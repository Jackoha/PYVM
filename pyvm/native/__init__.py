"""The C engine (core.c), compiled on first use and loaded with ctypes.

The hart runs in C (see core.c for exactly what); the few instructions it hands
back run in Python.  There is no other engine, so a C compiler is required the
first time: load() raises VMError, saying what to install, when there is none.
The compiled library is kept in ~/.cache/pyvm (or $PYVM_CACHE_DIR).
"""

import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
import sysconfig

from ..errors import VMError

TLB_SIZE = 4096
PMP_MAX = 64
EXIT_BUDGET, EXIT_TRAP, EXIT_PYTHON, EXIT_STOP = 0, 1, 2, 3

_HERE = os.path.dirname(os.path.abspath(__file__))
_lib = None


class Hart(ctypes.Structure):
    _fields_ = [
        ('pc', ctypes.c_uint64),
        ('mstatus', ctypes.c_uint64),
        ('satp', ctypes.c_uint64),
        ('priv', ctypes.c_uint64),
        ('status', ctypes.c_uint64),
        ('cause', ctypes.c_uint64),
        ('tval', ctypes.c_uint64),
        ('count', ctypes.c_uint64),
        ('ram', ctypes.c_void_p),
        ('ram_size', ctypes.c_uint64),
        ('x', ctypes.c_void_p),
        ('f', ctypes.c_void_p),
        ('mtime', ctypes.c_uint64),
        ('mcounteren', ctypes.c_uint64),
        ('scounteren', ctypes.c_uint64),
        ('mip', ctypes.c_uint64),
        ('mie', ctypes.c_uint64),
        ('mideleg', ctypes.c_uint64),
        ('reservation', ctypes.c_uint64),
        ('instret', ctypes.c_uint64),
        ('medeleg', ctypes.c_uint64),
        ('stvec', ctypes.c_uint64),
        ('sepc', ctypes.c_uint64),
        ('scause', ctypes.c_uint64),
        ('stval', ctypes.c_uint64),
        ('sscratch', ctypes.c_uint64),
        ('fflags', ctypes.c_uint64),
        ('frm', ctypes.c_uint64),
        ('npmp', ctypes.c_uint64),
        ('pmp', ctypes.c_uint64 * (4 * PMP_MAX)),      # (lo, hi, perm, locked) entries
        ('tlb', ctypes.c_uint64 * (3 * TLB_SIZE)),     # (tag, off, perm) entries
    ]


def _cache_dir():
    return os.environ.get('PYVM_CACHE_DIR') or os.path.join(
        os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache'),
        'pyvm')


def _build():
    """Path of the compiled library, building it if this core.c is new."""
    src = os.path.join(_HERE, 'core.c')
    with open(src, 'rb') as f:
        code = f.read()
    extra = os.environ.get('PYVM_NATIVE_CFLAGS', '').split()
    tag = hashlib.sha1(code + sys.platform.encode() + ' '.join(extra).encode() +
                       (sysconfig.get_platform() or '').encode()).hexdigest()[:16]
    out_dir = _cache_dir()
    so = os.path.join(out_dir, 'core-%s.so' % tag)
    if os.path.exists(so):
        return so
    cc = os.environ.get('CC') or shutil.which('cc') or shutil.which('gcc') or \
        shutil.which('clang')
    if not cc:
        raise VMError('no C compiler found; pyvm needs one the first time it runs '
                      '(on Debian or Ubuntu: sudo apt install gcc)')
    try:
        # 0700: this is code we are about to load, so nobody else may replace it
        os.makedirs(out_dir, mode=0o700, exist_ok=True)
        tmp = '%s.%d.tmp' % (so, os.getpid())
        p = subprocess.run([cc, '-O2', '-frounding-math', '-shared', '-fPIC'] + extra +
                           ['-o', tmp, src, '-lm'],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        if p.returncode:
            raise VMError('compiling %s failed:\n%s'
                          % (src, p.stdout.decode(errors='replace')[-2000:]))
        os.replace(tmp, so)
    except (OSError, subprocess.SubprocessError) as e:
        raise VMError('compiling %s failed: %s' % (src, e))
    return so


def load():
    """The ctypes library.  Raises VMError when it cannot be built or loaded."""
    global _lib
    if _lib is None:
        so = _build()
        try:
            lib = ctypes.CDLL(so)
        except OSError as e:
            raise VMError('loading %s failed: %s' % (so, e))
        lib.run.argtypes = [ctypes.POINTER(Hart), ctypes.c_uint64]
        lib.run.restype = None
        lib.flush.argtypes = [ctypes.POINTER(Hart)]
        lib.flush.restype = None
        _lib = lib
    return _lib

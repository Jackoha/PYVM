"""pyvm command line.

    python -m pyvm                    open the window and choose a machine
    python -m pyvm -k Image -d x.img  boot straight away (what the window does)
"""

import argparse
import sys
import time

from . import net as netbackend
from .console import Console
from .machine import Machine
from .errors import VMError


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog='python -m pyvm',
        description='RISC-V RV64GC virtual machine that boots Linux. With no arguments '
                    'it opens a window to choose a machine from.',
        epilog='network backends:\n' + netbackend.describe_options(),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-k', '--kernel', help='Linux kernel: arch/riscv/boot/Image (or a vmlinux ELF)')
    p.add_argument('-i', '--initrd', help='initramfs / initrd image')
    p.add_argument('-d', '--disk', help='raw disk image, appears as /dev/vda')
    p.add_argument('-a', '--append', help='kernel command line (replaces the default)')
    p.add_argument('-m', '--mem', type=int, default=128, help='RAM size in MiB (default 128)')
    p.add_argument('-n', '--net', default='user', metavar='SPEC',
                   help='network backend: user[,OPT=VAL...], tap[,...] or none '
                        '(default: user); see below')
    p.add_argument('--bios', help='M-mode firmware (e.g. OpenSBI fw_jump.bin) instead of the '
                                  'built-in Python SBI')
    p.add_argument('--bare', metavar='ELF', help='run a bare-metal program in M-mode '
                                                 '(e.g. riscv-tests); exit code = test result')
    p.add_argument('--resume', metavar='NAME', help='thaw a frozen machine saved under '
                                                    'NAME (see .pyvm-snapshots) and carry on')
    p.add_argument('--no-realtime', action='store_true',
                   help='deterministic time: idle periods are skipped instead of slept')
    p.add_argument('--max-insns', type=int, help='stop after this many instructions')
    p.add_argument('--stats', action='store_true', help='print instruction count and speed at exit')
    a = p.parse_args(argv)
    if not (a.kernel or a.bare or a.resume):
        p.error('need --kernel (Linux), --bare (bare-metal program) or --resume')
    return a


def resume(console, a):
    """Thaw a frozen machine and return (Machine, net backend).  The guest picks
    up exactly where it was; the network starts fresh (see pyvm/snapshot.py)."""
    from . import snapshot
    if not snapshot.exists('.', a.resume):
        raise VMError('no snapshot named %r (look in %s)'
                      % (a.resume, snapshot.SNAP_DIR))
    meta = snapshot.load_meta('.', a.resume)
    backend = netbackend.create(meta.get('net') or 'none')
    disk = snapshot.working_disk('.', a.resume)
    m = Machine(console, mem_mb=meta['mem_mb'], disk=disk,
                realtime=not a.no_realtime, net=backend)
    snapshot.restore_into(m, '.', a.resume)
    m.snap_meta = {'root': '.', 'net': meta.get('net', ''), 'kernel': meta.get('kernel', '')}
    if console.tty:
        sys.stderr.write('pyvm: resumed "%s" (%d MiB RAM). '
                         'Ctrl-A X quits, Ctrl-A S freezes.\r\n' % (a.resume, meta['mem_mb']))
        if m.net is not None:
            sys.stderr.write('pyvm: %s\r\n' % backend.describe())
    return m, backend


def default_bootargs(a):
    args = 'console=ttyS0 earlycon=sbi'
    if a.disk and not a.initrd:
        args += ' root=/dev/vda rw'
    return args


def read(path, limit):
    try:
        with open(path, 'rb') as f:
            data = f.read(limit + 1)
    except OSError as e:
        raise VMError('cannot read %r: %s' % (path, e.strerror))
    if len(data) > limit:
        raise VMError('%s is larger than guest RAM (%d bytes)' % (path, limit))
    return data


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        from .gui import choose
        try:
            argv = choose('.')
        except VMError as e:
            sys.stderr.write('pyvm: %s\n' % e)
            return 1
        if argv is None:
            return 0                        # the window was closed
    a = parse_args(argv)
    console = Console()
    code = 1
    m = None
    backend = None
    netstats = None
    t0 = time.monotonic()
    try:
        if a.resume:
            m, backend = resume(console, a)
        else:
            backend = None if a.bare else netbackend.create(a.net)
            m = Machine(console, mem_mb=a.mem, disk=a.disk,
                        realtime=not a.no_realtime, net=backend)
            limit = m.ram_size
            if a.bare:
                m.boot_bare(read(a.bare, limit))
            else:
                bootargs = a.append if a.append is not None else default_bootargs(a)
                m.boot_linux(read(a.kernel, limit),
                             read(a.initrd, limit) if a.initrd else None, bootargs,
                             bios=read(a.bios, limit) if a.bios else None)
                m.snap_meta = {'root': '.', 'net': a.net or '', 'kernel': a.kernel or ''}
                if console.tty:
                    sys.stderr.write('pyvm: RISC-V RV64GC, %d MiB RAM. '
                                     'Ctrl-A X quits, Ctrl-A S freezes.\r\n' % a.mem)
                    if m.net is not None:
                        sys.stderr.write('pyvm: %s\r\n' % backend.describe())
        code = m.run(a.max_insns)
        reason = getattr(m, 'halt_reason', '')
        if not a.bare or a.stats:
            sys.stderr.write('\r\npyvm: %s (exit code %d)\r\n' % (reason, code))
    except VMError as e:
        console.flush()
        sys.stderr.write('\r\npyvm: fatal: %s\r\n' % e)
        if m is not None:
            sys.stderr.write(m.cpu.dump().replace('\n', '\r\n') + '\r\n')
        code = 1
    except KeyboardInterrupt:
        sys.stderr.write('\r\npyvm: interrupted\r\n')
        code = 130
    finally:
        if m is not None:
            netstats = m.net.stats() if m.net is not None else None
            m.close()
        elif backend is not None:
            backend.close()                 # the board could not be built
        console.close()
    if a.stats and m is not None:
        dt = time.monotonic() - t0
        n = m.stats_insns
        sys.stderr.write('pyvm: %d instructions in %.1f s (%.2f MIPS)\n'
                         % (n, dt, n / dt / 1e6 if dt else 0))
        if netstats:
            sys.stderr.write('pyvm: %s\n' % netstats)
    return code


if __name__ == '__main__':
    sys.exit(main())

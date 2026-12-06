"""pyvm command line:  python -m pyvm --kernel Image [--initrd rootfs.cpio] ..."""

import argparse
import sys
import time

from . import jit
from . import native
from . import net as netbackend
from .console import Console
from .machine import Machine
from .errors import VMError


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog='python -m pyvm',
        description='RISC-V RV64GC virtual machine written in Python. Boots Linux.',
        epilog='network backends:\n' + netbackend.describe_options(),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-k', '--kernel', help='Linux kernel: arch/riscv/boot/Image (or a vmlinux ELF)')
    p.add_argument('-i', '--initrd', help='initramfs / initrd image')
    p.add_argument('-d', '--disk', help='raw disk image, appears as /dev/vda')
    p.add_argument('--disk-ro', action='store_true', help='attach the disk read-only')
    p.add_argument('-a', '--append', help='kernel command line (replaces the default)')
    p.add_argument('-m', '--mem', type=int, default=128, help='RAM size in MiB (default 128)')
    p.add_argument('--dtb', help='use this device tree blob instead of the generated one')
    p.add_argument('--dump-dtb', metavar='FILE', help='write the generated device tree and exit')
    p.add_argument('-M', '--menu', action='store_true',
                   help='choose kernel, root filesystem and options from a menu first '
                        '(the default when run with no arguments on a terminal)')
    p.add_argument('-n', '--net', default='user', metavar='SPEC',
                   help='network backend: user[,OPT=VAL...], tap[,...] or none '
                        '(default: user); see below')
    p.add_argument('--net-dump', metavar='FILE',
                   help='write every frame the NIC sees to FILE in pcap format')
    p.add_argument('--bios', help='M-mode firmware (e.g. OpenSBI fw_jump.bin) instead of the '
                                  'built-in Python SBI')
    p.add_argument('--bare', metavar='ELF', help='run a bare-metal program in M-mode '
                                                 '(e.g. riscv-tests); exit code = test result')
    p.add_argument('--no-realtime', action='store_true',
                   help='deterministic time: idle periods are skipped instead of slept')
    p.add_argument('--max-insns', type=int, help='stop after this many instructions')
    p.add_argument('--stats', action='store_true', help='print instruction count and speed at exit')
    p.add_argument('--no-native', action='store_true',
                   help='do not use the C core (pyvm/native): run everything in Python')
    p.add_argument('--no-jit', action='store_true',
                   help='without the C core: interpret only, do not compile hot code '
                        'into Python functions')
    p.add_argument('--jit-workers', type=int, metavar='N',
                   help='background processes compiling hot code (default: one per '
                        'spare CPU, at most 2; 0 compiles in the emulator itself)')
    p.add_argument('--no-jit-cache', action='store_true',
                   help='neither read nor write the compiled-code cache '
                        '(~/.cache/pyvm, or $PYVM_CACHE_DIR)')
    p.add_argument('--untrusted', action='store_true',
                   help='reduce the attack surface for hostile guests: pure Python '
                        'interpreter, no network, read-only disk, and no code caches')
    a = p.parse_args(argv)
    if not (a.kernel or a.bare):
        p.error('need --kernel (Linux) or --bare (bare-metal program)')
    return a


def make_net(a):
    """Build the network backend, or None when there is to be no NIC."""
    if a.bare or a.net is None:
        return None, None
    backend = netbackend.create(a.net)
    if backend is None:
        return None, None
    dump = None
    if a.net_dump:
        from .net.pcap import PcapWriter
        dump = PcapWriter(a.net_dump)
    return backend, dump


def default_bootargs(a):
    args = 'console=ttyS0 earlycon=sbi'
    if a.disk and not a.initrd:
        args += ' root=/dev/vda rw'
    return args


def read(path, limit=None):
    try:
        with open(path, 'rb') as f:
            data = f.read() if limit is None else f.read(limit + 1)
    except OSError as e:
        raise VMError('cannot read %r: %s' % (path, e.strerror))
    if limit is not None and len(data) > limit:
        raise VMError('%s is larger than guest RAM (%d bytes)' % (path, limit))
    return data


def pick_from_menu(argv):
    """Resolve the boot menu into an argument list, or None if it was cancelled.

    Arguments given alongside --menu are kept and placed after the menu's own,
    so they still win -- `--menu -m 512` boots the menu's choice with 512 MiB."""
    rest = [x for x in argv if x not in ('--menu', '-M')]
    asked = len(rest) != len(argv)
    if not asked and rest:
        return rest
    if not asked and not interactive():
        return rest                     # no menu without a terminal: let argparse complain
    from .launcher import choose
    picked = choose('.')
    if picked is None:
        return None
    return picked + rest


def interactive():
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = pick_from_menu(argv)
    if argv is None:
        sys.stderr.write('pyvm: cancelled\n')
        return 0
    a = parse_args(argv)
    if a.untrusted:
        # ctypes/native code, generated Python, writable disks, and host sockets
        # are useful accelerators/devices, but none is needed to emulate RISC-V.
        # Keep the hostile-guest boundary inside ordinary Python and guest RAM.
        native.ENABLED = False
        jit.ENABLED = False
        jit.CACHE = False
        jit.WORKERS = 0
        a.disk_ro = True
        a.net = 'none'
        a.net_dump = None
    if a.no_native:
        native.ENABLED = False
    if a.no_jit:
        jit.ENABLED = False
    if a.jit_workers is not None:
        jit.WORKERS = max(0, a.jit_workers)
    if a.no_jit_cache:
        jit.CACHE = False
    console = Console()
    code = 1
    m = None
    backend = dump = None
    netstats = None
    t0 = time.monotonic()
    try:
        backend, dump = make_net(a)
        m = Machine(console, mem_mb=a.mem, disk=a.disk, disk_readonly=a.disk_ro,
                    realtime=not a.no_realtime, net=backend, net_dump=dump)
        image_limit = m.ram_size
        if a.bare:
            m.boot_bare(read(a.bare, image_limit))
        else:
            bootargs = a.append if a.append is not None else default_bootargs(a)
            if a.dump_dtb:
                m.boot_linux(read(a.kernel, image_limit),
                             read(a.initrd, image_limit) if a.initrd else None, bootargs)
                blob = m.dtb_blob
                with open(a.dump_dtb, 'wb') as f:
                    f.write(blob)
                console.close()
                print('wrote %s (%d bytes)' % (a.dump_dtb, len(blob)))
                return 0
            m.boot_linux(read(a.kernel, image_limit),
                         read(a.initrd, image_limit) if a.initrd else None, bootargs,
                         dtb=read(a.dtb, image_limit) if a.dtb else None,
                         bios=read(a.bios, image_limit) if a.bios else None)
            if console.tty:
                sys.stderr.write('pyvm: RISC-V RV64GC, %d MiB RAM. Press Ctrl-A X to quit.\r\n'
                                 % a.mem)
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
        else:
            # Machine construction can fail after a TAP/capture file was opened.
            if backend is not None:
                backend.close()
            if dump is not None:
                dump.close()
        console.close()
    if a.stats and m is not None:
        dt = time.monotonic() - t0
        n = m.stats_insns
        sys.stderr.write('pyvm: %d instructions in %.1f s (%.2f MIPS)\n'
                         % (n, dt, n / dt / 1e6 if dt else 0))
        if m.cpu.native is not None:
            sys.stderr.write('pyvm: native core: on\n')
        else:
            sys.stderr.write('pyvm: native core: off (%s)\n' % native.error)
        j = m.cpu.jit
        if j.hot > 0 and m.cpu.native is None:
            sys.stderr.write('pyvm: jit: %d regions installed, %d compiled code objects%s%s\n'
                             % (j.compiled, len(j.codes),
                                ', %d builds failed' % j.failed if j.failed else '',
                                ', cache %s' % j.cache_path if j.cache_path else ''))
        if netstats:
            sys.stderr.write('pyvm: %s\n' % netstats)
    return code


if __name__ == '__main__':
    sys.exit(main())

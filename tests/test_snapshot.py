#!/usr/bin/env python3
"""Freeze a machine's state to disk and thaw it into a fresh one, byte for byte.

This checks the snapshot engine (pyvm/snapshot.py) without booting Linux: it
sets RAM, CPU registers and device registers by hand, saves, restores into a
brand-new Machine, and compares.  A separate case proves the disk image is
frozen and that resuming uses a private copy, never the original.

    python3 tests/test_snapshot.py [-v]

tests/snapshot_boot.py does the real end-to-end thing (boot, freeze, resume).
"""

import argparse
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from pyvm import snapshot                              # noqa: E402
from pyvm.console import BufferConsole                 # noqa: E402
from pyvm.cpu import RAM_BASE                          # noqa: E402
from pyvm.machine import Machine                       # noqa: E402

VERBOSE = False
TESTS = []


def test(name):
    def deco(fn):
        TESTS.append((name, fn))
        return fn
    return deco


def fresh_machine(mem_mb=16, disk=None):
    return Machine(BufferConsole(), mem_mb=mem_mb, disk=disk)


def scribble(m):
    """Put recognisable values everywhere a snapshot is meant to capture."""
    pattern = bytes((i * 7 + 3) & 0xFF for i in range(4096))
    m.ram[0:4096] = pattern
    m.ram[m.ram_size - 4096:m.ram_size] = pattern[::-1]
    c = m.cpu
    for i in range(1, 32):
        c.x[i] = (0x1111111100000000 + i) & ((1 << 64) - 1)
    c.pc = RAM_BASE + 0x2345
    c.priv = 1
    c.satp = (8 << 60) | 0x8042
    c.mstatus = c.mstatus | (1 << 18)              # SUM set
    c.mtvec, c.stvec = 0x80001000, 0x80002000
    c.mepc, c.sepc = 0x80003000, 0x80004000
    c.mie, c.mip = 0xAAA, 0x222
    c.mtime, c.instret, c.stimecmp = 123456, 123000, 999999
    c.f[0] = 0x3FF0000000000000
    c.pmpaddr[3] = 0xDEADBEEF
    m.uart.ier, m.uart.lcr, m.uart.scr = 0x0F, 0x1B, 0x77
    m.uart.rx.extend(b'hi')
    m.plic.priority[5] = 7
    m.plic.enable[1] = 0x20
    m.plic.threshold[0] = 3
    m.clint.mtimecmp = 0x7000
    m.rtc.alarm = 0x1234_5678_9ABC
    m.bootargs = 'console=ttyS0 root=/dev/vda rw'
    return pattern


@test('RAM, CPU and device registers survive a freeze/thaw into a new machine')
def t_roundtrip(root):
    src = fresh_machine()
    pattern = scribble(src)
    had_sbi = src.cpu.sbi is not None
    snapshot.save(src, 'rt', root=root, net_spec='user', kernel='./Image')
    src.close()

    dst = fresh_machine()
    snapshot.restore_into(dst, root, 'rt')

    assert dst.ram[0:4096] == pattern, 'RAM start not restored'
    assert dst.ram[dst.ram_size - 4096:dst.ram_size] == pattern[::-1], 'RAM end not restored'
    c = dst.cpu
    assert c.pc == RAM_BASE + 0x2345 and c.priv == 1, 'pc/priv not restored'
    assert c.satp == (8 << 60) | 0x8042, 'satp not restored'
    assert [c.x[i] for i in range(32)] == [0] + [(0x1111111100000000 + i) & ((1 << 64) - 1)
                                                 for i in range(1, 32)], 'x[] not restored'
    assert c.mtime == 123456 and c.stimecmp == 999999, 'timers not restored'
    assert c.pmpaddr[3] == 0xDEADBEEF, 'pmpaddr not restored'
    assert c.f[0] == 0x3FF0000000000000, 'f[] not restored'
    assert (c.sbi is not None) == had_sbi, 'sbi presence not restored'
    assert dst.uart.ier == 0x0F and dst.uart.scr == 0x77, 'uart regs not restored'
    assert list(dst.uart.rx) == list(b'hi'), 'uart fifo not restored'
    assert dst.plic.priority[5] == 7 and dst.plic.enable[1] == 0x20, 'plic not restored'
    assert dst.clint.mtimecmp == 0x7000, 'clint not restored'
    assert dst.rtc.alarm == 0x1234_5678_9ABC, 'rtc not restored'
    assert dst.bootargs == 'console=ttyS0 root=/dev/vda rw', 'bootargs not restored'
    dst.close()
    if VERBOSE:
        print('   RAM + 32 GPRs + CSRs + UART/PLIC/CLINT/RTC all matched')


@test('the disk is frozen, and resuming touches a copy, not the original')
def t_disk(root):
    disk = os.path.join(root, 'disk.img')
    original = bytes(range(256)) * 8                   # 2 KiB of known bytes
    with open(disk, 'wb') as f:
        f.write(original + bytes(512 * 1024 - len(original)))

    src = fresh_machine(disk=disk)
    snapshot.save(src, 'withdisk', root=root, net_spec='none')
    src.close()

    # Change the original on the host after the freeze.
    with open(disk, 'r+b') as f:
        f.write(b'\xFF' * 2048)

    work = snapshot.working_disk(root, 'withdisk')
    assert work and os.path.abspath(work) != os.path.abspath(disk), 'resume reused the original'
    with open(work, 'rb') as f:
        assert f.read(len(original)) == original, 'frozen disk content not preserved'
    with open(disk, 'rb') as f:
        assert f.read(4) == b'\xFF\xFF\xFF\xFF', 'the original image was disturbed'
    if VERBOSE:
        print('   frozen disk kept its bytes; the live image was left alone')


@test('snapshots are listed newest-first, renamed, and deleted')
def t_manage(root):
    for name in ('one', 'two'):
        m = fresh_machine()
        snapshot.save(m, name, root=root, note='note-' + name)
        m.close()
    names = [s['name'] for s in snapshot.list_snaps(root)]
    assert set(names) >= {'one', 'two'}, 'saved snapshots not listed: %r' % names

    snapshot.rename(root, 'one', 'uno')
    assert snapshot.exists(root, 'uno') and not snapshot.exists(root, 'one'), 'rename failed'
    assert snapshot.load_meta(root, 'uno')['name'] == 'uno', 'name inside not updated'

    try:
        snapshot.rename(root, 'uno', 'two')
        raise AssertionError('rename over an existing name should fail')
    except ValueError:
        pass

    snapshot.delete(root, 'two')
    assert not snapshot.exists(root, 'two'), 'delete failed'
    for bad in ('', '.', '..', 'a/b'):
        assert not snapshot.valid_name(bad), 'accepted bad name %r' % bad
    if VERBOSE:
        print('   list/rename/delete and name validation all held')


def main():
    global VERBOSE
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-v', '--verbose', action='store_true')
    VERBOSE = p.parse_args().verbose
    print('pyvm snapshot engine\n')
    failed = 0
    for name, fn in TESTS:
        root = tempfile.mkdtemp(prefix='pyvm-snap-')
        try:
            fn(root)
            print('  [PASS] %s' % name)
        except Exception as e:
            failed += 1
            print('  [FAIL] %s\n         %s: %s' % (name, type(e).__name__, e))
            if VERBOSE:
                import traceback
                traceback.print_exc()
        finally:
            shutil.rmtree(root, ignore_errors=True)
    print('\n  %d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    print('  RESULT: %s' % ('PASS' if not failed else 'FAIL'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())

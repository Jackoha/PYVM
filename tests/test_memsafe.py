#!/usr/bin/env python3
"""Hostile-guest tests: what a malicious guest must not be able to do.

Each test plays a guest that breaks the rules -- malformed virtqueues, page
tables built to exhaust the host, writes past the end of the disk -- by driving
the machine directly, with no kernel.  A guest may wreck itself; it must not
hang the VM, grow the host's memory or disk without bound, or reach memory it
was not given.

    python3 tests/test_memsafe.py [-v]
"""

import os
import shutil
import signal
import stat
import struct
import time
import threading
import sys
import tempfile
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from pyvm import cpu as cpumod, snapshot                    # noqa: E402
from pyvm.console import BufferConsole                      # noqa: E402
from pyvm.errors import Trap                                # noqa: E402
from pyvm.machine import Machine, RAM_BASE, UART_BASE       # noqa: E402
from pyvm.net import frame, slirp                           # noqa: E402

TESTS = []
M64 = (1 << 64) - 1
MB = 1 << 20
DESC, AVAIL, USED, BUF = (RAM_BASE + k * 0x10000 for k in (1, 2, 3, 4))
NEXT, WRITE, INDIRECT = 1, 2, 4
NEEDS_RESET = 0x40


def test(name):
    def deco(fn):
        TESTS.append((name, fn))
        return fn
    return deco


class Backend:
    """A network backend that only remembers what the guest sent."""
    mac, mtu = b'\x52\x54\0\0\0\1', 1500

    def __init__(self):
        self.sent, self.inbox = [], []

    def start(self, wake=None):
        pass

    def close(self):
        pass

    def send(self, f):
        self.sent.append(f)

    def recv(self):
        return self.inbox.pop(0) if self.inbox else None


def machine(tmp=None, **kw):
    if tmp:
        kw['disk'] = os.path.join(tmp, 'disk.img')
        with open(kw['disk'], 'wb') as f:
            f.write(b'D' * 8192)
    return Machine(BufferConsole(), mem_mb=16, **kw)


def setup_queue(dev, qi=0, desc=DESC, avail=AVAIL, used=USED):
    dev.write(0x30, 4, qi)
    dev.write(0x38, 4, 8)
    for off, v in ((0x80, desc), (0x90, avail), (0xA0, used)):
        dev.write(off, 4, v & 0xFFFFFFFF)
        dev.write(off + 4, 4, v >> 32)
    dev.write(0x44, 4, 1)
    dev.write(0x70, 4, 15)


def submit(m, dev, descs, qi=0):
    """Post one chain of (addr, len, flags) and kick the device."""
    for k, (a, n, fl) in enumerate(descs):
        if k + 1 < len(descs):
            fl |= NEXT
        m.phys_write(DESC + 16 * k, struct.pack('<QIHH', a, n, fl, k + 1))
    idx = struct.unpack('<H', m.phys_read(AVAIL + 2, 2))[0]
    m.phys_write(AVAIL + 4 + 2 * (idx % 8), struct.pack('<H', 0))
    m.phys_write(AVAIL + 2, struct.pack('<H', (idx + 1) & 0xFFFF))
    dev.write(0x50, 4, qi)


def blk(m, rtype, sector, data):
    """A block request; returns its status byte (0xEE if none was written)."""
    m.phys_write(BUF, struct.pack('<IIQ', rtype, 0, sector))
    m.phys_write(BUF + 32, b'\xEE')
    submit(m, m.disk, [(BUF, 16, 0)] + data + [(BUF + 32, 1, WRITE)])
    return m.phys_read(BUF + 32, 1)[0]


# ------------------------------------------------------------------ block device
@test('disk: ordinary reads and writes still work')
def t_disk_ok(tmp):
    m = machine(tmp)
    setup_queue(m.disk)
    m.phys_write(BUF + 0x1000, b'W' * 512)
    assert blk(m, 1, 15, [(BUF + 0x1000, 512, 0)]) == 0
    assert blk(m, 0, 15, [(BUF + 0x2000, 512, WRITE)]) == 0
    assert m.phys_read(BUF + 0x2000, 512) == b'W' * 512


@test('disk: a write past the end cannot grow the host file')
def t_disk_grow(tmp):
    m = machine(tmp)
    setup_queue(m.disk)
    st = blk(m, 1, 1 << 21, [(BUF + 0x1000, 512, 0)])
    size = os.path.getsize(m.disk.path)
    assert size == 8192, 'the host file grew to %d bytes' % size
    assert st == 1, 'status %#x, wanted IOERR' % st
    assert blk(m, 1, 15, [(BUF + 0x1000, 1024, 0)]) == 1, 'a write straddling the end passed'


@test('disk: absurd sector numbers and lengths are refused')
def t_disk_huge(tmp):
    m = machine(tmp)
    setup_queue(m.disk)
    assert blk(m, 0, M64, [(BUF + 0x1000, 512, WRITE)]) == 1
    asked = []
    real = os.pread
    os.pread = lambda fd, n, pos: asked.append(n) or real(fd, min(n, 4096), pos)
    try:
        blk(m, 0, 0, [(BUF + 0x1000, 0xFFFFFFF, WRITE)])
    finally:
        os.pread = real
    assert max(asked or [0]) <= 16 * MB, 'tried to allocate %d MiB' % (max(asked) >> 20)


# ------------------------------------------------------------------ virtqueues
@test('virtio: a self-referencing indirect descriptor cannot hang the VM')
def t_indirect_loop(tmp):
    m = machine(tmp)
    setup_queue(m.disk)
    submit(m, m.disk, [(DESC, 16, INDIRECT)])
    assert m.disk.read(0x70, 4) & NEEDS_RESET


@test('virtio: overlapping rings cannot keep the device busy for ever')
def t_ring_alias(tmp):
    m = machine(tmp)
    setup_queue(m.disk, used=AVAIL)
    submit(m, m.disk, [(BUF, 16, 0), (BUF + 32, 1, WRITE)])


@test('virtio: a bad guest address stops the device, not the VM')
def t_bad_addr(tmp):
    m = machine(tmp)
    setup_queue(m.disk)
    submit(m, m.disk, [(0x1000, 16, 0), (BUF + 32, 1, WRITE)])
    assert m.disk.read(0x70, 4) & NEEDS_RESET
    m.disk.write(0x70, 4, 0)                    # the driver may reset and carry on
    m.phys_write(AVAIL, bytes(64))
    setup_queue(m.disk)
    assert blk(m, 0, 0, [(BUF + 0x1000, 512, WRITE)]) == 0


@test('net: an oversized transmit is dropped, not assembled in host memory')
def t_net_huge(tmp):
    be = Backend()
    m = machine(net=be)
    setup_queue(m.net, qi=1)
    submit(m, m.net, [(RAM_BASE, 8 * MB, 0)] * 8, qi=1)
    assert not be.sent, 'forwarded a %d-byte frame' % len(be.sent[0])


# ------------------------------------------------------------------ other devices
@test('uart: loopback cannot queue unlimited bytes on the host')
def t_uart(tmp):
    m = machine()
    m.mmio_write(UART_BASE + 4, 1, 0x10)
    for _ in range(5000):
        m.mmio_write(UART_BASE, 1, 65)
    assert len(m.uart.rx) <= 16, '%d bytes queued' % len(m.uart.rx)


# ------------------------------------------------------------------ MMU and caches
def paged(m, leaf=0xDF, root=RAM_BASE + 0x100000):
    """S-mode with a gigapage at VA 0 -> RAM_BASE.  leaf: PTE flag bits."""
    m.phys_write(root, struct.pack('<Q', (RAM_BASE >> 2) | leaf))
    c = m.cpu
    c.priv, c.satp = 1, (8 << 60) | (root >> 12)
    c.mstatus |= cpumod.SUM
    c.flush_tlb()
    c.update_tlbs()
    return root


def faults(fn, *a):
    try:
        fn(*a)
    except Trap as t:
        return t.cause
    return None


@test('mmu: the software TLBs stay bounded')
def t_tlb(tmp):
    m = machine()
    # one table that is its own child at every level maps the whole address space
    root = RAM_BASE + 0x100000
    c = m.cpu
    m.phys_write(root, struct.pack('<Q', (root >> 2) | 1) * 511
                 + struct.pack('<Q', (RAM_BASE >> 2) | 0xCF))
    c.priv, c.satp = 1, (8 << 60) | (root >> 12)
    c.update_tlbs()
    top = max(getattr(cpumod, 'TLB_MAX', 0), 1 << 16) + 5000
    leaves = 0
    for i in range(top):                        # leaf slot 511 of each last-level view
        a = ((i // 511) << 30 | (i % 511) << 21 | 511 << 12)
        c.load_slow(a, 8)
        leaves += 1
    assert len(c.rtlb) < leaves, 'all %d translations were kept' % leaves


@test('mmu: superpage bookkeeping does not grow on repeated misses')
def t_super(tmp):
    m = machine()
    paged(m, 0xCF)
    c = m.cpu
    for _ in range(1000):
        c.wtlb.clear()
        c.store_slow(0x5000, 8, 1)
    n = sum(len(v) for v in c.super_regions.values())
    assert n <= 2, '%d records for one page' % n


@test('mmu: superpage entries are still flushed by a single-address sfence')
def t_super_flush(tmp):
    m = machine()
    paged(m, 0xCF)
    c = m.cpu
    c.load_slow(0x5000, 8)
    c.load_slow(0x9000, 8)
    c.flush_tlb(0x5000)
    assert not c.rtlb, 'stale translation survived: %r' % c.rtlb


@test('decoder: distinct instructions cannot fill host memory')
def t_decode(tmp):
    m = machine()
    from pyvm import decode
    limit = getattr(decode, 'CACHE_MAX', None)
    assert limit, 'the decode cache has no limit'
    decode.CACHE_MAX, old = 100, limit
    try:
        m = machine()
        c = m.cpu
        for k in range(1000):                   # addi x1, x0, k at successive addresses
            m.phys_write(RAM_BASE + 0x2000 + 4 * k, struct.pack('<I', (k << 20) | 0x93))
        c.pc = RAM_BASE + 0x2000
        c.reference = True                      # the side that decodes in Python
        done = 0
        while done < 1000:
            done += c.run_batch(1000 - done)
        assert c.x[1] == 999, 'eviction broke execution: x1=%d' % c.x[1]
    finally:
        decode.CACHE_MAX = old


@test('engine: a trap handler that itself faults cannot hang the VM')
def t_trap_loop(tmp):
    m = machine()
    c = m.cpu
    paged(m, 0)                                 # nothing is mapped
    c.priv, c.medeleg, c.stvec, c.pc = 1, 0xB3FF, 0x1000, 0x1000
    c.update_tlbs()
    signal.alarm(20)                            # it used to loop inside C for ever
    try:
        m.run(1000)
    finally:
        signal.alarm(0)
    assert 'limit' in m.halt_reason, m.halt_reason


@test('clock: a busy guest sees real time, not one tick per instruction')
def t_clock(tmp):
    con = BufferConsole()
    m = Machine(con, mem_mb=16)                 # realtime, as in normal use
    m.phys_write(RAM_BASE, struct.pack('<I', 0x0000006F))       # j .
    m.cpu.pc = RAM_BASE
    t0 = time.monotonic()
    threading.Timer(0.5, lambda: setattr(con, 'quit_requested', True)).start()
    m.run()
    host, guest = time.monotonic() - t0, m.cpu.mtime / 1e7
    assert abs(host - guest) < 0.1, '%.2f s passed, the guest saw %.2f' % (host, guest)


@test('engine: no load, store or fetch reaches outside guest RAM')
def t_engine_bounds(tmp):
    m = machine()
    c = m.cpu
    end = RAM_BASE + m.ram_size
    m.phys_write(RAM_BASE, struct.pack('<II', 0x0002B303, 0x0062B023))   # ld x6,(x5); sd x6,(x5)
    for a in (0, 8, RAM_BASE - 8, RAM_BASE - 1, end - 7, end - 1, end, end + 8,
              M64 - 7, M64, (1 << 63) + RAM_BASE, (1 << 32) + RAM_BASE):
        for k, cause in ((0, 5), (4, 7)):
            c.priv, c.pc, c.mcause, c.x[5] = 3, RAM_BASE + k, 0, a
            c.update_tlbs()
            assert c.run_batch(1) == 0 and c.mcause == cause, \
                'access at %#x gave cause %d' % (a, c.mcause)
    for a in (end, end - 2, RAM_BASE - 4, M64 - 3, 0):
        m.phys_write(end - 2, b'\x03\x00')      # a 32-bit instruction cut off by the end
        c.priv, c.pc, c.mcause = 3, a, 0
        c.update_tlbs()
        c.run_batch(1)
        assert c.mcause == 1, 'fetch at %#x gave cause %d' % (a, c.mcause)


@test('mmu: user/supervisor and read-only pages are enforced')
def t_perms(tmp):
    m = machine()
    c = m.cpu
    paged(m, 0xCF)                              # supervisor RWX
    assert faults(c.load_slow, 0, 8) is None
    c.priv = 0
    c.update_tlbs()
    assert faults(c.load_slow, 0, 8) == 13, 'user read a supervisor page'
    assert faults(c.fetch, 0) == 12, 'user executed a supervisor page'
    paged(m, 0xD3)                              # user, read-only
    c.priv = 0
    c.update_tlbs()
    assert faults(c.load_slow, 0, 8) is None
    assert faults(c.store_slow, 0, 8, 1) == 15, 'user wrote a read-only page'
    paged(m, 0xDF)
    c.mstatus &= ~cpumod.SUM
    c.update_tlbs()
    assert faults(c.load_slow, 0, 8) == 13, 'kernel read a user page without SUM'
    assert faults(c.fetch, 0) == 12, 'kernel executed a user page'


@test('mmu: reserved page-table bits fault')
def t_reserved(tmp):
    m = machine()
    root = paged(m, 0xCF)
    pte = struct.unpack('<Q', m.phys_read(root, 8))[0]
    for bit in (54, 61, 63):
        m.phys_write(root, struct.pack('<Q', pte | 1 << bit))
        m.cpu.flush_tlb()
        assert faults(m.cpu.load_slow, 0, 8) == 13, 'PTE bit %d was ignored' % bit


@test('pmp: firmware memory is closed to the kernel')
def t_pmp(tmp):
    m = machine()
    c = m.cpu
    c.load_slow(RAM_BASE, 8)
    # entry 0: first 64 KiB, no access; entry 1: everything, RWX (as OpenSBI does)
    c.csr_op(0x3B0, 1, (RAM_BASE >> 2) | (0x10000 >> 3) - 1, True, 0)
    c.csr_op(0x3B1, 1, (1 << 54) - 1, True, 0)
    c.csr_op(0x3A0, 1, 0x1F18, True, 0)
    assert faults(c.load_slow, RAM_BASE, 8) is None, 'M-mode must be unaffected'
    c.priv = 1
    c.update_tlbs()
    assert faults(c.load_slow, RAM_BASE + 0x100, 8) == 5, 'kernel read firmware memory'
    assert faults(c.store_slow, RAM_BASE + 0x100, 8, 0) == 7, 'kernel wrote firmware memory'
    assert faults(c.amo_offset, RAM_BASE + 0x100) == 7
    assert faults(c.fetch, RAM_BASE) == 1
    assert faults(c.load_slow, RAM_BASE + 0x10000, 8) is None
    # page tables placed in firmware memory must not be walked either
    c.satp = (8 << 60) | (RAM_BASE >> 12)
    c.flush_tlb()
    assert faults(c.load_slow, 0, 8) == 5


@test('pmp: a locked entry binds M-mode and cannot be rewritten')
def t_pmp_lock(tmp):
    m = machine()
    c = m.cpu
    c.csr_op(0x3B0, 1, (RAM_BASE >> 2) | (0x10000 >> 3) - 1, True, 0)
    c.csr_op(0x3A0, 1, 0x99, True, 0)           # L, NAPOT, R
    assert faults(c.load_slow, RAM_BASE, 8) is None
    assert faults(c.store_slow, RAM_BASE, 8, 0) == 7
    c.csr_op(0x3A0, 1, 0, True, 0)
    c.csr_op(0x3B0, 1, 0, True, 0)
    assert faults(c.store_slow, RAM_BASE, 8, 0) == 7, 'the lock was undone'


# ------------------------------------------------------------------ network stack
@test('slirp: data beyond the advertised window is not buffered')
def t_slirp_window(tmp):
    s = slirp.Slirp()

    class Stuck:
        def send(self, d):
            raise BlockingIOError()

    c = slirp._Tcp(s, (s.guest_ip, 1000, s.host_ip, 80), Stuck(), slirp.ESTABLISHED)
    seq = 0
    for _ in range(300):
        c.on_segment(seq & 0xFFFFFFFF, 0, 0, 65535, b'x' * 1400, b'')
        seq += 1400
    assert len(c.to_host) <= slirp.RCV_BUF, '%d bytes buffered' % len(c.to_host)


@test('slirp: unfinished IP fragments are bounded')
def t_slirp_frags(tmp):
    s = slirp.Slirp()
    base = {'src': s.guest_ip, 'dst': s.host_ip, 'proto': 17, 'mf': True}
    for ident in range(2000):
        s._reassemble(dict(base, ident=ident, off=8, payload=b'x' * 1400))
    for off in range(8, 65000, 8):
        s._reassemble(dict(base, ident=1, off=off, payload=b'x' * 1400))
    held = sum(len(p) for v in s.frags.values() for p in v[1].values())
    assert held <= 8 * MB, '%d MiB held' % (held >> 20)


@test('slirp: the number of host sockets is limited')
def t_slirp_flows(tmp):
    s = slirp.Slirp()
    opened = []

    class Sock:
        def __init__(self, *a):
            opened.append(self)

        def __getattr__(self, k):
            return lambda *a: 0

    real, slirp.socket.socket = slirp.socket.socket, Sock
    try:
        for port in range(1, 3000):
            s._udp(s.guest_ip, s.host_ip, frame.build_udp(s.guest_ip, s.host_ip, port + 100, 9, b'x'))
    finally:
        slirp.socket.socket = real
    assert len(opened) > 100 and len(s.udp) <= 1000, '%d sockets open' % len(s.udp)


# ------------------------------------------------------------------ snapshots
@test('snapshot: a RAM dump is private to its owner')
def t_snap_private(tmp):
    old = os.umask(0o022)
    try:
        snapshot.save(machine(), 's', root=tmp)
    finally:
        os.umask(old)
    mode = stat.S_IMODE(os.stat(snapshot._dir(tmp, 's')).st_mode)
    assert not mode & 0o077, 'snapshot directory is mode %o' % mode


def alarm(*_):
    raise TimeoutError('hung')


def main():
    verbose = '-v' in sys.argv
    signal.signal(signal.SIGALRM, alarm)
    failed = 0
    print('pyvm against a hostile guest\n')
    for name, fn in TESTS:
        tmp = tempfile.mkdtemp(prefix='pyvm-memsafe-')
        signal.alarm(20)
        try:
            fn(tmp)
            print('  [PASS] %s' % name)
        except (Exception, AssertionError) as e:
            failed += 1
            print('  [FAIL] %s\n         %s: %s' % (name, type(e).__name__, e))
            if verbose:
                traceback.print_exc()
        finally:
            signal.alarm(0)
            shutil.rmtree(tmp, ignore_errors=True)
    print('\n  %d/%d passed\n  RESULT: %s'
          % (len(TESTS) - failed, len(TESTS), 'FAIL' if failed else 'PASS'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())

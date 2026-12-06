#!/usr/bin/env python3
"""Adversarial boundary tests that do not need a kernel or network access."""

import os
import struct
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from pyvm.cpu import CPU, M64, MAX_TLB_ENTRIES, MTIP, RAM_BASE      # noqa: E402
from pyvm.__main__ import parse_args                                # noqa: E402
from pyvm.devices.virtio import DESC_NEXT, VirtioMMIO              # noqa: E402
from pyvm.devices.virtio_blk import S_IOERR, T_OUT, VirtioBlock    # noqa: E402
from pyvm.devices.uart import FIFO_SIZE, UART16550                 # noqa: E402
from pyvm.errors import VMError                                    # noqa: E402
from pyvm.machine import Machine                                   # noqa: E402
from pyvm.net import frame                                         # noqa: E402
from pyvm.net.slirp import MAX_FRAGS, Slirp                         # noqa: E402


class Plic:
    def set_irq(self, irq, level):
        pass


class Memory:
    def __init__(self, size=4 << 20):
        self.ram = bytearray(size)
        self.ram_size = size
        self.plic = Plic()

    def phys_valid(self, pa, n):
        off = pa - RAM_BASE
        return n >= 0 and off >= 0 and n <= self.ram_size and off <= self.ram_size - n

    def phys_read(self, pa, n):
        if not self.phys_valid(pa, n):
            return None
        off = pa - RAM_BASE
        return bytes(self.ram[off:off + n])

    def phys_write(self, pa, data):
        if not self.phys_valid(pa, len(data)):
            return False
        off = pa - RAM_BASE
        self.ram[off:off + len(data)] = data
        return True


class ProbeDevice(VirtioMMIO):
    def __init__(self, machine):
        self.handled = 0
        super().__init__(machine, 1)

    def handle(self, qi, descs):
        self.handled += 1
        return 0


def put(mem, pa, fmt, *values):
    assert mem.phys_write(pa, struct.pack(fmt, *values))


TESTS = []


def test(name):
    def decorate(fn):
        TESTS.append((name, fn))
        return fn
    return decorate


@test('cyclic virtqueue chains are consumed without hanging or crashing')
def virtqueue_cycle():
    mem = Memory()
    dev = ProbeDevice(mem)
    q = dev.queues[0]
    q.num, q.ready = 8, 1
    q.desc, q.avail, q.used = RAM_BASE, RAM_BASE + 0x1000, RAM_BASE + 0x2000
    put(mem, q.desc, '<QIHH', RAM_BASE + 0x3000, 0, DESC_NEXT, 0)
    put(mem, q.avail, '<HHH', 0, 1, 0)
    put(mem, q.used, '<HH', 0, 0)
    dev.process()
    assert dev.handled == 0
    assert struct.unpack('<H', mem.phys_read(q.used + 2, 2))[0] == 1


@test('an overrun available ring is dropped in constant work')
def virtqueue_overrun():
    mem = Memory()
    dev = ProbeDevice(mem)
    q = dev.queues[0]
    q.num, q.ready = 8, 1
    q.desc, q.avail, q.used = RAM_BASE, RAM_BASE + 0x1000, RAM_BASE + 0x2000
    put(mem, q.avail, '<HH', 0, 0xFFFF)
    dev.process()
    assert q.last_avail == 0xFFFF and dev.handled == 0


@test('block writes cannot grow the backing file past advertised capacity')
def block_capacity():
    mem = Memory()
    with tempfile.NamedTemporaryFile() as disk:
        disk.write(bytes(1024))
        disk.flush()
        dev = VirtioBlock(mem, 1, disk.name)
        try:
            header = RAM_BASE
            payload = RAM_BASE + 0x1000
            status = RAM_BASE + 0x3000
            put(mem, header, '<IIQ', T_OUT, 0, 1)
            assert mem.phys_write(payload, b'X' * 1024)
            written = dev.handle(0, [(header, 16, 0), (payload, 1024, 0),
                                     (status, 1, 2)])
            assert written == 1
            assert mem.phys_read(status, 1) == bytes((S_IOERR,))
            assert os.fstat(dev.fd).st_size == 1024
        finally:
            dev.close()


@test('truncated and oversized executable images become VM errors')
def malformed_images():
    m = Machine.__new__(Machine)
    m.ram_size = 16 << 20
    try:
        m.load_elf(b'\x7fELF', RAM_BASE)
    except VMError:
        pass
    else:
        raise AssertionError('truncated ELF was accepted')
    image = bytearray(64)
    image[56:60] = b'RSC\x05'
    struct.pack_into('<QQ', image, 8, m.ram_size, len(image))
    try:
        m.load_kernel(bytes(image), RAM_BASE)
    except VMError:
        pass
    else:
        raise AssertionError('out-of-RAM Linux image was accepted')


@test('invalid HTIF symbols are disabled instead of indexing host memory')
def invalid_htif():
    m = Machine.__new__(Machine)
    m.ram_size = 4096
    m.ram = bytearray(m.ram_size)
    m.cpu = SimpleNamespace(code_pages={})
    m.htif = (RAM_BASE - 8, None)
    m.poll_htif()
    assert m.htif is None


@test('translation aliases cannot grow the Python TLB without bound')
def bounded_tlb():
    cpu = CPU.__new__(CPU)
    full = {n: n for n in range(MAX_TLB_ENTRIES)}
    cpu.tlb_sets = {0: full}
    cpu.super_regions = {(1, 1): {1}}
    cpu._cache_tlb(full, MAX_TLB_ENTRIES + 1, 7)
    assert full == {MAX_TLB_ENTRIES + 1: 7}
    assert not cpu.super_regions


@test('UART loopback cannot grow an unbounded host deque')
def bounded_uart():
    machine = SimpleNamespace(plic=Plic(), console=SimpleNamespace(write=lambda data: None))
    uart = UART16550(machine, 10)
    uart.mcr = 0x10
    for n in range(FIFO_SIZE * 100):
        uart.write(0, 1, n)
    assert len(uart.rx) == FIFO_SIZE


@test('fragment state is bounded and overlapping fragments are rejected')
def bounded_fragments():
    s = Slirp()
    for n in range(MAX_FRAGS + 10):
        ip = {'src': n.to_bytes(4, 'big'), 'dst': s.host_ip, 'ident': n,
              'proto': frame.IPPROTO_UDP, 'off': 0, 'mf': True,
              'payload': b'12345678'}
        assert s._reassemble(ip) is None
    assert len(s.frags) == MAX_FRAGS

    key_src = b'\x01\x02\x03\x04'
    first = {'src': key_src, 'dst': s.host_ip, 'ident': 0xFFFF,
             'proto': frame.IPPROTO_UDP, 'off': 0, 'mf': True,
             'payload': b'A' * 16}
    overlap = dict(first, off=8, mf=False, payload=b'B' * 8)
    s._reassemble(first)
    assert s._reassemble(overlap) is None
    assert (key_src, s.host_ip, 0xFFFF, frame.IPPROTO_UDP) not in s.frags


@test('malformed UDP lengths and empty DHCP options are harmless')
def packet_lengths():
    bad = struct.pack('!HHHH', 1, 2, 7, 0)
    assert frame.parse_udp(bad) is None
    s = Slirp()
    bootp = bytearray(243)
    bootp[0] = 1
    bootp[236:240] = b'\x63\x82\x53\x63'
    bootp[240:243] = bytes((53, 0, 255))
    assert s._dhcp(bytes(bootp)) is None


@test('a WFI nothing can wake cannot hold the VM past its instruction budget')
def unwakeable_wfi():
    # Only an interrupt enabled in mie resumes a stalled hart, and a stalled
    # WFI retires no instructions -- so a guest that clears mie and parks used
    # to hold the process for as long as it liked, with --max-insns unable to
    # end it.  Run it in a thread so a regression reports instead of hanging.
    import threading
    from pyvm.console import BufferConsole

    code = struct.pack('<III',
                       0x30401073,          # csrw mie, zero
                       0x10500073,          # wfi
                       0x0000006F)          # j .   (burns the budget)
    con = BufferConsole()
    m = Machine(con, mem_mb=16, realtime=False, net=None)
    try:
        m.ram[0:len(code)] = code
        m.cpu.priv = 3
        m.cpu.pc = RAM_BASE
        m.cpu.mie = 0
        m.cpu.update_tlbs()
        done = []
        thread = threading.Thread(target=lambda: done.append(m.run(100000)), daemon=True)
        thread.start()
        thread.join(30)
        if thread.is_alive():
            con.quit_requested = True       # let the process exit either way
            thread.join(5)
            raise AssertionError('still running after 30 s with a 100k budget '
                                 '(executed %d)' % m.cpu.instret)
        assert m.cpu.instret >= 100000, 'stopped early at %d' % m.cpu.instret
        assert 'limit' in m.halt_reason, m.halt_reason
    finally:
        m.close()


@test('an idle guest that a timer will wake still waits for it')
def wakeable_wfi_still_waits():
    # the fix above must not turn every WFI into a spin: with a timer enabled
    # and armed, the hart is meant to stall until it fires
    m = Machine.__new__(Machine)
    m.cpu = SimpleNamespace(mie=MTIP, stimecmp=M64)
    m.clint = SimpleNamespace(mtimecmp=1234)
    assert m.wfi_deadline() == 1234
    m.cpu = SimpleNamespace(mie=0, stimecmp=M64)
    assert m.wfi_deadline() == M64


@test('the hostile-guest mode is an explicit CLI contract')
def untrusted_cli():
    args = parse_args(['--untrusted', '-k', 'Image'])
    assert args.untrusted


def main():
    failed = 0
    print('pyvm hostile-input boundaries\n')
    for name, fn in TESTS:
        try:
            fn()
            print('  [PASS] %s' % name)
        except Exception as exc:
            failed += 1
            print('  [FAIL] %s: %s: %s' % (name, type(exc).__name__, exc))
    print('\n  %d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    print('  RESULT: %s' % ('PASS' if not failed else 'FAIL'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())

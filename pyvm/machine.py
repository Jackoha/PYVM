"""The virtual board: RAM, devices, device tree, image loading and the main loop.

Memory map (same layout as QEMU's `virt` machine, so stock kernels just work):

    0x0010_0000  sifive,test0 (poweroff/reboot)
    0x0010_1000  goldfish RTC                 irq 11
    0x0200_0000  CLINT
    0x0C00_0000  PLIC
    0x1000_0000  NS16550A UART                irq 10
    0x1000_1000  virtio-mmio block device     irq 1
    0x1000_2000  virtio-mmio network device    irq 2
    0x8000_0000  RAM
"""

import mmap
import os
import struct
import time

from .cpu import (CPU, RAM_BASE, M64, SSIP, MSIP, STIP, MTIP, SEIP, MEIP,
                  S_INTS)
from .devices import (UART16550, PLIC, CLINT, GoldfishRTC, TestDevice,
                      VirtioBlock, VirtioNet)
from .sbi import SBI
from . import fdt
from .errors import Halt, VMError

TIMEBASE = 10_000_000       # timer ticks per second
MIN_BATCH = 4096            # do not cut a batch shorter than this for a timer
MAX_STEP = TIMEBASE // 10   # a longer gap means pyvm was paused, not the guest running
BATCH = 1 << 16             # instructions between device/interrupt polls (< 1 ms)
MB = 1 << 20
# Interrupts that can arrive while the hart is stalled in WFI from something
# other than a timer: a device through the PLIC, or a software interrupt.
IO_WAKE = SEIP | MEIP | MSIP | SSIP
MAX_ELF_HEADERS = 4096
MAX_ELF_LOAD_SEGMENTS = 128
MAX_ELF_SYMBOLS = 65536

TEST_BASE, RTC_BASE, CLINT_BASE = 0x100000, 0x101000, 0x2000000
PLIC_BASE, UART_BASE = 0xC000000, 0x10000000
VIRTIO_BASE, NET_BASE = 0x10001000, 0x10002000       # virtio-mmio slots 1 and 2
UART_IRQ, RTC_IRQ, VIRTIO_IRQ, NET_IRQ = 10, 11, 1, 2


def align_up(v, a):
    return (v + a - 1) & ~(a - 1)


class Machine:
    def __init__(self, console, mem_mb=128, disk=None, disk_readonly=False, realtime=True,
                 net=None):
        if mem_mb < 16:
            raise VMError('need at least 16 MiB of RAM')
        self.console = console
        self.ram_size = mem_mb * MB
        try:
            self.ram = mmap.mmap(-1, self.ram_size)
        except (OSError, OverflowError, ValueError) as e:
            raise VMError('cannot allocate %d MiB of guest RAM: %s' % (mem_mb, e))
        self.realtime = realtime
        self.plic = None
        self.cpu = CPU(self)
        self.plic = PLIC(self)
        self.clint = CLINT(self)
        self.uart = UART16550(self, UART_IRQ)
        self.rtc = GoldfishRTC(self)
        self.test = TestDevice(self)
        devs = [(TEST_BASE, self.test), (RTC_BASE, self.rtc), (CLINT_BASE, self.clint),
                (PLIC_BASE, self.plic), (UART_BASE, self.uart)]
        self.disk = None
        if disk:
            self.disk = VirtioBlock(self, VIRTIO_IRQ, disk, disk_readonly)
            devs.append((VIRTIO_BASE, self.disk))
        self.net = None
        if net is not None:
            self.net = VirtioNet(self, NET_IRQ, net)
            devs.append((NET_BASE, self.net))
            net.start(console.wake)
        self.mmio = [(base, base + dev.size, dev) for base, dev in devs]
        self.htif = None            # (tohost, fromhost) physical addresses for test programs
        self.bootargs = ''
        self.stats_insns = 0
        # Filled in by __main__ so the freeze hotkey can label a snapshot.
        self.snap_meta = {'root': '.', 'net': '', 'kernel': ''}
        self.last_snapshot = None

    def close(self):
        """Release the devices' host resources (disk file, network sockets)."""
        for _, _, dev in self.mmio:
            close = getattr(dev, 'close', None)
            if close is not None:
                close()

    # ------------------------------------------------------------------ snapshot
    # The named devices whose registers belong in a snapshot (TestDevice is
    # stateless; the disk's contents and RAM are captured separately as bytes).
    _SNAP_DEVICES = ('clint', 'plic', 'uart', 'rtc', 'disk', 'net')

    def capture_state(self):
        """All architectural state except RAM and the disk image (bytes, saved
        on their own).  Pairs with `apply_state` on a freshly built Machine."""
        st = {'cpu': self.cpu.state(),
              'bootargs': self.bootargs,
              'stats_insns': self.stats_insns,
              'htif': list(self.htif) if self.htif else None,
              'devices': {}}
        for name in self._SNAP_DEVICES:
            dev = getattr(self, name, None)
            if dev is not None and hasattr(dev, 'state'):
                st['devices'][name] = dev.state()
        return st

    def apply_state(self, st):
        """Restore state from `capture_state` into this (un-run) Machine."""
        for name, ds in st.get('devices', {}).items():
            dev = getattr(self, name, None)
            if dev is not None and hasattr(dev, 'load_state'):
                dev.load_state(ds)
        self.bootargs = st.get('bootargs', '')
        self.stats_insns = st.get('stats_insns', 0)
        h = st.get('htif')
        self.htif = tuple(h) if h else None
        self.cpu.load_state(st['cpu'])      # last: rebuilds the TLBs from mstatus/satp

    # ------------------------------------------------------------------ bus
    def mmio_read(self, pa, size):
        for base, end, dev in self.mmio:
            if base <= pa and size > 0 and pa + size <= end:
                return dev.read(pa - base, size) & ((1 << (8 * size)) - 1)
        return None

    def mmio_write(self, pa, size, v):
        for base, end, dev in self.mmio:
            if base <= pa and size > 0 and pa + size <= end:
                dev.write(pa - base, size, v)
                return True
        return False

    def in_ram(self, pa, n):
        """Is [pa, pa + n) entirely guest RAM?"""
        o = pa - RAM_BASE
        return o >= 0 and n >= 0 and o + n <= self.ram_size

    def phys_read(self, pa, n):
        if not self.in_ram(pa, n):
            return None
        o = pa - RAM_BASE
        return self.ram[o:o + n]

    def phys_write(self, pa, data):
        """DMA-style write into guest RAM."""
        n = len(data)
        if not self.in_ram(pa, n):
            return False
        o = pa - RAM_BASE
        if n:
            self.ram[o:o + n] = data
        return True

    def load_bytes(self, pa, data):
        if not self.phys_write(pa, data):
            raise VMError('image does not fit in RAM at %#x (%d bytes)' % (pa, len(data)))

    # ------------------------------------------------------------------ device tree
    def make_fdt(self, bootargs, initrd=None, syscon_reset=False):
        root = fdt.Node('')
        root.prop('#address-cells', 2).prop('#size-cells', 2)
        root.prop('compatible', fdt.string('pyvm,virt', 'riscv-virtio'))
        root.prop('model', 'pyvm RISC-V virtual machine')

        ch = root.child('chosen')
        ch.prop('bootargs', bootargs)
        # Seed the kernel's RNG the way a real bootloader does.  Without this
        # there is no entropy source on this board at all, the CRNG never
        # initialises, and anything calling getrandom() -- OpenSSL, and so
        # curl, ssh, python's secrets -- blocks forever.  Linux credits the
        # seed only when it trusts the bootloader, hence CONFIG_RANDOM_TRUST_
        # BOOTLOADER or random.trust_bootloader=1 on the command line.
        ch.prop('rng-seed', os.urandom(64))
        ch.prop('stdout-path', '/soc/serial@%x' % UART_BASE)
        if initrd:
            ch.prop('linux,initrd-start', fdt.u64(initrd[0]))
            ch.prop('linux,initrd-end', fdt.u64(initrd[1]))

        mem = root.child('memory@%x' % RAM_BASE)
        mem.prop('device_type', 'memory')
        mem.prop('reg', fdt.cells64(RAM_BASE, self.ram_size))

        cpus = root.child('cpus')
        cpus.prop('#address-cells', 1).prop('#size-cells', 0)
        cpus.prop('timebase-frequency', TIMEBASE)
        c0 = cpus.child('cpu@0')
        c0.prop('device_type', 'cpu').prop('reg', 0).prop('status', 'okay')
        c0.prop('compatible', 'riscv')
        c0.prop('riscv,isa', 'rv64imafdc_zicsr_zifencei')
        c0.prop('riscv,isa-base', 'rv64i')
        c0.prop('riscv,isa-extensions', fdt.string('i', 'm', 'a', 'f', 'd', 'c', 'zicsr', 'zifencei'))
        c0.prop('mmu-type', 'riscv,sv39')
        intc = c0.child('interrupt-controller')
        intc.prop('#interrupt-cells', 1).prop('interrupt-controller')
        intc.prop('compatible', 'riscv,cpu-intc').prop('phandle', 1)

        soc = root.child('soc')
        soc.prop('#address-cells', 2).prop('#size-cells', 2)
        soc.prop('compatible', 'simple-bus').prop('ranges')

        n = soc.child('test@%x' % TEST_BASE)
        n.prop('compatible', fdt.string('sifive,test1', 'sifive,test0', 'syscon'))
        n.prop('reg', fdt.cells64(TEST_BASE, 0x1000)).prop('phandle', 3)

        n = soc.child('rtc@%x' % RTC_BASE)
        n.prop('compatible', 'google,goldfish-rtc')
        n.prop('reg', fdt.cells64(RTC_BASE, 0x1000))
        n.prop('interrupts', RTC_IRQ).prop('interrupt-parent', 2)

        n = soc.child('clint@%x' % CLINT_BASE)
        n.prop('compatible', fdt.string('sifive,clint0', 'riscv,clint0'))
        n.prop('reg', fdt.cells64(CLINT_BASE, 0x10000))
        n.prop('interrupts-extended', fdt.u32(1, 3, 1, 7))

        n = soc.child('plic@%x' % PLIC_BASE)
        n.prop('compatible', fdt.string('sifive,plic-1.0.0', 'riscv,plic0'))
        n.prop('reg', fdt.cells64(PLIC_BASE, self.plic.size))
        n.prop('interrupts-extended', fdt.u32(1, 11, 1, 9))
        n.prop('riscv,ndev', 31)
        n.prop('interrupt-controller').prop('#interrupt-cells', 1).prop('#address-cells', 0)
        n.prop('phandle', 2)

        n = soc.child('serial@%x' % UART_BASE)
        n.prop('compatible', 'ns16550a')
        n.prop('reg', fdt.cells64(UART_BASE, 0x100))
        n.prop('clock-frequency', 3686400)
        n.prop('interrupts', UART_IRQ).prop('interrupt-parent', 2)

        if self.disk:
            n = soc.child('virtio_mmio@%x' % VIRTIO_BASE)
            n.prop('compatible', 'virtio,mmio')
            n.prop('reg', fdt.cells64(VIRTIO_BASE, 0x1000))
            n.prop('interrupts', VIRTIO_IRQ).prop('interrupt-parent', 2)
        if self.net:
            n = soc.child('virtio_mmio@%x' % NET_BASE)
            n.prop('compatible', 'virtio,mmio')
            n.prop('reg', fdt.cells64(NET_BASE, 0x1000))
            n.prop('interrupts', NET_IRQ).prop('interrupt-parent', 2)
        if syscon_reset:
            # for external firmware (OpenSBI); with the built-in SBI the kernel
            # powers off through the SBI SRST extension instead
            n = root.child('poweroff')
            n.prop('compatible', 'syscon-poweroff').prop('regmap', 3)
            n.prop('offset', 0).prop('value', 0x5555)
            n = root.child('reboot')
            n.prop('compatible', 'syscon-reboot').prop('regmap', 3)
            n.prop('offset', 0).prop('value', 0x7777)
        return fdt.build(root)

    # ------------------------------------------------------------------ image loading
    def load_kernel(self, data, default_addr):
        """Load a RISC-V Linux `Image`, an ELF file, or a raw binary.

        Returns (entry, end_of_image, elf_symbols)."""
        if data[:4] == b'\x7fELF':
            return self.load_elf(data, default_addr)
        if len(data) >= 64 and (data[56:60] == b'RSC\x05' or data[48:56] == b'RISCV\0\0\0'):
            text_offset, image_size = struct.unpack_from('<QQ', data, 8)
            addr = RAM_BASE + text_offset
            end = addr + max(image_size, len(data))
            if addr < RAM_BASE or end > RAM_BASE + self.ram_size:
                raise VMError('Linux image does not fit in guest RAM')
            self.load_bytes(addr, data)
            return addr, end, {}
        self.load_bytes(default_addr, data)
        return default_addr, default_addr + len(data), {}

    def load_elf(self, data, default_addr):
        if len(data) < 64 or data[4] != 2 or data[5] != 1 \
                or struct.unpack_from('<H', data, 18)[0] != 243:
            raise VMError('not a little-endian 64-bit RISC-V ELF file')
        entry, phoff, shoff = struct.unpack_from('<QQQ', data, 24)
        phentsize, phnum, shentsize, shnum, shstrndx = struct.unpack_from('<HHHHH', data, 54)
        if phentsize < 56 or phnum > MAX_ELF_HEADERS or phoff > len(data) \
                or phnum > (len(data) - phoff) // phentsize:
            raise VMError('ELF program header table is truncated')
        segs = []
        for k in range(phnum):
            p = phoff + k * phentsize
            ptype, _, off, vaddr, paddr, filesz, memsz = struct.unpack_from('<IIQQQQQ', data, p)
            if ptype == 1 and memsz:
                if filesz > memsz or off > len(data) or filesz > len(data) - off:
                    raise VMError('ELF loadable segment is truncated or malformed')
                segs.append((off, vaddr, paddr, filesz, memsz))
                if len(segs) > MAX_ELF_LOAD_SEGMENTS:
                    raise VMError('ELF has too many loadable segments')
        if not segs:
            raise VMError('ELF file has no loadable segments')
        if sum(s[4] for s in segs) > self.ram_size * 2:
            raise VMError('ELF loadable segments contain excessive overlapping data')
        lo = min(s[2] for s in segs)
        hi = max(s[2] + s[4] for s in segs)
        if RAM_BASE <= lo and hi <= RAM_BASE + self.ram_size:
            bias = 0                                    # load at physical addresses
            entry_pa = entry if RAM_BASE <= entry < RAM_BASE + self.ram_size else \
                entry - min(s[1] for s in segs) + lo
        else:                                           # e.g. vmlinux linked at a VA
            vlo = min(s[1] for s in segs)
            bias = default_addr - lo
            entry_pa = entry - vlo + default_addr
            segs = [(o, v, v - vlo + lo, f, m) for o, v, p, f, m in segs]
            hi = max(s[2] + s[4] for s in segs)
        ram_end = RAM_BASE + self.ram_size
        if entry_pa & 1 or not RAM_BASE <= entry_pa < ram_end:
            raise VMError('ELF entry point is outside guest RAM or misaligned')
        for off, vaddr, paddr, filesz, memsz in segs:
            dest = paddr + bias
            if dest < RAM_BASE or memsz > self.ram_size or dest > ram_end - memsz:
                raise VMError('ELF loadable segment does not fit in guest RAM')
        # Validate every segment before changing RAM, and avoid constructing one
        # attacker-sized bytes object for a large BSS.
        zero = bytes(1 << 20)
        for off, vaddr, paddr, filesz, memsz in segs:
            dest = paddr + bias
            self.load_bytes(dest, data[off:off + filesz])
            left = memsz - filesz
            dest += filesz
            while left:
                n = min(left, len(zero))
                self.load_bytes(dest, zero[:n])
                dest += n
                left -= n
        return entry_pa, hi + bias, self._elf_symbols(data, shoff, shentsize, shnum)

    @staticmethod
    def _elf_symbols(data, shoff, shentsize, shnum):
        syms = {}
        if not shoff:
            return syms
        if shentsize < 64 or shnum > MAX_ELF_HEADERS or shoff > len(data) \
                or shnum > (len(data) - shoff) // shentsize:
            return syms
        secs = [struct.unpack_from('<IIQQQQIIQQ', data, shoff + k * shentsize)
                for k in range(shnum)]
        count = 0
        for s in secs:
            if s[1] != 2:                               # SHT_SYMTAB
                continue
            if s[6] >= len(secs) or s[9] < 24 or s[4] > len(data) \
                    or s[5] > len(data) - s[4]:
                continue
            strtab = secs[s[6]]
            if strtab[4] > len(data) or strtab[5] > len(data) - strtab[4]:
                continue
            for k in range(s[5] // s[9]):
                if count >= MAX_ELF_SYMBOLS:
                    return syms
                count += 1
                pos = s[4] + s[9] * k
                name, info, other, shndx, value, size = struct.unpack_from('<IBBHQQ', data, pos)
                if name:
                    start = strtab[4] + name
                    limit = strtab[4] + strtab[5]
                    if start >= limit:
                        continue
                    end = data.find(b'\0', start, limit)
                    if end >= 0:
                        syms[data[start:end].decode(errors='replace')] = value
        return syms

    # ------------------------------------------------------------------ boot modes
    def boot_linux(self, kernel, initrd=None, bootargs='', bios=None):
        """Boot a Linux kernel.  With bios=None the built-in Python SBI is used and
        the kernel starts directly in S-mode; otherwise `bios` (e.g. OpenSBI
        fw_jump.bin) is started in M-mode at the start of RAM."""
        cpu = self.cpu
        kbase = RAM_BASE + 0x200000
        entry, kend, _ = self.load_kernel(kernel, kbase)
        if bios is not None:
            self.load_bytes(RAM_BASE, bios)

        dtb_reserve = 2 * MB
        top = RAM_BASE + self.ram_size - dtb_reserve
        rd_range = None
        if initrd is not None:
            start = RAM_BASE + (self.ram_size // 2 if self.ram_size < 256 * MB else 128 * MB)
            start = max(start, align_up(kend, 2 * MB))
            if start + len(initrd) > top:
                start = align_up(kend, 4096)
            if start + len(initrd) > top:
                raise VMError('initrd (%d KiB) does not fit in RAM; use more --mem'
                              % (len(initrd) >> 10))
            self.load_bytes(start, initrd)
            rd_range = (start, start + len(initrd))
        self.bootargs = bootargs
        blob = self.make_fdt(bootargs, rd_range, bios is not None)
        dtb_addr = (RAM_BASE + self.ram_size - len(blob)) & ~(2 * MB - 1)
        if dtb_addr < (rd_range[1] if rd_range else kend):
            dtb_addr = align_up(rd_range[1] if rd_range else kend, 4096)
        self.load_bytes(dtb_addr, blob)

        cpu.x[10] = 0               # a0 = hart id
        cpu.x[11] = dtb_addr         # a1 = device tree
        if bios is None:
            cpu.sbi = SBI(self)
            cpu.medeleg = 0xB1FF     # everything except ecall-from-S goes to the kernel
            cpu.mideleg = S_INTS
            cpu.mcounteren = 7
            cpu.scounteren = 7
            cpu.priv = 1
            cpu.pc = entry
        else:
            cpu.priv = 3
            cpu.pc = RAM_BASE
        cpu.update_tlbs()
        return dtb_addr

    def boot_bare(self, image):
        """Run a bare-metal program in M-mode (e.g. riscv-tests).  HTIF `tohost`
        is honoured when the ELF has that symbol."""
        cpu = self.cpu
        entry, _, syms = self.load_kernel(image, RAM_BASE)
        tohost = syms.get('tohost')
        fromhost = syms.get('fromhost')
        if self._valid_word(tohost):
            self.htif = (tohost, fromhost if self._valid_word(fromhost) else None)
        cpu.priv = 3
        cpu.pc = entry
        cpu.update_tlbs()

    # ------------------------------------------------------------------ main loop
    def run(self, max_insns=None):
        """Run until the guest halts.  Returns the exit code."""
        cpu = self.cpu
        con = self.console
        uart = self.uart
        clint = self.clint
        net = self.net
        executed = 0
        realtime = self.realtime
        clock = time.monotonic
        last = clock()                      # host time that cpu.mtime corresponds to
        try:
            while True:
                if cpu.wfi:
                    self.idle()
                    last = clock()
                else:
                    # stop the batch when the next (future) timer event is due;
                    # an already-expired timer is pending in mip and needs no batch cut
                    n = BATCH
                    floor = MIN_BATCH if realtime else 1
                    now = cpu.mtime
                    d = cpu.stimecmp - now
                    if 0 < d < n:
                        n = max(d, floor)
                    d = clint.mtimecmp - now
                    if 0 < d < n:
                        n = max(d, floor)
                    if max_insns is not None:
                        n = min(n, max_insns - executed)
                        if n <= 0:
                            raise Halt(0, 'instruction limit reached')
                    # a batch that only trapped still takes time, or a guest whose
                    # trap handler faults would stop the clock and never use up max_insns
                    ex = cpu.run_batch(n) or 1
                    if realtime:
                        # The guest's clock follows the host's.  Counting
                        # instructions instead would run it many times too fast
                        # and every timeout in the guest would expire early.
                        ticks = int((clock() - last) * TIMEBASE)
                        last += ticks / TIMEBASE
                        cpu.mtime += min(ticks, MAX_STEP)
                    else:
                        cpu.mtime += ex     # deterministic: one tick per instruction
                    cpu.instret += ex
                    executed += ex
                    if max_insns is not None and executed >= max_insns:
                        raise Halt(0, 'instruction limit reached')
                t = cpu.mtime
                if t >= cpu.stimecmp:
                    cpu.mip |= STIP
                if t >= clint.mtimecmp:
                    cpu.mip |= MTIP
                if con.inq:
                    uart.poll(con)
                if net is not None:
                    net.poll()
                if con.buf:
                    con.flush()
                if cpu.mip & cpu.mie:
                    cpu.check_irq()
                if self.htif is not None:
                    self.poll_htif()
                if con.snapshot_requested:
                    con.snapshot_requested = False
                    self.freeze()
                if con.quit_requested:
                    raise Halt(0, 'quit (Ctrl-A X)')
        except Halt as h:
            self.halt_reason = h.reason
            return h.code
        finally:
            self.stats_insns += executed
            con.flush()

    def freeze(self, name=None):
        """Write a snapshot of the running machine and keep going.  Triggered by
        Ctrl-A S; returns the snapshot's name, or None if it could not be saved."""
        from . import snapshot
        info = self.snap_meta
        root = info.get('root', '.')
        try:
            name = name or snapshot.auto_name(root)
            snapshot.save(self, name, root=root,
                          net_spec=info.get('net', ''), kernel=info.get('kernel', ''))
        except Exception as e:                       # a bad disk, a full filesystem...
            self.console.write(('\r\n[pyvm] snapshot failed: %s\r\n' % e).encode())
            return None
        self.last_snapshot = name
        self.console.write(('\r\n[pyvm] frozen as "%s" -- resume it from the pyvm window\r\n'
                            % name).encode())
        return name

    def wfi_deadline(self):
        """When an enabled timer will next fire, or M64 if none ever will."""
        cpu = self.cpu
        deadline = M64
        if cpu.mie & STIP:
            deadline = cpu.stimecmp
        if cpu.mie & MTIP and self.clint.mtimecmp < deadline:
            deadline = self.clint.mtimecmp
        return deadline

    def idle(self):
        """The hart executed WFI: wait for the next timer event or console input."""
        cpu = self.cpu
        con = self.console
        clint = self.clint
        net = self.net
        # Only an interrupt enabled in mie can resume a stalled hart.  If none
        # can ever arrive -- no device or software source enabled, and no enabled
        # timer that will ever fire -- then stalling here would hold the process
        # for as long as the guest likes, and no instruction budget could end it,
        # because a stalled WFI retires nothing.  The spec makes WFI a hint, so
        # treat it as the no-op it is allowed to be and let the guest spend its
        # budget instead.
        if not cpu.mie & IO_WAKE and self.wfi_deadline() == M64:
            cpu.wfi = False
            return
        while True:
            if net is not None:
                net.poll()
            if cpu.mtime >= cpu.stimecmp:
                cpu.mip |= STIP
            if cpu.mtime >= clint.mtimecmp:
                cpu.mip |= MTIP
            if cpu.mip & cpu.mie:
                cpu.wfi = False
                return
            # only timers whose interrupt is enabled can end the WFI
            deadline = self.wfi_deadline()
            ticks = deadline - cpu.mtime        # > 0, or the interrupt would be pending
            if self.realtime or deadline == M64:
                timeout = min(ticks / TIMEBASE, 0.5)
                t0 = time.monotonic()
                got = con.wait(timeout)
                adv = int((time.monotonic() - t0) * TIMEBASE)
                if net is not None and net.poll():
                    got = True
                if not got and ticks <= 0.5 * TIMEBASE:
                    adv = max(adv, ticks)       # slept the whole way: reach the deadline
                cpu.mtime += max(adv, 1)
            elif con.inq:
                got = True
            else:
                cpu.mtime = deadline            # deterministic mode: skip idle time
                got = False
            if got:
                self.uart.poll(con)
            if con.snapshot_requested:
                return                      # let the main loop freeze, then idle again
            if con.quit_requested:
                raise Halt(0, 'quit (Ctrl-A X)')

    def poll_htif(self):
        tohost, fromhost = self.htif
        raw = self.phys_read(tohost, 8)
        if raw is None:
            self.htif = None
            return
        v, = struct.unpack('<Q', raw)
        if not v:
            return
        dev, cmd, payload = v >> 56, (v >> 48) & 0xFF, v & ((1 << 48) - 1)
        self.phys_write(tohost, bytes(8))
        if dev == 0 and cmd == 0:
            if payload & 1:
                raise Halt(payload >> 1, 'htif exit')
            ret = -1
            raw = self.phys_read(payload, 64)
            if raw is not None:
                args = struct.unpack('<8Q', raw)
                if args[0] == 64:                      # write(fd, buf, len)
                    data = self.phys_read(args[2], args[3])
                    if data is not None:
                        self.console.write(data)
                        ret = args[3]
                self.phys_write(payload, struct.pack('<q', ret))
            if fromhost:
                self.phys_write(fromhost, struct.pack('<Q', 1))
        elif dev == 1 and cmd == 1:
            self.console.write(bytes((payload & 0xFF,)))
            if fromhost:
                self.phys_write(fromhost, struct.pack('<Q', (1 << 56) | (1 << 48)))

    def _valid_word(self, pa):
        return pa is not None and not pa & 7 and self.phys_read(pa, 8) is not None

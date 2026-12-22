"""virtio-mmio block device backed by a raw disk image (Linux `/dev/vda`)."""

import os
import struct

from ..errors import VMError
from .virtio import VirtioMMIO, VirtioError, VIRTIO_F_VERSION_1

VIRTIO_BLK_F_RO = 1 << 5
VIRTIO_BLK_F_FLUSH = 1 << 9

T_IN, T_OUT, T_FLUSH, T_GET_ID = 0, 1, 4, 8
S_OK, S_IOERR, S_UNSUPP = 0, 1, 2
CHUNK = 1 << 20             # largest single host read or write


class VirtioBlock(VirtioMMIO):
    device_id = 2
    num_queues = 1

    def __init__(self, machine, irq, path, readonly=False):
        super().__init__(machine, irq)
        self.readonly = readonly
        self.path = path
        try:
            self.fd = os.open(path, os.O_RDONLY if readonly else os.O_RDWR)
        except OSError as e:
            raise VMError('cannot open disk image %r: %s' % (path, e.strerror))
        self.capacity = os.fstat(self.fd).st_size // 512
        self.features = VIRTIO_F_VERSION_1 | VIRTIO_BLK_F_FLUSH
        if readonly:
            self.features |= VIRTIO_BLK_F_RO
        # capacity (sectors), size_max, seg_max
        self.config = struct.pack('<QII', self.capacity, 0, 128)

    def close(self):
        if self.fd >= 0:
            if not self.readonly:
                try:
                    os.fsync(self.fd)       # the guest's writes reach the real disk
                except OSError:
                    pass
            os.close(self.fd)
            self.fd = -1

    def handle(self, qi, descs):
        readable = [(a, n) for a, n, w in descs if not w]
        writable = [(a, n) for a, n, w in descs if w]
        head, readable = self._take(readable, 16)
        if len(head) < 16 or not writable or writable[-1][1] < 1:
            raise VirtioError('malformed block request')
        rtype, _, sector = struct.unpack('<IIQ', head)
        # the last writable byte is the status; what precedes it is data
        a, n = writable[-1]
        status_addr = a + n - 1
        writable[-1] = (a, n - 1)
        written = 0
        status = S_OK
        try:
            if rtype == T_IN:
                if self._on_disk(sector, writable):
                    written = self._transfer(writable, sector * 512, self._read)
                else:
                    status = S_IOERR
            elif rtype == T_OUT:
                if self.readonly or not self._on_disk(sector, readable):
                    status = S_IOERR
                else:
                    self._transfer(readable, sector * 512, self._write)
            elif rtype == T_FLUSH:
                if not self.readonly:
                    os.fsync(self.fd)
            elif rtype == T_GET_ID:
                a, n = writable[0]
                written = min(n, 20)
                self._wr(a, b'pyvm-disk'.ljust(20, b'\0')[:written])
            else:
                status = S_UNSUPP
        except OSError:
            status = S_IOERR
        self._wr(status_addr, bytes((status,)))
        return written + 1

    def _take(self, bufs, want):
        """Split the first `want` bytes off a list of guest buffers."""
        out, rest = b'', []
        for a, n in bufs:
            k = min(n, want - len(out))
            if k:
                out += self._rd(a, k)
            if n > k:
                rest.append((a + k, n - k))
        return out, rest

    def _on_disk(self, sector, bufs):
        """Is the whole transfer inside the disk?  Without this a guest could
        extend the image file, and so fill the host's filesystem."""
        return sector * 512 + sum(n for _, n in bufs) <= self.capacity * 512

    @staticmethod
    def _transfer(bufs, pos, op):
        total = 0
        for a, n in bufs:
            while n:
                k = min(n, CHUNK)
                op(a, k, pos)
                a, n, pos, total = a + k, n - k, pos + k, total + k
        return total

    def _read(self, a, n, pos):
        data = os.pread(self.fd, n, pos)
        self._wr(a, data + bytes(n - len(data)))

    def _write(self, a, n, pos):
        if os.pwrite(self.fd, self._rd(a, n), pos) != n:
            raise OSError('short write')

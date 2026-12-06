"""virtio-mmio block device backed by a raw disk image (Linux `/dev/vda`)."""

import os
import struct

from ..errors import VMError
from .virtio import VirtioMMIO, VIRTIO_F_VERSION_1

VIRTIO_BLK_F_RO = 1 << 5
VIRTIO_BLK_F_FLUSH = 1 << 9

T_IN, T_OUT, T_FLUSH, T_GET_ID = 0, 1, 4, 8
S_OK, S_IOERR, S_UNSUPP = 0, 1, 2
MAX_REQUEST = 32 << 20
IO_CHUNK = 1 << 20


class VirtioBlock(VirtioMMIO):
    device_id = 2
    num_queues = 1

    def __init__(self, machine, irq, path, readonly=False):
        super().__init__(machine, irq)
        self.readonly = readonly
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
        header = self._read_prefix(readable, 16)
        if len(header) < 16 or not writable or writable[-1][1] < 1:
            return 0
        rtype, _, sector = struct.unpack('<IIQ', header)
        status_addr = writable[-1][0] + writable[-1][1] - 1
        out_bufs = list(writable)
        out_bufs[-1] = (out_bufs[-1][0], out_bufs[-1][1] - 1)
        written = 0
        status = S_OK
        try:
            if rtype == T_IN:
                pos = sector * 512
                total = sum(n for _, n in out_bufs)
                if total > MAX_REQUEST or pos > self.capacity * 512 \
                        or total > self.capacity * 512 - pos:
                    raise ValueError('request outside disk')
                for a, n in out_bufs:
                    while n:
                        k = min(n, IO_CHUNK)
                        data = os.pread(self.fd, k, pos)
                        data += bytes(k - len(data))
                        self._wr(a, data)
                        a, n, pos, written = a + k, n - k, pos + k, written + k
            elif rtype == T_OUT:
                if self.readonly:
                    status = S_IOERR
                else:
                    payload = list(self._skip(readable, 16))
                    total = sum(n for _, n in payload)
                    pos = sector * 512
                    if total > MAX_REQUEST or pos > self.capacity * 512 \
                            or total > self.capacity * 512 - pos:
                        raise ValueError('request outside disk')
                    for a, n in payload:
                        while n:
                            k = min(n, IO_CHUNK)
                            data = self._rd(a, k)
                            done = os.pwrite(self.fd, data, pos)
                            if done != k:
                                raise OSError('short disk write')
                            a, n, pos = a + k, n - k, pos + k
            elif rtype == T_FLUSH:
                if not self.readonly:
                    os.fsync(self.fd)
            elif rtype == T_GET_ID:
                ident = b'pyvm-disk'.ljust(20, b'\0')
                for a, n in out_bufs:
                    chunk = ident[written:written + n]
                    self._wr(a, chunk)
                    written += len(chunk)
                    if written == len(ident):
                        break
            else:
                status = S_UNSUPP
        except (OSError, ValueError):
            status = S_IOERR
            written = 0
        self._wr(status_addr, bytes((status,)))
        return written + 1

    def _read_prefix(self, bufs, wanted):
        out = bytearray()
        for a, n in bufs:
            if len(out) == wanted:
                break
            k = min(n, wanted - len(out))
            out += self._rd(a, k)
        return bytes(out)

    @staticmethod
    def _skip(bufs, count):
        for a, n in bufs:
            k = min(n, count)
            a, n, count = a + k, n - k, count - k
            if n:
                yield a, n

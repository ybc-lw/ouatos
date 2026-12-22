"""Read-only FAT12/16/32 reader: finds one file in the root directory, long names included.

Used to read the unattended-install configuration from the EFI system partition of the installation USB stick, where
the user drops it after writing the ISO. Seek/read based, so it needs no kernel vfat driver and no mount, and it works on
block devices and image files alike (fatfs.py is the matching writer; tests/fatcheck.py the independent validator).
"""
import struct


class FatError(Exception):
    pass


class FileTooLarge(FatError):
    pass


def _checksum(short11):
    s = 0
    for b in short11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


class Volume:
    def __init__(self, f, offset=0):
        self.f, self.off = f, offset
        bs = self._read(0, 512)
        if len(bs) < 512 or bs[510:512] != b'\x55\xAA':
            raise FatError('not a FAT volume (no boot sector signature)')
        bps, spc, rsvd, nfats, rootent, tot16, _media, fatsz16 = struct.unpack_from('<HBHBHHBH', bs, 11)
        tot32 = struct.unpack_from('<I', bs, 32)[0]
        if bps not in (512, 1024, 2048, 4096) or spc == 0 or spc & (spc - 1) or rsvd == 0 or nfats == 0:
            raise FatError('not a FAT volume (bad boot sector)')
        self.bps, self.spc, self.rsvd, self.nfats = bps, spc, rsvd, nfats
        self.fatsz = fatsz16 or struct.unpack_from('<I', bs, 36)[0]
        total = tot16 or tot32
        self.root_entries = rootent
        self.root_start = rsvd + nfats * self.fatsz
        self.data_start = self.root_start + (rootent * 32 + bps - 1) // bps
        if total <= self.data_start or self.fatsz == 0:
            raise FatError('not a FAT volume (bad geometry)')
        self.clusters = (total - self.data_start) // spc
        self.bits = 12 if self.clusters < 4085 else 16 if self.clusters < 65525 else 32
        self.root_cluster = struct.unpack_from('<I', bs, 44)[0] if self.bits == 32 else 0
        self.cluster_bytes = spc * bps
        self._fat = {}

    def _read(self, pos, n):
        self.f.seek(self.off + pos)
        return self.f.read(n)

    def _fat_entry(self, c):
        pos = {12: c + c // 2, 16: c * 2, 32: c * 4}[self.bits]
        sector = pos // self.bps
        if sector not in self._fat:
            if sector >= self.fatsz:
                raise FatError('damaged FAT')
            if len(self._fat) > 64:
                self._fat.clear()
            self._fat[sector] = self._read((self.rsvd + sector) * self.bps, 2 * self.bps)   # 2 sectors: a FAT12 entry may straddle
        raw = self._fat[sector]
        i = pos % self.bps
        if self.bits == 12:
            v = struct.unpack_from('<H', raw, i)[0]
            return (v >> 4) if c & 1 else (v & 0xFFF)
        if self.bits == 16:
            return struct.unpack_from('<H', raw, i)[0]
        return struct.unpack_from('<I', raw, i)[0] & 0x0FFFFFFF

    def chain(self, start):
        out, c = [], start
        eoc = {12: 0xFF8, 16: 0xFFF8, 32: 0x0FFFFFF8}[self.bits]
        while c < eoc:
            if c < 2 or c > self.clusters + 1 or len(out) > self.clusters:
                raise FatError('damaged cluster chain')
            out.append(c)
            c = self._fat_entry(c)
        return out

    def _cluster(self, c):
        return self._read((self.data_start + (c - 2) * self.spc) * self.bps, self.cluster_bytes)

    def root_directory(self):
        if self.bits == 32:
            return b''.join(self._cluster(c) for c in self.chain(self.root_cluster))
        return self._read(self.root_start * self.bps, self.root_entries * 32)

    def entries(self):
        """[(name, attr, first_cluster, size)] of the root directory; long names where there are any."""
        raw = self.root_directory()
        out, lfn = [], {}
        for i in range(0, len(raw) - 31, 32):
            e = raw[i:i + 32]
            if e[0] == 0:
                break
            if e[0] == 0xE5:
                lfn = {}
                continue
            attr = e[11]
            if attr == 0x0F:                                              # a piece of a long name
                seq = e[0] & 0x3F
                lfn[seq] = (e[13], e[1:11] + e[14:26] + e[28:32])
                continue
            if attr & 0x08:                                               # the volume label
                lfn = {}
                continue
            name = None
            if lfn and sorted(lfn) == list(range(1, len(lfn) + 1)) and {c for c, _ in lfn.values()} == {_checksum(e[:11])}:
                raw16 = b''.join(lfn[k][1] for k in sorted(lfn))
                name = raw16.decode('utf-16-le', 'replace').split('\x00')[0].split('\uffff')[0]
            lfn = {}
            if name is None:
                base, ext = e[:8].decode('latin1').rstrip(), e[8:11].decode('latin1').rstrip()
                if e[12] & 0x08:
                    base = base.lower()
                if e[12] & 0x10:
                    ext = ext.lower()
                name = base + ('.' + ext if ext else '')
            first = (struct.unpack_from('<H', e, 20)[0] << 16) | struct.unpack_from('<H', e, 26)[0]
            out.append((name, attr, first, struct.unpack_from('<I', e, 28)[0]))
        return out

    def read_file(self, first, size, limit):
        if size > limit:
            raise FileTooLarge('the file is too large (%d bytes at most)' % limit)
        if size == 0:
            return b''
        data = b''.join(self._cluster(c) for c in self.chain(first))
        if len(data) < size:
            raise FatError('the file is truncated')
        return data[:size]


def find_file(f, offset, names, limit=1 << 20):
    """Contents of the first root-directory file whose name is in `names` (compared without regard to case), or None.

    Raises FatError if the volume is damaged or the file is larger than `limit`.
    """
    wanted = {n.lower() for n in names}
    vol = Volume(f, offset)
    for name, attr, first, size in vol.entries():
        if name.lower() in wanted and not attr & 0x10:
            return vol.read_file(first, size, limit)
    return None

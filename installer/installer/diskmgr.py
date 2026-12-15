"""Disk model for the partition editor: reading an existing GPT, recognising the file systems in it, working out how
far each one can be shrunk, a plan of edits (keep / resize / delete / format / create) and the wrappers around the
file-system tools that carry the plan out.

Nothing in here depends on the UI or on engine.py (engine imports this module).  Reading needs no tools: the GPT and the
file-system superblocks are parsed here, so the editor also works when blkid, udev or the kernel's partition scan are
missing.  Only GPT is ever written (no MBR partition tables).
"""
import contextlib
import glob
import os
import re
import shutil
import struct
import subprocess
import tempfile
import uuid
import zlib

MiB, GiB = 1 << 20, 1 << 30

GUID_ESP = 'C12A7328-F81F-11D2-BA4B-00A0C93EC93B'
GUID_LINUX = '0FC63DAF-8483-4772-8E79-3D69D8477DE4'
GUID_SWAP = '0657FD6D-A4AB-43C4-84E5-0933C84B4F4F'
GUID_MSDATA = 'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7'
GUID_MSR = 'E3C9E316-0B5C-4DB8-817D-F92DF00215AE'
GUID_WINRE = 'DE94BBA4-06D1-4D40-A16A-BFD50179D6AC'
GUID_LVM = 'E6D6D379-F507-44C2-A23C-238F2A3DF928'
GUID_RAID = 'A19D880F-05FC-4D3B-A006-743F0F84911E'
GUID_LUKS = 'CA7D7CCB-63ED-4C53-861C-1742536059CC'
GUID_BIOSBOOT = '21686148-6449-6E6F-744E-656564454649'
GUID_HOME = '933AC7E1-2EB4-4F13-B844-0E14E2AEF915'

TYPE_NAMES = {
    GUID_ESP: 'EFI system partition', GUID_LINUX: 'Linux file system', GUID_SWAP: 'Linux swap',
    GUID_MSDATA: 'Basic data', GUID_MSR: 'Microsoft reserved', GUID_WINRE: 'Windows recovery',
    GUID_LVM: 'Linux LVM', GUID_RAID: 'Linux RAID', GUID_LUKS: 'Linux encrypted', GUID_BIOSBOOT: 'BIOS boot',
    GUID_HOME: 'Linux /home',
}

BRAND = 'ouatos'
ESP_MOUNT = '/boot/efi'
ESP_MIN_KEEP = 64 * MiB          # an existing ESP smaller than this cannot be trusted with a bootloader
ESP_MIN_NEW = 100 * MiB
ESP_DEFAULT = 512 * MiB
MAX_SLOTS = 128

# Mount points offered for data partitions.  The image carries these directories; anything else is created by
# systemd at boot (the installer itself creates no directories in the new system).
MOUNT_PRESETS = ['/home', '/srv', '/opt', '/mnt']


class DiskError(Exception):
    """An error whose text is safe to show to the user."""

    def __init__(self, msg, detail=''):
        super().__init__(msg)
        self.detail = detail


def fmt_size(n):
    if n >= 1024 * GiB:
        return '%.1f TiB' % (n / (1024 * GiB))
    if n >= GiB:
        v = n / GiB
        return ('%.0f GiB' if v >= 100 else '%.1f GiB') % v
    return '%d MiB' % (n // MiB)


def align_up(v, a):
    return -(-v // a) * a


def part_dev(disk_path, n):
    base = os.path.basename(disk_path)
    return '%s%s%d' % (disk_path, 'p' if base[-1].isdigit() else '', n)


def parse_size(text, default_unit=MiB):
    """'20G', '512', '1.5 GiB', '700M' -> bytes (a bare number is in `default_unit`).  Raises ValueError."""
    m = re.fullmatch(r'\s*([0-9]+(?:[.,][0-9]+)?)\s*([kmgt]?)(?:i?b)?\s*', text or '', re.I)
    if not m:
        raise ValueError('Enter a size such as 20480, 512M or 20G.')
    num = float(m.group(1).replace(',', '.'))
    unit = {'': default_unit, 'k': 1024, 'm': MiB, 'g': GiB, 't': 1024 * GiB}[m.group(2).lower()]
    return int(num * unit)


# ---------------------------------------------------------------------------
# file-system recognition (superblocks, parsed here)
# ---------------------------------------------------------------------------
def _u16(b, o): return struct.unpack_from('<H', b, o)[0]
def _u32(b, o): return struct.unpack_from('<I', b, o)[0]
def _u64(b, o): return struct.unpack_from('<Q', b, o)[0]
def _be32(b, o): return struct.unpack_from('>I', b, o)[0]
def _be64(b, o): return struct.unpack_from('>Q', b, o)[0]


def _text(raw):
    return raw.split(b'\0', 1)[0].decode('utf-8', 'replace').strip()


def _guid_text(raw):
    """File-system UUID (big-endian bytes) as blkid spells it."""
    return str(uuid.UUID(bytes=bytes(raw)))


def _gpt_guid(raw):
    """GPT GUID (mixed-endian on disk) as the partition-type constants spell it (upper case)."""
    return str(uuid.UUID(bytes_le=bytes(raw))).upper()


def _pread(fd, off, n):
    try:
        return os.pread(fd, n, off)
    except OSError:
        return b''


def probe_fs(fd, off, size):
    """Recognise the file system at byte offset `off` of the open file `fd`.

    Returns {fs, uuid, label, fs_bytes, used} (fs_bytes / used may be None) or {} when nothing is recognised.
    fs is one of ext2 ext3 ext4 ntfs btrfs xfs vfat exfat swap f2fs, or crypto_LUKS LVM2_member BitLocker linux_raid_member."""
    head = _pread(fd, off, 4096)
    if len(head) < 1536:
        return {}
    # ---- ext2/3/4
    sb = head[1024:2048]
    if _u16(sb, 56) == 0xEF53:
        bs = 1024 << _u32(sb, 24)
        compat, incompat, rocompat = _u32(sb, 92), _u32(sb, 96), _u32(sb, 100)
        blocks, free = _u32(sb, 4), _u32(sb, 12)
        if incompat & 0x80 and len(sb) >= 0x15C:
            blocks |= _u32(sb, 0x150) << 32
            free |= _u32(sb, 0x158) << 32
        ext4_only = (incompat & (0x40 | 0x80 | 0x200)) or (rocompat & (0x8 | 0x10 | 0x20 | 0x40 | 0x400))
        fs = 'ext4' if ext4_only else ('ext3' if compat & 0x4 else 'ext2')
        return dict(fs=fs, uuid=_guid_text(sb[104:120]), label=_text(sb[120:136]),
                    fs_bytes=blocks * bs, used=max(0, blocks - free) * bs)
    # ---- NTFS / exFAT / BitLocker (boot sector)
    if head[3:11] == b'NTFS    ':
        bps = _u16(head, 11) or 512
        return dict(fs='ntfs', uuid='%016X' % _u64(head, 72), label='', fs_bytes=(_u64(head, 40) + 1) * bps, used=None)
    if head[3:11] == b'EXFAT   ':
        ser = _u32(head, 100)
        return dict(fs='exfat', uuid='%04X-%04X' % (ser >> 16, ser & 0xFFFF), label='',
                    fs_bytes=_u64(head, 72) << head[108], used=None)
    if head[3:11] == b'-FVE-FS-':
        return dict(fs='BitLocker', uuid='', label='', fs_bytes=None, used=None)
    # ---- FAT (needs the boot-sector signature: the type strings alone are also found in random data)
    if head[510:512] == b'\x55\xAA':
        for typ, so, lo, ls in ((b'FAT32   ', 82, 71, 67), (b'FAT16   ', 54, 43, 39), (b'FAT12   ', 54, 43, 39),
                                (b'FAT     ', 54, 43, 39)):
            if head[so:so + 8] == typ and _u16(head, 11) in (512, 1024, 2048, 4096):
                ser = _u32(head, ls)
                total = _u16(head, 19) or _u32(head, 32)
                return dict(fs='vfat', uuid='%04X-%04X' % (ser >> 16, ser & 0xFFFF),
                            label=head[lo:lo + 11].decode('latin-1').strip() if head[lo:lo + 11] != b'NO NAME    ' else '',
                            fs_bytes=total * _u16(head, 11), used=None, fat=typ.strip().decode())
    # ---- XFS
    if head[0:4] == b'XFSB':
        bsz = _be32(head, 4)
        return dict(fs='xfs', uuid=_guid_text(head[32:48]), label=_text(head[108:120]), fs_bytes=_be64(head, 8) * bsz,
                    used=max(0, _be64(head, 8) - _be64(head, 144)) * bsz)
    # ---- swap
    if head[4086:4096] in (b'SWAPSPACE2', b'SWAP-SPACE'):
        return dict(fs='swap', uuid=_guid_text(head[0x40C:0x41C]), label=_text(head[0x41C:0x42C]), fs_bytes=None, used=0)
    # ---- btrfs
    bt = _pread(fd, off + 0x10000, 4096)
    if len(bt) >= 0x200 and bt[64:72] == b'_BHRfS_M':
        return dict(fs='btrfs', uuid=_guid_text(bt[32:48]), label=_text(bt[299:299 + 256]),
                    fs_bytes=_u64(bt, 112), used=_u64(bt, 120))
    # ---- f2fs
    if _u32(head, 1024) == 0xF2F52010:
        return dict(fs='f2fs', uuid=_guid_text(sb[F2FS_UUID_OFF:F2FS_UUID_OFF + 16]), label='',
                    fs_bytes=_u64(sb, 36) << (_u32(sb, 16)), used=None)
    # ---- things we only recognise, never touch
    if head[0:6] == b'LUKS\xba\xbe':
        return dict(fs='crypto_LUKS', uuid='', label='', fs_bytes=None, used=None)
    if _pread(fd, off + 512, 8) == b'LABELONE':
        return dict(fs='LVM2_member', uuid='', label='', fs_bytes=None, used=None)
    if _u32(_pread(fd, off + 4096, 4) or b'\0\0\0\0', 0) == 0xA92B4EFC:
        return dict(fs='linux_raid_member', uuid='', label='', fs_bytes=None, used=None)
    return {}


F2FS_UUID_OFF = 108       # fixed by test_diskmgr against mkfs.f2fs + blkid

OPAQUE_FS = ('crypto_LUKS', 'LVM2_member', 'BitLocker', 'linux_raid_member')
FS_TITLES = {'ext2': 'ext2', 'ext3': 'ext3', 'ext4': 'ext4', 'btrfs': 'Btrfs', 'xfs': 'XFS', 'ntfs': 'NTFS',
             'vfat': 'FAT32', 'exfat': 'exFAT', 'f2fs': 'F2FS', 'swap': 'swap',
             'crypto_LUKS': 'encrypted (LUKS)', 'LVM2_member': 'LVM', 'BitLocker': 'BitLocker',
             'linux_raid_member': 'RAID member'}


def fs_title(fs):
    return FS_TITLES.get(fs, fs or 'unknown')


# ---------------------------------------------------------------------------
# reading the existing partition table
# ---------------------------------------------------------------------------
def gpt_entry_sectors(lbs):
    return -(-128 * 128 // lbs)


class PartInfo:
    """A partition that exists on the disk."""

    def __init__(self, slot, first, last, guid, uid, attrs, name, lbs):
        self.slot, self.first, self.last = slot, first, last
        self.guid, self.uuid, self.attrs, self.name, self.lbs = guid, uid, attrs, name, lbs
        self.fs = None              # recognised file system, None if empty / unknown
        self.fs_uuid = ''
        self.label = ''
        self.fs_bytes = None        # size recorded inside the file system
        self.used = None            # bytes in use (None = not known without a tool)
        self.fat = ''

    @property
    def sectors(self):
        return self.last - self.first + 1

    @property
    def bytes(self):
        return self.sectors * self.lbs

    def type_name(self):
        return TYPE_NAMES.get(self.guid, 'Partition')


class TableInfo:
    def __init__(self, kind, disk_guid='', entries=(), note='', mbr=(), primary_ok=False, backup_ok=False):
        self.kind = kind                    # 'gpt' | 'mbr' | 'none'
        self.primary_ok = primary_ok        # the primary / backup GPT (header and entry array, with their CRCs) are valid
        self.backup_ok = backup_ok
        self.disk_guid = disk_guid
        self.entries = list(entries)
        self.note = note
        self.mbr = list(mbr)                # [(type, start_lba, sectors)] of a legacy MBR (shown, never kept)


def _parse_header(raw, lbs, expect_lba, total):
    if len(raw) < 92 or raw[:8] != b'EFI PART':
        return None
    size = _u32(raw, 12)
    if size < 92 or size > lbs or len(raw) < size:
        return None
    h = bytearray(raw[:size])
    crc = _u32(h, 16)
    h[16:20] = b'\0\0\0\0'
    if zlib.crc32(bytes(h)) & 0xFFFFFFFF != crc:
        return None
    return dict(cur=_u64(raw, 24), alt=_u64(raw, 32), first=_u64(raw, 40), last=_u64(raw, 48),
                guid=_gpt_guid(raw[56:72]), elba=_u64(raw, 72), num=_u32(raw, 80),
                esz=_u32(raw, 84), ecrc=_u32(raw, 88))


def read_table(fd, size, lbs, probe=True):
    """Parse the partition table of the open disk `fd` (size bytes, logical block size lbs) -> TableInfo.

    Raises DiskError for a GPT that cannot be rewritten safely (the caller then offers erase-whole-disk only)."""
    total = size // lbs
    mbr = _pread(fd, 0, lbs)
    candidates = []
    for lba, tag in ((1, 'primary'), (total - 1, 'backup')):
        h = _parse_header(_pread(fd, lba * lbs, lbs), lbs, lba, total)
        if h and h['cur'] == lba:
            candidates.append((tag, h))
    info = None
    good = set()
    for tag, h in candidates:
        n = h['num'] * h['esz']
        if h['esz'] < 128 or h['num'] == 0 or n > 4 * MiB:
            continue
        ents = _pread(fd, h['elba'] * lbs, n)
        if len(ents) == n and zlib.crc32(ents) & 0xFFFFFFFF == h['ecrc']:
            good.add(tag)
            if info is None:
                info = (tag, h, ents)
    if info is not None:
        tag, h, ents = info
        esec = gpt_entry_sectors(lbs)
        first_ok, last_ok = 2 + esec, total - 2 - esec
        out = []
        for i in range(h['num']):
            e = ents[i * h['esz']:(i + 1) * h['esz']]
            if e[:16] == bytes(16):
                continue
            slot = i + 1
            first, last, attrs = struct.unpack_from('<QQQ', e, 32)
            if slot > MAX_SLOTS:
                raise DiskError('The partition table uses more than %d partition slots.' % MAX_SLOTS)
            if first < first_ok or last > last_ok or last < first:
                raise DiskError('The partition table has an unusual layout; it can only be erased completely.')
            name = e[56:128].decode('utf-16le', 'replace').split('\0', 1)[0]
            out.append(PartInfo(slot, first, last, _gpt_guid(e[0:16]), _gpt_guid(e[16:32]), attrs, name, lbs))
        out.sort(key=lambda p: p.first)
        for a, b in zip(out, out[1:]):
            if b.first <= a.last:
                raise DiskError('Partitions overlap in the partition table; it can only be erased completely.')
        if probe:
            for p in out:
                _fill_probe(fd, p)
        return TableInfo('gpt', h['guid'], out, 'primary header damaged; the backup copy is used' if tag == 'backup' else '',
                         primary_ok='primary' in good, backup_ok='backup' in good)
    # no usable GPT: a legacy MBR is shown but can only be replaced
    parts = []
    if len(mbr) >= 512 and mbr[510:512] == b'\x55\xAA':
        for i in range(4):
            e = mbr[446 + 16 * i:462 + 16 * i]
            ptype, start, cnt = e[4], _u32(e, 8), _u32(e, 12)
            if ptype and cnt and ptype != 0xEE:
                parts.append((ptype, start, cnt))
        if parts:
            return TableInfo('mbr', mbr=parts)
    if candidates:
        raise DiskError('The GPT of this disk is damaged; it can only be erased completely.')
    return TableInfo('none')


def _fill_probe(fd, p):
    r = probe_fs(fd, p.first * p.lbs, p.bytes)
    if r:
        p.fs, p.fs_uuid, p.label = r['fs'], r['uuid'], r['label']
        p.fs_bytes, p.used, p.fat = r['fs_bytes'], r['used'], r.get('fat', '')


def read_disk(path, size, lbs):
    fd = os.open(path, os.O_RDONLY)
    try:
        return read_table(fd, size, lbs)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# GPT writing
# ---------------------------------------------------------------------------
def build_gpt(total, lbs, entries, disk_guid):
    """[(byte_offset, bytes)] for the protective MBR, both headers and both entry arrays.

    `entries` : objects with slot (1..128), first, last, guid, uuid, name and (optionally) attrs; every partition sits
    in the entry slot named by its `slot`, so partition numbers survive an edit."""
    esec = gpt_entry_sectors(lbs)
    ents = bytearray(128 * 128)
    for p in entries:
        i = p.slot - 1
        ents[i * 128:(i + 1) * 128] = (uuid.UUID(p.guid).bytes_le + uuid.UUID(p.uuid).bytes_le +
                                       struct.pack('<QQQ', p.first, p.last, getattr(p, 'attrs', 0)) +
                                       p.name.encode('utf-16le').ljust(72, b'\0')[:72])
    ecrc = zlib.crc32(bytes(ents)) & 0xFFFFFFFF
    first_usable, last_usable = 2 + esec, total - 2 - esec

    def header(cur, alt, elba):
        h = bytearray(92)
        h[0:8] = b'EFI PART'
        struct.pack_into('<IIII', h, 8, 0x00010000, 92, 0, 0)
        struct.pack_into('<QQQQ', h, 24, cur, alt, first_usable, last_usable)
        h[56:72] = uuid.UUID(disk_guid).bytes_le
        struct.pack_into('<QIII', h, 72, elba, 128, 128, ecrc)
        struct.pack_into('<I', h, 16, zlib.crc32(bytes(h)) & 0xFFFFFFFF)
        return bytes(h).ljust(lbs, b'\0')

    mbr = bytearray(lbs)
    struct.pack_into('<B3sB3sII', mbr, 446, 0, b'\x00\x02\x00', 0xEE, b'\xFF\xFF\xFF', 1, min(total - 1, 0xFFFFFFFF))
    mbr[510:512] = b'\x55\xAA'
    return [(0, bytes(mbr)), (lbs, header(1, total - 1, 2)), (2 * lbs, bytes(ents)),
            ((total - 1 - esec) * lbs, bytes(ents)), ((total - 1) * lbs, header(total - 1, 1, total - 1 - esec))]


# ---------------------------------------------------------------------------
# a copy of the partition table, and exact comparisons
# ---------------------------------------------------------------------------
class TableBackup:
    """The sectors a GPT rewrite overwrites (protective MBR, primary header + entries, backup entries + header), as they are
    before the change.  Saved to a file, and put back byte for byte if the change fails half way."""
    MAGIC = b'OUATOS-PARTITION-TABLE-BACKUP 1\n'

    def __init__(self, size, lbs, regions, meta=None):
        self.size, self.lbs = size, lbs
        self.regions = list(regions)                # [(byte offset, bytes)]
        self.meta = meta or {}

    @classmethod
    def regions_for(cls, size, lbs):
        esec = gpt_entry_sectors(lbs)
        total = size // lbs
        return [(0, (2 + esec) * lbs), ((total - 1 - esec) * lbs, (1 + esec) * lbs)]

    @classmethod
    def capture(cls, fd, size, lbs, meta=None):
        regions = []
        for off, n in cls.regions_for(size, lbs):
            data = _pread(fd, off, n)
            if len(data) != n:
                raise DiskError('The partition table could not be read for a backup (short read at byte %d).' % off)
            regions.append((off, data))
        return cls(size, lbs, regions, meta)

    def save(self, path):
        import hashlib
        import json
        head = json.dumps(dict(size=self.size, lbs=self.lbs, meta=self.meta,
                               regions=[dict(offset=o, length=len(b), sha256=hashlib.sha256(b).hexdigest())
                                        for o, b in self.regions]), sort_keys=True).encode()
        with open(path, 'wb') as f:
            f.write(self.MAGIC + head + b'\n')
            for _o, b in self.regions:
                f.write(b)
            f.flush()
            os.fsync(f.fileno())
        back = TableBackup.load(path)                     # a backup that cannot be read back is no backup
        if back.regions != self.regions:
            raise DiskError('The partition table backup %s could not be verified.' % path)
        return path

    @classmethod
    def load(cls, path):
        import hashlib
        import json
        raw = open(path, 'rb').read()
        if not raw.startswith(cls.MAGIC):
            raise DiskError('%s is not a partition table backup.' % path)
        nl = raw.index(b'\n', len(cls.MAGIC))
        head = json.loads(raw[len(cls.MAGIC):nl])
        pos, regions = nl + 1, []
        for r in head['regions']:
            b = raw[pos:pos + r['length']]
            if len(b) != r['length'] or hashlib.sha256(b).hexdigest() != r['sha256']:
                raise DiskError('The partition table backup %s is damaged.' % path)
            regions.append((r['offset'], b))
            pos += r['length']
        return cls(head['size'], head['lbs'], regions, head.get('meta'))

    def restore(self, f):
        """Write the saved sectors back to the open, writable disk `f` and check them."""
        for off, data in self.regions:
            f.seek(off)
            f.write(data)
        f.flush()
        os.fsync(f.fileno())
        for off, data in self.regions:
            f.seek(off)
            if f.read(len(data)) != data:
                raise DiskError('The saved partition table could not be restored (it does not read back correctly).')

    def describe(self, disk_path, table):
        """Text for a human: what the table looked like and how to put it back by hand."""
        lines = ['Partition table of %s before the %s installer changed it.' % (disk_path, BRAND),
                 'Table type: %s%s' % (table.kind.upper(), ('   disk GUID: ' + table.disk_guid) if table.disk_guid else '')]
        for p in table.entries:
            lines.append('  %3d  type %s  first %d  last %d  attrs %#x  name %r  fs %s' % (
                p.slot, p.guid, p.first, p.last, p.attrs, p.name, p.fs or '-'))
        lines += ['', 'The .bin file next to this text holds the raw sectors. To put the old table back, with nothing on the disk mounted,',
                  'run this (replace FILE.bin; it writes the saved sectors to %s and checks them):' % disk_path, '',
                  RESTORE_SCRIPT.replace('DISK', disk_path)]
        return '\n'.join(lines) + '\n'


RESTORE_SCRIPT = """python3 - FILE.bin DISK <<'EOF'
import hashlib, json, os, sys
raw = open(sys.argv[1], 'rb').read()
nl = raw.index(b'\\n', raw.index(b'\\n') + 1)
head = json.loads(raw[raw.index(b'\\n') + 1:nl])
pos = nl + 1
with open(sys.argv[2], 'r+b') as f:
    for r in head['regions']:
        data = raw[pos:pos + r['length']]
        assert hashlib.sha256(data).hexdigest() == r['sha256'], 'backup file is damaged'
        f.seek(r['offset']); f.write(data); pos += r['length']
    f.flush(); os.fsync(f.fileno())
print('partition table restored')
EOF"""

_FIELDS = (('first', 'first sector'), ('last', 'last sector'), ('guid', 'type'), ('uuid', 'unique id'), ('attrs', 'attributes'),
           ('name', 'name'))


def entry_differences(expected, found):
    """Compare two lists of partitions (objects with slot first last guid uuid attrs name) field by field.
    Returns sentences; an empty list means identical."""
    out = []
    e = {p.slot: p for p in expected}
    f = {p.slot: p for p in found}
    for slot in sorted(set(e) | set(f)):
        if slot not in f:
            out.append('partition %d is missing' % slot)
        elif slot not in e:
            out.append('partition %d appeared' % slot)
        else:
            for attr, label in _FIELDS:
                a, b = getattr(e[slot], attr, None), getattr(f[slot], attr, None)
                if attr in ('guid', 'uuid'):
                    a, b = str(a).upper(), str(b).upper()
                if a != b:
                    out.append('partition %d: %s differs (%r, found %r)' % (slot, label, a, b))
    return out


def table_differences(before, now):
    """What changed between the TableInfo the editor was built from and the one on the disk now (kind, disk GUID, every
    partition's position, type GUID, unique GUID, attributes and name; for a legacy MBR its partition list)."""
    if before.kind != now.kind:
        return ['the partition table type changed (%s, now %s)' % (before.kind, now.kind)]
    out = []
    if before.kind == 'gpt':
        if before.disk_guid.upper() != now.disk_guid.upper():
            out.append('the disk GUID changed')
        out += entry_differences(before.entries, now.entries)
    elif before.kind == 'mbr' and before.mbr != now.mbr:
        out.append('the MBR partitions changed')
    return out


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------
TOOL_DIRS = ('/usr/local/sbin', '/usr/local/bin', '/usr/sbin', '/usr/bin', '/sbin', '/bin')
EXT_FS = ('ext2', 'ext3', 'ext4')
# file systems offered for formatting, in the order the editor shows them
FORMAT_ORDER = ('ext4', 'btrfs', 'xfs', 'ntfs', 'vfat', 'exfat', 'f2fs', 'ext3', 'ext2', 'swap')

FSTAB = {   # fs -> (fstab type, options for a data partition)
    'ext2': ('ext2', 'defaults,nofail'), 'ext3': ('ext3', 'defaults,nofail'), 'ext4': ('ext4', 'defaults,nofail'),
    'btrfs': ('btrfs', 'defaults,nofail'), 'xfs': ('xfs', 'defaults,nofail'), 'f2fs': ('f2fs', 'defaults,nofail'),
    'ntfs': ('ntfs3', 'nofail,uid=1000,gid=1000,umask=022'),
    'vfat': ('vfat', 'nofail,uid=1000,gid=1000,umask=022'),
    'exfat': ('exfat', 'nofail,uid=1000,gid=1000,umask=022'),
}
KERNEL_FS = {'ntfs': 'ntfs3', 'vfat': 'vfat', 'exfat': 'exfat', 'btrfs': 'btrfs', 'xfs': 'xfs', 'f2fs': 'f2fs',
             'ext2': 'ext4', 'ext3': 'ext4', 'ext4': 'ext4'}
MIN_FORMAT = {   # smallest partition each mkfs accepts (measured), in MiB; vfat is FAT32 which needs >= 65525 clusters
    'ext2': 8, 'ext3': 8, 'ext4': 8, 'btrfs': 109, 'xfs': 300, 'ntfs': 8, 'vfat': 33, 'exfat': 8, 'f2fs': 48, 'swap': 1,
}
BTRFS_MIN_SHRINK = 256 * MiB      # the kernel refuses to shrink a Btrfs device below this (measured)
MIN_MARGIN = {  # extra room kept above the data in a file system that is shrunk: (fraction, fixed bytes)
    'ext2': (0.05, 64 * MiB), 'ext3': (0.05, 64 * MiB), 'ext4': (0.05, 64 * MiB),
    'ntfs': (0.05, 128 * MiB),          # Windows wants free space for its own metadata and shadow copies
    'btrfs': (0.10, 128 * MiB),         # on top of min-dev-size, which already accounts for chunk allocation
    'vfat': (0.0, 16 * MiB),
}


def _default_run(cmd, input=None, check=True, env=None, what=None, timeout=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.run(cmd, input=input, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=e, timeout=timeout)
    p.output = p.stdout.decode('utf-8', 'replace')
    return p


def find_tool(name):
    for d in TOOL_DIRS:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)


def kernel_has_fs(modname):
    """True if the running kernel can mount this file system (built in, loaded, or available as a module)."""
    try:
        for line in open('/proc/filesystems'):
            if line.split()[-1] == modname:
                return True
    except OSError:
        pass
    if modname in ('ntfs3', 'vfat', 'exfat', 'btrfs', 'xfs', 'f2fs', 'ext4'):
        pats = ['/lib/modules/*/kernel/fs/*/%s.ko*' % modname, '/usr/lib/modules/*/kernel/fs/*/%s.ko*' % modname]
        if any(glob.glob(p) for p in pats):
            return True
    return False


class Toolbox:
    """The file-system tools: which exist, formatting, size limits, shrinking and growing."""

    def __init__(self, run=None, mke2fs=None, can_mount=None, find=None):
        self._run = run or _default_run
        self._mke2fs = mke2fs                       # command list for mke2fs (the installer bundles its own)
        self._can_mount = can_mount or (lambda fs: kernel_has_fs(KERNEL_FS.get(fs, fs)))
        self.find = find or find_tool

    # ---- running things
    def run(self, cmd, what, input=None, timeout=None, ok=(0,)):
        try:
            r = self._run(cmd, input=input, check=False, what=what, timeout=timeout)
        except Exception as e:
            raise DiskError('%s failed: %s' % (what, e))
        if r.returncode not in ok:
            raise DiskError('%s failed (exit status %d)' % (what, r.returncode), (getattr(r, 'output', '') or '')[-1500:])
        return r

    def has(self, name):
        return bool(self.find(name))

    def mke2fs(self):
        if self._mke2fs:
            return list(self._mke2fs)
        for n in ('mkfs.ext4', 'mke2fs'):
            p = self.find(n)
            if p:
                return [p]
        return None

    # ---- capabilities
    def formats(self):
        """File systems that can be created here, in display order."""
        have = {
            'ext4': bool(self.mke2fs()), 'ext3': bool(self.mke2fs()), 'ext2': bool(self.mke2fs()),
            'btrfs': self.has('mkfs.btrfs'), 'xfs': self.has('mkfs.xfs'), 'ntfs': self.has('mkntfs'),
            'vfat': True,                                   # engine writes FAT itself when mkfs.fat is missing
            'exfat': self.has('mkfs.exfat'), 'f2fs': self.has('mkfs.f2fs'), 'swap': self.has('mkswap'),
        }
        return [f for f in FORMAT_ORDER if have.get(f)]

    def can_shrink(self, fs):
        """(True, '') or (False, reason)."""
        if fs in EXT_FS:
            return (self.has('resize2fs') and self.has('e2fsck')), 'The ext tools (resize2fs, e2fsck) are not available.'
        if fs == 'ntfs':
            return self.has('ntfsresize'), 'ntfsresize is not available, so NTFS cannot be resized.'
        if fs == 'btrfs':
            return (self.has('btrfs') and self._can_mount('btrfs')), 'Btrfs resizing needs the btrfs tool and kernel support.'
        if fs == 'vfat':
            return self.has('fatresize'), 'fatresize is not available, so FAT cannot be resized.'
        if fs in ('xfs', 'exfat', 'f2fs'):
            return False, '%s file systems cannot be shrunk.' % fs_title(fs)
        return False, 'This file system is not recognised; it can be kept, formatted or deleted but not resized.'

    def can_grow(self, fs):
        if fs in EXT_FS:
            return (self.has('resize2fs') and self.has('e2fsck')), 'The ext tools are not available.'
        if fs == 'ntfs':
            return self.has('ntfsresize'), 'ntfsresize is not available.'
        if fs == 'btrfs':
            return (self.has('btrfs') and self._can_mount('btrfs')), 'Btrfs resizing needs the btrfs tool and kernel support.'
        if fs == 'xfs':
            return (self.has('xfs_growfs') and self._can_mount('xfs')), 'XFS growing needs xfs_growfs and kernel support.'
        if fs == 'vfat':
            return self.has('fatresize'), 'fatresize is not available.'
        if fs == 'f2fs':
            return self.has('resize.f2fs'), 'resize.f2fs is not available.'
        return False, 'This file system cannot be grown.'

    def can_mount(self, fs):
        return fs in FSTAB and bool(self._can_mount(fs))

    # ---- creating file systems
    def mkfs(self, fs, dev, label='', fs_uuid=None, size_bytes=0, lbs=512, hidden=0):
        """Create `fs` on `dev`.  Returns the new file system's UUID as fstab spells it."""
        label = label or ''
        if fs in EXT_FS:
            cmd = self.mke2fs() + ['-q', '-F', '-t', fs]
            if fs == 'ext4':
                cmd += ['-O', '^orphan_file']
            if fs != 'ext2':
                cmd += ['-E', 'lazy_itable_init=1,lazy_journal_init=1']
            if label:
                cmd += ['-L', label[:16]]
            if fs_uuid:
                cmd += ['-U', fs_uuid]
            self.run(cmd + [dev], 'Creating the %s file system' % fs_title(fs))
        elif fs == 'btrfs':
            cmd = [self.find('mkfs.btrfs'), '-q', '-f']
            cmd += (['-L', label[:255]] if label else []) + (['-U', fs_uuid] if fs_uuid else [])
            self.run(cmd + [dev], 'Creating the Btrfs file system')
        elif fs == 'xfs':
            cmd = [self.find('mkfs.xfs'), '-q', '-f']
            cmd += (['-L', label[:12]] if label else []) + (['-m', 'uuid=' + fs_uuid] if fs_uuid else [])
            self.run(cmd + [dev], 'Creating the XFS file system')
        elif fs == 'ntfs':
            cmd = [self.find('mkntfs'), '-F', '-Q', '-q']
            self.run(cmd + (['-L', label[:128]] if label else []) + [dev], 'Creating the NTFS file system')
        elif fs == 'exfat':
            cmd = [self.find('mkfs.exfat')] + (['-L', label[:15]] if label else [])
            self.run(cmd + [dev], 'Creating the exFAT file system')
        elif fs == 'f2fs':
            cmd = [self.find('mkfs.f2fs'), '-f', '-q'] + (['-l', label[:512]] if label else [])
            self.run(cmd + [dev], 'Creating the F2FS file system')
        elif fs == 'swap':
            cmd = ['mkswap', '-q'] + (['-L', label[:15]] if label else []) + (['-U', fs_uuid] if fs_uuid else [])
            self.run(cmd + [dev], 'Creating swap space')
        elif fs == 'vfat':
            self._mkfs_vfat(dev, label, fs_uuid, size_bytes, lbs, hidden)
        else:
            raise DiskError('Cannot create a %s file system.' % fs_title(fs))
        return self.uuid_of(dev)

    def _mkfs_vfat(self, dev, label, fs_uuid, size_bytes, lbs, hidden):
        volid = int(fs_uuid.replace('-', ''), 16) if fs_uuid else (uuid.uuid4().int & 0xFFFFFFFF)
        tool = self.find('mkfs.fat')
        if tool:
            self.run([tool, '-F', '32', '-i', '%08X' % volid] + (['-n', label.upper()[:11]] if label else []) + [dev],
                     'Creating the FAT32 file system')
            return
        import fatfs                                        # no dosfstools: the engine's own formatter
        with open(dev, 'r+b', buffering=0) as f:
            fs = fatfs.FatFS(f, 0, size_bytes, lbs, label=(label or 'NO NAME'), volid=volid, fat_bits=32, hidden_sectors=hidden)
            fs.close()

    def uuid_of(self, dev):
        fd = os.open(dev, os.O_RDONLY)
        try:
            r = probe_fs(fd, 0, 0)
        finally:
            os.close(fd)
        return r.get('uuid', '')

    # ---- how small can a file system get?
    def measure(self, p):
        """Fill in what only a tool can tell (used bytes of NTFS / FAT) for the partition `p`; returns (min_bytes, why_not).

        min_bytes is None when the partition must not be shrunk.  The value includes a safety margin and is never below
        the space in use.  Read-only: nothing on the disk is changed."""
        dev = p.dev
        if p.guid == GUID_ESP:
            return None, 'The EFI system partition cannot be resized.'
        if not p.fs:
            return None, 'Nothing is recognised on this partition, so it cannot be resized safely.'
        ok, why = self.can_shrink(p.fs)
        if not ok:
            return None, why
        used, floor = p.used, None
        if p.fs == 'ntfs':
            r = self.run([self.find('ntfsresize'), '--info', '--force', '--no-progress-bar', dev], 'Checking the NTFS volume', ok=(0, 1))
            out = r.output or ''
            m = re.search(r'You might resize at (\d+) bytes', out)
            if r.returncode != 0 or not m:
                why = _ntfs_reason(out)
                return None, why
            floor = int(m.group(1))
            u = re.search(r'Space in use\s*:\s*(\d+) MB', out)
            used = int(u.group(1)) * 1000000 if u else floor
            p.used = max(used, 0)
        elif p.fs == 'vfat':
            r = self.run([self.find('fatresize'), '--info', dev], 'Checking the FAT volume', ok=(0, 1))
            m = re.search(r'Min size:\s*(\d+)', r.output or '')
            if r.returncode != 0 or not m:
                return None, 'The FAT volume could not be examined.'
            floor = int(m.group(1))
            p.used = floor
        elif p.fs == 'btrfs':
            floor = max(used or 0, BTRFS_MIN_SHRINK)
            try:
                with self._mount_tmp(dev, 'btrfs', 'Mounting the Btrfs volume', ro=True) as d:
                    r = self.run([self.find('btrfs'), 'inspect-internal', 'min-dev-size', d], 'Checking the Btrfs volume', ok=(0, 1))
                    m = re.match(r'\s*(\d+)', r.output or '')
                    if m:
                        floor = max(floor, int(m.group(1)))
            except DiskError:
                pass                                    # no mount support: fall back to the superblock numbers
        elif used is None:
            return None, 'The space in use could not be determined.'
        else:
            floor = used
        frac, fixed = MIN_MARGIN.get(p.fs, (0.1, 128 * MiB))
        need = max(floor, p.used or 0)
        lowest = int(need + max(need * frac, fixed))
        lowest = align_up(lowest, MiB)
        return min(lowest, p.bytes), ''

    # ---- changing sizes
    def _mount_tmp(self, dev, fs, what, ro=False):
        @contextlib.contextmanager
        def cm():
            d = tempfile.mkdtemp(prefix='ouatos-fs-')
            try:
                self.run(['mount', '-t', fs, '-o', 'ro' if ro else 'rw', dev, d], what)
                try:
                    yield d
                finally:
                    r = self._run(['umount', d], check=False)
                    if getattr(r, 'returncode', 1) != 0:
                        self._run(['umount', '-l', d], check=False)
            finally:
                try:
                    os.rmdir(d)
                except OSError:
                    pass
        return cm()

    def check_ext(self, dev):
        r = self.run([self.find('e2fsck'), '-f', '-p', dev], 'Checking the file system', ok=(0, 1))
        return r

    def ext_min_blocks(self, dev):
        """resize2fs's own estimate of the smallest size, in bytes (after a successful e2fsck); None if unavailable."""
        r = self.run([self.find('resize2fs'), '-P', dev], 'Estimating the minimum size', ok=(0, 1))
        m = re.search(r'minimum size of the filesystem:\s*(\d+)', r.output or '')
        if not m:
            return None
        bs = 4096
        s = re.search(r'Block size:\s*(\d+)', self.run([self.find('dumpe2fs'), '-h', dev], 'Reading the file system', ok=(0, 1)).output or '') \
            if self.has('dumpe2fs') else None
        if s:
            bs = int(s.group(1))
        return int(m.group(1)) * bs

    def shrink(self, fs, dev, new_bytes):
        what = 'Shrinking the %s file system' % fs_title(fs)
        if fs in EXT_FS:
            self.check_ext(dev)
            self.run([self.find('resize2fs'), dev, '%dK' % (new_bytes // 1024)], what, timeout=7200)
        elif fs == 'ntfs':
            self.run([self.find('ntfsresize'), '--force', '--no-progress-bar', '--size', str(new_bytes), dev], what,
                     input=b'y\n', timeout=7200)
        elif fs == 'btrfs':
            with self._mount_tmp(dev, 'btrfs', 'Mounting the Btrfs volume') as d:
                self.run([self.find('btrfs'), 'filesystem', 'resize', str(new_bytes), d], what, timeout=7200)
        elif fs == 'vfat':
            self.run([self.find('fatresize'), '-s', str(new_bytes), dev], what, timeout=7200)
        else:
            raise DiskError('%s file systems cannot be shrunk.' % fs_title(fs))

    def grow(self, fs, dev, dev_bytes):
        what = 'Growing the %s file system' % fs_title(fs)
        if fs in EXT_FS:
            self.check_ext(dev)
            self.run([self.find('resize2fs'), dev], what, timeout=7200)
        elif fs == 'ntfs':
            self.run([self.find('ntfsresize'), '--force', '--no-progress-bar', dev], what, input=b'y\n', timeout=7200)
        elif fs == 'btrfs':
            with self._mount_tmp(dev, 'btrfs', 'Mounting the Btrfs volume') as d:
                self.run([self.find('btrfs'), 'filesystem', 'resize', 'max', d], what, timeout=7200)
        elif fs == 'xfs':
            with self._mount_tmp(dev, 'xfs', 'Mounting the XFS volume') as d:
                self.run([self.find('xfs_growfs'), d], what, timeout=7200)
        elif fs == 'vfat':
            self.run([self.find('fatresize'), '-s', str(dev_bytes), dev], what, timeout=7200)
        elif fs == 'f2fs':
            self.run([self.find('resize.f2fs'), dev], what, timeout=7200)
        else:
            raise DiskError('%s file systems cannot be grown.' % fs_title(fs))


def _ntfs_reason(out):
    low = out.lower()
    if 'hibernat' in low or 'fast restart' in low or 'fast startup' in low or 'unclean' in low or 'was not shut down' in low:
        return ('Windows did not shut down completely (hibernation or fast startup). Start Windows, turn off fast startup, '
                'shut it down fully and try again.')
    if 'inconsistent' in low or 'chkdsk' in low or 'check' in low and 'schedul' in low:
        return 'The NTFS volume has errors. Run a disk check in Windows (chkdsk /f) first.'
    return 'The NTFS volume cannot be resized right now.'


# ---------------------------------------------------------------------------
# the edit plan
# ---------------------------------------------------------------------------
class Item:
    """One partition of the planned layout (existing, resized, or new)."""

    def __init__(self, slot, first, last, guid, name, uid=None, attrs=0, orig=None):
        self.slot, self.first, self.last = slot, first, last
        self.guid, self.name, self.attrs = guid, name, attrs
        self.uuid = uid or str(uuid.uuid4())
        self.orig = orig                    # PartInfo when the partition already exists, else None
        self.fs = orig.fs if orig else None
        self.fs_uuid = orig.fs_uuid if orig else ''
        self.label = orig.label if orig else ''
        self.format = orig is None          # True: a new file system is created
        self.mount = ''

    @property
    def is_new(self):
        return self.orig is None

    @property
    def sectors(self):
        return self.last - self.first + 1

    def bytes(self, lbs):
        return self.sectors * lbs

    @property
    def kind(self):
        if self.mount == '/':
            return 'root'
        if self.mount == ESP_MOUNT:
            return 'esp'
        if self.fs == 'swap':
            return 'swap'
        return 'data'

    def resized(self):
        return bool(self.orig) and (self.first, self.last) != (self.orig.first, self.orig.last)


class Plan:
    """The layout the user is building.  All edits go through here and are checked as they are made."""

    def __init__(self, size, lbs, table, tools):
        self.size, self.lbs, self.tools = size, lbs, tools
        self.total = size // lbs
        self.esec = gpt_entry_sectors(lbs)
        self.first_usable, self.last_usable = 2 + self.esec, self.total - 2 - self.esec
        self.align = MiB // lbs if lbs <= MiB else 1
        self.disk_guid = table.disk_guid or str(uuid.uuid4())     # the GUID the new table gets: the old one is kept
        self.table = table                  # exactly what the editor started from (compared with the disk before any change)
        self.table_kind = table.kind
        self.orig = {p.slot: p for p in table.entries}
        self.items = [Item(p.slot, p.first, p.last, p.guid, p.name, p.uuid, p.attrs, p) for p in table.entries]
        self._sort()
        self.min_cache = {}                 # slot -> (min_bytes or None, reason)
        self.dev_of = lambda part: ''       # set by the caller: PartInfo -> device path (for tools that need it)

    # ---- queries
    def _sort(self):
        self.items.sort(key=lambda i: i.first)

    def item(self, slot):
        return next((i for i in self.items if i.slot == slot), None)

    def deleted(self):
        have = {i.slot for i in self.items if i.orig}
        return [p for s, p in sorted(self.orig.items()) if s not in have]

    def free_regions(self):
        """[(first, last)] of unused, MiB-aligned space of at least 1 MiB."""
        out, cur = [], align_up(self.first_usable, self.align)
        end = self.last_usable
        for it in self.items + [None]:
            nxt = it.first if it else end + 1
            a = align_up(cur, self.align)
            if nxt - a >= self.align:
                last = a + ((nxt - a) // self.align) * self.align - 1 if it is None else nxt - 1
                last = min(last, nxt - 1)
                out.append((a, last))
            if it:
                cur = max(cur, it.last + 1)
        return out

    def max_last(self, item):
        later = [i.first for i in self.items if i.first > item.first]
        return (min(later) - 1) if later else self.last_usable

    def min_last(self, item):
        """Smallest `last` this partition may take: the used space of a kept file system (plus margin), 1 MiB if it is
        going to be formatted anyway."""
        if item.is_new or item.format:
            return item.first + self.align - 1
        mn, _ = self.min_for(item)
        if mn is None:
            return item.orig.last
        return item.first + align_up(mn // self.lbs, self.align) - 1

    def min_for(self, item):
        """(min_bytes or None, reason).  Runs the read-only size check once per partition."""
        o = item.orig
        if o is None:
            return None, ''
        if o.slot not in self.min_cache:
            o.dev = self.dev_of(o)
            try:
                self.min_cache[o.slot] = self.tools.measure(o)
            except DiskError as e:
                self.min_cache[o.slot] = (None, str(e))
        return self.min_cache[o.slot]

    def can_resize(self, item):
        """(True, '') or (False, reason)."""
        if item.is_new or item.format:
            return True, ''
        mn, why = self.min_for(item)
        if mn is None:
            ok, why2 = self.tools.can_grow(item.fs) if (item.orig and item.orig.fs) else (False, '')
            if item.orig and item.orig.guid != GUID_ESP and ok and self.max_last(item) > item.orig.last:
                return True, ''          # cannot shrink, but there is free space behind it to grow into
            return False, why or why2
        return True, ''

    def lowest_slot(self):
        """The number for a new partition.  The numbers of partitions deleted in this plan stay reserved, so "partition 2"
        never means two different partitions on the review page and a deletion can always be undone."""
        used = {i.slot for i in self.items} | set(self.orig)
        return next((n for n in range(1, MAX_SLOTS + 1) if n not in used), None)

    # ---- edits
    def delete(self, item):
        self.items.remove(item)

    def resize(self, item, new_bytes):
        """Set the partition's size (it keeps its first sector).  Raises DiskError with a user-safe message."""
        sectors = align_up(new_bytes // self.lbs, self.align)
        if new_bytes < MiB:
            raise DiskError('The size must be at least 1 MiB.')
        last = item.first + sectors - 1
        if last > self.max_last(item):
            raise DiskError('There is not enough free space after this partition (at most %s).'
                            % fmt_size((self.max_last(item) - item.first + 1) * self.lbs))
        if not item.is_new and not item.format:
            ok, why = self.can_resize(item)
            if not ok:
                raise DiskError(why)
            if last < item.orig.last:                                   # shrinking
                mn, why = self.min_for(item)
                if mn is None:
                    raise DiskError(why or 'This partition cannot be shrunk.')
                if sectors * self.lbs < mn:
                    raise DiskError('Too small: %s of this file system are in use. The smallest possible size is %s.'
                                    % (fmt_size(item.orig.used or 0), fmt_size(mn)))
            elif last > item.orig.last:                                 # growing
                ok, why = self.tools.can_grow(item.fs)
                if not ok:
                    raise DiskError(why)
        if item.format and item.fs and sectors * self.lbs < MIN_FORMAT.get(item.fs, 1) * MiB:
            raise DiskError('%s needs a partition of at least %s.' % (fs_title(item.fs), fmt_size(MIN_FORMAT[item.fs] * MiB)))
        item.last = last

    def add(self, region, size_bytes, fs, mount=''):
        """New partition at the start of the free `region` = (first, last)."""
        first, rlast = region
        slot = self.lowest_slot()
        if slot is None:
            raise DiskError('No free partition slot (GPT has %d).' % MAX_SLOTS)
        sectors = align_up(size_bytes // self.lbs, self.align)
        if sectors * self.lbs < MiB:
            raise DiskError('The size must be at least 1 MiB.')
        last = first + sectors - 1
        if last > rlast:
            raise DiskError('The free space is only %s.' % fmt_size((rlast - first + 1) * self.lbs))
        it = Item(slot, first, last, GUID_LINUX, 'data')
        self.items.append(it)
        self._sort()
        try:
            self.set_use(it, fs, mount)
        except DiskError:
            self.items.remove(it)                       # a rejected new partition leaves no trace
            raise
        return it

    def set_use(self, item, fs, mount=''):
        """Decide what the partition becomes.  fs=None keeps the file system it has (existing partitions only).
        `mount` '/' forces ext4 + format; '/boot/efi' forces FAT."""
        if fs is None and item.is_new:
            raise DiskError('Choose a file system for the new partition.')
        if mount == '/' and fs not in (None, 'ext4'):
            raise DiskError('The system partition (/) must be ext4.')
        if mount == '/':
            fs = 'ext4'
        if mount == ESP_MOUNT:
            if item.orig and fs is None and item.orig.fs == 'vfat':
                pass                                    # keep an existing EFI system partition as it is
            elif fs not in (None, 'vfat'):
                raise DiskError('The EFI system partition must be FAT32.')
            elif fs is None:
                fs = 'vfat'
        if fs == 'swap':
            mount = ''
        if fs is None:                                  # keep what is there
            item.format = False
            item.fs, item.fs_uuid, item.label = item.orig.fs, item.orig.fs_uuid, item.orig.label
        else:
            if fs not in self.tools.formats():
                raise DiskError('%s cannot be created: its tool is not available.' % fs_title(fs))
            need = MIN_FORMAT.get(fs, 1) * MiB
            if item.bytes(self.lbs) < need:
                raise DiskError('%s needs a partition of at least %s.' % (fs_title(fs), fmt_size(need)))
            item.format = True
            item.fs, item.fs_uuid = fs, ''
        if mount:
            self._check_mount(item, mount)
        item.mount = mount
        self._retag(item)

    def _check_mount(self, item, mount):
        if not re.fullmatch(r'/[A-Za-z0-9_./-]*', mount) or '//' in mount or '/../' in mount + '/' or mount.endswith('..'):
            raise DiskError('"%s" is not a valid mount point.' % mount)
        if mount not in ('/', ESP_MOUNT) and (mount == '/boot' or mount.startswith('/boot/')):
            raise DiskError('/boot cannot be a separate partition here: the kernel lives on the system partition.')
        if mount not in ('/',) and mount.rstrip('/') in ('/usr', '/etc', '/bin', '/sbin', '/lib', '/lib64', '/dev', '/proc',
                                                          '/sys', '/run', '/tmp', '/var'):
            raise DiskError('%s cannot be a separate partition here.' % mount)
        if item.fs and item.fs != 'swap' and mount not in ('/', ESP_MOUNT) and not item.format:
            if item.fs in OPAQUE_FS or item.fs not in FSTAB:
                raise DiskError('This partition holds a %s file system that cannot be mounted. Format it first.' % fs_title(item.fs))
        if item.fs in FSTAB and mount not in ('/', ESP_MOUNT) and not self.tools.can_mount(item.fs):
            raise DiskError('%s cannot be mounted in the installer (no kernel support).' % fs_title(item.fs))
        for other in self.items:
            if other is not item and other.mount == mount:
                raise DiskError('%s is already used by another partition.' % mount)

    def _retag(self, item):
        """Partition type, name and label follow what the partition is used for (only when its file system is replaced)."""
        if not item.format:
            return
        mount, fs = item.mount, item.fs
        old = item.guid
        if mount == ESP_MOUNT:
            item.guid, item.name, item.label = GUID_ESP, 'EFI System Partition', 'EFI'
        elif mount == '/':
            item.guid, item.name, item.label = GUID_LINUX, BRAND, BRAND
        elif fs == 'swap':
            item.guid, item.name, item.label = GUID_SWAP, 'swap', 'swap'
        elif fs in ('ntfs', 'exfat', 'vfat'):
            item.guid, item.label = GUID_MSDATA, item.label if item.orig else ''
            item.name = item.name if item.orig else 'data'
        else:
            item.guid = GUID_HOME if mount == '/home' else GUID_LINUX
            item.name = item.name if item.orig and item.orig.name else ('home' if mount == '/home' else 'data')
            item.label = item.label if item.orig else ''
        if item.guid != old:
            item.attrs = 0                      # e.g. Windows' "hidden / no drive letter" flags do not carry over
        if item.orig and item.format and not item.mount and item.fs != 'swap' and mount != '/':
            item.name = item.orig.name or item.name

    def revert(self, item):
        """Undo all edits of an existing partition."""
        o = item.orig
        if not o:
            return
        item.first, item.last, item.guid, item.name, item.attrs = o.first, o.last, o.guid, o.name, o.attrs
        item.fs, item.fs_uuid, item.label, item.format, item.mount = o.fs, o.fs_uuid, o.label, False, ''

    _FIELDS = ('first', 'last', 'guid', 'name', 'attrs', 'fs', 'fs_uuid', 'label', 'format', 'mount')

    def snapshot(self, item):
        return {k: getattr(item, k) for k in self._FIELDS}

    def restore(self, item, snap):
        for k, v in snap.items():
            setattr(item, k, v)

    def restore_deleted(self, part):
        if self.item(part.slot) is not None:
            raise DiskError('Partition number %d is used by another partition now.' % part.slot)
        if any(not (part.last < i.first or part.first > i.last) for i in self.items):
            raise DiskError('The space of this partition is used by another partition now.')
        it = Item(part.slot, part.first, part.last, part.guid, part.name, part.uuid, part.attrs, part)
        self.items.append(it)
        self._sort()
        return it

    # ---- the automatic layout, expressed as a plan
    @classmethod
    def automatic(cls, size, lbs, tools, swap_bytes=0):
        """Whole disk: ESP + ext4 root (+ swap).  Existing partitions are all deleted."""
        p = cls(size, lbs, TableInfo('none'), tools)
        region = p.free_regions()[0]
        p.add(region, ESP_DEFAULT, 'vfat', ESP_MOUNT)
        region = p.free_regions()[0]
        total = region[1] - region[0] + 1
        swap_sec = align_up(swap_bytes // lbs, p.align) if swap_bytes else 0
        p.add(region, (total - swap_sec) * lbs, 'ext4', '/')
        if swap_sec:
            p.add(p.free_regions()[0], swap_sec * lbs, 'swap')
        return p

    def preservation_errors(self):
        """A kept partition (file system not replaced) must leave exactly as it came: type GUID, unique GUID, attributes and
        name, and the disk GUID must survive.  Returns violations; the engine refuses to write while there is one."""
        out = []
        for i in self.items:
            o = i.orig
            if o is None or i.format:
                continue
            for attr in ('guid', 'uuid', 'attrs', 'name'):
                if str(getattr(i, attr)).upper() != str(getattr(o, attr)).upper() if attr in ('guid', 'uuid') \
                        else getattr(i, attr) != getattr(o, attr):
                    out.append('partition %d: %s would change' % (i.slot, attr))
            if i.first != o.first:
                out.append('partition %d would move' % i.slot)
        if self.table.kind == 'gpt' and self.disk_guid.upper() != self.table.disk_guid.upper():
            out.append('the disk GUID would change')
        return out

    # ---- validation
    def problems(self, root_need=0):
        """Everything that stops the plan from being installed, as user-facing sentences."""
        out = []
        roots = [i for i in self.items if i.mount == '/']
        if not roots:
            out.append('Choose a partition for the system (mount point "/").')
        for r in roots:
            if r.fs != 'ext4' or not r.format:
                out.append('The system partition must be a new ext4 file system.')
            if root_need and r.bytes(self.lbs) < root_need:
                out.append('The system partition is too small: %s are needed, it has %s.'
                           % (fmt_size(root_need), fmt_size(r.bytes(self.lbs))))
        esps = [i for i in self.items if i.mount == ESP_MOUNT]
        if not esps:
            out.append('An EFI system partition is needed (FAT32, mounted at %s) so the computer can start.' % ESP_MOUNT)
        for e in esps:
            small = ESP_MIN_NEW if e.format else ESP_MIN_KEEP
            if e.bytes(self.lbs) < small:
                out.append('The EFI system partition is too small (at least %s).' % fmt_size(small))
            if not e.format and (e.fs != 'vfat'):
                out.append('The EFI system partition must hold a FAT file system.')
        prev = None
        mounts = {}
        for i in self.items:
            if i.first < self.first_usable or i.last > self.last_usable or i.last < i.first:
                out.append('Partition %d lies outside the usable area of the disk.' % i.slot)
            if prev and i.first <= prev.last:
                out.append('Partitions %d and %d overlap.' % (prev.slot, i.slot))
            prev = i
            if i.mount:
                if i.mount in mounts:
                    out.append('%s is used twice.' % i.mount)
                mounts[i.mount] = i
            if i.orig and not i.format and i.resized():
                if i.last < i.orig.last:
                    mn, why = self.min_for(i)
                    if mn is None or i.bytes(self.lbs) < mn:
                        out.append('Partition %d is smaller than its data allows.' % i.slot)
        return out

    def changes(self):
        """[(level, text)] describing every change to the disk, for the review page.  level: 'danger' | 'warn' | 'ok'."""
        L, lines = self.lbs, []
        for p in self.deleted():
            lines.append(('danger', 'Delete partition %d (%s, %s%s): its data is lost' % (
                p.slot, fs_title(p.fs) if p.fs else p.type_name(), fmt_size(p.bytes), (', "%s"' % p.label) if p.label else '')))
        for i in self.items:
            what = fs_title(i.fs) if i.fs else 'partition'
            if i.is_new:
                lines.append(('warn', 'Create partition %d: %s, %s%s' % (i.slot, what, fmt_size(i.bytes(L)),
                                                                          ', mounted at %s' % i.mount if i.mount else '')))
                continue
            o = i.orig
            if i.format:
                lines.append(('danger', 'Format partition %d as %s (%s): its data is lost%s' % (
                    i.slot, fs_title(i.fs), fmt_size(i.bytes(L)), ', mounted at %s' % i.mount if i.mount else '')))
            elif i.resized():
                verb = 'Shrink' if i.last < o.last else 'Grow'
                lines.append(('warn', '%s partition %d (%s): %s to %s, data is kept' % (verb, i.slot, fs_title(i.fs),
                                                                                  fmt_size(o.bytes), fmt_size(i.bytes(L)))))
            else:
                lines.append(('ok', 'Keep partition %d (%s, %s)%s' % (
                    i.slot, fs_title(i.fs) if i.fs else i.orig.type_name(), fmt_size(i.bytes(L)),
                    ', mounted at %s' % i.mount if i.mount else '')))
        return lines

    def touches_existing_data(self):
        return bool(self.deleted()) or any(i.orig and (i.format or i.resized()) for i in self.items)

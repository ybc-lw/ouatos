"""Test helper: add a file with a long name to the root directory of an existing FAT16/FAT32 volume.

It does what an operating system does when the user copies a file onto the USB stick's first partition (long-name entries
+ short entry, clusters from the FAT, every FAT copy updated), so the tests need neither root, a loop device nor a kernel
vfat driver. The result is checked by tests/fatcheck.py, which shares no code with this.

    add_file(f, offset, 'autoinstall.conf', data)       # f: file object opened 'r+b'; offset: start of the volume
    add_file_to_esp(iso_or_usb_image, 'autoinstall.conf', data)   # the volume is the hybrid MBR's first partition
"""
import math
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'installer', 'installer'))
import fatread


def _checksum(short11):
    s = 0
    for b in short11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def add_file(f, offset, name, data):
    vol = fatread.Volume(f, offset)
    if vol.bits == 12:
        raise ValueError('FAT12 is not supported by this helper')
    existing = {e[:11] for e in _slots(vol) if e[0] not in (0, 0xE5)}
    # --- clusters
    need = math.ceil(len(data) / vol.cluster_bytes) if data else 0
    free = [c for c in range(2, vol.clusters + 2) if vol._fat_entry(c) == 0][:need]
    if len(free) < need:
        raise IOError('FAT volume full')
    for i, c in enumerate(free):
        _set_fat(vol, c, free[i + 1] if i + 1 < len(free) else (0xFFFF if vol.bits == 16 else 0x0FFFFFFF))
        f.seek(offset + (vol.data_start + (c - 2) * vol.spc) * vol.bps)
        f.write(data[i * vol.cluster_bytes:(i + 1) * vol.cluster_bytes].ljust(vol.cluster_bytes, b'\0'))
    # --- directory entries: long name pieces, then the short entry
    base, _, ext = name.upper().rpartition('.')
    n = 1
    while True:
        short = ('%s~%d' % (base.replace('.', '')[:6], n)).ljust(8).encode() + ext[:3].ljust(3).encode()
        if short not in existing:
            break
        n += 1
    units = name.encode('utf-16-le') + b'\0\0'
    units = units.ljust(-(-len(units) // 26) * 26, b'\xff')
    pieces = [units[i:i + 26] for i in range(0, len(units), 26)]
    entries = []
    for k in range(len(pieces), 0, -1):
        p = pieces[k - 1]
        e = bytearray(32)
        e[0] = k | (0x40 if k == len(pieces) else 0)
        e[1:11], e[11], e[13], e[14:26], e[28:32] = p[:10], 0x0F, _checksum(short), p[10:22], p[22:26]
        entries.append(bytes(e))
    first = free[0] if free else 0
    e = bytearray(32)
    e[:11], e[11] = short, 0x20
    struct.pack_into('<HHI', e, 20, first >> 16, 0, 0)
    struct.pack_into('<HI', e, 26, first & 0xFFFF, len(data))
    entries.append(bytes(e))
    slots = list(_slots(vol))
    for i in range(len(slots) - len(entries) + 1):
        if all(s[0] in (0, 0xE5) for s in slots[i:i + len(entries)]):
            _write_slots(vol, f, offset, i, entries)
            return
    raise IOError('root directory full')


def _slots(vol):
    raw = vol.root_directory()
    return [raw[i:i + 32] for i in range(0, len(raw) - 31, 32)]


def _write_slots(vol, f, offset, index, entries):
    if vol.bits == 32:
        chain = vol.chain(vol.root_cluster)
        if (index + len(entries)) * 32 > vol.cluster_bytes * len(chain):
            raise IOError('root directory full')
        for k, e in enumerate(entries):
            pos = (index + k) * 32
            c = chain[pos // vol.cluster_bytes]
            f.seek(offset + (vol.data_start + (c - 2) * vol.spc) * vol.bps + pos % vol.cluster_bytes)
            f.write(e)
    else:
        f.seek(offset + vol.root_start * vol.bps + index * 32)
        f.write(b''.join(entries))


def _set_fat(vol, c, value):
    for copy in range(vol.nfats):
        base = offset_of_fat(vol, copy)
        if vol.bits == 16:
            vol.f.seek(vol.off + base + c * 2)
            vol.f.write(struct.pack('<H', value))
        else:
            vol.f.seek(vol.off + base + c * 4)
            vol.f.write(struct.pack('<I', value & 0x0FFFFFFF))
    vol._fat.clear()


def offset_of_fat(vol, copy):
    return (vol.rsvd + copy * vol.fatsz) * vol.bps


def esp_offset(f):
    """Byte offset of the first partition of the hybrid MBR (what a USB stick written from the ISO has)."""
    f.seek(0)
    mbr = f.read(512)
    if mbr[510:512] != b'\x55\xAA':
        raise ValueError('no MBR')
    start, sectors = struct.unpack_from('<II', mbr, 446 + 8)
    return start * 512


def add_file_to_esp(path, name, data):
    with open(path, 'r+b') as f:
        add_file(f, esp_offset(f), name, data)

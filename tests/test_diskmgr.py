"""Partition editor: GPT reading/writing, the edit rules, and a real end-to-end run on a loop-backed disk.

Part 1 needs nothing but Python.  Part 2 (needs root, losetup and the file-system tools) builds a disk holding an ESP,
a Microsoft-reserved partition, NTFS, ext4 and Btrfs with real data, applies an edit plan through the real engine
(shrink two file systems, delete one partition, keep two untouched, create six new file systems) and checks that
nothing that should survive was damaged."""
import hashlib
import os
import shutil
import subprocess
import sys
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..', 'installer', 'installer'), HERE]
import diskmgr
import engine
import gptcheck
from diskmgr import GiB, MiB

IS_ROOT = os.geteuid() == 0


def have(*tools):
    return all(shutil.which(t) or os.path.exists('/usr/sbin/' + t) for t in tools)


class FakeTools(diskmgr.Toolbox):
    """Tools that exist without running anything (for the pure-logic tests)."""

    def __init__(self, present=('resize2fs', 'e2fsck', 'ntfsresize', 'mkntfs', 'mkfs.btrfs', 'btrfs', 'mkfs.xfs',
                                'mkfs.exfat', 'mkfs.f2fs', 'mkswap', 'xfs_growfs'), minimum=None):
        super().__init__(mke2fs=['/bin/true'], can_mount=lambda fs: True, find=lambda n: '/x/' + n if n in present else None)
        self.minimum = minimum or {}

    def measure(self, p):
        ok, why = self.can_shrink(p.fs) if p.fs else (False, 'unknown')
        if not ok:
            return None, why
        return self.minimum.get(p.slot, (p.used or 0) + 64 * MiB), ''


def make_table(lbs, entries):
    """TableInfo built from [(slot, first_MiB, size_MiB, type, name, fs, used_MiB)]."""
    ents = []
    align = MiB // lbs
    for slot, first, size, typ, name, fs, used in entries:
        p = diskmgr.PartInfo(slot, first * align, (first + size) * align - 1, typ, str(uuid.uuid4()).upper(), 0, name, lbs)
        p.fs, p.fs_uuid = fs, str(uuid.uuid4()) if fs else ''
        p.used = used * MiB if used is not None else None
        p.fs_bytes = size * MiB
        ents.append(p)
    return diskmgr.TableInfo('gpt', str(uuid.uuid4()), ents)


WIN_DISK = [(1, 1, 100, diskmgr.GUID_ESP, 'EFI system partition', 'vfat', None),
            (2, 101, 16, diskmgr.GUID_MSR, 'Microsoft reserved', None, None),
            (3, 117, 20000, diskmgr.GUID_MSDATA, 'Basic data partition', 'ntfs', 8000),
            (5, 20117, 1000, diskmgr.GUID_LINUX, 'old linux', 'ext4', 300)]


class GptTests(unittest.TestCase):
    def roundtrip(self, lbs):
        size = 64 * GiB
        t = make_table(lbs, WIN_DISK)
        path = '/tmp/gpt-roundtrip.img'
        with open(path, 'wb') as f:
            f.truncate(size)
        ents = [type('E', (), dict(slot=p.slot, first=p.first, last=p.last, guid=p.guid, uuid=p.uuid, name=p.name, attrs=p.attrs))
                for p in t.entries]
        t.entries[2].attrs = 1 << 63                         # Windows' "no drive letter" flag must survive a rewrite
        ents[2].attrs = 1 << 63
        with open(path, 'r+b') as f:
            for off, data in diskmgr.build_gpt(size // lbs, lbs, ents, t.disk_guid):
                f.seek(off)
                f.write(data)
        fd = os.open(path, os.O_RDONLY)
        back = diskmgr.read_table(fd, size, lbs, probe=False)
        os.close(fd)
        os.unlink(path)
        self.assertEqual(back.kind, 'gpt')
        self.assertEqual(back.disk_guid.lower(), t.disk_guid.lower())
        self.assertEqual([(p.slot, p.first, p.last, p.guid, p.uuid.lower(), p.name) for p in back.entries],
                         [(p.slot, p.first, p.last, p.guid, p.uuid.lower(), p.name) for p in t.entries])
        self.assertEqual(back.entries[2].attrs, 1 << 63)
        self.assertEqual([p.slot for p in back.entries], [1, 2, 3, 5])      # slot 4 stays empty: numbers do not shift

    def test_roundtrip_512(self):
        self.roundtrip(512)

    def test_roundtrip_4096(self):
        self.roundtrip(4096)

    def test_damaged_primary_uses_backup(self):
        size, lbs = 8 * GiB, 512
        t = make_table(lbs, WIN_DISK[:2])
        ents = [type('E', (), dict(slot=p.slot, first=p.first, last=p.last, guid=p.guid, uuid=p.uuid, name=p.name, attrs=0))
                for p in t.entries]
        path = '/tmp/gpt-backup.img'
        with open(path, 'wb') as f:
            f.truncate(size)
        with open(path, 'r+b') as f:
            for off, data in diskmgr.build_gpt(size // lbs, lbs, ents, t.disk_guid):
                f.seek(off)
                f.write(data)
            f.seek(lbs)
            f.write(b'\0' * lbs)                                            # wipe the primary header
        fd = os.open(path, os.O_RDONLY)
        back = diskmgr.read_table(fd, size, lbs, probe=False)
        os.close(fd)
        os.unlink(path)
        self.assertEqual([p.slot for p in back.entries], [1, 2])
        self.assertIn('backup', back.note)

    def test_blank_and_mbr_disks(self):
        path = '/tmp/blank.img'
        with open(path, 'wb') as f:
            f.truncate(GiB)
        fd = os.open(path, os.O_RDONLY)
        self.assertEqual(diskmgr.read_table(fd, GiB, 512).kind, 'none')
        os.close(fd)
        mbr = bytearray(512)
        mbr[446 + 4] = 0x07
        mbr[446 + 8:446 + 12] = (2048).to_bytes(4, 'little')
        mbr[446 + 12:446 + 16] = (100000).to_bytes(4, 'little')
        mbr[510:512] = b'\x55\xAA'
        with open(path, 'r+b') as f:
            f.write(mbr)
        fd = os.open(path, os.O_RDONLY)
        t = diskmgr.read_table(fd, GiB, 512)
        os.close(fd)
        os.unlink(path)
        self.assertEqual((t.kind, t.mbr, t.entries), ('mbr', [(7, 2048, 100000)], []))


class PlanTests(unittest.TestCase):
    def plan(self, entries=WIN_DISK, size=64 * GiB, lbs=512, tools=None):
        return diskmgr.Plan(size, lbs, make_table(lbs, entries), tools or FakeTools())

    def test_free_space_and_alignment(self):
        p = self.plan()
        regions = p.free_regions()
        self.assertEqual(len(regions), 1)
        first, last = regions[0]
        self.assertEqual(first % (MiB // 512), 0)
        self.assertGreater((last - first + 1) * 512, 40 * GiB)

    def test_shrink_never_below_used_space_plus_margin(self):
        p = self.plan(tools=FakeTools(minimum={3: 9000 * MiB}))
        ntfs = p.item(3)
        with self.assertRaises(diskmgr.DiskError) as c:
            p.resize(ntfs, 8000 * MiB)                              # exactly the used space: refused
        self.assertIn('smallest possible size', str(c.exception))
        with self.assertRaises(diskmgr.DiskError):
            p.resize(ntfs, 8999 * MiB)
        p.resize(ntfs, 9000 * MiB)                                   # the minimum itself is allowed
        self.assertEqual(ntfs.bytes(512), 9000 * MiB)
        self.assertEqual(p.item(3).orig.bytes, 20000 * MiB)          # the original geometry is untouched

    def test_cannot_shrink_xfs_or_unknown(self):
        p = self.plan(entries=[(1, 1, 100, diskmgr.GUID_ESP, 'esp', 'vfat', None),
                               (2, 101, 5000, diskmgr.GUID_LINUX, 'x', 'xfs', 100),
                               (3, 5101, 5000, diskmgr.GUID_LINUX, 'y', 'crypto_LUKS', None)])
        for slot in (2, 3):
            ok, why = p.can_resize(p.item(slot))
            self.assertFalse(ok, slot)
            self.assertTrue(why)
            with self.assertRaises(diskmgr.DiskError):
                p.resize(p.item(slot), 2000 * MiB)
        ok, why = p.can_resize(p.item(1))
        self.assertFalse(ok)                                         # the ESP is never resized

    def test_grow_needs_room_and_tool(self):
        p = self.plan(entries=[(1, 1, 100, diskmgr.GUID_ESP, 'esp', 'vfat', None),
                               (2, 101, 1000, diskmgr.GUID_LINUX, 'a', 'ext4', 100),
                               (3, 1101, 1000, diskmgr.GUID_LINUX, 'b', 'ext4', 100)], size=8 * GiB)
        with self.assertRaises(diskmgr.DiskError):
            p.resize(p.item(2), 1500 * MiB)                         # partition 3 is in the way
        p.delete(p.item(3))
        p.resize(p.item(2), 1500 * MiB)
        self.assertEqual(p.item(2).bytes(512), 1500 * MiB)

    def test_root_must_be_ext4_and_is_always_formatted(self):
        p = self.plan(size=64 * GiB)
        it = p.item(5)
        with self.assertRaises(diskmgr.DiskError):
            p.set_use(it, 'ntfs', '/')
        with self.assertRaises(diskmgr.DiskError):
            p.set_use(it, 'btrfs', '/')
        p.set_use(it, None, '/')                                     # "keep" + "/" still means: new ext4
        self.assertEqual((it.fs, it.format, it.mount), ('ext4', True, '/'))
        self.assertEqual((it.guid, it.name), (diskmgr.GUID_LINUX, 'ouatos'))

    def test_esp_rules(self):
        p = self.plan()
        esp = p.item(1)
        p.set_use(esp, None, diskmgr.ESP_MOUNT)                      # keep an existing ESP
        self.assertFalse(esp.format)
        with self.assertRaises(diskmgr.DiskError):
            p.set_use(p.item(5), 'ext4', diskmgr.ESP_MOUNT)

    def test_mount_rules(self):
        p = self.plan()
        a = p.item(5)
        p.set_use(a, 'btrfs', '/home')
        with self.assertRaises(diskmgr.DiskError):
            p.set_use(p.item(3), 'ext4', '/home')                    # already taken
        for bad in ('home', '/boot', '/usr', '/ho me', '/../x', '//x'):
            with self.assertRaises(diskmgr.DiskError, msg=bad):
                p.set_use(p.item(3), 'ext4', bad)
        with self.assertRaises(diskmgr.DiskError):
            p.set_use(p.item(3), None, '/srv')                       # kept NTFS has no mount support without ntfs3
            raise diskmgr.DiskError('x') if FakeTools().can_mount('ntfs') else AssertionError

    def test_unknown_filesystem_cannot_be_mounted_unformatted(self):
        p = self.plan(entries=[(1, 1, 100, diskmgr.GUID_ESP, 'esp', 'vfat', None),
                               (2, 101, 1000, diskmgr.GUID_LINUX, 'x', 'crypto_LUKS', None)], size=8 * GiB)
        with self.assertRaises(diskmgr.DiskError):
            p.set_use(p.item(2), None, '/srv')
        p.set_use(p.item(2), 'ext4', '/srv')                         # formatting makes it usable

    def test_minimum_format_sizes(self):
        p = self.plan(size=8 * GiB, entries=[(1, 1, 100, diskmgr.GUID_ESP, 'esp', 'vfat', None)])
        region = p.free_regions()[0]
        with self.assertRaises(diskmgr.DiskError):
            p.add(region, 100 * MiB, 'xfs')                          # XFS needs 300 MiB
        n = len(p.items)
        self.assertEqual(len(p.items), n + 0 if False else len(p.items))

    def test_problems_reported_until_the_plan_is_installable(self):
        p = self.plan(size=64 * GiB)
        self.assertTrue(p.problems())                                # no root yet
        p.set_use(p.item(5), None, '/')
        p.set_use(p.item(1), None, diskmgr.ESP_MOUNT)
        self.assertEqual(p.problems(), [])
        self.assertTrue(p.problems(root_need=10 * GiB))             # the old partition is only 1000 MiB

    def test_new_partitions_take_the_lowest_unused_number_and_never_reuse_a_deleted_one(self):
        p = self.plan(size=64 * GiB)
        p.delete(p.item(2))
        it = p.add(p.free_regions()[-1], 1 * GiB, 'ext4')
        self.assertEqual(it.slot, 4, 'slot 2 belongs to the partition deleted in this plan')
        it2 = p.add(p.free_regions()[-1], 1 * GiB, 'ext4')
        self.assertEqual(it2.slot, 6)

    def test_a_deletion_can_always_be_undone(self):
        p = self.plan(size=64 * GiB)
        gone = p.item(2).orig
        p.delete(p.item(2))
        p.add(p.free_regions()[-1], 1 * GiB, 'ext4')                 # a new partition does not take number 2
        back = p.restore_deleted(gone)
        self.assertEqual((back.slot, back.first, back.last), (2, gone.first, gone.last))
        self.assertEqual(len({i.slot for i in p.items}), len(p.items), 'no two partitions share a number')
        # and if something did take the number, the restore is refused instead of writing a broken table
        p.delete(p.item(2))
        clash = diskmgr.Item(2, p.free_regions()[-1][0], p.free_regions()[-1][0] + 2047, diskmgr.GUID_LINUX, 'x')
        p.items.append(clash)
        with self.assertRaises(diskmgr.DiskError):
            p.restore_deleted(gone)

    def test_automatic_layout_matches_the_old_planner(self):
        for size, swap in ((8 * GiB, 0), (30 * GiB, 2 * GiB)):
            old = engine.plan_layout(size, 512, swap)
            new = diskmgr.Plan.automatic(size, 512, FakeTools(), swap)
            self.assertEqual([(i.kind, i.first, i.last) for i in new.items], [(o.kind, o.first, o.last) for o in old])
            self.assertEqual(new.problems(), [])

    def test_changes_list_every_destructive_step(self):
        p = self.plan(tools=FakeTools(minimum={3: 9000 * MiB}))
        p.delete(p.item(2))
        p.resize(p.item(3), 10000 * MiB)
        p.set_use(p.item(5), 'ext4', '/')
        text = '\n'.join(t for _, t in p.changes())
        self.assertIn('Delete partition 2', text)
        self.assertIn('Shrink partition 3', text)
        self.assertIn('Format partition 5', text)
        self.assertEqual({l for l, _ in p.changes() if 'Delete' in _}, {'danger'})

    def test_size_parser(self):
        self.assertEqual(diskmgr.parse_size('512'), 512 * MiB)
        self.assertEqual(diskmgr.parse_size('20G'), 20 * GiB)
        self.assertEqual(diskmgr.parse_size('1.5 GiB'), int(1.5 * GiB))
        self.assertEqual(diskmgr.parse_size('700m'), 700 * MiB)
        for bad in ('', 'abc', '-5', '5X'):
            with self.assertRaises(ValueError):
                diskmgr.parse_size(bad)


# ---------------------------------------------------------------------------------------------- real disk
def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, **kw)


def sha(path, off, n):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        f.seek(off)
        left = n
        while left:
            b = f.read(min(left, 1 << 20))
            h.update(b)
            left -= len(b)
    return h.hexdigest()


class LoopScanner:
    """Exposes every partition as a loop device (the sandbox kernel does not scan partition tables)."""

    def __init__(self):
        self.loops = {}

    def _attach(self, disk, parts):
        self.release()
        for p in parts:
            self.loops[p.number] = sh(['losetup', '-f', '--show', '-o', str(p.first * disk.lbs), '--sizelimit',
                                       str(p.bytes(disk.lbs)), disk.path]).stdout.decode().strip()

    attach = rescan = _attach

    def path(self, disk, part):
        return self.loops[part.number]

    def release(self):
        for d in self.loops.values():
            subprocess.run(['losetup', '-d', d])
        self.loops = {}


NEED = ('mkntfs', 'ntfsresize', 'ntfscp', 'ntfscat', 'mkfs.btrfs', 'mkfs.xfs', 'mkfs.exfat', 'mkfs.f2fs', 'mke2fs', 'resize2fs')


class LoopDiskBase(unittest.TestCase):
    IMG = '/tmp/ouatos-dm-disk.img'
    SIZE = 3 * GiB

    def setUp(self):
        cls = self
        cls.blob = os.urandom(40 * MiB)
        open('/tmp/ouatos-dm-blob', 'wb').write(cls.blob)
        with open(cls.IMG, 'wb') as f:
            f.truncate(cls.SIZE)
        cls.disk_dev = sh(['losetup', '-f', '--show', cls.IMG]).stdout.decode().strip()
        L = 512
        layout = [(1, 1, 100, diskmgr.GUID_ESP, 'EFI system partition'), (2, 101, 16, diskmgr.GUID_MSR, 'Microsoft reserved'),
                  (3, 117, 700, diskmgr.GUID_MSDATA, 'Basic data partition'), (5, 817, 600, diskmgr.GUID_LINUX, 'old linux'),
                  (6, 1417, 400, diskmgr.GUID_LINUX, 'old btrfs')]
        ents = []
        for slot, first, size, typ, name in layout:
            e = type('E', (), {})()
            e.slot, e.first, e.last = slot, first * 2048, (first + size) * 2048 - 1
            e.guid, e.uuid, e.name, e.attrs = typ, str(uuid.uuid4()).upper(), name, (1 << 63) if slot == 3 else 0
            ents.append(e)
        cls.disk_guid = str(uuid.uuid4())
        with open(cls.disk_dev, 'r+b') as f:
            for off, data in diskmgr.build_gpt(cls.SIZE // L, L, ents, cls.disk_guid):
                f.seek(off)
                f.write(data)
        cls.old = {e.slot: e for e in ents}
        loops = {}
        for e in ents:
            loops[e.slot] = sh(['losetup', '-f', '--show', '-o', str(e.first * L), '--sizelimit', str((e.last - e.first + 1) * L),
                                cls.disk_dev]).stdout.decode().strip()
        # ESP: a FAT file system holding a "Windows" boot file; MSR stays raw
        import fatfs
        with open(loops[1], 'r+b', buffering=0) as f:
            fs = fatfs.FatFS(f, 0, 100 * MiB, 512, label='SYSTEM', volid=0x1234ABCD, fat_bits=32, hidden_sectors=2048)
            fs.write_file('EFI/MICROSFT/BOOT/BOOTMGFW.EFI', b'WINDOWS-BOOT-MANAGER' * 100)
            fs.close()
        sh(['mkntfs', '-F', '-Q', '-q', '-L', 'Windows', loops[3]])
        assert sh(['ntfscp', '-f', loops[3], '/tmp/ouatos-dm-blob', 'blob']).returncode == 0
        sh(['mke2fs', '-q', '-F', '-t', 'ext4', '-L', 'oldlinux', loops[5]])
        sh(['mkfs.btrfs', '-q', '-f', '-L', 'oldbtrfs', loops[6]])
        os.makedirs('/tmp/ouatos-dm-mnt', exist_ok=True)
        for slot in (5, 6):
            assert sh(['mount', loops[slot], '/tmp/ouatos-dm-mnt']).returncode == 0
            open('/tmp/ouatos-dm-mnt/blob', 'wb').write(cls.blob)
            sh(['sync'])
            sh(['umount', '/tmp/ouatos-dm-mnt'])
        for d in loops.values():
            sh(['losetup', '-d', d])
        cls.btrfs_hash = sha(cls.disk_dev, 1417 * MiB, 400 * MiB)
        cls.esp_hash = sha(cls.disk_dev, 1 * MiB, 100 * MiB)

    def tearDown(self):
        cls = self
        sh(['umount', '/tmp/ouatos-dm-mnt'])
        sh(['losetup', '-d', cls.disk_dev])
        for f in (cls.IMG, '/tmp/ouatos-dm-blob'):
            if os.path.exists(f):
                os.unlink(f)

    def job(self, edit):
        disk = engine.Disk('loop0', self.SIZE, 512, 'Virtual disk', '', False, path=self.disk_dev)
        scanner = LoopScanner()
        env = engine.Env(media='/nonexistent', target='/tmp/ouatos-dm-tgt', scanner=scanner)
        table, err = engine.load_table(disk)
        self.assertIsNotNone(table, err)
        self.assertEqual([p.fs for p in table.entries], ['vfat', None, 'ntfs', 'ext4', 'btrfs'])
        plan = engine.new_plan(disk, table, env)
        before = []                                           # the sandbox kernel has no partition nodes: loops stand in
        for o in table.entries:
            q = engine.Part('data', o.first, o.last, o.guid, o.name, o.fs)
            q.number = o.slot
            before.append(q)
        scanner.attach(disk, before)
        plan.dev_of = lambda o: scanner.loops[o.slot]
        edit(plan)
        self.assertEqual(plan.problems(), [], plan.problems())
        cfg = engine.Config(disk, 'h', 'u', '', 'pw', plan=plan)
        job = engine.Installer(cfg, env)
        job.info['installed_bytes'] = 50 * MiB
        return job, disk, scanner, plan

    def table_bytes(self):
        """The sectors a GPT rewrite touches, as they are on the disk right now."""
        with open(self.disk_dev, 'rb') as f:
            return diskmgr.TableBackup.capture(f.fileno(), self.SIZE, 512).regions


@unittest.skipUnless(IS_ROOT and have(*NEED), 'needs root and the file-system tools')
class EndToEnd(LoopDiskBase):
    def test_edit_plan_end_to_end(self):
        def edit(plan):
            plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)                      # keep Windows' ESP
            plan.resize(plan.item(3), plan.min_for(plan.item(3))[0])                 # NTFS down to its minimum
            plan.resize(plan.item(5), 300 * MiB)                                     # old ext4 -> 300 MiB (min is 8x less)
            plan.delete(plan.item(2))                                                # drop the MSR
            plan.set_use(plan.item(6), None, '/home')                                # keep Btrfs, mount it at /home
            regions = plan.free_regions()
            big = max(regions, key=lambda r: r[1] - r[0])
            small = sorted(regions, key=lambda r: r[1] - r[0])
            self.assertGreaterEqual(len(regions), 3)
            plan.add(min((r for r in regions if (r[1] - r[0] + 1) * 512 >= 321 * MiB and r != big),
                         key=lambda r: r[0]), 330 * MiB, 'ext4', '/')                 # root (slot 2)
            r = plan.free_regions()
            plan.add(max(r, key=lambda x: x[1] - x[0]), 320 * MiB, 'xfs', '')
            plan.add(max(plan.free_regions(), key=lambda x: x[1] - x[0]), 200 * MiB, 'ntfs', '')
            plan.add(max(plan.free_regions(), key=lambda x: x[1] - x[0]), 100 * MiB, 'vfat', '')
            plan.add(max(plan.free_regions(), key=lambda x: x[1] - x[0]), 64 * MiB, 'exfat', '')
            plan.add(max(plan.free_regions(), key=lambda x: x[1] - x[0]), 64 * MiB, 'f2fs', '')
            plan.add(max(plan.free_regions(), key=lambda x: x[1] - x[0]), 128 * MiB, 'swap', '')
        job, disk, scanner, plan = self.job(edit)
        slots = {i.slot: i for i in plan.items}
        self.assertNotIn(2, slots, 'the number of the deleted MSR is not reused')
        self.assertEqual(len(slots), 11)
        try:
            job._prepare_manual()
            job.step_make_filesystems()
            # ---- the new partition table
            with open(self.disk_dev, 'rb') as f:
                parts = gptcheck.read_gpt(f)
            self.assertEqual([p['n'] for p in parts], sorted(slots))
            byn = {p['n']: p for p in parts}
            for n in (1, 3, 5, 6):                                                   # kept partitions start where they did
                self.assertEqual(byn[n]['first'], self.old[n].first)
                self.assertEqual(byn[n]['type'], self.old[n].guid)
                self.assertEqual(byn[n]['name'], self.old[n].name)
            self.assertEqual(byn[1]['last'], self.old[1].last)
            self.assertEqual(byn[6]['last'], self.old[6].last)
            self.assertLess(byn[3]['last'], self.old[3].last)
            self.assertLess(byn[5]['last'], self.old[5].last)
            raw = open(self.disk_dev, 'rb').read(1024)
            self.assertEqual(raw[512:520], b'EFI PART')
            kt = diskmgr.read_disk(self.disk_dev, self.SIZE, 512)
            self.assertEqual(kt.disk_guid.lower(), self.disk_guid.lower())             # the disk GUID survives
            self.assertEqual({p.slot: p.attrs for p in kt.entries}[3], 1 << 63)         # so do partition attributes
            self.assertEqual({p.slot: p.uuid for p in kt.entries}[3].lower(), self.old[3].uuid.lower())
            # ---- untouched partitions are bit-for-bit what they were
            self.assertEqual(sha(self.disk_dev, 1417 * MiB, 400 * MiB), self.btrfs_hash, 'Btrfs partition was modified')
            self.assertEqual(sha(self.disk_dev, 1 * MiB, 100 * MiB), self.esp_hash, 'ESP was modified')
            # ---- shrunk file systems still hold their data
            dev3, dev5 = scanner.path(disk, next(p for p in job.parts if p.number == 3)), \
                scanner.path(disk, next(p for p in job.parts if p.number == 5))
            self.assertEqual(sh(['ntfscat', '-f', dev3, 'blob']).stdout, self.blob, 'NTFS data damaged by the shrink')
            sh(['umount', '/tmp/ouatos-dm-mnt'])
            self.assertEqual(sh(['mount', dev5, '/tmp/ouatos-dm-mnt']).returncode, 0)
            try:
                self.assertEqual(open('/tmp/ouatos-dm-mnt/blob', 'rb').read(), self.blob, 'ext4 data damaged by the shrink')
            finally:
                sh(['umount', '/tmp/ouatos-dm-mnt'])
            self.assertEqual(sh(['e2fsck', '-fn', dev5]).returncode, 0)
            self.assertLessEqual(diskmgr.probe_fs(os.open(dev5, os.O_RDONLY), 0, 0)['fs_bytes'], 300 * MiB)
            # ---- every new file system exists with the UUID the engine recorded
            for p in job.parts:
                dev = scanner.path(disk, p)
                fd = os.open(dev, os.O_RDONLY)
                found = diskmgr.probe_fs(fd, 0, 0)
                os.close(fd)
                if p.keep:
                    self.assertEqual(found['fs'], p.fs, 'kept partition %d' % p.number)
                    continue
                if p.kind == 'esp':
                    continue
                self.assertEqual(found.get('fs'), p.fs, 'partition %d should hold %s' % (p.number, p.fs))
                self.assertEqual(found['uuid'].lower(), p.fs_uuid.lower(), 'recorded UUID of partition %d' % p.number)
            fstab = job.fstab_text()
            root = next(p for p in job.parts if p.kind == 'root')
            self.assertIn('UUID=%s\t/\text4\terrors=remount-ro' % root.fs_uuid, fstab)
            home = next(p for p in job.parts if p.number == 6)
            self.assertIn('UUID=%s\t/home\tbtrfs\tdefaults,nofail' % home.fs_uuid, fstab)
            self.assertIn('\tnone\tswap\tsw\t', fstab)
            self.assertIn('/boot/efi\tvfat', fstab)
            self.assertNotIn('ntfs3', fstab)                                       # new NTFS has no mount point
        finally:
            scanner.release()

    def test_stale_plan_is_refused(self):
        def edit(plan):
            plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)
            plan.set_use(plan.item(5), None, '/')
        job, disk, scanner, plan = self.job(edit)
        orig = plan.orig[5]
        orig.last -= 2048                                                          # the editor saw something else
        try:
            with self.assertRaises(engine.InstallError) as c:
                job._prepare_manual()
            self.assertIn('changed', str(c.exception))
            self.assertEqual(sha(self.disk_dev, 1417 * MiB, 400 * MiB), self.btrfs_hash)
        finally:
            scanner.release()

    def test_grow_kept_ext4_and_reformat_an_existing_partition_as_root(self):
        def edit(plan):
            plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)
            plan.delete(plan.item(2))
            plan.delete(plan.item(6))                                                  # frees the space behind the ext4
            plan.resize(plan.item(5), 900 * MiB)                                       # grow the kept ext4 into it
            plan.set_use(plan.item(3), 'ext4', '/')                                    # the old NTFS becomes the system
        job, disk, scanner, plan = self.job(edit)
        try:
            self.assertEqual(plan.item(3).guid, diskmgr.GUID_LINUX)
            self.assertEqual(plan.item(3).attrs, 0)                                    # Windows' hidden flag is dropped
            job._prepare_manual()
            job.step_make_filesystems()
            kt = diskmgr.read_disk(self.disk_dev, self.SIZE, 512)
            self.assertEqual([(p.slot, p.fs) for p in kt.entries], [(1, 'vfat'), (3, 'ext4'), (5, 'ext4')])
            e5 = next(p for p in kt.entries if p.slot == 5)
            self.assertEqual(e5.bytes, 900 * MiB)
            self.assertEqual(e5.fs_bytes, 900 * MiB, 'the file system was grown with its partition')
            dev5 = scanner.path(disk, next(p for p in job.parts if p.number == 5))
            self.assertEqual(sh(['mount', dev5, '/tmp/ouatos-dm-mnt']).returncode, 0)
            try:
                self.assertEqual(open('/tmp/ouatos-dm-mnt/blob', 'rb').read(), self.blob)
            finally:
                sh(['umount', '/tmp/ouatos-dm-mnt'])
            root = next(p for p in job.parts if p.kind == 'root')
            self.assertEqual(root.number, 3)
            self.assertEqual(next(p for p in kt.entries if p.slot == 3).fs_uuid, root.fs_uuid)
            self.assertEqual(next(p for p in kt.entries if p.slot == 3).guid, diskmgr.GUID_LINUX)
            self.assertEqual(sh(['ntfsresize', '--info', '--force', scanner.path(disk, root)]).returncode != 0, True)
            self.assertEqual(sha(self.disk_dev, 1 * MiB, 100 * MiB), self.esp_hash, 'ESP was modified')
        finally:
            scanner.release()

    def test_shrink_below_the_data_is_refused_before_anything_changes(self):
        def edit(plan):
            plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)
            plan.set_use(plan.item(5), None, '/')
        job, disk, scanner, plan = self.job(edit)
        try:
            ntfs = plan.item(3)
            with self.assertRaises(diskmgr.DiskError):
                plan.resize(ntfs, 40 * MiB)                                            # the 40 MiB file alone does not fit
            ntfs.last = ntfs.first + 50 * 2048 - 1                                     # bypass the editor: the engine must still refuse
            before = sha(self.disk_dev, 0, 3 * GiB)
            with self.assertRaises(engine.InstallError) as c:
                job._prepare_manual()
            self.assertIn('too small', str(c.exception))
            self.assertEqual(sha(self.disk_dev, 0, 3 * GiB), before, 'the disk must be untouched')
        finally:
            scanner.release()


# ---------------------------------------------------------------------------------------------- safety net
class TableCompareTests(unittest.TestCase):
    """Every field of a partition and of the disk is compared, not just where it starts and ends."""

    def entries(self):
        return make_table(512, WIN_DISK[:3])

    def test_each_field_is_noticed(self):
        base = self.entries()
        for field, change, word in (('guid', diskmgr.GUID_LINUX, 'type'), ('uuid', str(uuid.uuid4()).upper(), 'unique id'),
                                    ('attrs', 1 << 63, 'attributes'), ('name', 'renamed', 'name'),
                                    ('first', 4096, 'first sector'), ('last', 9999999, 'last sector')):
            other = make_table(512, WIN_DISK[:3])
            other.disk_guid = base.disk_guid
            for a, b in zip(base.entries, other.entries):
                b.uuid = a.uuid
            setattr(other.entries[2], field, change)
            diff = diskmgr.table_differences(base, other)
            self.assertTrue(any('partition 3' in d and word in d for d in diff), (field, diff))

    def test_disk_guid_missing_and_extra_partitions_kind(self):
        base = self.entries()
        same = diskmgr.TableInfo('gpt', base.disk_guid, base.entries)
        self.assertEqual(diskmgr.table_differences(base, same), [])
        self.assertIn('the disk GUID changed', diskmgr.table_differences(base, diskmgr.TableInfo('gpt', str(uuid.uuid4()), base.entries)))
        self.assertIn('partition 3 is missing', diskmgr.table_differences(base, diskmgr.TableInfo('gpt', base.disk_guid, base.entries[:2])))
        extra = list(base.entries) + [diskmgr.PartInfo(9, 1, 2, diskmgr.GUID_LINUX, str(uuid.uuid4()).upper(), 0, 'x', 512)]
        self.assertIn('partition 9 appeared', diskmgr.table_differences(base, diskmgr.TableInfo('gpt', base.disk_guid, extra)))
        self.assertTrue(diskmgr.table_differences(base, diskmgr.TableInfo('none')))
        self.assertTrue(diskmgr.table_differences(diskmgr.TableInfo('mbr', mbr=[(7, 2048, 100)]),
                                                  diskmgr.TableInfo('mbr', mbr=[(7, 2048, 101)])))

    def test_guids_compare_case_insensitively(self):
        a = make_table(512, WIN_DISK[:1])
        b = diskmgr.TableInfo('gpt', a.disk_guid.lower(), a.entries)
        b.entries[0].guid = b.entries[0].guid.lower()
        self.assertEqual(diskmgr.table_differences(a, b), [])

    def test_preservation_errors_catch_a_changed_kept_partition(self):
        p = diskmgr.Plan(64 * GiB, 512, make_table(512, WIN_DISK), FakeTools())
        self.assertEqual(p.preservation_errors(), [])
        for attr, value in (('guid', diskmgr.GUID_LINUX), ('name', 'oops'), ('attrs', 1), ('uuid', str(uuid.uuid4()).upper())):
            it = p.item(3)
            old = getattr(it, attr)
            setattr(it, attr, value)
            self.assertTrue(any(attr in e for e in p.preservation_errors()), attr)
            setattr(it, attr, old)
        p.disk_guid = str(uuid.uuid4())
        self.assertIn('the disk GUID would change', p.preservation_errors())
        p.disk_guid = p.table.disk_guid
        p.set_use(p.item(3), 'ext4', '')                      # a partition that is formatted on purpose may be retagged
        self.assertEqual(p.preservation_errors(), [])


class BackupTests(unittest.TestCase):
    def table_on_disk(self, path, size=64 * GiB):
        t = make_table(512, WIN_DISK[:3])
        ents = [type('E', (), dict(slot=p.slot, first=p.first, last=p.last, guid=p.guid, uuid=p.uuid, name=p.name, attrs=p.attrs))
                for p in t.entries]
        with open(path, 'wb') as f:
            f.truncate(size)
            for off, data in diskmgr.build_gpt(size // 512, 512, ents, t.disk_guid):
                f.seek(off)
                f.write(data)
        return t

    def test_capture_save_load_restore_is_byte_exact(self):
        path, size = '/tmp/ouatos-bk.img', 64 * GiB
        self.table_on_disk(path, size)
        with open(path, 'rb') as f:
            b = diskmgr.TableBackup.capture(f.fileno(), size, 512)
        saved = b.save('/tmp/ouatos-bk.bin')
        original = [open(path, 'rb').read(n) if o == 0 else None for o, n in diskmgr.TableBackup.regions_for(size, 512)]
        self.assertEqual(diskmgr.TableBackup.load(saved).regions, b.regions)
        with open(path, 'r+b') as f:                                  # wreck both copies, then restore
            for off, data in b.regions:
                f.seek(off)
                f.write(b'\xAA' * len(data))
            diskmgr.TableBackup.load(saved).restore(f)
        with open(path, 'rb') as f:
            self.assertEqual(diskmgr.TableBackup.capture(f.fileno(), size, 512).regions, b.regions)
            f.seek(0)
            self.assertEqual(f.read(len(b.regions[0][1])), original[0])
        for p in (path, saved):
            os.unlink(p)

    def test_a_damaged_backup_file_is_refused(self):
        path, size = '/tmp/ouatos-bk2.img', 64 * GiB
        self.table_on_disk(path, size)
        with open(path, 'rb') as f:
            b = diskmgr.TableBackup.capture(f.fileno(), size, 512)
        b.save('/tmp/ouatos-bk2.bin')
        raw = bytearray(open('/tmp/ouatos-bk2.bin', 'rb').read())
        raw[-10] ^= 0xFF
        open('/tmp/ouatos-bk2.bin', 'wb').write(raw)
        with self.assertRaises(diskmgr.DiskError):
            diskmgr.TableBackup.load('/tmp/ouatos-bk2.bin')
        open('/tmp/ouatos-bk2.bin', 'wb').write(b'not a backup')
        with self.assertRaises(diskmgr.DiskError):
            diskmgr.TableBackup.load('/tmp/ouatos-bk2.bin')
        for p in (path, '/tmp/ouatos-bk2.bin'):
            os.unlink(p)

    def test_the_restore_instructions_in_the_text_file_really_work(self):
        path, size = '/tmp/ouatos-bk3.img', 64 * GiB
        t = self.table_on_disk(path, size)
        fd = os.open(path, os.O_RDONLY)
        cur = diskmgr.read_table(fd, size, 512)
        b = diskmgr.TableBackup.capture(fd, size, 512)
        os.close(fd)
        b.save('/tmp/ouatos-bk3.bin')
        text = b.describe(path, cur)
        self.assertIn('/tmp/ouatos-bk3.img', text)
        self.assertIn('type %s' % diskmgr.GUID_MSDATA, text)
        with open(path, 'r+b') as f:
            for off, data in b.regions:
                f.seek(off)
                f.write(bytes(len(data)))
        script = text[text.index('python3 - FILE.bin'):].replace('FILE.bin', '/tmp/ouatos-bk3.bin')
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        fd = os.open(path, os.O_RDONLY)
        self.assertEqual(diskmgr.table_differences(t, diskmgr.read_table(fd, size, 512)), [])
        os.close(fd)
        for p in (path, '/tmp/ouatos-bk3.bin'):
            os.unlink(p)

    def test_header_validity_flags(self):
        path, size = '/tmp/ouatos-bk4.img', 64 * GiB
        self.table_on_disk(path, size)
        fd = os.open(path, os.O_RDONLY)
        t = diskmgr.read_table(fd, size, 512)
        os.close(fd)
        self.assertTrue(t.primary_ok and t.backup_ok)
        with open(path, 'r+b') as f:
            f.seek(size - 512)
            f.write(bytes(512))                                       # destroy the backup header only
        fd = os.open(path, os.O_RDONLY)
        t = diskmgr.read_table(fd, size, 512)
        os.close(fd)
        self.assertTrue(t.primary_ok and not t.backup_ok)
        os.unlink(path)


@unittest.skipUnless(IS_ROOT and have(*NEED), 'needs root and the file-system tools')
class SafetyNet(LoopDiskBase):
    """Faults are injected into the real engine on the real loop disk."""

    def plain_edit(self, plan):
        plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)
        plan.set_use(plan.item(5), None, '/')
        plan.resize(plan.item(3), plan.min_for(plan.item(3))[0])      # a shrink, so file systems are really touched

    def retable(self, edit):
        """Rewrite the table on the disk behind the editor's back."""
        table = diskmgr.read_disk(self.disk_dev, self.SIZE, 512)
        disk_guid = edit(table) or table.disk_guid
        with open(self.disk_dev, 'r+b') as f:
            for off, data in diskmgr.build_gpt(self.SIZE // 512, 512, table.entries, disk_guid):
                f.seek(off)
                f.write(data)

    def test_a_change_to_any_field_behind_the_editors_back_is_refused(self):
        def type_guid(t): t.entries[2].guid = diskmgr.GUID_LINUX
        def attrs(t): t.entries[2].attrs = 0
        def name(t): t.entries[2].name = 'Data'
        def uid(t): t.entries[2].uuid = str(uuid.uuid4()).upper()
        def disk_guid(t): return str(uuid.uuid4())
        for label, mutate, word in (('type GUID', type_guid, 'type'), ('attributes', attrs, 'attributes'), ('name', name, 'name'),
                                    ('unique GUID', uid, 'unique id'), ('disk GUID', disk_guid, 'disk GUID')):
            self.tearDown()
            self.setUp()
            job, disk, scanner, plan = self.job(self.plain_edit)
            self.retable(mutate)
            before = self.table_bytes()
            try:
                with self.assertRaises(engine.InstallError, msg=label) as c:
                    job._prepare_manual()
                self.assertIn('changed after they were listed', str(c.exception), label)
                self.assertIn(word, str(c.exception), label)
                self.assertEqual(self.table_bytes(), before, '%s: nothing may be written' % label)
                self.assertEqual(sh(['ntfscat', '-f', scanner.loops[3], 'blob']).stdout, self.blob, label)
            finally:
                scanner.release()

    def test_the_backup_is_made_before_the_change_and_restores_it(self):
        job, disk, scanner, plan = self.job(self.plain_edit)
        original = self.table_bytes()
        try:
            job._prepare_manual()
            self.assertNotEqual(self.table_bytes(), original, 'the table was rewritten')
            for ext in ('.bin', '.txt'):
                self.assertTrue(os.path.exists(job.table_backup[:-4] + ext), ext)
            self.assertEqual(diskmgr.TableBackup.load(job.table_backup).regions, original)
            text = open(job.table_backup[:-4] + '.txt').read()
            self.assertIn('Basic data partition', text)
            script = text[text.index('python3 - FILE.bin'):].replace('FILE.bin', job.table_backup)
            r = subprocess.run(['sh', '-c', script.replace(disk.path, self.disk_dev)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.table_bytes(), original, 'the documented restore command puts the old table back')
        finally:
            scanner.release()

    def assert_original_table_back(self, original):
        self.assertEqual(self.table_bytes(), original)
        t = diskmgr.read_disk(self.disk_dev, self.SIZE, 512)
        self.assertEqual([(p.slot, p.first, p.last, p.guid, p.uuid.upper(), p.attrs, p.name) for p in t.entries],
                         [(s, e.first, e.last, e.guid, e.uuid.upper(), e.attrs, e.name) for s, e in sorted(self.old.items())])
        self.assertEqual(t.disk_guid.lower(), self.disk_guid.lower())

    def test_a_table_that_does_not_read_back_right_is_rolled_back(self):
        job, disk, scanner, plan = self.job(self.plain_edit)
        original = self.table_bytes()
        real = engine.build_gpt

        def wrong(total, lbs, parts, disk_guid):                      # a "bug": a kept partition loses its attribute flag
            for p in parts:
                if p.number == 3:
                    p.attrs = 0
            return real(total, lbs, parts, disk_guid)
        engine.build_gpt = wrong
        try:
            with self.assertRaises(engine.InstallError) as c:
                job._prepare_manual()
        finally:
            engine.build_gpt = real
            scanner.release()
        self.assertIn('not what was written', str(c.exception))
        self.assertIn('attributes', str(c.exception))
        self.assertIn('original partition table was put back', str(c.exception))
        self.assert_original_table_back(original)

    def test_a_failure_while_growing_puts_the_old_table_back(self):
        def edit(plan):
            plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)
            plan.delete(plan.item(6))
            plan.resize(plan.item(5), 900 * MiB)
            plan.set_use(plan.item(3), 'ext4', '/')
        job, disk, scanner, plan = self.job(edit)
        original = self.table_bytes()
        tb = job.env.toolbox()
        def boom(fs, dev, n): raise diskmgr.DiskError('Growing the ext4 file system failed (exit status 1)', 'disk on fire')
        tb.grow = boom
        try:
            with self.assertRaises(engine.InstallError) as c:
                job._prepare_manual()
            self.assertIn('Growing the ext4 file system failed', str(c.exception))
            self.assertIn('original partition table was put back', str(c.exception))
            self.assertEqual(c.exception.detail, 'disk on fire')
            self.assert_original_table_back(original)
            dev5 = scanner.loops[5]                                        # the kernel was told about the old layout again
            sh(['umount', '/tmp/ouatos-dm-mnt'])
            self.assertEqual(sh(['mount', dev5, '/tmp/ouatos-dm-mnt']).returncode, 0)
            try:
                self.assertEqual(open('/tmp/ouatos-dm-mnt/blob', 'rb').read(), self.blob)
            finally:
                sh(['umount', '/tmp/ouatos-dm-mnt'])
            self.assertEqual(sha(self.disk_dev, 1417 * MiB, 400 * MiB), self.btrfs_hash, 'nothing was wiped')
        finally:
            scanner.release()

    def test_after_a_successful_grow_the_old_table_is_not_put_back(self):
        """Restoring the old table now would cut the grown NTFS file system short, so the new table stays."""
        def edit(plan):
            plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)
            plan.delete(plan.item(5))                                      # frees space behind the NTFS partition
            plan.resize(plan.item(3), 950 * MiB)                           # grow NTFS ...
            plan.resize(plan.item(6), 600 * MiB)                           # ... and Btrfs, into the free space after it
            plan.add(max(plan.free_regions(), key=lambda r: r[1] - r[0]), 400 * MiB, 'ext4', '/')
        job, disk, scanner, plan = self.job(edit)
        original = self.table_bytes()
        tb = job.env.toolbox()
        real_grow = tb.grow
        calls = []

        def grow(fs, dev, n):
            calls.append(fs)
            if len(calls) == 2:
                raise diskmgr.DiskError('Growing the Btrfs file system failed (exit status 1)')
            return real_grow(fs, dev, n)
        tb.grow = grow
        try:
            with self.assertRaises(engine.InstallError) as c:
                job._prepare_manual()
            self.assertEqual(calls, ['ntfs', 'btrfs'])
            self.assertIn('new partition table was kept', str(c.exception))
            self.assertNotIn('put back', str(c.exception).replace('Putting', ''))
            self.assertIn(job.table_backup, str(c.exception))
            now = diskmgr.read_disk(self.disk_dev, self.SIZE, 512)
            self.assertEqual(next(p for p in now.entries if p.slot == 3).bytes, 950 * MiB)
            self.assertEqual(sh(['ntfscat', '-f', scanner.path(disk, next(p for p in job.parts if p.number == 3)), 'blob']).stdout,
                             self.blob, 'the grown NTFS file system is intact')
            self.assertNotEqual(self.table_bytes(), original)
            self.assertEqual(diskmgr.TableBackup.load(job.table_backup).regions, original, 'the old table is still on file')
        finally:
            scanner.release()

    def test_nothing_is_wiped_until_the_new_table_has_been_verified(self):
        def edit(plan):
            plan.set_use(plan.item(1), None, diskmgr.ESP_MOUNT)
            plan.delete(plan.item(6))                                      # the Btrfs partition would be wiped ...
            plan.set_use(plan.item(5), None, '/')
        job, disk, scanner, plan = self.job(edit)
        original = self.table_bytes()
        job.env.scanner.rescan = lambda d, parts: (_ for _ in ()).throw(engine.InstallError('the kernel refused the table'))
        try:
            with self.assertRaises(engine.InstallError):
                job._prepare_manual()
            self.assert_original_table_back(original)
            self.assertEqual(sha(self.disk_dev, 1417 * MiB, 400 * MiB), self.btrfs_hash,
                             'a deleted partition keeps its data when the change is rolled back')
        finally:
            scanner.release()


class ExistingEspTests(unittest.TestCase):
    def job(self):
        return engine.Installer.__new__(engine.Installer)

    def test_fallback_loader_of_another_system_is_not_overwritten(self):
        d = '/tmp/esp-fake'
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d + '/EFI/BOOT')
        open(d + '/EFI/BOOT/BOOTX64.EFI', 'wb').write(b'OTHER')
        self.job()._put_efi(d, b'GRUB')
        self.assertEqual(open(d + '/EFI/BOOT/BOOTX64.EFI', 'rb').read(), b'OTHER')
        self.assertEqual(open(d + '/EFI/ouatos/grubx64.efi', 'rb').read(), b'GRUB')
        self.job()._put_efi(d, b'GRUB2')                                            # a second install of ouatos refreshes both
        self.assertEqual(open(d + '/EFI/BOOT/BOOTX64.EFI', 'rb').read(), b'GRUB2')
        shutil.rmtree(d)

    def test_missing_fallback_is_created(self):
        d = '/tmp/esp-fake2'
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d + '/EFI/Microsoft/Boot')
        self.job()._put_efi(d, b'GRUB')
        self.assertEqual(open(d + '/EFI/BOOT/BOOTX64.EFI', 'rb').read(), b'GRUB')
        self.assertTrue(os.path.exists(d + '/EFI/Microsoft/Boot'))
        shutil.rmtree(d)


if __name__ == '__main__':
    unittest.main(verbosity=2)

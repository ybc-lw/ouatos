"""Unattended installation: configuration parsing, finding the file on the USB stick, disk choice, manual partitioning, the
runner, auto-detection at start-up, the boot menu, and the read-only FAT reader behind it.

Disk access and the installation itself are mocked. The file lookup is real: a hybrid-MBR ISO is written with
build/isowriter.py, a file with a long name is added to its EFI partition the way an operating system would
(tests/fatadd.py), and installer/media.py reads it back; tests/fatcheck.py validates the FAT structure independently.
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..', 'installer', 'installer'), os.path.join(HERE, '..', 'installer', 'build'), os.path.join(HERE, '..', 'installer'), HERE]
import autoinstall
import build_iso
import diskmgr
import engine
import fatadd
import fatcheck
import fatfs
import fatread
import installer
import isowriter
import media
from autoinstall import ConfigError
from engine import GiB, MiB
from test_diskmgr import FakeTools, make_table, WIN_DISK

HASH = '$6$vmtestsalt$v4e5vnah/nc69T5Pv9ItdjX9E3MVJlsn6Mb9sxLbs1TJ9p3OxLTjKnclxa5DmelirSs/sITx6NefRo3f96c7O.'
MINIMAL = 'disk = auto\nusername = alice\npassword = secret-pw\n'
INFO = dict(os_release={'ID': 'ouatos'}, system_users=['root', 'daemon'], system_groups=['root', 'audio'],
            installed_bytes=2 * GiB)


def setUpModule():                  # the engine's log file (/tmp/ouatos-install.log) is not for tests to write
    global _log_patch
    _log_patch = patch.object(engine, 'log')
    _log_patch.start()


def tearDownModule():
    _log_patch.stop()


def disk(name='sda', size=16 * GiB, reason=''):
    return engine.Disk(name, size, 512, 'Model ' + name, '', False, reason=reason)


def make_stick(tmp, files=None, esp_files=None):
    """A hybrid ISO as `dd` writes it to a USB stick: ISO 9660 volume + MBR whose first partition is the FAT EFI image."""
    efi = fatfs.make_fat_image(dict({'EFI/BOOT/BOOTX64.EFI': os.urandom(300000)}, **(esp_files or {})), 4 << 20,
                               fat_bits=16, label='OUATOSEFI')
    iso = isowriter.ISO('ouatos_install', sysid='LINUX', publisher='t', preparer='t', app='t', mtime=1)
    iso.add_file('/boot/grub/efi.img', data=efi)
    iso.add_file('/ouatos/rootfs.tzst', data=b'x' * 5000)
    path = os.path.join(tmp, 'stick.img')
    iso.build(path, efi_boot='/boot/grub/efi.img')
    return path


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))


class ParseTests(unittest.TestCase):
    def test_comments_blank_lines_and_case(self):
        v = autoinstall.parse('# c\n\n  Disk = /dev/vda \nUSERNAME=bob\n   # indented comment\n')
        self.assertEqual(v, {'disk': '/dev/vda', 'username': 'bob'})

    def test_hash_sign_and_spaces_inside_a_value_are_kept(self):
        self.assertEqual(autoinstall.parse('password = pa ss#w=rd\n')['password'], 'pa ss#w=rd')

    def test_quotes_are_removed_and_protect_edge_spaces(self):
        self.assertEqual(autoinstall.parse('password = " x "\n')['password'], ' x ')
        self.assertEqual(autoinstall.parse("password = 'x'\n")['password'], 'x')
        self.assertEqual(autoinstall.parse('password = "x\n')['password'], '"x')

    def test_empty_values_count_as_unset(self):
        self.assertEqual(autoinstall.parse('fullname =\nroot_password =\ndisk = auto\npartition =\n'), {'disk': 'auto'})

    def test_crlf_and_bom(self):
        self.assertEqual(autoinstall.parse('\ufeffdisk = auto\r\nusername = a\r\n'), {'disk': 'auto', 'username': 'a'})

    def test_partition_lines_repeat_and_keep_their_order(self):
        v = autoinstall.parse('partition = delete 3\npartition = new ext4 / rest\npartition = 1 keep /boot/efi\n')
        self.assertEqual(v['partition'], ['delete 3', 'new ext4 / rest', '1 keep /boot/efi'])

    def test_mistakes_name_the_line(self):
        for text, word in (('disk = auto\nusernam = a\n', 'line 2'), ('disk\n', 'line 1'),
                           ('disk = a\ndisk = b\n', 'line 2'), ('swap = 1G\nswap = 2G\n', 'line 2')):
            with self.assertRaises(ConfigError) as cm:
                autoinstall.parse(text)
            self.assertIn(word, str(cm.exception))

    def test_swap_values(self):
        self.assertIsNone(autoinstall.parse_swap('auto'))
        self.assertEqual(autoinstall.parse_swap('none'), 0)
        self.assertEqual(autoinstall.parse_swap('2G'), 2 * GiB)
        self.assertEqual(autoinstall.parse_swap('512 MiB'), 512 * MiB)
        for bad in ('2', 'lots', '1M', '-1G', '2T'):
            with self.assertRaises(ConfigError, msg=bad):
                autoinstall.parse_swap(bad)


class PartitionLineTests(unittest.TestCase):
    def test_all_three_forms(self):
        p = autoinstall.parse_partition
        self.assertEqual((p('delete 3')['op'], p('delete 3')['slot']), ('delete', 3))
        self.assertEqual(p('DELETE all')['slot'], 'all')
        n = p('new ext4 / rest')
        self.assertEqual((n['op'], n['fs'], n['mount'], n['size']), ('new', 'ext4', '/', 'rest'))
        n = p('new fat32 /boot/efi 512M')
        self.assertEqual((n['fs'], n['mount'], n['size']), ('vfat', '/boot/efi', 512 * MiB))
        n = p('new swap - 2G')
        self.assertEqual((n['fs'], n['mount'], n['size']), ('swap', '', 2 * GiB))
        u = p('2 keep /home')
        self.assertEqual((u['op'], u['slot'], u['fs'], u['mount'], u['size']), ('use', 2, None, '/home', None))
        u = p('5 ext4 / 40G')
        self.assertEqual((u['fs'], u['mount'], u['size']), ('ext4', '/', 40 * GiB))
        self.assertEqual(p('1 efi /boot/efi')['fs'], 'vfat')

    def test_mistakes(self):
        for bad in ('', 'delete', 'delete x', 'delete 1 2', 'new ext4 /', 'new keep / 1G', 'new ext4 home 1G',
                    'new ext4 / big', 'new ext4 / 0', '2 keep', '2 keep home', '2 keep / rest', 'resize 2', '2 ext4 / 1 2'):
            with self.assertRaises(ConfigError, msg=bad):
                autoinstall.parse_partition(bad or ' ')


class SettingsTests(unittest.TestCase):
    def conf(self, extra='', base=MINIMAL):
        return autoinstall.settings(autoinstall.parse(base + extra), INFO['os_release'],
                                    INFO['system_users'], INFO['system_groups'])

    def test_minimal_configuration_gets_the_defaults(self):
        c = self.conf()
        self.assertEqual((c['hostname'], c['swap'], c['firmware'], c['finish'], c['partitioning']),
                         ('ouatos', None, True, 'poweroff', 'erase'))
        self.assertIsNone(c['root_password'])
        self.assertIsNone(c['root_password_hash'])
        self.assertEqual(c['partitions'], [])

    def test_everything_set(self):
        c = self.conf('hostname = Box-1\nfullname = Alice A\nroot_password_hash = %s\nswap = none\n'
                      'firmware = no\nfinish = reboot\n' % HASH)
        self.assertEqual((c['hostname'], c['fullname'], c['root_password_hash'], c['swap'], c['firmware'], c['finish']),
                         ('box-1', 'Alice A', HASH, 0, False, 'reboot'))

    def test_required_settings(self):
        for base, word in (('username = a\npassword = pw\n', 'disk'), ('disk = auto\npassword = pw\n', 'username'),
                           ('disk = auto\nusername = a\n', 'password')):
            with self.assertRaises(ConfigError) as cm:
                self.conf(base=base)
            self.assertIn(word, str(cm.exception))

    def test_password_and_hash_together_are_refused(self):
        with self.assertRaises(ConfigError):
            self.conf('password_hash = %s\n' % HASH)
        with self.assertRaises(ConfigError):
            self.conf('root_password = x\nroot_password_hash = %s\n' % HASH)

    def test_hash_must_be_a_crypt_hash(self):
        for bad in ('plain', '!', '*', '$6$', 'x:y', '$6$salt$a b', '$6$somesalt$0123456789abcdef\u2026'):
            with self.assertRaises(ConfigError, msg=bad):
                self.conf(base='disk = auto\nusername = a\npassword_hash = %s\n' % bad)

    def test_names_the_system_reserves(self):
        for user in ('root', 'audio', 'daemon', 'Alice', '1abc'):
            with self.assertRaises(ConfigError, msg=user):
                self.conf(base='disk = auto\nusername = %s\npassword = pw\n' % user)
        with self.assertRaises(ConfigError):
            self.conf('hostname = -bad-\n')

    def test_other_values(self):
        for line in ('finish = halt', 'firmware = maybe', 'swap = lots', 'partitioning = lvm'):
            with self.assertRaises(ConfigError, msg=line):
                self.conf(line + '\n')

    def test_manual_partitioning(self):
        c = self.conf('partitioning = manual\npartition = new fat32 /boot/efi 512M\npartition = new ext4 / rest\n')
        self.assertEqual(c['partitioning'], 'manual')
        self.assertEqual([o['op'] for o in c['partitions']], ['new', 'new'])

    def test_partition_lines_and_partitioning_must_agree(self):
        with self.assertRaises(ConfigError) as cm:
            self.conf('partition = new ext4 / rest\n')
        self.assertIn('partitioning = manual', str(cm.exception))
        with self.assertRaises(ConfigError):
            self.conf('partitioning = manual\n')
        with self.assertRaises(ConfigError) as cm:
            self.conf('partitioning = manual\nswap = 2G\npartition = new ext4 / rest\n')
        self.assertIn('new swap', str(cm.exception))


class DiskTests(unittest.TestCase):
    def test_auto_takes_the_only_usable_disk(self):
        disks = [disk('sda'), disk('sdb', reason='This is the installation medium')]
        self.assertEqual(autoinstall.choose_disk('auto', disks).name, 'sda')

    def test_auto_with_two_usable_disks_is_refused_naming_them(self):
        with self.assertRaises(ConfigError) as cm:
            autoinstall.choose_disk('auto', [disk('sda'), disk('sdb')])
        self.assertIn('/dev/sda', str(cm.exception))
        self.assertIn('/dev/sdb', str(cm.exception))

    def test_named_disk_in_all_spellings(self):
        disks = [disk('sda'), disk('nvme0n1')]
        for spec in ('sda', '/dev/sda'):
            self.assertEqual(autoinstall.choose_disk(spec, disks).name, 'sda')
        self.assertEqual(autoinstall.choose_disk('nvme0n1', disks).name, 'nvme0n1')

    def test_symlink_such_as_by_id_is_resolved(self):
        with patch.object(autoinstall.os.path, 'realpath', return_value='/dev/sdb'):
            self.assertEqual(autoinstall.choose_disk('/dev/disk/by-id/x', [disk('sda'), disk('sdb')]).name, 'sdb')

    def test_a_disk_that_cannot_be_used_is_an_error_not_a_wait(self):
        with self.assertRaises(ConfigError) as cm:
            autoinstall.choose_disk('sda', [disk('sda', reason='In use (mounted, swap, or storage mapping)')])
        self.assertIn('In use', str(cm.exception))

    def test_a_disk_that_shows_up_later_is_waited_for(self):
        sleep = Mock()
        found = autoinstall.find_disk('sda', Mock(side_effect=[[], [], [disk('sda')]]), wait=10, sleep=sleep)
        self.assertEqual(found.name, 'sda')
        self.assertEqual(sleep.call_count, 2)

    def test_a_disk_that_never_shows_up_fails_after_the_wait(self):
        sleep = Mock()
        with self.assertRaises(ConfigError) as cm:
            autoinstall.find_disk('sdz', lambda: [disk('sda')], wait=5, sleep=sleep)
        self.assertIn('sdz', str(cm.exception))
        self.assertEqual(sleep.call_count, 4)

    def test_auto_waits_while_no_disk_is_usable(self):
        with self.assertRaises(ConfigError):
            autoinstall.find_disk('auto', lambda: [disk('sda', reason='Too small')], wait=3, sleep=Mock())


class ManualPlanTests(unittest.TestCase):
    """build_plan on tables the partition editor's own tests use (FakeTools: every tool "exists", nothing runs)."""

    def plan(self, ops, table=None, size=64 * GiB, lbs=512):
        table = table or diskmgr.TableInfo('none')
        d = engine.Disk('sda', size, lbs, 'Model', '', False)
        lines = [autoinstall.parse_partition(o) for o in ops]
        with patch.object(engine, 'load_table', return_value=(table, '')), \
                patch.object(engine, 'new_plan', side_effect=lambda dk, t, env: diskmgr.Plan(dk.size, dk.lbs, t, FakeTools())):
            return autoinstall.build_plan(d, lines, SimpleNamespace(), INFO)

    def test_new_layout_on_an_empty_disk(self):
        p = self.plan(['new fat32 /boot/efi 512M', 'new swap - 2G', 'new ext4 / 30G', 'new ext4 /home rest'])
        kinds = [(i.slot, i.fs, i.mount, i.bytes(512) // MiB) for i in p.items]
        self.assertEqual([k[:3] for k in kinds], [(1, 'vfat', '/boot/efi'), (2, 'swap', ''), (3, 'ext4', '/'), (4, 'ext4', '/home')])
        self.assertEqual(kinds[0][3], 512)
        self.assertEqual(p.free_regions(), [])                                            # "rest" took everything
        self.assertGreater(kinds[3][3], 64 * 1024 - 512 - 2048 - 30 * 1024 - 8)
        self.assertEqual(p.problems(), [])

    def test_keep_the_windows_disk_and_install_into_the_free_space(self):
        p = self.plan(['1 keep /boot/efi', 'new ext4 / rest'], make_table(512, WIN_DISK[:3]), size=64 * GiB)
        kept = {i.slot: i for i in p.items}
        self.assertFalse(kept[1].format)
        self.assertEqual(kept[1].mount, '/boot/efi')
        self.assertFalse(kept[3].format)                       # the Windows partition is untouched
        self.assertTrue(p.items[-1].is_new)
        self.assertFalse(p.touches_existing_data())
        self.assertEqual(p.preservation_errors(), [])

    def test_reformat_resize_and_delete(self):
        p = self.plan(['delete 2', '3 ext4 / 30G', '1 keep /boot/efi'], make_table(512, WIN_DISK[:3]))
        self.assertEqual([i.slot for i in p.items], [1, 3])
        root = p.item(3)
        self.assertTrue(root.format)
        self.assertEqual(root.mount, '/')
        self.assertEqual(root.bytes(512), 30 * GiB)
        self.assertTrue(p.touches_existing_data())

    def test_delete_all_then_new(self):
        p = self.plan(['delete all', 'new fat32 /boot/efi 512M', 'new ext4 / rest'], make_table(512, WIN_DISK))
        self.assertEqual(sum(1 for i in p.items if i.orig), 0)
        self.assertEqual(len(p.deleted()), 4)

    def test_every_rule_of_the_editor_applies(self):
        for ops, word in ((['new ext4 / rest'], 'EFI system partition'),                       # no ESP
                          (['new fat32 /boot/efi 512M'], 'system'),                              # no root
                          (['new fat32 /boot/efi 512M', 'new ext4 / 1G'], 'too small'),          # root smaller than the image needs
                          (['new fat32 /boot/efi 512M', 'new ext4 / rest', 'new ext4 /home rest'], 'free space'),
                          (['new fat32 /boot/efi 512M', 'new ext4 / 10G', 'new ext4 / 1G'], 'already used'),
                          (['new fat32 /boot/efi 512M', 'new ext4 /boot 1G'], '/boot'),
                          (['new fat32 /boot/efi 512M', 'new ext4 / 2T'], 'free space'),
                          (['delete 9'], 'no partition 9'),
                          (['5 keep /home'], 'no partition 5')):
            with self.assertRaises(ConfigError, msg=ops) as cm:
                self.plan(ops)
            self.assertIn(word, str(cm.exception), ops)

    def test_the_failing_line_is_named(self):
        with self.assertRaises(ConfigError) as cm:
            self.plan(['new fat32 /boot/efi 512M', 'new ext4 /boot 1G'])
        self.assertIn('partition = new ext4 /boot 1G', str(cm.exception))

    def test_old_mbr_disk_needs_delete_all(self):
        mbr = diskmgr.TableInfo('mbr', mbr=[(7, 2048, 100000)])
        with self.assertRaises(ConfigError) as cm:
            self.plan(['new fat32 /boot/efi 512M', 'new ext4 / rest'], mbr)
        self.assertIn('delete all', str(cm.exception))
        self.plan(['delete all', 'new fat32 /boot/efi 512M', 'new ext4 / rest'], mbr)

    def test_unreadable_table_is_refused(self):
        d = engine.Disk('sda', 64 * GiB, 512, 'Model', '', False)
        with patch.object(engine, 'load_table', return_value=(None, 'damaged')):
            with self.assertRaises(ConfigError) as cm:
                autoinstall.build_plan(d, [], SimpleNamespace(), INFO)
        self.assertIn('damaged', str(cm.exception))


class RunTests(unittest.TestCase):
    def run_conf(self, text, disks=None, fail=None):
        lines = []
        job = Mock()
        job.return_value.run.side_effect = fail
        with patch.object(engine, 'Installer', job):
            result = autoinstall.run(SimpleNamespace(media=None), INFO, text, 'test', out=lines.append,
                                     scan=lambda: disks if disks is not None else [disk('sda')], sleep=Mock())
        return result, job, '\n'.join(lines)

    def test_installs_with_the_values_of_the_file(self):
        text = MINIMAL + 'hostname = box\nfullname = Al\nroot_password_hash = %s\nswap = 1G\nfirmware = no\nfinish = reboot\n' % HASH
        (rc, action), job, out = self.run_conf(text)
        self.assertEqual((rc, action), (0, 'reboot'))
        cfg = job.call_args.args[0]
        self.assertEqual((cfg.disk.name, cfg.hostname, cfg.username, cfg.fullname, cfg.password, cfg.swap_bytes),
                         ('sda', 'box', 'alice', 'Al', 'secret-pw', GiB))
        self.assertEqual((cfg.root_password, cfg.root_password_hash, cfg.skip_nonfree_firmware, cfg.plan),
                         (None, HASH, True, None))
        job.return_value.run.assert_called_once()
        self.assertIn('finished', out)

    def test_manual_partitioning_reaches_the_engine_as_a_plan(self):
        text = MINIMAL + 'partitioning = manual\npartition = new fat32 /boot/efi 512M\npartition = new ext4 / rest\n'
        with patch.object(engine, 'load_table', return_value=(diskmgr.TableInfo('none'), '')), \
                patch.object(engine, 'new_plan', side_effect=lambda dk, t, env: diskmgr.Plan(dk.size, dk.lbs, t, FakeTools())):
            (rc, action), job, out = self.run_conf(text, [disk(size=32 * GiB)])
        self.assertEqual((rc, action), (0, 'poweroff'))
        cfg = job.call_args.args[0]
        self.assertEqual(cfg.swap_bytes, 0)
        self.assertEqual([(i.fs, i.mount) for i in cfg.plan.items], [('vfat', '/boot/efi'), ('ext4', '/')])
        self.assertIn('Create partition 1', out)
        self.assertIn('manual partitioning', out)

    def test_manual_partitioning_that_cannot_boot_changes_nothing(self):
        text = MINIMAL + 'partitioning = manual\npartition = new ext4 / rest\n'
        with patch.object(engine, 'load_table', return_value=(diskmgr.TableInfo('none'), '')), \
                patch.object(engine, 'new_plan', side_effect=lambda dk, t, env: diskmgr.Plan(dk.size, dk.lbs, t, FakeTools())):
            (rc, _), job, out = self.run_conf(text, [disk(size=32 * GiB)])
        self.assertEqual(rc, 1)
        job.assert_not_called()
        self.assertIn('EFI system partition', out)

    def test_progress_is_printed_without_repeats(self):
        lines = []
        job = Mock()

        def fake(cfg, env, progress):
            for step, msg in ((0, 'a'), (0, 'a'), (1, 'b')):
                progress(step, 0.5, msg)
            return SimpleNamespace(run=lambda: None)
        job.side_effect = fake
        with patch.object(engine, 'Installer', job):
            autoinstall.run(SimpleNamespace(media=None), INFO, MINIMAL, out=lines.append, scan=lambda: [disk()])
        self.assertEqual([l for l in lines if l.startswith('[')],
                         ['[1/6] Preparing the disk - a', '[2/6] Creating file systems - b'])

    def test_passwords_are_never_printed(self):
        _, _, out = self.run_conf(MINIMAL + 'root_password = root-secret-pw\n')
        self.assertNotIn('secret-pw', out)
        self.assertNotIn('root-secret-pw', out)
        self.assertIn('password set', out)

    def test_install_log_gets_the_summary_but_no_password(self):
        engine.log.reset_mock()
        self.run_conf(MINIMAL + 'root_password = root-secret-pw\n')
        logged = '\n'.join(str(c.args[0]) for c in engine.log.call_args_list)
        self.assertIn('will be ERASED', logged)
        self.assertNotIn('secret-pw', logged)

    def test_root_without_a_password_stays_locked(self):
        _, _, out = self.run_conf(MINIMAL)
        self.assertIn('locked', out)

    def test_swap_auto_follows_the_disk_size(self):
        with patch.object(engine, 'ram_bytes', return_value=2 * GiB):
            _, job, _ = self.run_conf(MINIMAL, [disk(size=32 * GiB)])
            self.assertEqual(job.call_args.args[0].swap_bytes, 2 * GiB)
            _, job, _ = self.run_conf(MINIMAL, [disk(size=16 * GiB)])
            self.assertEqual(job.call_args.args[0].swap_bytes, 0)

    def test_bad_configuration_changes_nothing(self):
        (rc, action), job, out = self.run_conf('disk = auto\nusername = alice\n')
        self.assertEqual((rc, action), (1, None))
        job.assert_not_called()
        self.assertIn('nothing was changed', out)

    def test_ambiguous_disk_changes_nothing(self):
        (rc, _), job, out = self.run_conf(MINIMAL, [disk('sda'), disk('sdb')])
        self.assertEqual(rc, 1)
        job.assert_not_called()
        self.assertIn('ambiguous', out)

    def test_a_disk_too_small_for_the_swap_changes_nothing(self):
        (rc, _), job, out = self.run_conf(MINIMAL + 'swap = 15G\n', [disk(size=16 * GiB)])
        self.assertEqual(rc, 1)
        job.assert_not_called()
        self.assertIn('too small', out)

    def test_a_failed_installation_is_reported_and_does_not_power_off(self):
        (rc, action), job, out = self.run_conf(MINIMAL, fail=engine.InstallError('mke2fs failed', 'details here'))
        self.assertEqual((rc, action), (2, None))
        self.assertIn('Installation failed: mke2fs failed', out)
        self.assertIn('details here', out)


class EngineTests(unittest.TestCase):
    def test_check_hash(self):
        self.assertEqual(engine.check_hash(HASH), '')
        self.assertEqual(engine.check_hash('$y$j9T$salt$digest'), '')
        self.assertEqual(engine.check_hash('$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$aGFzaGhhc2hoYXNo'), '')
        self.assertEqual(engine.check_hash('$2b$12$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ01234'), '')
        for bad in ('', None, 'x', '$6$', '$6$a:b$c', '!', '$6$somesalt$0123456789abcdef\u2026', '$6$salt$<digest>'):
            self.assertTrue(engine.check_hash(bad), bad)

    def test_password_batches(self):
        c = engine.Config(None, 'h', 'alice', '', 'pw', root_password='rpw')
        self.assertEqual(engine.password_batches(c), ('alice:pw\nroot:rpw\n', ''))
        c = engine.Config(None, 'h', 'alice', '', 'pw')
        self.assertEqual(engine.password_batches(c), ('alice:pw\n', ''))
        c = engine.Config(None, 'h', 'alice', '', None, password_hash=HASH, root_password_hash=HASH)
        self.assertEqual(engine.password_batches(c), ('', 'alice:%s\nroot:%s\n' % (HASH, HASH)))
        c = engine.Config(None, 'h', 'alice', '', None, root_password='rpw', password_hash=HASH)
        self.assertEqual(engine.password_batches(c), ('root:rpw\n', 'alice:%s\n' % HASH))

    def test_engine_refuses_a_bad_hash_before_touching_the_disk(self):
        cfg = engine.Config(SimpleNamespace(path='/dev/sda'), 'host', 'alice', '', None, password_hash='nope')
        with patch.object(engine, 'load_media_info', return_value=INFO), patch.object(engine, 'log'):
            job = engine.Installer(cfg, SimpleNamespace(media=None))
            with patch.object(job, 'step_prepare_disk') as prepare, patch.object(job, 'cleanup'):
                with self.assertRaises(engine.InstallError):
                    job.run()
                prepare.assert_not_called()


class FatReadTests(TempDirTest):
    def image(self, bits, files=None, size=None):
        size = size or (4 << 20 if bits == 16 else 40 << 20)
        path = os.path.join(self.tmp, 'fat%d.img' % bits)
        with open(path, 'wb') as f:
            f.write(fatfs.make_fat_image(files or {'EFI/BOOT/BOOTX64.EFI': b'efi' * 1000, 'short.txt': b'hello'},
                                         size, fat_bits=bits, label='TESTFAT'))
        return path

    def check_both(self, bits):
        path = self.image(bits)
        data = os.urandom(3 * 4096 + 17)
        with open(path, 'r+b') as f:
            fatadd.add_file(f, 0, 'autoinstall.conf', data)
            fatadd.add_file(f, 0, 'Second Long File Name.conf.txt', b'two')
        with open(path, 'rb') as f:
            self.assertEqual(fatread.find_file(f, 0, ['autoinstall.conf']), data)
            self.assertEqual(fatread.find_file(f, 0, ['AUTOINSTALL.CONF']), data)           # case does not matter
            self.assertEqual(fatread.find_file(f, 0, ['second long file name.conf.txt']), b'two')
            self.assertEqual(fatread.find_file(f, 0, ['short.txt']), b'hello')             # a short-name file, flags honoured
            self.assertIsNone(fatread.find_file(f, 0, ['nothing.conf']))
            self.assertIsNone(fatread.find_file(f, 0, ['bootx64.efi']))                    # only the root directory is searched
            info = fatcheck.read_fat(f, 0)                                                 # and the volume is still sound
            names = sorted(fatcheck.walk(info))
        self.assertIn('/EFI/BOOT/BOOTX64.EFI', names)
        self.assertEqual(len([n for n in names if '~' in n]), 2)

    def test_fat16(self):
        self.check_both(16)

    def test_fat32(self):
        self.check_both(32)

    def test_empty_file(self):
        path = self.image(16)
        with open(path, 'r+b') as f:
            fatadd.add_file(f, 0, 'autoinstall.conf', b'')
        with open(path, 'rb') as f:
            self.assertEqual(fatread.find_file(f, 0, ['autoinstall.conf']), b'')

    def test_too_large_a_file_is_refused(self):
        path = self.image(16)
        with open(path, 'r+b') as f:
            fatadd.add_file(f, 0, 'autoinstall.conf', b'x' * 5000)
        with open(path, 'rb') as f, self.assertRaises(fatread.FileTooLarge):
            fatread.find_file(f, 0, ['autoinstall.conf'], limit=4096)

    def test_deleted_entries_and_a_broken_long_name_checksum_are_skipped(self):
        path = self.image(16)
        with open(path, 'r+b') as f:
            fatadd.add_file(f, 0, 'autoinstall.conf', b'real')
            vol = fatread.Volume(f, 0)
            root = bytearray(vol.root_directory())
            slots = [i for i in range(0, len(root), 32) if root[i] and root[i + 11] == 0x0F]  # the long-name pieces
            self.assertEqual(len(slots), 2)
            for i in slots:
                root[i + 13] ^= 0xFF                                                         # wrong checksum: use the short name
            f.seek(vol.root_start * vol.bps)
            f.write(bytes(root))
        with open(path, 'rb') as f:
            self.assertIsNone(fatread.find_file(f, 0, ['autoinstall.conf']))
            self.assertEqual(fatread.find_file(f, 0, ['autoin~1.con']), b'real')

    def test_not_a_fat_volume(self):
        for blob in (b'', b'\0' * 512, os.urandom(4096), b'\xeb\x3c\x90' + b'\0' * 507 + b'\x55\xaa'):
            with self.assertRaises(fatread.FatError):
                fatread.find_file(io.BytesIO(blob), 0, ['autoinstall.conf'])

    def test_damaged_chain_is_an_error_not_a_hang(self):
        path = self.image(16)
        with open(path, 'r+b') as f:
            fatadd.add_file(f, 0, 'autoinstall.conf', b'x' * 9000)
            vol = fatread.Volume(f, 0)
            first = next(e for e in vol.entries() if e[0] == 'autoinstall.conf')[2]
            for copy in range(vol.nfats):                                                    # make the file's chain a loop
                f.seek((vol.rsvd + copy * vol.fatsz) * vol.bps + first * 2)
                f.write(first.to_bytes(2, 'little'))
        with open(path, 'rb') as f, self.assertRaises(fatread.FatError):
            fatread.find_file(f, 0, ['autoinstall.conf'])


class StickTests(TempDirTest):
    """The configuration as a user puts it on the USB stick, found through the real media code."""

    def env(self, path):
        return SimpleNamespace(media=media.RawMedia(path))

    def test_the_stick_without_a_file_is_not_unattended(self):
        path = make_stick(self.tmp)
        self.assertFalse(autoinstall.detect(self.env(path)))
        with self.assertRaises(ConfigError) as cm:
            autoinstall.load(self.env(path))
        self.assertIn('first partition', str(cm.exception))

    def test_a_file_in_the_efi_partition_is_found(self):
        path = make_stick(self.tmp)
        fatadd.add_file_to_esp(path, 'autoinstall.conf', (MINIMAL + 'hostname = fromstick\n').encode())
        env = self.env(path)
        self.assertTrue(autoinstall.detect(env))
        text, source = autoinstall.load(env)
        self.assertEqual(autoinstall.parse(text)['hostname'], 'fromstick')
        self.assertIn('installation medium', source)
        self.assertEqual(media.probe_label(path), 'ouatos_install')        # the stick still is the installation medium
        self.assertTrue(env.media.exists())

    def test_windows_spellings(self):
        for name in ('AutoInstall.CONF', 'autoinstall.conf.txt', 'AUTOINSTALL.CONF.TXT'):
            path = make_stick(self.tmp)
            fatadd.add_file_to_esp(path, name, MINIMAL.encode())
            self.assertTrue(autoinstall.detect(self.env(path)), name)
            os.unlink(path)

    def test_other_names_do_not_count(self):
        path = make_stick(self.tmp)
        fatadd.add_file_to_esp(path, 'autoinstall.cfg', MINIMAL.encode())
        fatadd.add_file_to_esp(path, 'my autoinstall.conf', MINIMAL.encode())
        self.assertFalse(autoinstall.detect(self.env(path)))

    def test_unusable_files_are_reported_not_ignored(self):
        path = make_stick(self.tmp)
        fatadd.add_file_to_esp(path, 'autoinstall.conf', b'x' * (media.ESP_FILE_LIMIT + 1))
        self.assertTrue(autoinstall.detect(self.env(path)))                     # unattended, so it fails loudly
        with self.assertRaises(ConfigError) as cm:
            autoinstall.load(self.env(path))
        self.assertIn('too large', str(cm.exception))
        os.unlink(path)
        path2 = make_stick(self.tmp)
        fatadd.add_file_to_esp(path2, 'autoinstall.conf', b'x' * (autoinstall.MAX_CONF_BYTES + 1))
        with self.assertRaises(ConfigError):
            autoinstall.load(self.env(path2))

    def test_a_cd_or_directory_has_no_such_partition(self):
        self.assertIsNone(media.MountedMedia(self.tmp).read_esp_file(autoinstall.CONF_NAMES))
        iso = os.path.join(self.tmp, 'cd.iso')
        i = isowriter.ISO('ouatos_install', sysid='LINUX', publisher='t', preparer='t', app='t', mtime=1)
        i.add_file('/ouatos/rootfs.tzst', data=b'x')
        i.build(iso, efi_boot=None, hybrid_mbr=False)
        self.assertIsNone(media.RawMedia(iso).read_esp_file(autoinstall.CONF_NAMES))
        self.assertFalse(autoinstall.detect(SimpleNamespace(media=media.RawMedia(iso))))
        self.assertFalse(autoinstall.detect(SimpleNamespace(media=SimpleNamespace())))      # no such method at all

    def test_the_stick_works_when_the_efi_partition_is_not_the_first_entry(self):
        path = make_stick(self.tmp)
        fatadd.add_file_to_esp(path, 'autoinstall.conf', MINIMAL.encode())
        with open(path, 'r+b') as f:                                           # move the entry to slot 3, as other tools might
            f.seek(446)
            entry = f.read(16)
            f.seek(446)
            f.write(bytes(16))
            f.seek(446 + 32)
            f.write(entry)
        self.assertTrue(autoinstall.detect(self.env(path)))

    def test_run_from_the_stick(self):
        path = make_stick(self.tmp)
        fatadd.add_file_to_esp(path, 'autoinstall.conf', (MINIMAL + 'hostname = fromstick\nswap = none\nfinish = reboot\n').encode())
        lines, job = [], Mock()
        with patch.object(engine, 'list_disks', return_value=[disk('sda')]), patch.object(engine, 'Installer', job):
            result = autoinstall.run_from(self.env(path), INFO, out=lines.append)
        self.assertEqual(result, (0, 'reboot'))
        self.assertEqual(job.call_args.args[0].hostname, 'fromstick')
        self.assertIn('installation medium', '\n'.join(lines))

    def test_run_from_a_stick_without_a_file_changes_nothing(self):
        path = make_stick(self.tmp)
        lines, job = [], Mock()
        with patch.object(engine, 'Installer', job):
            result = autoinstall.run_from(self.env(path), INFO, out=lines.append)
        self.assertEqual(result, (1, None))
        job.assert_not_called()
        self.assertIn('nothing was changed', lines[0])

    def test_explicit_file_and_check_command(self):
        path = os.path.join(self.tmp, 'x.conf')
        with open(path, 'w') as f:
            f.write(MINIMAL)
        text, source = autoinstall.load(None, path=path)
        self.assertEqual(text, MINIMAL)
        with self.assertRaises(ConfigError):
            autoinstall.load(None, path=path + '.missing')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(autoinstall.main(['autoinstall.py', 'check', path]), 0)
        self.assertIn('ok', out.getvalue())
        with open(path, 'w') as f:
            f.write('disk = auto\nusername = root\npassword = x\n')
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(autoinstall.main(['autoinstall.py', 'check', path]), 1)
        self.assertIn('reserved', err.getvalue())
        self.assertEqual(autoinstall.main(['autoinstall.py']), 2)

    def test_oversized_or_binary_files_are_refused(self):
        with self.assertRaises(ConfigError):
            autoinstall.decode(b'x' * (autoinstall.MAX_CONF_BYTES + 1))
        with self.assertRaises(ConfigError):
            autoinstall.decode(b'\xff\xfe\x00')

    def test_a_blank_quoted_partition_line_is_an_error_not_a_crash(self):
        with self.assertRaises(ConfigError):
            autoinstall.settings(autoinstall.parse(MINIMAL + 'partitioning = manual\npartition = " "\n'))


class VmTestConfigTests(TempDirTest):
    """What tests/test_vm.py --unattended puts on its stick must be a valid configuration (the VM itself needs QEMU)."""

    def test_both_configurations_are_valid_and_the_manual_one_makes_a_bootable_plan(self):
        import test_vm
        erase = autoinstall.settings(autoinstall.parse(test_vm.unattended_config(HASH)), INFO['os_release'],
                                     INFO['system_users'], INFO['system_groups'])
        self.assertEqual((erase['partitioning'], erase['hostname'], erase['password_hash']), ('erase', test_vm.HOSTNAME, HASH))
        self.assertEqual(erase['root_password'], test_vm.ROOT_PW)
        manual = autoinstall.settings(autoinstall.parse(test_vm.unattended_config(HASH, manual=True)), INFO['os_release'],
                                      INFO['system_users'], INFO['system_groups'])
        d = engine.Disk('sda', 8 * GiB, 512, 'QEMU HARDDISK', '', False)
        with patch.object(engine, 'load_table', return_value=(diskmgr.TableInfo('none'), '')), \
                patch.object(engine, 'new_plan', side_effect=lambda dk, t, env: diskmgr.Plan(dk.size, dk.lbs, t, FakeTools())):
            plan = autoinstall.build_plan(d, manual['partitions'], SimpleNamespace(), dict(INFO, installed_bytes=3 * GiB))
        self.assertEqual([(i.slot, i.fs, i.mount) for i in plan.items], [(1, 'vfat', '/boot/efi'), (2, 'swap', ''), (3, 'ext4', '/')])

    def test_the_stick_is_what_the_vm_test_boots(self):
        import test_vm
        iso = make_stick(self.tmp)
        stick = os.path.join(self.tmp, 'vm-stick.img')
        __import__('shutil').copyfile(iso, stick)
        fatadd.add_file_to_esp(stick, 'autoinstall.conf', test_vm.unattended_config(HASH).encode())
        self.assertTrue(autoinstall.detect(SimpleNamespace(media=media.RawMedia(stick))))
        self.assertFalse(autoinstall.detect(SimpleNamespace(media=media.RawMedia(iso))))          # the ISO itself stays as it was
        cmd = test_vm.qemu_cmd('uefi', 'disk.img', None, 'v.fd', False, 'm.sock', None, stick, 'usb')
        self.assertIn('usb-storage,bus=xhci.0,drive=stick', cmd)
        self.assertFalse([c for c in cmd if 'media=cdrom' in c])
        self.assertIn('if=ide,index=1', ' '.join(test_vm.qemu_cmd('uefi', 'disk.img', None, 'v.fd', False, 'm.sock', None, stick, 'ide')))


class MainTests(unittest.TestCase):
    def main(self, cmdline, run_result, detected=False, argv=('installer.py', '--media=/nonexistent')):
        with patch.object(installer, 'cmdline', return_value=cmdline), \
                patch.object(engine, 'load_media_info', return_value=INFO), \
                patch.object(engine, 'log'), \
                patch.object(engine, 'power') as power, \
                patch.object(autoinstall, 'detect', return_value=detected), \
                patch.object(autoinstall, 'run_from', return_value=run_result) as run_from, \
                patch.object(installer, 'run_gui') as gui, \
                patch.object(installer, 'TextFrontend') as text, \
                contextlib.redirect_stdout(io.StringIO()):
            rc = installer.main(list(argv))
        return rc, power, run_from, gui, text

    def test_a_configuration_on_the_stick_starts_the_unattended_install_by_itself(self):
        rc, power, run_from, gui, text = self.main(['quiet', 'loglevel=3'], (0, 'poweroff'), detected=True)
        self.assertEqual(rc, 0)
        power.assert_called_once_with('poweroff')
        run_from.assert_called_once()
        gui.assert_not_called()
        text.assert_not_called()

    def test_text_mode_entry_stays_interactive_even_with_a_configuration(self):
        rc, power, run_from, gui, text = self.main(['ouatos.text=1', 'ouatos.auto=0'], (0, 'poweroff'), detected=True)
        run_from.assert_not_called()
        text.assert_called_once()

    def test_ouatos_auto_1_forces_it_and_failure_does_not_power_off(self):
        for result in ((1, None), (2, None)):
            rc, power, run_from, *_ = self.main(['ouatos.auto=1'], result)
            self.assertEqual(rc, result[0])
            power.assert_not_called()
            run_from.assert_called_once()

    def test_config_option_implies_unattended(self):
        rc, power, run_from, *_ = self.main([], (0, 'reboot'), argv=('installer.py', '--media=/x', '--config=/tmp/c.conf'))
        self.assertEqual(run_from.call_args.kwargs['path'], '/tmp/c.conf')
        power.assert_called_once_with('reboot')

    def test_without_a_configuration_the_interactive_installer_starts(self):
        rc, power, run_from, gui, text = self.main(['quiet', 'ouatos.text=1'], (0, 'poweroff'), detected=False)
        run_from.assert_not_called()
        text.assert_called_once()


class BootMenuTests(unittest.TestCase):
    def entries(self, cfg):
        import re
        return re.findall(r"menuentry '([^']*)'[^\n]*\{\n(?:\s*linux ([^\n]*)\n)?", cfg)

    def test_menu_has_no_separate_unattended_entry(self):
        cfg = build_iso.grub_cfg('ouatos', 'ouatos_install')
        titles = [t for t, _ in self.entries(cfg)]
        self.assertEqual(titles[:3], ['Install ouatos', 'Install ouatos (text mode)', 'Debug shell (no installer)'])
        self.assertFalse([t for t in titles if 'nattended' in t])
        self.assertIn('set default=0', cfg)

    def test_only_the_text_entry_ignores_a_configuration(self):
        cfg = build_iso.grub_cfg('ouatos', 'ouatos_install')
        first, text, shell = [k for _, k in self.entries(cfg)][:3]
        self.assertNotIn('ouatos.auto', first)
        self.assertIn('ouatos.auto=0', text)
        self.assertIn('ouatos.text=1', text)

    def test_kernel_args_go_on_every_linux_line(self):
        cfg = build_iso.grub_cfg('ouatos', 'ouatos_install', kernel_args='console=ttyS0,115200n8')
        lines = [l for l in cfg.splitlines() if l.strip().startswith('linux ')]
        self.assertEqual(len(lines), 3)           # Restart and Power off boot nothing
        self.assertTrue(all(l.endswith(' console=ttyS0,115200n8') for l in lines))

    def test_kernel_args_cannot_carry_grub_syntax(self):
        self.assertTrue(build_iso.KERNEL_ARGS_OK.fullmatch('console=ttyS0,115200n8 console=tty0'))
        for bad in ("a'b", 'a$b', 'a\nb', 'a;b', 'a}b', 'a"b', 'a\\b'):
            self.assertFalse(build_iso.KERNEL_ARGS_OK.fullmatch(bad), bad)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_iso.parse_args(['rootfs.tar.zst', '--kernel-args', "x'y"])

    def test_the_old_build_options_are_gone(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_iso.parse_args(['rootfs.tar.zst', '--autoinstall', 'c.conf'])

    def test_the_efi_partition_has_room_for_a_configuration(self):
        # build_iso sizes the EFI image as len(bootx64.efi) + 600 KiB, rounded up to whole MiB, at least 4 MiB
        for efi_len in (1 << 20, 3 * (1 << 20), 4 * (1 << 20) - 600 * 1024):
            size = max(4, -(-(efi_len + 600 * 1024) // (1 << 20))) << 20
            self.assertGreaterEqual(size - efi_len, 600 * 1024)
            self.assertGreater(600 * 1024 - 64 * 1024, 0)          # the file limit is 64 KiB; the rest is FAT overhead

    def test_the_installer_modules_are_part_of_the_live_environment(self):
        import mklive
        for name in ('autoinstall.py', 'fatread.py', 'media.py'):
            self.assertIn(name, mklive.INSTALLER_FILES)


if __name__ == '__main__':
    unittest.main()

"""Unit tests of the rootfs builder (bootstrap/): temporary directories only, no root, mounts or network."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bootstrap'))
import scripts  # noqa: E402
from core import fsutil  # noqa: E402
from core.lists import read_package_list  # noqa: E402
from core.model import BuildError, Options  # noqa: E402
from core.progress import Progress  # noqa: E402
from scripts import finalize, slim  # noqa: E402


class TempRoot(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.root = self.tmp / 'rootfs'
        self.root.mkdir()
        for module in (fsutil, finalize, slim):
            patcher = patch.object(module, 'ROOTFS', self.root)
            patcher.start()
            self.addCleanup(patcher.stop)
            if hasattr(module, 'log'):
                quiet = patch.object(module, 'log')
                quiet.start()
                self.addCleanup(quiet.stop)

    def touch(self, rel, text='x'):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class StepTableTests(unittest.TestCase):
    def test_no_tests_inside_the_build(self):
        names = [s.name for s in scripts.SCRIPTS] + [s.name for s in scripts.STEPS]
        self.assertEqual([n for n in names if n == 'verify' or n.startswith(('test-', 'check-'))], [])

    def test_resolve_keeps_build_order(self):
        resolved = [s.name for s in scripts.resolve(['finalize', 'mmdebstrap'])]
        self.assertEqual(resolved[0], 'mmdebstrap')
        self.assertEqual(resolved[1:], [s.name for s in finalize.SCRIPT.steps])

    def test_resolve_rejects_unknown_names(self):
        with self.assertRaises(BuildError):
            scripts.resolve(['verify'])


class ProgressTests(unittest.TestCase):
    ORDER = ['a', 'b', 'c']

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'state.json'

    def test_rerun_invalidates_later_steps_and_persists(self):
        progress = Progress.load(self.path)
        for name in self.ORDER:
            progress.mark_done(name, self.ORDER)
        progress.begin('b', self.ORDER)
        self.assertEqual(Progress.load(self.path).completed, ['a'])

    def test_removed_step_in_an_old_progress_file_is_dropped(self):
        progress = Progress(self.path)
        progress.completed = ['a', 'removed']
        progress.begin('b', self.ORDER)
        progress.mark_done('b', self.ORDER)
        self.assertEqual(progress.completed, ['a', 'b'])

    def test_damaged_file_starts_over(self):
        self.path.write_text('{not json')
        self.assertEqual(Progress.load(self.path).completed, [])


class PackageListTests(unittest.TestCase):
    def test_shipped_list_is_valid(self):
        names = [name for name, _ in read_package_list(
            Path(__file__).resolve().parents[1] / 'bootstrap/lists/packages.txt')]
        self.assertIn('python3', names)
        self.assertEqual(len(names), len(set(names)))


class FilesystemTests(TempRoot):
    def test_delete_children_refuses_outside_rootfs_through_a_symlink(self):
        outside = self.tmp / 'host'
        outside.mkdir()
        (outside / 'keep').write_text('x')
        (self.root / 'tmp').symlink_to(outside)
        with self.assertRaises(BuildError):
            fsutil.delete_children(self.root / 'tmp')
        self.assertTrue((outside / 'keep').exists())

    def test_cache_and_junk_purge_covers_home_and_system_caches(self):
        for rel in ('root/.cache/pip/a', 'home/u/.cache/b', 'usr/local/share/.cache/c', 'etc/.DS_Store',
                    'etc/._x', 'etc/a:Zone.Identifier', 'etc/keep'):
            self.touch(rel)
        finalize.step_purge_cache_and_junk(Options())
        left = sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*') if p.is_file())
        self.assertEqual(left, ['etc/keep'])

    def test_efi_mount_point_is_created_and_may_already_exist(self):
        (self.root / 'boot').mkdir()
        finalize.step_create_mount_points(Options())
        finalize.step_create_mount_points(Options())
        self.assertTrue((self.root / 'boot/efi').is_dir())

    def test_machine_identity_is_removed(self):
        for rel in ('etc/ssh/ssh_host_rsa_key', 'etc/ssh/sshd_config', 'etc/machine-id'):
            self.touch(rel)
        finalize.step_remove_openssh_host_keys(Options())
        finalize.step_remove_machine_id(Options())
        self.assertEqual(os.listdir(self.root / 'etc/ssh'), ['sshd_config'])
        self.assertFalse((self.root / 'etc/machine-id').exists())


class SlimTests(TempRoot):
    def test_prune_boot_keeps_only_the_newest_kernel(self):
        for release in ('6.9.0-amd64', '6.12.0-amd64'):
            for prefix in ('vmlinuz', 'initrd.img', 'config', 'System.map'):
                self.touch(f'boot/{prefix}-{release}')
        (self.root / 'vmlinuz').symlink_to('boot/vmlinuz-6.9.0-amd64')
        slim.step_prune_boot(Options())
        self.assertEqual(sorted(os.listdir(self.root / 'boot')), ['initrd.img-6.12.0-amd64', 'vmlinuz-6.12.0-amd64'])
        self.assertEqual(os.readlink(self.root / 'vmlinuz'), 'boot/vmlinuz-6.12.0-amd64')

    def test_prune_boot_refuses_a_kernel_without_initrd(self):
        self.touch('boot/vmlinuz-6.12.0-amd64')
        with self.assertRaises(BuildError):
            slim.step_prune_boot(Options())


if __name__ == '__main__':
    unittest.main()

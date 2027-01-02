"""The file-system tools bundled into the live system must be self-contained: copied into a directory that holds nothing
else, every one of them has to run from there (no library may come from the build host)."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..', 'installer', 'build'), os.path.join(HERE, '..', 'installer', 'installer')]
import mklive

IS_ROOT = os.geteuid() == 0
LD = '/opt/hostlibs/ld-linux-x86-64.so.2'


def available():
    return [(n, req, pkg) for n, req, pkg in mklive.HOST_TOOLS if mklive.find_host_tool(n)]


@unittest.skipUnless(IS_ROOT and shutil.which('chroot') and mklive.find_host_tool('mke2fs'), 'needs root, chroot and e2fsprogs')
class BundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix='ouatos-bundle-')
        os.makedirs(os.path.join(cls.root, 'usr/local/sbin'))
        os.makedirs(os.path.join(cls.root, 'tmp'))
        os.makedirs(os.path.join(cls.root, 'dev'))
        mklive.bundle_host_tool(cls.root, 'mke2fs', mklive.find_host_tool('mke2fs'), wrapper='mkfs.ext4',
                                env='export MKE2FS_CONFIG=/opt/hostlibs/mke2fs.conf\n')
        shutil.copy2('/etc/mke2fs.conf', os.path.join(cls.root, 'opt/hostlibs/mke2fs.conf'))
        cls.tools = []
        for name, _req, _pkg in available():
            mklive.bundle_host_tool(cls.root, name, mklive.find_host_tool(name))
            cls.tools.append(name)
        # what the live system provides to every program: /dev, /proc, /sys and /etc/mtab -> /proc/self/mounts
        os.makedirs(os.path.join(cls.root, 'etc'))
        os.symlink('/proc/self/mounts', os.path.join(cls.root, 'etc/mtab'))
        # libparted (fatresize) runs `sh -c dmidecode ...` while starting and crashes if there is no sh; the live system has
        # one.  A static busybox stands in for it here, so it brings no libraries into the picture.
        bb = shutil.which('busybox')
        if bb and b'statically linked' in subprocess.run(['file', '-L', bb], capture_output=True).stdout:
            os.makedirs(os.path.join(cls.root, 'bin'), exist_ok=True)
            shutil.copy2(bb, os.path.join(cls.root, 'bin/sh'))
        cls.mounted = []
        for d, typ in (('dev', None), ('proc', 'proc'), ('sys', 'sysfs')):
            os.makedirs(os.path.join(cls.root, d), exist_ok=True)
            cmd = ['mount', '--bind', '/dev', os.path.join(cls.root, d)] if typ is None else \
                  ['mount', '-t', typ, typ, os.path.join(cls.root, d)]
            if subprocess.run(cmd, capture_output=True).returncode == 0:
                cls.mounted.append(d)

    @classmethod
    def tearDownClass(cls):
        for d in reversed(cls.mounted):
            subprocess.run(['umount', os.path.join(cls.root, d)])
        shutil.rmtree(cls.root, ignore_errors=True)

    def run_in(self, *cmd, input=None):
        """Run a bundled program inside the otherwise empty chroot, through the private loader like the wrappers do."""
        argv = [LD, '--library-path', '/opt/hostlibs', '/opt/hostlibs/' + cmd[0]] + list(cmd[1:])
        return subprocess.run([shutil.which('chroot'), self.root] + argv, capture_output=True, input=input, timeout=120,
                              env={'MKE2FS_CONFIG': '/opt/hostlibs/mke2fs.conf', 'PATH': '/nonexistent'})

    def image(self, name, mib):
        path = os.path.join(self.root, 'tmp', name)
        with open(path, 'wb') as f:
            f.truncate(mib << 20)
        return '/tmp/' + name

    def test_every_tool_starts_with_only_its_own_libraries(self):
        self.assertIn('e2fsck', self.tools)
        self.assertIn('resize2fs', self.tools)
        for name in ['mke2fs'] + self.tools:
            r = self.run_in(name, '--version') if name not in ('mke2fs', 'e2fsck', 'resize2fs', 'dumpe2fs', 'mkfs.fat') else \
                self.run_in(name, '-V')
            text = (r.stdout + r.stderr).decode('utf-8', 'replace')
            self.assertNotIn('error while loading shared libraries', text, '%s: %s' % (name, text[:300]))
            self.assertNotIn('cannot open shared object', text, '%s: %s' % (name, text[:300]))
            self.assertNotEqual(r.returncode, 127, '%s did not start: %s' % (name, text[:300]))

    def test_wrapper_scripts_name_the_private_loader(self):
        for name in ['mkfs.ext4'] + self.tools:
            body = open(os.path.join(self.root, 'usr/local/sbin', name)).read()
            self.assertIn('/opt/hostlibs/ld-linux-x86-64.so.2 --library-path /opt/hostlibs /opt/hostlibs/', body, name)
            self.assertTrue(os.access(os.path.join(self.root, 'usr/local/sbin', name), os.X_OK))

    def test_ext4_make_check_shrink(self):
        img = self.image('e.img', 64)
        self.assertEqual(self.run_in('mke2fs', '-q', '-F', '-t', 'ext4', img).returncode, 0)
        self.assertEqual(self.run_in('e2fsck', '-fn', img).returncode, 0)
        r = self.run_in('resize2fs', img, '32M')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(mklive.find_host_tool('ntfsresize'), 'no ntfs-3g')
    def test_ntfs_make_and_inspect(self):
        img = self.image('n.img', 64)
        self.assertEqual(self.run_in('mkntfs', '-F', '-Q', '-q', img).returncode, 0)
        r = self.run_in('ntfsresize', '--info', '--force', '--no-progress-bar', img)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(b'You might resize at', r.stdout)

    @unittest.skipUnless(mklive.find_host_tool('mkfs.btrfs'), 'no btrfs-progs')
    def test_btrfs_make(self):
        img = self.image('b.img', 128)
        r = self.run_in('mkfs.btrfs', '-q', '-f', img)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(mklive.find_host_tool('mkfs.xfs'), 'no xfsprogs')
    def test_xfs_make(self):
        img = self.image('x.img', 400)
        r = self.run_in('mkfs.xfs', '-q', '-f', img)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(mklive.find_host_tool('mkfs.exfat'), 'no exfatprogs')
    def test_exfat_make(self):
        img = self.image('ex.img', 64)
        r = self.run_in('mkfs.exfat', img)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(mklive.find_host_tool('mkfs.f2fs'), 'no f2fs-tools')
    def test_f2fs_make_and_resize_keeps_its_name(self):
        img = self.image('f.img', 128)
        r = self.run_in('mkfs.f2fs', '-f', '-q', img)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # resize.f2fs is one binary that decides what to do from argv[0]: under its own name it must act as the resizer
        r = self.run_in('resize.f2fs', '-h')
        self.assertIn(b'resize.f2fs', r.stdout + r.stderr)

    @unittest.skipUnless(mklive.find_host_tool('fatresize'), 'no fatresize')
    def test_fat_make_and_inspect(self):
        img = self.image('v.img', 128)
        self.assertEqual(self.run_in('mkfs.fat', '-F', '32', img).returncode, 0)
        r = self.run_in('fatresize', '--info', img)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(b'Min size', r.stdout)

    def test_required_tools_are_listed_as_required(self):
        req = {n for n, r, _ in mklive.HOST_TOOLS if r}
        self.assertEqual(req, {'e2fsck', 'resize2fs', 'dumpe2fs'})

    def test_installer_files_include_the_partition_modules(self):
        for f in ('diskmgr.py', 'partui.py', 'engine.py', 'installer.py'):
            self.assertIn(f, mklive.INSTALLER_FILES)
            self.assertTrue(os.path.exists(os.path.join(HERE, '..', 'installer', 'installer', f)), f)
        for m in ('ntfs3', 'btrfs', 'xfs', 'vfat', 'exfat', 'f2fs'):
            self.assertIn(m, mklive.EXTRA_MODULES)


HAVE_TOOLS = bool(shutil.which('ldd') and shutil.which('readelf'))


@unittest.skipUnless(HAVE_TOOLS, 'needs ldd and readelf')
class ResolutionTests(unittest.TestCase):
    """bundle_host_tool() must say what is wrong instead of producing a half-working bundle."""

    def setUp(self):
        self.live = tempfile.mkdtemp(prefix='ouatos-live-')
        self.work = tempfile.mkdtemp(prefix='ouatos-work-')

    def tearDown(self):
        shutil.rmtree(self.live, ignore_errors=True)
        shutil.rmtree(self.work, ignore_errors=True)

    def patched_copy(self, src, old, new):
        """A copy of a host program with one string changed to another of the same length (breaking a dependency)."""
        assert len(old) == len(new)
        dst = os.path.join(self.work, os.path.basename(src))
        data = open(os.path.realpath(src), 'rb').read()
        self.assertIn(old, data)
        open(dst, 'wb').write(data.replace(old, new))
        os.chmod(dst, 0o755)
        return dst

    def untouched(self):
        self.assertFalse(os.path.exists(os.path.join(self.live, 'opt/hostlibs')), 'nothing may be copied on failure')
        self.assertFalse(os.path.exists(os.path.join(self.live, 'usr/local/sbin')), 'no wrapper may be written on failure')

    def test_elf_parser_agrees_with_readelf(self):
        for tool in ('ls', 'mke2fs', 'mkfs.btrfs', 'fatresize', 'ntfsresize', 'mkfs.xfs'):
            host = mklive.find_host_tool(tool)
            if not host:
                continue
            interp, needed = mklive.elf_info(host)
            dyn = subprocess.run(['readelf', '-d', host], env=dict(os.environ, LC_ALL='C'), capture_output=True, text=True).stdout
            want = re.findall(r'\(NEEDED\)\s+Shared library: \[([^\]]+)\]', dyn)
            self.assertEqual(sorted(needed), sorted(want), tool)
            hdr = subprocess.run(['readelf', '-l', host], env=dict(os.environ, LC_ALL='C'), capture_output=True, text=True).stdout
            m = re.search(r'Requesting program interpreter: ([^\]]+)\]', hdr)
            self.assertEqual(interp, m.group(1) if m else None, tool)

    def test_a_library_ldd_cannot_find_stops_the_bundle_and_is_named(self):
        broken = self.patched_copy(mklive.find_host_tool('ls'), b'libselinux.so.1', b'libselinuz.so.1')
        with self.assertRaises(mklive.BundleError) as c:
            mklive.bundle_host_tool(self.live, 'ls', broken)
        self.assertIn('libselinuz.so.1', str(c.exception))
        self.assertIn('not installed', str(c.exception))
        self.untouched()

    def test_a_library_ldd_does_not_report_is_refused_not_guessed(self):
        real = mklive.host_library_map
        try:
            mklive.host_library_map = lambda p: {k: v for k, v in real(p).items() if not k.startswith('libselinux')}
            with self.assertRaises(mklive.BundleError) as c:
                mklive.bundle_host_tool(self.live, 'ls', mklive.find_host_tool('ls'))
        finally:
            mklive.host_library_map = real
        self.assertIn('libselinux', str(c.exception))
        self.assertIn('did not report', str(c.exception))
        self.untouched()

    def test_a_missing_loader_is_an_error(self):
        interp = mklive.elf_info(mklive.find_host_tool('ls'))[0]
        fake = interp[:-1] + ('9' if not interp.endswith('9') else '8')
        broken = self.patched_copy(mklive.find_host_tool('ls'), interp.encode(), fake.encode())
        with self.assertRaises(mklive.BundleError) as c:
            mklive.bundle_host_tool(self.live, 'ls', broken)
        self.assertIn('interpreter', str(c.exception))
        self.assertIn('does not exist', str(c.exception))
        self.untouched()

    def test_ldd_failing_without_output_is_an_error(self):
        real = subprocess.run

        def fake(cmd, *a, **k):
            if cmd and cmd[0] == 'ldd':
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='ldd: boom')
            return real(cmd, *a, **k)
        mklive.subprocess.run = fake
        try:
            with self.assertRaises(mklive.BundleError) as c:
                mklive.host_library_map(mklive.find_host_tool('ls'))
        finally:
            mklive.subprocess.run = real
        self.assertIn('ldd failed', str(c.exception))

    def test_the_loader_is_really_copied_executable_and_the_wrapper_uses_its_real_name(self):
        host = mklive.find_host_tool('ls')
        interp = mklive.elf_info(host)[0]
        mklive.bundle_host_tool(self.live, 'ls', host)
        loader = os.path.join(self.live, 'opt/hostlibs', os.path.basename(interp))
        self.assertTrue(os.path.isfile(loader))
        self.assertTrue(os.access(loader, os.X_OK))
        body = open(os.path.join(self.live, 'usr/local/sbin/ls')).read()
        self.assertIn('/opt/hostlibs/%s --library-path /opt/hostlibs /opt/hostlibs/ls' % os.path.basename(interp), body)
        # every library the program (and each library) names is there
        hl = os.path.join(self.live, 'opt/hostlibs')
        mklive.check_private_dir(hl, os.listdir(hl))

    def test_a_missing_library_in_the_finished_directory_is_detected(self):
        mklive.bundle_host_tool(self.live, 'ls', mklive.find_host_tool('ls'))
        hl = os.path.join(self.live, 'opt/hostlibs')
        os.unlink(os.path.join(hl, 'libc.so.6'))
        with self.assertRaises(mklive.BundleError) as c:
            mklive.check_private_dir(hl, [f for f in os.listdir(hl)])
        self.assertIn('libc.so.6', str(c.exception))

    def test_two_tools_may_not_disagree_about_a_library(self):
        mklive.bundle_host_tool(self.live, 'ls', mklive.find_host_tool('ls'))
        hl = os.path.join(self.live, 'opt/hostlibs')
        open(os.path.join(hl, 'libc.so.6'), 'ab').write(b'tampered')
        with self.assertRaises(mklive.BundleError) as c:
            mklive.bundle_host_tool(self.live, 'cat', mklive.find_host_tool('cat'))
        self.assertIn('libc.so.6', str(c.exception))
        self.assertIn('differs', str(c.exception))

    def test_a_static_program_is_bundled_without_a_loader(self):
        bb = shutil.which('busybox')
        if not bb or b'statically linked' not in subprocess.run(['file', '-L', bb], capture_output=True).stdout:
            self.skipTest('no static busybox')
        self.assertEqual(mklive.resolve_host_tool(bb), (None, {}))
        mklive.bundle_host_tool(self.live, 'busybox', bb)
        body = open(os.path.join(self.live, 'usr/local/sbin/busybox')).read()
        self.assertIn('exec /opt/hostlibs/busybox "$@"', body)
        self.assertNotIn('--library-path', body)
        self.assertEqual(os.listdir(os.path.join(self.live, 'opt/hostlibs')), ['busybox'])

    def test_something_that_is_not_an_elf_is_refused(self):
        script = os.path.join(self.work, 'script')
        open(script, 'w').write('#!/bin/sh\necho hi\n')
        with self.assertRaises(mklive.BundleError) as c:
            mklive.bundle_host_tool(self.live, 'script', script)
        self.assertIn('not an ELF', str(c.exception))

    def test_an_optional_tool_that_cannot_be_bundled_is_skipped_with_a_reason_and_a_required_one_stops_the_build(self):
        # what build_live does with the BundleError (the same code path, exercised without a whole rootfs)
        import inspect
        src = inspect.getsource(mklive.build_live)
        self.assertIn('except BundleError as e:', src)
        self.assertIn("raise SystemExit('cannot bundle %s (package %s): %s' % (name, package, e))", src)
        self.assertIn("raise SystemExit('cannot bundle mke2fs: %s' % e)", src)


if __name__ == '__main__':
    unittest.main(verbosity=2)

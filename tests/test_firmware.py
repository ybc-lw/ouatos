"""Network firmware bundle: build-time table derivation (build/firmware.py) and install-time matching (engine.py).

Offline: the .deb files are real (dpkg-deb), the kernel modules are tiny hand-made ELF objects with a .modinfo section,
the apt download is a stub `apt-get` on PATH, the target system is a temporary directory and its chroot is a recorder.
"""
import hashlib
import importlib.util
import json
import lzma
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1] / 'installer'
sys.path[:0] = [str(ROOT / 'installer'), str(ROOT / 'build')]
import engine
import firmware
import isowriter
import media


# ------------------------------------------------------------------------------------------------ fixtures
def fake_ko(firmware_files=(), extra=()):
    """A minimal ELF64 relocatable object whose .modinfo section holds firmware=... entries."""
    info = b''.join(b'firmware=%s\0' % f.encode() for f in firmware_files) + b'license=GPL\0' + b''.join(extra)
    shstr = b'\0.modinfo\0.shstrtab\0'
    off_info, off_str = 64, 64 + len(info)
    off_sh = (off_str + len(shstr) + 7) & ~7
    ehdr = b'\x7fELF' + bytes([2, 1, 1, 0]) + bytes(8) + struct.pack('<HHIQQQIHHHHHH', 1, 62, 1, 0, 0, off_sh, 0, 64, 0, 0, 64, 3, 2)
    sh = lambda *f: struct.pack('<IIQQQQIIQQ', *f)
    shdrs = (sh(0, 0, 0, 0, 0, 0, 0, 0, 0, 0) + sh(1, 1, 2, 0, off_info, len(info), 0, 0, 1, 0)
             + sh(10, 3, 0, 0, off_str, len(shstr), 0, 0, 1, 0))
    body = ehdr + info + shstr
    return body + bytes(off_sh - len(body)) + shdrs


def make_deb(directory, name, version, files, depends=''):
    pkg = Path(directory) / ('src-' + name)
    (pkg / 'DEBIAN').mkdir(parents=True)
    ctl = 'Package: %s\nVersion: %s\nArchitecture: all\nMaintainer: t <t@example.org>\nDescription: test\n' % (name, version)
    if depends:
        ctl += 'Depends: %s\n' % depends
    (pkg / 'DEBIAN/control').write_text(ctl)
    files = dict(files)
    files['usr/share/doc/%s/copyright' % name] = b'license text of ' + name.encode()
    for rel, data in files.items():
        p = pkg / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    out = Path(directory) / ('%s_%s_all.deb' % (name, version))
    subprocess.run(['dpkg-deb', '--root-owner-group', '-Zxz', '--build', str(pkg), str(out)], check=True, capture_output=True)
    shutil.rmtree(pkg)
    return out


KVER = '6.1.0-test'
R8169 = 'pci:v000010ECd00008168sv*sd*bc*sc*i*'
R8152 = 'usb:v0BDAp8153d*dc*dsc*dp*ic*isc*ip*in*'
MT76 = 'usb:v0E8Dp7612d*dc*dsc*dp*ic*isc*ip*in*'


def make_kernel(rootfs):
    base = Path(rootfs) / 'usr/lib/modules' / KVER
    mods = {   # path -> (firmware, deps)
        'kernel/drivers/net/ethernet/realtek/r8169.ko.xz': (['rtl_nic/rtl8168g-2.fw'], []),
        'kernel/drivers/net/usb/r8152.ko': (['rtl_nic/rtl8153a-2.fw'], []),
        'kernel/drivers/net/wireless/mediatek/mt76x2u.ko.xz': ([], ['kernel/drivers/net/wireless/mediatek/mt76x02-lib.ko']),
        'kernel/drivers/net/wireless/mediatek/mt76x02-lib.ko': (['mediatek/mt7662.bin'], []),
        'kernel/drivers/net/ethernet/intel/e1000e.ko': ([], []),
        'kernel/drivers/gpu/other/gpudrv.ko': (['rtl_nic/rtl8168g-2.fw'], []),         # not a network driver
    }
    dep = []
    for path, (fw, deps) in mods.items():
        p = base / path
        p.parent.mkdir(parents=True, exist_ok=True)
        blob = fake_ko(fw)
        p.write_bytes(lzma.compress(blob) if path.endswith('.xz') else blob)
        dep.append('%s: %s' % (path, ' '.join(deps)))
    (base / 'modules.dep').write_text('\n'.join(dep) + '\n')
    (base / 'modules.alias').write_text('\n'.join([
        'alias %s r8169' % R8169,
        'alias pci:v*d*sv*sd*bc02sc00i* r8169',                    # class-wide: ignored
        'alias pci:v000010ECd* r8169',                             # vendor-wide: ignored
        'alias %s r8152' % R8152,
        'alias %s mt76x2u' % MT76,
        'alias pci:v00008086d0000100Esv*sd*bc*sc*i* e1000e',
        'alias pci:v000010ECd00008168sv*sd*bc*sc*i* gpudrv',
        'alias usb:v0E8Dp7612d*dc*dsc*dp*ic*isc*ip*in* mt76x2u']) + '\n')
    return base


def make_debs(directory):
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    make_deb(d, 'firmware-realtek', '20230210-5', {'usr/lib/firmware/rtl_nic/rtl8168g-2.fw': b'a', 'lib/firmware/rtl_nic/rtl8153a-2.fw': b'b'})
    make_deb(d, 'firmware-misc-nonfree', '20230210-5', {'usr/lib/firmware/mediatek/mt7662.bin.zst': b'c'})
    make_deb(d, 'firmware-iwlwifi', '20230210-5', {'usr/lib/firmware/iwlwifi-x.ucode': b'd'})
    return d


# ------------------------------------------------------------------------------------------------ build side
class ModuleParsing(unittest.TestCase):
    def test_modinfo(self):
        blob = fake_ko(['a/b.fw', 'c.bin'], extra=[b'alias=x\0'])
        self.assertEqual(firmware.modinfo_values(blob, 'firmware'), ['a/b.fw', 'c.bin'])
        self.assertEqual(firmware.modinfo_values(blob, 'alias'), ['x'])
        with self.assertRaises(ValueError):
            firmware.modinfo_values(b'not an elf file at all', 'firmware')

    def test_only_single_device_patterns_are_used(self):
        for good in (R8169, R8152, 'sdio:c*v02D0d4329', 'sdio:c07v02D0d4329'):
            self.assertTrue(firmware.usable_pattern(good), good)
        for bad in ('pci:v*d*sv*sd*bc02sc00i*', 'pci:v000010ECd*sv*sd*bc*sc*i*', 'usb:v0BDAp*d*dc*', 'usb:v*p*', 'acpi:PNP0C0A:', 'platform:foo'):
            self.assertFalse(firmware.usable_pattern(bad), bad)

    def test_compression_suffix_is_ignored(self):
        self.assertEqual(firmware.norm_fw('rtl_nic/x.fw.zst'), 'rtl_nic/x.fw')
        self.assertEqual(firmware.norm_fw('rtl_nic/x.fw'), 'rtl_nic/x.fw')


class DebParsing(unittest.TestCase):
    def test_deb(self):
        with tempfile.TemporaryDirectory() as td:
            p = make_deb(td, 'firmware-x', '1.2-3', {'usr/lib/firmware/a/b.fw.zst': b'1', 'lib/firmware/c.fw': b'2', 'usr/bin/other': b'3'},
                         depends='libc6 (>= 2.0), foo | bar')
            d = firmware.Deb(str(p))
            self.assertEqual((d.name, d.version), ('firmware-x', '1.2-3'))
            self.assertEqual(d.firmware, {'a/b.fw', 'c.fw'})
            self.assertEqual(d.depends(), ['libc6', 'foo'])
            self.assertEqual(d.copyright, b'license text of firmware-x')


class DerivedTable(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.rootfs = os.path.join(self.td, 'rootfs')
        make_kernel(self.rootfs)
        self.debs = make_debs(os.path.join(self.td, 'debs'))

    def test_patterns_follow_the_firmware_the_drivers_ask_for(self):
        kn = firmware.KernelNet(self.rootfs, KVER)
        pats, drivers, dropped = kn.patterns_for({'rtl_nic/rtl8168g-2.fw', 'rtl_nic/rtl8153a-2.fw'})
        self.assertEqual(pats, sorted([R8169, R8152]))
        self.assertEqual(drivers, ['r8152', 'r8169'])
        self.assertEqual(dropped, 2)                                   # the class-wide and the vendor-wide pattern
        # the driver module has no firmware of its own: it comes through the module it depends on
        pats, drivers, _ = kn.patterns_for({'mediatek/mt7662.bin'})
        self.assertEqual((pats, drivers), ([MT76], ['mt76x2u']))
        self.assertEqual(kn.patterns_for({'iwlwifi-x.ucode'})[0], [])
        # a module outside drivers/net asking for the same file does not widen the table
        self.assertNotIn('pci:v000010ECd00008168sv*sd*bc*sc*i*', kn.patterns_for({'mediatek/mt7662.bin'})[0])

    def bundle(self, **kw):
        out = os.path.join(self.td, 'out')
        lic = os.path.join(self.td, 'lic')
        names = kw.pop('names', ['firmware-realtek', 'firmware-misc-nonfree', 'firmware-iwlwifi'])
        with mock.patch('builtins.print'):
            return firmware.build_bundle(self.rootfs, KVER, out, lic, self.td, names=names, deb_dir=str(self.debs), **kw), out, lic

    def test_bundle(self):
        manifest, out, lic = self.bundle()
        self.assertEqual([m['name'] for m in manifest], ['firmware-realtek', 'firmware-misc-nonfree'])   # iwlwifi: no driver, left out
        self.assertEqual([m['file'] for m in manifest], ['fw00.deb', 'fw01.deb'])
        for m in manifest:
            data = Path(out, m['file']).read_bytes()
            self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (m['size'], m['sha256']))
        self.assertEqual(manifest[0]['patterns'], sorted([R8169, R8152]))
        self.assertEqual(manifest[0]['drivers'], {'r8152': [R8152], 'r8169': [R8169]})
        self.assertEqual(manifest[1]['drivers'], {'mt76x2u': [MT76]})
        on_disk = json.loads(Path(out, 'firmware.json').read_text())
        self.assertEqual(on_disk['packages'], manifest)
        self.assertEqual(sorted(os.listdir(out)), ['firmware.json', 'fw00.deb', 'fw01.deb'])
        self.assertEqual(Path(lic, 'firmware-realtek.txt').read_bytes(), b'license text of firmware-realtek')
        self.assertFalse(Path(lic, 'firmware-iwlwifi.txt').exists())

    def test_missing_package_is_an_error(self):
        with self.assertRaisesRegex(SystemExit, 'firmware-nothing'):
            self.bundle(names=['firmware-realtek', 'firmware-nothing'])

    def test_nothing_matching_is_an_error(self):
        with self.assertRaisesRegex(SystemExit, 'none of the firmware packages'):
            self.bundle(names=['firmware-iwlwifi'])

    def test_unmet_dependency_is_reported(self):
        make_deb(self.debs, 'firmware-needy', '1', {'usr/lib/firmware/rtl_nic/rtl8168g-2.fw': b'x'}, depends='some-missing-pkg')
        out = os.path.join(self.td, 'out2')
        with mock.patch('builtins.print') as pr:
            firmware.build_bundle(self.rootfs, KVER, out, os.path.join(self.td, 'l2'), self.td, names=['firmware-needy'], deb_dir=str(self.debs))
        self.assertIn('some-missing-pkg', ' '.join(str(c.args[0]) for c in pr.call_args_list))


class SuiteDetection(unittest.TestCase):
    def detect(self, files):
        with tempfile.TemporaryDirectory() as td:
            for rel, text in files.items():
                p = Path(td, rel)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
            return firmware.detect_suite(td)

    def test_one_line_sources(self):
        self.assertEqual(self.detect({'etc/apt/sources.list': '# c\ndeb [arch=amd64] http://mirror/debian bookworm-updates main\n'}), 'bookworm')

    def test_deb822_sources(self):
        self.assertEqual(self.detect({'etc/apt/sources.list.d/debian.sources': 'Types: deb\nURIs: http://x\nSuites: trixie trixie-updates\nComponents: main\n'}), 'trixie')

    def test_os_release_fallback(self):
        self.assertEqual(self.detect({'usr/lib/os-release': 'NAME=ouatos\nVERSION_CODENAME=trixie\n'}), 'trixie')

    def test_unknown(self):
        self.assertIsNone(self.detect({'usr/lib/os-release': 'NAME=ouatos\n'}))


class AptDownload(unittest.TestCase):
    def test_apt_is_run_privately_against_non_free_firmware(self):
        with tempfile.TemporaryDirectory() as td:
            rootfs = os.path.join(td, 'rootfs')
            Path(rootfs, 'usr/share/keyrings').mkdir(parents=True)
            Path(rootfs, 'usr/share/keyrings/debian-archive-keyring.gpg').write_bytes(b'key')
            debs = make_debs(os.path.join(td, 'prepared'))
            bin_ = Path(td, 'bin')
            bin_.mkdir()
            calls = Path(td, 'calls')
            stub = bin_ / 'apt-get'
            stub.write_text('#!/bin/sh\necho "$PWD :: $@" >> %s\ncase " $* " in *" download "*) cp %s/*.deb . ;; esac\nexit 0\n' % (calls, debs))
            stub.chmod(0o755)
            with mock.patch.dict(os.environ, {'PATH': '%s:%s' % (bin_, os.environ['PATH'])}):
                got = firmware.apt_download(rootfs, td, ['firmware-realtek', 'firmware-misc-nonfree'], 'bookworm',
                                            'http://mirror.example/debian', os.path.join(td, 'dl'))
            self.assertEqual(len(got), 3)
            src = Path(td, 'apt/sources.list').read_text()
            self.assertEqual(src, 'deb [arch=amd64 signed-by=%s/usr/share/keyrings/debian-archive-keyring.gpg] '
                                  'http://mirror.example/debian bookworm non-free-firmware\n' % rootfs)
            lines = calls.read_text().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].endswith(' update') and lines[1].endswith('download firmware-realtek firmware-misc-nonfree'))
            self.assertIn('Dir::Etc::sourcelist=%s/apt/sources.list' % td, lines[0])
            self.assertIn('Dir::Etc::sourceparts=/dev/null', lines[0])             # the host's own sources are never used
            self.assertTrue(lines[1].startswith(os.path.join(td, 'dl') + ' ::'))   # downloaded into the bundle dir

    def test_no_keyring_no_download(self):
        with tempfile.TemporaryDirectory() as td, mock.patch('os.path.isfile', return_value=False):
            with self.assertRaisesRegex(SystemExit, 'keyring'):
                firmware.apt_download(td, td, ['x'], 'bookworm', 'http://m', os.path.join(td, 'dl'))


# ------------------------------------------------------------------------------------------------ install side
def entry(name, file, data, patterns, version='1.0', drivers=None):
    d = dict(name=name, version=version, file=file, size=len(data), sha256=hashlib.sha256(data).hexdigest(), patterns=patterns)
    if drivers is not None:
        d['drivers'] = drivers
    return d


class Matching(unittest.TestCase):
    def test_match(self):
        pk = [entry('firmware-realtek', 'fw00.deb', b'x', [R8169, R8152]), entry('firmware-misc-nonfree', 'fw01.deb', b'y', [MT76])]
        here = {'pci:v000010ECd00008168sv00001043sd00008677bc02sc00i00', 'pci:v00008086d0000100Esv00000000sd00000000bc02sc00i00', 'acpi:PNP0C0A:'}
        hits = engine.match_firmware(pk, here)
        self.assertEqual([(e['name'], a) for e, a in hits], [('firmware-realtek', 'pci:v000010ECd00008168sv00001043sd00008677bc02sc00i00')])
        both = here | {'usb:v0E8Dp7612d0100dcEFdsc02dp01icFFisc00ip00in00', 'usb:v0BDAp8153d3000dc00dsc00dp00ic09isc00ip00in00'}
        self.assertEqual([e['name'] for e, _ in engine.match_firmware(pk, both)], ['firmware-realtek', 'firmware-misc-nonfree'])

    def test_match_drivers_picks_only_matching_modules(self):
        pk = [
            entry('firmware-realtek', 'fw00.deb', b'x', [R8169, R8152], drivers={'r8169': [R8169], 'r8152': [R8152]}),
            entry('firmware-misc-nonfree', 'fw01.deb', b'y', [MT76], drivers={'mt76x2u': [MT76]}),
        ]
        here = {'pci:v000010ECd00008168sv00001043sd00008677bc02sc00i00'}
        self.assertEqual(engine.match_drivers(pk, here), ['r8169'])
        both = here | {'usb:v0E8Dp7612d0100dcEFdsc02dp01icFFisc00ip00in00'}
        self.assertEqual(engine.match_drivers(pk, both), ['mt76x2u', 'r8169'])

    def test_no_adapter_no_match(self):
        pk = [entry('firmware-realtek', 'fw00.deb', b'x', [R8169])]
        self.assertEqual(engine.match_firmware(pk, set()), [])
        self.assertEqual(engine.match_firmware(pk, {'pci:v00008086d0000100Esv00000000sd00000000bc02sc00i00'}), [])
        self.assertEqual(engine.match_firmware(pk, {'pci:v000010ecd00008168sv00001043sd00008677bc02sc00i00'}), [])   # hex digits are upper case in sysfs

    def test_hw_modaliases_reads_every_modalias_file(self):
        with tempfile.TemporaryDirectory() as td:
            for rel, v in (('pci0000:00/0000:00:1f.6/modalias', 'pci:v00008086d00001570\n'), ('usb1/1-1/1-1:1.0/modalias', 'usb:v0BDAp8153\n'),
                           ('virtual/x/modalias', '\n'), ('virtual/y/other', 'zzz\n')):
                p = Path(td, rel)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(v)
            self.assertEqual(engine.hw_modaliases(td), {'pci:v00008086d00001570', 'usb:v0BDAp8153'})


class Manifest(unittest.TestCase):
    def load(self, doc):
        with tempfile.TemporaryDirectory() as td:
            Path(td, 'ouatos/firmware').mkdir(parents=True)
            if doc is not None:
                Path(td, 'ouatos/firmware/firmware.json').write_text(doc if isinstance(doc, str) else json.dumps(doc))
            return engine.load_firmware_manifest(td)

    def test_good_and_bad_entries(self):
        good = entry('firmware-realtek', 'fw00.deb', b'x', [R8169])
        good_drv = entry('firmware-realtek', 'fw00.deb', b'x', [R8169], drivers={'r8169': [R8169]})
        bad = [dict(good, name='../evil'), dict(good, file='../../etc/passwd'), dict(good, file='fw.deb;rm'), dict(good, sha256='zz'),
               dict(good, size=0), dict(good, size='5'), dict(good, patterns='pci:*'), dict(good, patterns=[1]), dict(good, version='1 2'),
               dict(good, drivers='r8169'), dict(good, drivers={'../evil': [R8169]}), dict(good, drivers={'r8169': 'pci:*'}),
               dict(good, drivers={'r8169': [1]}), 'x', None]
        got = self.load({'version': 1, 'packages': bad + [good, good_drv]})
        self.assertEqual(got, [good, good_drv])

    def test_absent_or_broken_means_nothing(self):
        self.assertEqual(self.load(None), [])
        self.assertEqual(self.load('{not json'), [])
        self.assertEqual(self.load([1, 2]), [])
        self.assertEqual(self.load({'packages': 'x'}), [])


class FakeChroot:
    """Stands in for engine.Chroot: records commands; what dpkg-query / dpkg report is set by the test."""

    def __init__(self, target, installed=None, dpkg_rc=0):
        self.target, self.installed, self.dpkg_rc = target, installed or {}, dpkg_rc
        self.cmds, self.staged_when_installed = [], []

    def run(self, cmd, **kw):
        self.cmds.append(list(cmd))
        if cmd[0].endswith('dpkg-query'):
            v = self.installed.get(cmd[-1])
            return types.SimpleNamespace(returncode=0 if v else 1, output=('ii  ' + v) if v else 'dpkg-query: no packages found')
        if cmd[0].endswith('dpkg') and cmd[1] == '--compare-versions':
            a, b = cmd[2], cmd[4]
            return types.SimpleNamespace(returncode=0 if a >= b else 1, output='')
        if cmd[0].endswith('dpkg') and cmd[1] == '-i':
            self.staged_when_installed = [os.path.exists(self.target + p) for p in cmd[3:]]
            return types.SimpleNamespace(returncode=self.dpkg_rc, output='')
        return types.SimpleNamespace(returncode=0, output='')


class InstallFirmware(unittest.TestCase):
    DEBS = {'fw00.deb': b'realtek deb bytes', 'fw01.deb': b'mediatek deb bytes' * 1000}

    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.med = os.path.join(self.td, 'media')
        self.tgt = os.path.join(self.td, 'target')
        Path(self.med, 'ouatos/firmware').mkdir(parents=True)
        Path(self.tgt, 'etc/modules-load.d').mkdir(parents=True)
        Path(self.tgt, 'tmp').mkdir(parents=True)
        Path(self.tgt, 'usr/bin').mkdir(parents=True)
        Path(self.tgt, 'usr/bin/dpkg').write_text('')
        for f, d in self.DEBS.items():
            Path(self.med, 'ouatos/firmware', f).write_bytes(d)
        self.pk = [entry('firmware-realtek', 'fw00.deb', self.DEBS['fw00.deb'], [R8169, R8152], '20230210-5',
                         drivers={'r8169': [R8169], 'r8152': [R8152]}),
                   entry('firmware-misc-nonfree', 'fw01.deb', self.DEBS['fw01.deb'], [MT76], '20230210-5',
                         drivers={'mt76x2u': [MT76]})]
        self.write_manifest(self.pk)

    def write_manifest(self, pk):
        Path(self.med, 'ouatos/firmware/firmware.json').write_text(json.dumps({'version': 1, 'packages': pk}))

    def run_install(self, aliases, **chroot_kw):
        job = object.__new__(engine.Installer)
        job.env = types.SimpleNamespace(target=self.tgt, media=engine.as_media(self.med), modaliases=lambda: set(aliases))
        job._progress = lambda *a: None
        job.ch = FakeChroot(self.tgt, **chroot_kw)
        with mock.patch.object(engine, 'log') as lg:
            job.install_network_firmware()
        return job.ch, ' | '.join(str(c.args[0]) for c in lg.call_args_list)

    REALTEK = 'pci:v000010ECd00008168sv00001043sd00008677bc02sc00i00'
    MT = 'usb:v0E8Dp7612d0100dcEFdsc02dp01icFFisc00ip00in00'

    def installed_args(self, ch):
        return [c for c in ch.cmds if c[:2] == ['/usr/bin/dpkg', '-i']]

    def modules_load_lines(self):
        p = Path(self.tgt, 'etc/modules-load.d/ouatos-network.conf')
        if not p.exists():
            return None
        return [l for l in p.read_text().splitlines() if l and not l.startswith('#')]

    def test_installs_only_the_packages_for_adapters_that_are_there(self):
        ch, log = self.run_install({self.REALTEK, 'acpi:PNP0C0A:'})
        inst = self.installed_args(ch)
        self.assertEqual(inst, [['/usr/bin/dpkg', '-i', '--', '/tmp/ouatos-fw-fw00.deb']])
        self.assertEqual(ch.staged_when_installed, [True])                 # the file was in the target when dpkg ran
        self.assertEqual(os.listdir(self.tgt + '/tmp'), [])                 # ... and is gone afterwards
        self.assertEqual(self.modules_load_lines(), ['r8169'])              # only r8169 matched, not r8152 or mt76x2u
        self.assertIn('firmware-realtek', log)
        self.assertNotIn('firmware-misc-nonfree', log)

    def test_several_adapters_install_several_packages_in_one_dpkg_call(self):
        ch, _ = self.run_install({self.REALTEK, self.MT})
        self.assertEqual(self.installed_args(ch), [['/usr/bin/dpkg', '-i', '--', '/tmp/ouatos-fw-fw00.deb', '/tmp/ouatos-fw-fw01.deb']])
        self.assertEqual(ch.staged_when_installed, [True, True])
        self.assertEqual(os.listdir(self.tgt + '/tmp'), [])
        self.assertEqual(self.modules_load_lines(), ['mt76x2u', 'r8169'])

    def test_no_matching_adapter_does_nothing_at_all(self):
        ch, log = self.run_install({'pci:v00008086d0000100Esv00000000sd00000000bc02sc00i00'})
        self.assertEqual(ch.cmds, [])
        self.assertEqual(os.listdir(self.tgt + '/tmp'), [])
        self.assertIsNone(self.modules_load_lines())
        self.assertIn('no adapter', log)

    def test_no_bundle_on_the_medium_does_nothing(self):
        os.unlink(self.med + '/ouatos/firmware/firmware.json')
        ch, log = self.run_install({self.REALTEK})
        self.assertEqual(ch.cmds, [])
        self.assertIn('none on the medium', log)

    def test_damaged_package_is_not_installed_and_does_not_stop_the_installation(self):
        Path(self.med, 'ouatos/firmware/fw00.deb').write_bytes(b'realtek deb bytez')    # same size, other content
        ch, log = self.run_install({self.REALTEK})
        self.assertEqual(self.installed_args(ch), [])
        self.assertEqual(os.listdir(self.tgt + '/tmp'), [])
        self.assertIn('damaged', log)

    def test_truncated_and_oversized_files_are_refused(self):
        for data in (b'short', self.DEBS['fw00.deb'] + b'extra'):
            Path(self.med, 'ouatos/firmware/fw00.deb').write_bytes(data)
            ch, _ = self.run_install({self.REALTEK})
            self.assertEqual(self.installed_args(ch), [])
            self.assertEqual(os.listdir(self.tgt + '/tmp'), [])

    def test_dpkg_failure_is_tolerated_and_dpkg_is_asked_to_finish(self):
        ch, log = self.run_install({self.REALTEK}, dpkg_rc=1)
        self.assertIn(['/usr/bin/dpkg', '--configure', '-a'], ch.cmds)
        self.assertEqual(os.listdir(self.tgt + '/tmp'), [])
        self.assertIsNone(self.modules_load_lines())
        self.assertIn('WARNING', log)

    def test_never_downgrades(self):
        ch, log = self.run_install({self.REALTEK}, installed={'firmware-realtek': '20240101-1'})
        self.assertEqual(self.installed_args(ch), [])
        self.assertEqual(self.modules_load_lines(), ['r8169'])              # already-installed firmware still adds matched driver
        self.assertIn('already installed', log)
        ch, _ = self.run_install({self.REALTEK}, installed={'firmware-realtek': '20200101-1'})
        self.assertEqual(len(self.installed_args(ch)), 1)
        self.assertEqual(self.modules_load_lines(), ['r8169'])

    def test_target_without_dpkg(self):
        os.unlink(self.tgt + '/usr/bin/dpkg')
        ch, log = self.run_install({self.REALTEK})
        self.assertEqual(ch.cmds, [])
        self.assertIn('no dpkg', log)

    def test_an_unexpected_error_never_propagates(self):
        job = object.__new__(engine.Installer)
        job.env = types.SimpleNamespace(target=self.tgt, media=engine.as_media(self.med),
                                        modaliases=mock.Mock(side_effect=RuntimeError('sysfs exploded')))
        job._progress, job.ch = (lambda *a: None), FakeChroot(self.tgt)
        with mock.patch.object(engine, 'log') as lg:
            job.install_network_firmware()
        self.assertIn('sysfs exploded', str(lg.call_args_list))

    def test_installer_rules_hold_no_mkdir_chown_chmod(self):
        touched = []
        spy = lambda n: (lambda *a, **k: touched.append(n))
        with mock.patch.object(os, 'chown', spy('chown')), mock.patch.object(os, 'lchown', spy('lchown')), \
             mock.patch.object(os, 'chmod', spy('chmod')), mock.patch.object(os, 'mkdir', spy('mkdir')), \
             mock.patch.object(os, 'makedirs', spy('makedirs')):
            ch, _ = self.run_install({self.REALTEK, self.MT})
        self.assertEqual(touched, [])
        self.assertEqual(len(self.installed_args(ch)), 1)

    def test_a_staging_name_that_is_a_symlink_to_the_host_is_replaced_not_followed(self):
        victim = Path(self.td, 'host-file')
        victim.write_text('do not touch')
        os.symlink(str(victim), self.tgt + '/tmp/ouatos-fw-fw00.deb')
        self.run_install({self.REALTEK})
        self.assertEqual(victim.read_text(), 'do not touch')

    def test_modules_load_symlink_is_replaced_not_followed(self):
        victim = Path(self.td, 'host-modules')
        victim.write_text('do not touch')
        os.symlink(str(victim), self.tgt + '/etc/modules-load.d/ouatos-network.conf')
        self.run_install({self.REALTEK})
        self.assertEqual(victim.read_text(), 'do not touch')
        self.assertEqual(self.modules_load_lines(), ['r8169'])

    def test_missing_modules_load_dir_warns_without_creating_it(self):
        shutil.rmtree(self.tgt + '/etc/modules-load.d')
        ch, log = self.run_install({self.REALTEK})
        self.assertEqual(len(self.installed_args(ch)), 1)
        self.assertFalse(os.path.exists(self.tgt + '/etc/modules-load.d'))
        self.assertIn('WARNING: /etc/modules-load.d is missing', log)

    def test_the_default_hook_reads_sysfs_and_a_test_hook_replaces_it(self):
        self.assertIs(engine.Env(media=self.med).modaliases, engine.hw_modaliases)
        fixed = lambda: {'x'}
        self.assertIs(engine.Env(media=self.med, modaliases=fixed).modaliases, fixed)

    def test_step_configure_stays_quiet_without_media(self):
        job = object.__new__(engine.Installer)
        job.env = types.SimpleNamespace(target=self.tgt)                    # as in tests/test_policy.py: no media attribute
        job.install_network_firmware()


# ------------------------------------------------------------------------------------------------ the medium
class OnTheIso(unittest.TestCase):
    """The bundle written the way build_iso.py writes it can be read back by the installer's raw ISO reader."""

    def test_round_trip_through_a_real_iso_image(self):
        with tempfile.TemporaryDirectory() as td:
            data = os.urandom(300000)
            pk = [entry('firmware-realtek', 'fw00.deb', data, [R8169])]
            iso = isowriter.ISO('ouatos_install', mtime=1700000000)
            iso.add_file('/ouatos/rootfs.tzst', data=b'payload')
            iso.add_file('/ouatos/firmware/fw00.deb', data=data)
            iso.add_file('/ouatos/firmware/firmware.json', data=json.dumps({'version': 1, 'packages': pk}).encode())
            out = os.path.join(td, 'x.iso')
            iso.build(out, hybrid_mbr=False)
            m = media.RawMedia(out)
            self.assertEqual(engine.load_firmware_manifest(m), pk)
            with m.open_file('firmware/fw00.deb') as f:
                self.assertEqual(f.read(), data)
            with self.assertRaises(media.MediaError):
                m.open_file('firmware/missing.deb')
            for bad in ('../etc/passwd', '/etc/passwd', 'firmware//x', 'a b', ''):
                with self.assertRaises(media.MediaError):
                    m.open_file(bad)

    def test_mounted_media(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, 'ouatos/firmware').mkdir(parents=True)
            Path(td, 'ouatos/firmware/fw00.deb').write_bytes(b'abc')
            m = media.MountedMedia(td)
            with m.open_file('firmware/fw00.deb') as f:
                self.assertEqual(f.read(), b'abc')
            with self.assertRaises(media.MediaError):
                m.open_file('../x')
            with self.assertRaises(media.MediaError):
                m.open_file('firmware/nothing.deb')


class CommandLine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('build_iso', ROOT / 'build_iso.py')
        cls.b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.b)

    def test_defaults(self):
        a = self.b.parse_args(['rootfs.tar.zst'])
        self.assertEqual((a.rootfs, a.output, a.work, a.no_firmware, a.firmware_dir, a.firmware_suite),
                         ('rootfs.tar.zst', None, '/tmp/ouatos-build', False, None, None))
        self.assertEqual(a.firmware_pkgs.split(','), firmware.DEFAULT_PACKAGES)
        self.assertEqual(a.firmware_mirror, firmware.DEFAULT_MIRROR)

    def test_options_in_any_position(self):
        a = self.b.parse_args(['--work', '/w', 'r.tzst', '--firmware-suite', 'trixie', 'out.iso', '--no-firmware',
                               '--firmware-dir', '/debs', '--firmware-pkgs', 'firmware-realtek,firmware-iwlwifi'])
        self.assertEqual((a.rootfs, a.output, a.work, a.no_firmware, a.firmware_dir, a.firmware_suite, a.firmware_pkgs),
                         ('r.tzst', 'out.iso', '/w', True, '/debs', 'trixie', 'firmware-realtek,firmware-iwlwifi'))

    def test_wrong_usage_exits(self):
        for argv in ([], ['a', 'b', 'c']):
            with self.assertRaises(SystemExit), mock.patch('sys.stderr'):
                self.b.parse_args(argv)


if __name__ == '__main__':
    unittest.main()

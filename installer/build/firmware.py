"""Network firmware bundle: fetched from Debian's non-free-firmware archive at build time, matched to hardware at install time.

Build time (build_iso.py)
    1. The firmware-* packages named in DEFAULT_PACKAGES are fetched with `apt-get download` from the
       `non-free-firmware` component of the Debian suite the OS image is built on (or taken from a directory of
       .deb files that you downloaded yourself: --firmware-dir).
    2. Nothing is hard-coded about which card needs which package.  The table is derived from the image's own kernel:
       for every network driver (kernel/drivers/net/**) the firmware files it asks for (MODULE_FIRMWARE, read from the
       module's .modinfo, including the modules it depends on) are looked up in the packages' file lists, and the
       driver's PCI / USB / SDIO device-ID patterns from modules.alias are recorded per driver and per package.
    3. The .deb files and the table (firmware.json) go to /ouatos/firmware/ on the ISO.

Install time (engine.Installer.install_network_firmware)
    The modalias of every device the kernel has found is matched against the patterns; the packages that match are
    installed into the new system with dpkg, and the matched driver modules are written to /etc/modules-load.d/ so
    systemd-modules-load loads them on every boot.  If no device matches, nothing is done.
"""
import bz2
import gzip
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import tarfile

# Packages from Debian's non-free-firmware component that carry network-adapter firmware.  Wired: Realtek, Broadcom
# NetXtreme (bnx2/bnx2x), QLogic, Netronome.  Wireless: Intel, Atheros/Qualcomm, Broadcom, and MediaTek/Ralink et al.
# (firmware-misc-nonfree also has Broadcom tigon for tg3).  Packages whose files no network driver of the image's
# kernel asks for are left out of the ISO automatically.
DEFAULT_PACKAGES = ['firmware-realtek', 'firmware-iwlwifi', 'firmware-atheros', 'firmware-brcm80211', 'firmware-bnx2',
                    'firmware-bnx2x', 'firmware-qlogic', 'firmware-netronome', 'firmware-misc-nonfree']
DEFAULT_MIRROR = 'http://deb.debian.org/debian'
COMPONENT = 'non-free-firmware'
KEYRING = 'usr/share/keyrings/debian-archive-keyring.gpg'
NET_MODULE_DIRS = ('kernel/drivers/net/',)                 # what counts as a network adapter driver
MANIFEST_NAME = 'firmware.json'
MANIFEST_VERSION = 1

# Only patterns that name one device (vendor AND product) are used: a vendor-wide or class-wide pattern would install
# the package on every machine with, say, any Intel device.
_USABLE = (re.compile(r'pci:v[0-9A-F]{8}d[0-9A-F]{8}'),
           re.compile(r'usb:v[0-9A-F]{4}p[0-9A-F]{4}'),
           re.compile(r'sdio:c(?:\*|[0-9A-F]{2})v[0-9A-F]{4}d[0-9A-F]{4}'))


def log(*a):
    print('  ', *a, flush=True)


# ---------------------------------------------------------------------------------- decompression
def decompress(name, data):
    if name.endswith('.xz'):
        return lzma.decompress(data)
    if name.endswith('.gz'):
        return gzip.decompress(data)
    if name.endswith('.bz2'):
        return bz2.decompress(data)
    if name.endswith('.zst'):
        r = subprocess.run(['zstd', '-dc'], input=data, capture_output=True)
        if r.returncode:
            raise SystemExit('cannot decompress %s: install the zstd tool on the build host' % name)
        return r.stdout
    return data


# ---------------------------------------------------------------------------------- .deb files
def _ar_members(path):
    with open(path, 'rb') as f:
        if f.read(8) != b'!<arch>\n':
            raise SystemExit('%s is not a .deb file' % path)
        while True:
            hdr = f.read(60)
            if len(hdr) < 60:
                return
            name, size = hdr[:16].decode().strip().rstrip('/'), int(hdr[48:58])
            yield name, f.read(size)
            if size % 2:
                f.read(1)


class Deb:
    """What the build needs to know about one .deb: control fields, the firmware files it installs, its copyright."""

    def __init__(self, path):
        self.path = path
        self.control, self.firmware, self.copyright = {}, set(), None
        for name, data in _ar_members(path):
            if name.startswith('control.tar'):
                with tarfile.open(fileobj=io.BytesIO(decompress(name, data))) as tf:
                    for m in tf:
                        if os.path.basename(m.name) == 'control' and m.isreg():
                            self.control = self._parse_control(tf.extractfile(m).read().decode('utf-8', 'replace'))
            elif name.startswith('data.tar'):
                with tarfile.open(fileobj=io.BytesIO(decompress(name, data))) as tf:
                    for m in tf:
                        n = m.name[2:] if m.name.startswith('./') else m.name
                        mm = re.fullmatch(r'(?:usr/)?lib/firmware/(.+)', n)
                        if mm and not m.isdir():
                            self.firmware.add(norm_fw(mm.group(1)))
                        elif re.fullmatch(r'usr/share/doc/[^/]+/copyright', n) and m.isreg():
                            self.copyright = tf.extractfile(m).read()
        if not self.control.get('Package'):
            raise SystemExit('%s has no control file' % path)
        self.name, self.version = self.control['Package'], self.control.get('Version', '')

    @staticmethod
    def _parse_control(text):
        d, key = {}, None
        for line in text.splitlines():
            if line[:1] in ' \t' and key:
                d[key] += '\n' + line.strip()
            elif ':' in line:
                key, _, v = line.partition(':')
                d[key] = v.strip()
        return d

    def depends(self):
        """Package names this .deb needs (first alternative of each entry)."""
        out = []
        for part in self.control.get('Depends', '').split(','):
            n = re.match(r'\s*([a-z0-9][a-z0-9+.-]*)', part.split('|')[0])
            if n:
                out.append(n.group(1))
        return out


def norm_fw(name):
    """Firmware file name without a compression suffix (a package may ship foo.bin.zst for a module asking for foo.bin)."""
    return re.sub(r'\.(zst|xz|gz)$', '', name)


# ---------------------------------------------------------------------------------- kernel modules
def modinfo_values(blob, key):
    """Values of `key` in the .modinfo section of an ELF64 little-endian kernel module."""
    if blob[:4] != b'\x7fELF' or blob[4] != 2 or blob[5] != 1:
        raise ValueError('not an ELF64 little-endian file')
    shoff, = struct.unpack_from('<Q', blob, 0x28)
    shentsize, shnum, shstrndx = struct.unpack_from('<HHH', blob, 0x3A)

    def section(i):
        return struct.unpack_from('<IIQQQQ', blob, shoff + i * shentsize)       # name, type, flags, addr, offset, size

    stroff = section(shstrndx)[4]
    for i in range(shnum):
        nm, _, _, _, off, size = section(i)
        end = blob.index(b'\0', stroff + nm)
        if blob[stroff + nm:end] == b'.modinfo':
            prefix = key.encode() + b'='
            return [e[len(prefix):].decode('utf-8', 'replace') for e in blob[off:off + size].split(b'\0')
                    if e.startswith(prefix)]
    return []


def modname(path):
    return re.sub(r'\.ko(\.\w+)?$', '', os.path.basename(path)).replace('-', '_')


def usable_pattern(p):
    return any(r.match(p) for r in _USABLE)


class KernelNet:
    """The image kernel's network drivers: device-ID patterns and firmware wanted (module + everything it depends on)."""

    def __init__(self, rootfs, kver, module_dirs=NET_MODULE_DIRS):
        self.base = os.path.join(rootfs, 'usr/lib/modules', kver)
        self.dep, self.aliases, self._own = {}, {}, {}
        with open(os.path.join(self.base, 'modules.dep')) as f:
            for line in f:
                k, _, v = line.strip().partition(':')
                self.dep[k] = v.split()
        with open(os.path.join(self.base, 'modules.alias')) as f:
            for line in f:
                p = line.split()
                if len(p) == 3 and p[0] == 'alias':
                    self.aliases.setdefault(p[2].replace('-', '_'), []).append(p[1])
        self.net = sorted(k for k in self.dep if k.startswith(module_dirs))

    def _own_firmware(self, key):
        if key not in self._own:
            path = os.path.join(self.base, key)
            try:
                with open(path, 'rb') as f:
                    blob = decompress(path, f.read())
                self._own[key] = {norm_fw(x) for x in modinfo_values(blob, 'firmware')}
            except (OSError, ValueError, EOFError, lzma.LZMAError, struct.error):
                self._own[key] = set()                      # unreadable module: it asks for nothing we can see
        return self._own[key]

    def firmware(self, key):
        """Firmware names the module `key` and the modules it depends on ask for."""
        out = set()
        for k in [key] + self.dep.get(key, []):
            out |= self._own_firmware(k)
        return out

    def driver_patterns_for(self, firmware_files):
        """({driver: sorted device-ID patterns}, dropped patterns) for network drivers that ask for these files."""
        by_driver, dropped = {}, 0
        for key in self.net:
            name = modname(key)
            alias = self.aliases.get(name, [])
            if not alias:
                continue
            want = self.firmware(key)
            if not (want & firmware_files):
                continue
            good = [a for a in alias if usable_pattern(a)]
            dropped += len(alias) - len(good)
            if good:
                by_driver.setdefault(name, set()).update(good)
        return {name: sorted(pats) for name, pats in sorted(by_driver.items())}, dropped

    def patterns_for(self, firmware_files):
        """({device-ID patterns of the network drivers that ask for any of these files}, drivers, dropped patterns)."""
        by_driver, dropped = self.driver_patterns_for(firmware_files)
        pats = sorted({p for ps in by_driver.values() for p in ps})
        return pats, sorted(by_driver), dropped


# ---------------------------------------------------------------------------------- fetching
def detect_suite(rootfs):
    """Debian suite the image is built on: from its apt sources, else VERSION_CODENAME of its os-release."""
    def strip(s):
        s = re.sub(r'-(updates|security|backports|proposed-updates)$', '', s)
        return s if s and not any(c in s for c in '$/') else None

    files = []
    for d, ext in (('etc/apt', ('sources.list',)), ('etc/apt/sources.list.d', ('.list', '.sources'))):
        p = os.path.join(rootfs, d)
        if d == 'etc/apt':
            files += [os.path.join(p, e) for e in ext]
        elif os.path.isdir(p):
            files += [os.path.join(p, e) for e in sorted(os.listdir(p)) if e.endswith(ext)]
    for fn in files:
        try:
            with open(fn, errors='replace') as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            m = re.match(r'Suites:\s*(\S+)', line)
            if m and strip(m.group(1)):
                return strip(m.group(1))
            m = re.match(r'deb\s+(?:\[[^\]]*\]\s*)?\S+\s+(\S+)', line)
            if m and strip(m.group(1)):
                return strip(m.group(1))
    try:
        with open(os.path.join(rootfs, 'usr/lib/os-release')) as f:
            for line in f:
                m = re.match(r'VERSION_CODENAME="?([\w.-]+)"?', line.strip())
                if m:
                    return m.group(1)
    except OSError:
        pass
    return None


def apt_download(rootfs, work, names, suite, mirror, dest):
    """`apt-get download` from the non-free-firmware component of `suite`, with signature checking, in private apt dirs."""
    keyring = next((p for p in (os.path.join(rootfs, KEYRING), '/' + KEYRING) if os.path.isfile(p)), None)
    if not keyring:
        raise SystemExit('no debian-archive-keyring.gpg (in the image or on the build host) to verify the firmware '
                         'packages; install debian-archive-keyring, or pass --firmware-dir with .deb files you fetched')
    base = os.path.join(work, 'apt')
    shutil.rmtree(base, ignore_errors=True)
    for d in ('state/lists/partial', 'cache/archives/partial'):
        os.makedirs(os.path.join(base, d))
    open(os.path.join(base, 'status'), 'w').close()
    with open(os.path.join(base, 'sources.list'), 'w') as f:
        f.write('deb [arch=amd64 signed-by=%s] %s %s %s\n' % (keyring, mirror, suite, COMPONENT))
    opt = ['-o', 'Dir::Etc::sourcelist=' + os.path.join(base, 'sources.list'), '-o', 'Dir::Etc::sourceparts=/dev/null',
           '-o', 'Dir::State=' + os.path.join(base, 'state'), '-o', 'Dir::State::status=' + os.path.join(base, 'status'),
           '-o', 'Dir::Cache=' + os.path.join(base, 'cache'), '-o', 'APT::Architecture=amd64',
           '-o', 'Debug::NoLocking=true', '-o', 'APT::Sandbox::User=root']
    shutil.rmtree(dest, ignore_errors=True)                      # no .deb files left over from an earlier build
    os.makedirs(dest)
    for cmd, cwd in ((['apt-get'] + opt + ['update'], base), (['apt-get'] + opt + ['download'] + list(names), dest)):
        r = subprocess.run(cmd, cwd=cwd)
        if r.returncode:
            raise SystemExit('command failed: %s\n(is %s/dists/%s/%s reachable, and are all of these packages in it: %s?)'
                             % (' '.join(cmd[:1] + cmd[-1:]), mirror, suite, COMPONENT, ' '.join(names)))
    return sorted(os.path.join(dest, f) for f in os.listdir(dest) if f.endswith('.deb'))


def local_debs(directory, names):
    found = [os.path.join(directory, f) for f in sorted(os.listdir(directory)) if f.endswith('.deb')]
    return [p for p in found if Deb(p).name in names]


# ---------------------------------------------------------------------------------- the bundle
def build_bundle(rootfs, kver, out_dir, licenses_dir, work, names=None, suite=None, mirror=DEFAULT_MIRROR, deb_dir=None):
    """Writes fwNN.deb files + firmware.json into out_dir; returns the manifest packages (a list of dicts)."""
    names = list(names or DEFAULT_PACKAGES)
    if deb_dir:
        debs = local_debs(deb_dir, set(names))
        log('using the .deb files in %s' % deb_dir)
    else:
        suite = suite or detect_suite(rootfs)
        if not suite:
            raise SystemExit('cannot tell which Debian suite the image is based on; pass --firmware-suite (e.g. bookworm)')
        log('fetching %d packages from %s %s %s' % (len(names), mirror, suite, COMPONENT))
        debs = apt_download(rootfs, work, names, suite, mirror, os.path.join(work, 'firmware-debs'))
    parsed = {}
    for p in debs:
        d = Deb(p)
        if d.name in names:
            parsed[d.name] = d
    missing = [n for n in names if n not in parsed]
    if missing:
        raise SystemExit('firmware packages not found: %s' % ' '.join(missing))

    kn = KernelNet(rootfs, kver)
    log('kernel %s: %d network drivers' % (kver, len(kn.net)))
    installed = _installed_packages(rootfs)
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(licenses_dir, exist_ok=True)
    manifest = []
    for n in names:
        d = parsed[n]
        by_driver, dropped = kn.driver_patterns_for(d.firmware)
        pats = sorted({p for ps in by_driver.values() for p in ps})
        drivers = sorted(by_driver)
        if not pats:
            log('%-22s %s: no network driver of this kernel uses its files; left out' % (n, d.version))
            continue
        for dep in d.depends():
            if dep not in installed and dep not in parsed:
                print('\n   *** WARNING: %s depends on %s, which is neither in the image nor in the bundle\n' % (n, dep))
        fn = 'fw%02d.deb' % len(manifest)                      # ISO-safe name; the real name is in the manifest
        shutil.copyfile(d.path, os.path.join(out_dir, fn))
        with open(d.path, 'rb') as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        manifest.append(dict(name=n, version=d.version, file=fn, size=os.path.getsize(d.path),
                             sha256=sha, patterns=pats, drivers=by_driver))
        if d.copyright:
            with open(os.path.join(licenses_dir, '%s.txt' % n), 'wb') as f:
                f.write(d.copyright)
        log('%-22s %s: %d device patterns from %d drivers (%s%s)' % (
            n, d.version, len(pats), len(drivers), ', '.join(drivers[:4]) + (', ...' if len(drivers) > 4 else ''),
            '; %d broader patterns ignored' % dropped if dropped else ''))
    if not manifest:
        raise SystemExit('none of the firmware packages matches a network driver of kernel %s' % kver)
    with open(os.path.join(out_dir, MANIFEST_NAME), 'w') as f:
        json.dump(dict(version=MANIFEST_VERSION, kernel=kver, packages=manifest), f, separators=(',', ':'))
    return manifest


def _installed_packages(rootfs):
    try:
        with open(os.path.join(rootfs, 'var/lib/dpkg/status'), errors='replace') as f:
            return set(re.findall(r'(?m)^Package: (\S+)', f.read()))
    except OSError:
        return set()

"""ouatos installer engine (no UI code in here).

Everything the installer does to a machine lives in this module so it can be
driven by the graphical front-end, the text fallback, or the test-suite.
"""
import ctypes
import errno
import fcntl
import fnmatch
import glob
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import uuid

import diskmgr
import fatfs
import media as _media
import policy

BRAND = 'ouatos'                      # the system name is ALWAYS written in lowercase
ISO_LABEL = 'ouatos_install'
LOG_FILE = '/tmp/ouatos-install.log'
MiB, GiB = 1 << 20, 1 << 30

# ---------------------------------------------------------------------------
# logging / process helpers
# ---------------------------------------------------------------------------
_log_lock = threading.Lock()


def log(msg):
    line = '[%s] %s\n' % (time.strftime('%H:%M:%S'), msg)
    with _log_lock:
        try:
            with open(LOG_FILE, 'a') as f:
                f.write(line)
        except OSError:
            pass


class InstallError(Exception):
    """An error whose `args[0]` is safe to show to the user."""

    def __init__(self, msg, detail=''):
        super().__init__(msg)
        self.detail = detail


class ZstdError(Exception):
    pass


class _ZstdInBuffer(ctypes.Structure):
    _fields_ = [('src', ctypes.c_void_p), ('size', ctypes.c_size_t), ('pos', ctypes.c_size_t)]


class _ZstdOutBuffer(ctypes.Structure):
    _fields_ = [('dst', ctypes.c_void_p), ('size', ctypes.c_size_t), ('pos', ctypes.c_size_t)]


_zstd_lib = None


def _libzstd():
    global _zstd_lib
    if _zstd_lib is not None:
        return _zstd_lib
    lib = ctypes.CDLL('libzstd.so.1')
    lib.ZSTD_createDStream.restype = ctypes.c_void_p
    lib.ZSTD_freeDStream.argtypes = [ctypes.c_void_p]
    lib.ZSTD_freeDStream.restype = ctypes.c_size_t
    lib.ZSTD_DStreamInSize.restype = ctypes.c_size_t
    lib.ZSTD_DStreamOutSize.restype = ctypes.c_size_t
    lib.ZSTD_decompressStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ZstdOutBuffer), ctypes.POINTER(_ZstdInBuffer)]
    lib.ZSTD_decompressStream.restype = ctypes.c_size_t
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint
    lib.ZSTD_getErrorName.argtypes = [ctypes.c_size_t]
    lib.ZSTD_getErrorName.restype = ctypes.c_char_p
    lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
    lib.ZSTD_compressBound.restype = ctypes.c_size_t
    lib.ZSTD_compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    lib.ZSTD_compress.restype = ctypes.c_size_t
    _zstd_lib = lib
    return lib


def zstd_compress(data, level=3):
    """Compress bytes into a zstd frame using libzstd."""
    lib = _libzstd()
    raw = bytes(data)
    cap = lib.ZSTD_compressBound(len(raw))
    dst = ctypes.create_string_buffer(cap)
    src = ctypes.create_string_buffer(raw, len(raw))
    n = lib.ZSTD_compress(dst, cap, src, len(raw), level)
    if lib.ZSTD_isError(n):
        raise ZstdError('zstd compression error: %s' % lib.ZSTD_getErrorName(n).decode('utf-8', 'replace'))
    return dst.raw[:n]


class _ZstdStream(io.RawIOBase):
    """Streaming zstd decompressor backed by libzstd.so.1."""

    def __init__(self, fp, own_fp):
        self._fp = fp
        self._own_fp = own_fp
        self._lib = _libzstd()
        self._dstream = self._lib.ZSTD_createDStream()
        if not self._dstream:
            raise ZstdError('ZSTD_createDStream failed')
        self._in_size = self._lib.ZSTD_DStreamInSize()
        self._out_size = self._lib.ZSTD_DStreamOutSize()
        self._in_mem = ctypes.create_string_buffer(self._in_size)
        self._out_mem = ctypes.create_string_buffer(self._out_size)
        self._in_ptr = ctypes.addressof(self._in_mem)
        self._out_ptr = ctypes.addressof(self._out_mem)
        self._in_buf = _ZstdInBuffer(self._in_ptr, 0, 0)
        self._pending = b''
        self._eof = False
        self._last_ret = 0

    def readable(self):
        return True

    def readinto(self, b):
        if self.closed:
            raise ValueError('I/O operation on closed file')
        n = len(b)
        if n == 0:
            return 0
        while not self._pending:
            if self._in_buf.pos == self._in_buf.size:
                if self._eof:
                    if self._last_ret != 0:
                        raise EOFError('Compressed file ended before the end-of-stream marker was reached')
                    return 0
                chunk = self._fp.read(self._in_size)
                if not chunk:
                    self._eof = True
                    if self._last_ret != 0:
                        raise EOFError('Compressed file ended before the end-of-stream marker was reached')
                    return 0
                ctypes.memmove(self._in_ptr, chunk, len(chunk))
                self._in_buf.size = len(chunk)
                self._in_buf.pos = 0
            out = _ZstdOutBuffer(self._out_ptr, self._out_size, 0)
            ret = self._lib.ZSTD_decompressStream(self._dstream, ctypes.byref(out), ctypes.byref(self._in_buf))
            if self._lib.ZSTD_isError(ret):
                msg = self._lib.ZSTD_getErrorName(ret).decode('utf-8', 'replace')
                raise ZstdError('zstd decompression error: %s' % msg)
            self._last_ret = ret
            if out.pos:
                self._pending = self._out_mem.raw[:out.pos]
                break
        take = min(n, len(self._pending))
        b[:take] = self._pending[:take]
        self._pending = self._pending[take:]
        return take

    def close(self):
        if not self.closed:
            try:
                if self._dstream:
                    self._lib.ZSTD_freeDStream(self._dstream)
                    self._dstream = None
                if self._own_fp and self._fp is not None:
                    self._fp.close()
            finally:
                super().close()


class ZstdFile(io.BufferedReader):
    """Readable file-like wrapper for decompressing a zstd stream or path."""

    def __init__(self, file):
        own = isinstance(file, (str, os.PathLike))
        fp = open(file, 'rb') if own else file
        try:
            super().__init__(_ZstdStream(fp, own))
        except BaseException:
            if own:
                fp.close()
            raise


def sh(cmd, input=None, check=True, env=None, what=None, timeout=None):
    """Run a command, log it (never logs `input`, which may hold a password)."""
    log('$ ' + ' '.join(str(c) for c in cmd))
    e = dict(os.environ)
    e.setdefault('PATH', '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')
    if env:
        e.update(env)
    try:
        p = subprocess.run(cmd, input=input, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=e, timeout=timeout)
    except FileNotFoundError:
        raise InstallError('%s failed: program not found (%s)' % (what or cmd[0], cmd[0]))
    out = p.stdout.decode('utf-8', 'replace')
    if out.strip():
        log(out.rstrip())
    if check and p.returncode != 0:
        raise InstallError('%s failed (exit status %d)' % (what or cmd[0], p.returncode), out[-2000:])
    p.output = out
    return p


# ---------------------------------------------------------------------------
# branding: everything shown to the user is derived from the OS's own os-release
# ---------------------------------------------------------------------------
def parse_os_release(text):
    d = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
            v = v[1:-1]
        d[k.strip()] = re.sub(r'\\(["\\$`])', r'\1', v)
    return d


def enforce_brand(s):
    """'ouatos' is always lowercase, whatever case the source text used."""
    return re.sub('ouatos', BRAND, s, flags=re.I)


def system_name(osr):
    """Display name: hard-coded to BRAND ('ouatos'), regardless of os-release."""
    return BRAND


def brand_name(osr):
    """Short name, e.g. 'ouatos' (NAME without a trailing 'GNU/Linux' or 'GNU/systemd/Linux')."""
    n = osr.get('NAME') or osr.get('ID') or BRAND
    n = re.sub(r'\s*GNU(?:/[\w.+-]+)*/Linux\s*$', '', n, flags=re.I).strip() or BRAND
    return enforce_brand(n)


def default_hostname(osr):
    h = re.sub(r'[^a-z0-9-]', '-', (osr.get('ID') or BRAND).lower()).strip('-')
    return h or BRAND


def as_media(m):
    return _media.MountedMedia(m) if isinstance(m, str) else m


def load_media_info(media):
    """Reads os-release + facts about the OS image that were recorded on the ISO."""
    media = as_media(media)
    info = {}
    try:
        raw = media.read_small(_media.INFO_NAMES)
        if raw:
            parsed = json.loads(raw.decode())
            if not isinstance(parsed, dict):
                raise ValueError('image metadata must be an object')
            info = parsed
    except (OSError, ValueError, _media.MediaError):
        pass
    osr = info.get('os_release')
    if not isinstance(osr, dict) or any(not isinstance(v, str) for v in osr.values()):
        osr = None
    if not osr:
        try:
            raw = media.read_small(_media.OSREL_NAMES)
            osr = parse_os_release(raw.decode()) if raw else {}
        except (OSError, ValueError, _media.MediaError):
            osr = {}
    info['os_release'] = osr
    info.setdefault('installed_bytes', 1 * GiB)
    info.setdefault('system_users', [])
    info.setdefault('system_groups', [])
    return info


# ---------------------------------------------------------------------------
# network firmware bundled on the medium (build/firmware.py writes it)
# ---------------------------------------------------------------------------
FIRMWARE_MANIFEST = 'firmware/firmware.json'
FIRMWARE_STAGE = 'tmp/ouatos-fw-'       # .deb files are staged as /tmp/ouatos-fw-<file> in the target (no new directory)
MODULES_LOAD_FILE = 'etc/modules-load.d/%s-network.conf' % BRAND
_FW_NAME = re.compile(r'[a-z0-9][a-z0-9+.-]{0,99}')
_FW_FILE = re.compile(r'[A-Za-z0-9_.-]{1,60}\.deb')
_FW_MOD = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}')


def _valid_patterns(pats):
    return isinstance(pats, list) and len(pats) < 50000 and all(isinstance(p, str) and 0 < len(p) < 300 for p in pats)


def _valid_drivers(drivers):
    return (isinstance(drivers, dict) and len(drivers) < 5000
            and all(isinstance(k, str) and _FW_MOD.fullmatch(k) and _valid_patterns(v) for k, v in drivers.items()))


def hw_modaliases(sysdir='/sys/devices'):
    """The modalias of every device the kernel has found (PCI, USB, SDIO, ...): what a driver's alias patterns match."""
    found = set()
    for dirpath, _dirs, files in os.walk(sysdir):
        if 'modalias' in files:
            try:
                with open(os.path.join(dirpath, 'modalias')) as f:
                    v = f.read(512).strip()
            except (OSError, UnicodeDecodeError):
                continue
            if v:
                found.add(v)
    return found


def load_firmware_manifest(media):
    """The packages listed in the medium's firmware table: [{name, version, file, size, sha256, patterns}], [] if none.

    Entries that do not look right are dropped: names from the medium end up in paths and in a command line."""
    try:
        raw = as_media(media).read_small((FIRMWARE_MANIFEST,))
        data = json.loads(raw.decode()) if raw else None
    except (OSError, ValueError, _media.MediaError):
        return []
    pkgs = data.get('packages') if isinstance(data, dict) else None
    out = []
    for e in pkgs if isinstance(pkgs, list) else []:
        if (isinstance(e, dict) and isinstance(e.get('name'), str) and _FW_NAME.fullmatch(e['name'])
                and isinstance(e.get('file'), str) and _FW_FILE.fullmatch(e['file'])
                and isinstance(e.get('version'), str) and re.fullmatch(r'[A-Za-z0-9.+~:-]{1,100}', e['version'])
                and isinstance(e.get('size'), int) and 0 < e['size'] < 1 << 30
                and isinstance(e.get('sha256'), str) and re.fullmatch(r'[0-9a-f]{64}', e['sha256'])
                and _valid_patterns(e.get('patterns'))
                and ('drivers' not in e or _valid_drivers(e['drivers']))):
            out.append(e)
    return out


def _first_matching_alias(patterns, modaliases):
    if not patterns:
        return None
    rx = re.compile('|'.join(fnmatch.translate(p) for p in patterns))
    return next((a for a in sorted(modaliases) if rx.fullmatch(a)), None)


def match_firmware(packages, modaliases):
    """[(package, first matching device modalias)] for the packages that have a device-ID pattern matching a device."""
    hits = []
    for e in packages:
        alias = _first_matching_alias(e['patterns'], modaliases)
        if alias:
            hits.append((e, alias))
    return hits


def match_drivers(packages, modaliases):
    """Sorted kernel module names from `packages` whose device-ID patterns match a device in `modaliases`."""
    mods = set()
    for e in packages:
        for mod, pats in (e.get('drivers') or {}).items():
            if _first_matching_alias(pats, modaliases):
                mods.add(mod)
    return sorted(mods)


# ---------------------------------------------------------------------------
# validation (shared by the GUI and the text front-end)
# ---------------------------------------------------------------------------
def check_hostname(h):
    if not h:
        return 'Please enter a computer name.'
    if len(h) > 63:
        return 'The name is too long (63 characters at most).'
    if not re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?', h):
        return 'Use only lowercase letters, digits and hyphens (not at the start or end).'
    return ''


def check_username(u, reserved=(), reserved_groups=()):
    if not u:
        return 'Please enter a username.'
    if not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', u):
        return 'Start with a lowercase letter; then letters, digits, "-" or "_" (32 characters at most).'
    if u in set(reserved) | set(reserved_groups) or u in ('root', 'nobody', 'daemon', 'sudo'):
        return 'That name is reserved by the system. Please choose another.'
    return ''


def check_password(pw, pw2=None):
    if not pw:
        return 'Please enter a password.'
    if '\n' in pw or '\r' in pw or '\0' in pw:
        return 'The password contains an invalid character.'
    if len(pw) > 127:
        return 'The password is too long.'
    if pw2 is not None and pw != pw2:
        return 'The two passwords do not match.'
    return ''


def check_hash(h):
    """A crypt(3) password hash such as $6$salt$digest or $y$j9T$salt$digest (what `openssl passwd -6` prints)."""
    if not re.fullmatch(r'\$[0-9a-z]{1,10}\$[A-Za-z0-9./$=,+-]{4,}', h or '') or len(h) > 256:
        return 'The password hash is not a crypt hash (it must look like $6$salt$digest).'
    return ''


def clean_fullname(s):
    return re.sub(r'[:,=\\\x00-\x1f\x7f]', '', s).strip()[:60]


# ---------------------------------------------------------------------------
# disks
# ---------------------------------------------------------------------------
class Disk:
    def __init__(self, name, size, lbs, model, transport, removable, path=None, reason=''):
        self.name, self.size, self.lbs = name, size, lbs
        self.model, self.transport, self.removable = model, transport, removable
        self.path = path or '/dev/' + name
        self.identity = _rd('/sys/class/block/' + name + '/diskseq')
        self.reason = reason            # non-empty => cannot be selected

    @property
    def usable(self):
        return not self.reason

    def size_text(self):
        return fmt_size(self.size)

    def title(self):
        return self.model or ('Disk ' + self.name)


def fmt_size(n):
    if n >= 1024 * GiB:
        return '%.1f TiB' % (n / (1024 * GiB))
    if n >= GiB:
        v = n / GiB
        return ('%.0f GiB' if v >= 100 else '%.1f GiB') % v
    return '%d MiB' % (n // MiB)


def _rd(path, default=''):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


_SKIP = ('loop', 'ram', 'zram', 'sr', 'fd', 'dm-', 'md', 'nbd', 'nullb', 'zd')


def mounted_sources():
    src = set()
    try:
        for line in open('/proc/mounts'):
            d = line.split()[0]
            if d.startswith('/dev/'):
                src.add(os.path.realpath(d))
    except OSError:
        pass
    return src


def disk_in_use(name, mounted):
    nodes = ['/dev/' + name]
    nodes += ['/dev/' + os.path.basename(os.path.dirname(p))
              for p in glob.glob('/sys/block/' + name + '/*/partition')]
    swaps = set()
    for line in _rd('/proc/swaps').splitlines()[1:]:
        swaps.add(os.path.realpath(line.split()[0]))
    return any(node in mounted or node in swaps or
               glob.glob('/sys/class/block/' + os.path.basename(node) + '/holders/*') for node in nodes)


def validate_disk(disk, media):
    current = next((d for d in list_disks(media) if d.path == disk.path), None)
    if (current is None or not current.usable or not disk.identity or
            current.identity != disk.identity or (current.size, current.lbs) != (disk.size, disk.lbs)):
        raise InstallError('The selected disk changed or is in use. Select the disk again.')


def list_disks(media=None, allow_loop=False, min_size=4 * GiB):
    skip_name = as_media(media).parent_disk() if media else None
    mounted = mounted_sources()
    disks = []
    for name in sorted(os.listdir('/sys/block')):
        if name.startswith(_SKIP) and not (allow_loop and name.startswith('loop')):
            continue
        base = '/sys/block/' + name
        try:
            sectors = int(_rd(base + '/size', '0'))
        except ValueError:
            continue
        if sectors == 0 or not os.path.exists('/dev/' + name):
            continue
        size = sectors * 512
        lbs = int(_rd(base + '/queue/logical_block_size', '512') or 512)
        model = ' '.join((_rd(base + '/device/vendor') + ' ' + _rd(base + '/device/model')).split())
        if not model:
            model = _rd(base + '/device/name')
        real = os.path.realpath(base)
        if name.startswith('nvme'):
            tran = 'NVMe'
        elif '/usb' in real:
            tran = 'USB'
        elif name.startswith('vd'):
            tran = 'VirtIO'
        elif name.startswith('mmcblk'):
            tran = 'MMC'
        else:
            tran = 'SATA/SCSI' if name.startswith('sd') else ''
        reason = ''
        if name == skip_name:
            reason = 'This is the installation medium'
        elif _rd(base + '/ro') == '1':
            reason = 'Read-only'
        elif size < min_size:
            reason = 'Too small (at least %s needed)' % fmt_size(min_size)
        else:
            if disk_in_use(name, mounted):
                reason = 'In use (mounted, swap, or storage mapping)'
        disks.append(Disk(name, size, lbs, model, tran, _rd(base + '/removable') == '1', reason=reason))
    return disks


def part_path(disk_path, n):
    base = os.path.basename(disk_path)
    sep = 'p' if base[-1].isdigit() else ''
    return '%s%s%d' % (disk_path, sep, n)


def ram_bytes():
    try:
        for line in open('/proc/meminfo'):
            if line.startswith('MemTotal:'):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 2 * GiB


def default_swap_bytes(disk_size):
    if disk_size < 24 * GiB:
        return 0
    return int(min(max(ram_bytes(), 1 * GiB), 4 * GiB) // MiB * MiB)


# ---------------------------------------------------------------------------
# partition layout + GPT
# ---------------------------------------------------------------------------
GUID_ESP, GUID_LINUX, GUID_SWAP = diskmgr.GUID_ESP, diskmgr.GUID_LINUX, diskmgr.GUID_SWAP
ESP_SIZE = 512 * MiB


class Part:
    def __init__(self, kind, first, last, guid, name, fs, label=''):
        self.kind, self.first, self.last = kind, first, last
        self.guid, self.name, self.fs, self.label = guid, name, fs, label
        self.uuid = str(uuid.uuid4())           # GPT partition GUID
        self.number = 0
        self.fs_uuid = None
        self.attrs = 0                          # GPT attribute flags (kept for partitions that already existed)
        self.keep = False                       # True: the file system on it is not created again
        self.mount = ''                         # mount point in the new system ('' = not mounted)
        self.orig = None                        # diskmgr.PartInfo of a partition that existed before

    def bytes(self, lbs):
        return (self.last - self.first + 1) * lbs


def gpt_entry_sectors(lbs):
    return math.ceil(128 * 128 / lbs)


def plan_layout(size, lbs, swap_bytes):
    """Partition plan: [ESP, root, (swap)] — MiB aligned, GPT."""
    align = MiB // lbs if lbs <= MiB else 1
    total = size // lbs
    esec = gpt_entry_sectors(lbs)
    end = ((total - 1 - esec) // align) * align          # exclusive, aligned
    cur = align
    parts = []
    n = ESP_SIZE // lbs
    parts.append(Part('esp', cur, cur + n - 1, GUID_ESP, 'EFI System Partition', 'vfat'))
    cur += n
    swap_sec = (swap_bytes // MiB) * align if swap_bytes else 0
    root_end = end - swap_sec
    if root_end - cur < (1 * GiB) // lbs:
        raise InstallError('The disk is too small for this installation.')
    parts.append(Part('root', cur, root_end - 1, GUID_LINUX, BRAND, 'ext4', BRAND))
    if swap_sec:
        parts.append(Part('swap', root_end, end - 1, GUID_SWAP, 'swap', 'swap', 'swap'))
    for i, p in enumerate(parts, 1):
        p.number = i
        p.mount = {'esp': diskmgr.ESP_MOUNT, 'root': '/'}.get(p.kind, '')
    return parts


def parts_from_plan(plan):
    """The engine's partition list for a diskmgr.Plan; every partition keeps its GPT slot as its number."""
    parts = []
    for it in plan.items:
        p = Part(it.kind, it.first, it.last, it.guid, it.name, it.fs, it.label)
        p.uuid, p.number, p.attrs = it.uuid, it.slot, it.attrs
        p.keep, p.mount, p.orig = not it.format, it.mount, it.orig
        p.fs_uuid = (it.fs_uuid or None) if p.keep else None
        parts.append(p)
    return parts


def load_table(disk):
    """The partition table of `disk` as diskmgr.TableInfo, or (None, reason) if it cannot be used for editing."""
    try:
        return diskmgr.read_disk(disk.path, disk.size, disk.lbs), ''
    except diskmgr.DiskError as e:
        return None, str(e)
    except OSError as e:
        return None, 'The disk could not be read (%s).' % (e.strerror or e)


def new_plan(disk, table, env):
    """An editable diskmgr.Plan that starts out as the disk is now."""
    plan = diskmgr.Plan(disk.size, disk.lbs, table, env.toolbox())
    plan.dev_of = lambda part: part_path(disk.path, part.slot)
    return plan


def build_gpt(total, lbs, parts, disk_guid):
    """Returns [(byte_offset, bytes)] covering protective MBR, both headers, both entry arrays.

    A partition sits in the GPT slot named by its `number` (partitions without a number are numbered in order)."""
    class _E:
        pass
    ents = []
    for i, p in enumerate(parts, 1):
        e = _E()
        e.slot, e.first, e.last, e.guid, e.uuid, e.name = p.number or i, p.first, p.last, p.guid, p.uuid, p.name
        e.attrs = getattr(p, 'attrs', 0)
        ents.append(e)
    return diskmgr.build_gpt(total, lbs, ents, disk_guid)


# ---------------------------------------------------------------------------
# environment hooks (overridden by the test-suite)
# ---------------------------------------------------------------------------
BLKRRPART = 0x125F


class KernelPartitions:
    """Uses the kernel's own partition scanning (what a real disk needs)."""

    def rescan(self, disk, parts):
        fd = os.open(disk.path, os.O_RDONLY)
        try:
            for _ in range(50):
                try:
                    fcntl.ioctl(fd, BLKRRPART)
                    break
                except OSError as e:
                    if e.errno != errno.EBUSY:
                        raise InstallError('The kernel could not re-read the new partition table.', str(e))
                    time.sleep(0.2)
            else:
                raise InstallError('The disk is still busy; the new partition table could not be loaded.')
        finally:
            os.close(fd)
        for p in parts:
            path = part_path(disk.path, p.number)
            for _ in range(100):
                if os.path.exists(path):
                    break
                time.sleep(0.1)
            else:
                raise InstallError('Partition device %s did not appear.' % path)

    def path(self, disk, part):
        return part_path(disk.path, part.number)

    def attach(self, disk, parts):
        """Device nodes of partitions that already exist: the kernel has them."""

    def release(self):
        pass


class Env:
    def __init__(self, media='/run/iso', target='/mnt/target', scanner=None, mke2fs=None, modaliases=None, tools=None):
        self.media, self.target = as_media(media), target
        self.scanner = scanner or KernelPartitions()
        self._mke2fs = mke2fs
        self._tools = tools
        self.modaliases = modaliases or hw_modaliases       # tests replace it with a fixed set of devices

    def mke2fs(self):
        if self._mke2fs:
            return list(self._mke2fs)
        for c in ('/usr/local/sbin/mkfs.ext4', '/usr/sbin/mkfs.ext4', '/sbin/mkfs.ext4', '/usr/sbin/mke2fs'):
            if os.path.exists(c):
                return [c]
        raise InstallError('No ext4 formatting tool is available in the installer.')

    def toolbox(self):
        """The file-system tools (formatting, resizing); which ones exist depends on what the ISO bundles."""
        if self._tools is None:
            try:
                mk = self.mke2fs()
            except InstallError:
                mk = None
            self._tools = diskmgr.Toolbox(run=sh, mke2fs=mk)
        return self._tools


# ---------------------------------------------------------------------------
# chroot helper
# ---------------------------------------------------------------------------
class Chroot:
    def __init__(self, root):
        self.root = root
        self.mounts = []

    def _mountpoint(self, d):
        """The mount point /<d> of the target as a path on THIS system.  The image must carry it as a real
        directory: mount(8) follows symlinks, so an absolute link such as dev -> /dev would mount over the live
        system's /dev."""
        path = policy.tpath(self.root, d)
        if os.path.islink(path):
            raise InstallError('/%s in the new system is a symbolic link; refusing to mount over it.' % d, os.readlink(path))
        if not os.path.lexists(path):
            raise InstallError('/%s is missing from the system image.' % d)
        if not os.path.isdir(path):
            raise InstallError('/%s in the new system is not a directory.' % d)
        return path

    def _mount(self, args, path):
        sh(['mount'] + args + [path], what='mount ' + path)
        self.mounts.append(path)

    def __enter__(self):
        points = {d: self._mountpoint(d) for d in ('dev', 'proc', 'sys', 'run')}   # check all four before mounting any
        self._mount(['--rbind', '/dev'], points['dev'])
        self._mount(['-t', 'proc', 'proc'], points['proc'])
        self._mount(['--rbind', '/sys'], points['sys'])
        self._mount(['-t', 'tmpfs', 'tmpfs'], points['run'])
        return self

    def __exit__(self, *a):
        for p in reversed(self.mounts):
            if sh(['umount', '-R', p], check=False).returncode != 0:
                sh(['umount', '-R', '-l', p], check=False)
        self.mounts = []

    def run(self, cmd, **kw):
        return sh(['chroot', self.root] + list(cmd), **kw)


# ---------------------------------------------------------------------------
# the installation
# ---------------------------------------------------------------------------
class Config:
    def __init__(self, disk, hostname, username, fullname, password, swap_bytes=0, root_password=None,
                 skip_nonfree_firmware=False, plan=None, password_hash=None, root_password_hash=None):
        self.disk, self.hostname, self.username = disk, hostname, username
        self.fullname, self.password, self.swap_bytes = fullname, password, swap_bytes
        self.root_password = root_password          # None = leave the root account locked
        # the unattended installer may give crypt hashes instead (then `password` / `root_password` stay None)
        self.password_hash, self.root_password_hash = password_hash, root_password_hash
        self.skip_nonfree_firmware = skip_nonfree_firmware  # True = do not install the bundled non-free firmware
        self.plan = plan            # diskmgr.Plan from the partition editor; None = erase the disk and lay it out automatically


def password_batches(cfg):
    """chpasswd input for the new system: (plain 'user:password' lines, crypt-hash lines for `chpasswd -e`)."""
    plain, hashed = '', ''
    if cfg.password_hash is not None:
        hashed += '%s:%s\n' % (cfg.username, cfg.password_hash)
    else:
        plain += '%s:%s\n' % (cfg.username, cfg.password)
    if cfg.root_password_hash is not None:
        hashed += 'root:%s\n' % cfg.root_password_hash
    elif cfg.root_password is not None:
        plain += 'root:%s\n' % cfg.root_password
    return plain, hashed


STEPS = [
    ('Preparing the disk', 4),
    ('Creating file systems', 4),
    ('Copying the system', 70),
    ('Configuring the system', 6),
    ('Installing the bootloader', 12),
    ('Finishing up', 4),
]

def grub_early_config(root_uuid):
    """Early configs use GRUB's rescue parser, before normal shell syntax exists."""
    return ('search --no-floppy --fs-uuid --set=root %s\n'
            'set prefix=($root)/boot/grub\n') % root_uuid


GRUB_EFI_MODS = ['part_gpt', 'part_msdos', 'fat', 'ext2', 'search', 'search_fs_uuid', 'search_fs_file',
                 'normal', 'configfile', 'linux', 'boot', 'echo', 'test', 'gzio', 'efi_gop', 'all_video',
                 'chain', 'loadenv', 'efifwsetup']
USER_GROUPS = ['sudo', 'adm', 'cdrom', 'audio', 'video', 'plugdev', 'users']
# Kernel modules kept out of the installed system (used by /etc/default/grub AND the minimal fallback grub.cfg).
MODULE_BLACKLIST = ('nouveau,nvidia,nvidia_drm,nvidia_modeset,nvidia_uvm,'
                    'amdgpu,radeon,i915,xe,virtio_gpu,vmwgfx,qxl,'
                    'snd_hda_intel,snd_usb_audio,snd_hda_codec,snd_hda_core,snd_soc_core,snd_sof,'
                    'bluetooth,btusb,btintel,btrtl,btbcm,btmtk,hci_uart')

# --- boot-time CPU count -----------------------------------------------------------------------------------------
# possible_cpus is not fixed at install time: GRUB asks the firmware (UEFI hands the SMBIOS table to GRUB) how many
# CPUs the machine has and passes that number to the kernel.  SMBIOS type 4 (Processor Information) has one
# structure per socket; GRUB's `smbios` command reads fields at decimal offsets.
GRUB_CPU_SOCKETS = 16          # sockets probed (a missing structure ends the loop early)
GRUB_CPU_MAX = 1024            # largest count GRUB can express: it has no arithmetic, see grub_cpu_probe()


def grub_cpu_probe(threads=True):
    """GRUB (normal-mode) script that sets $ouatos_cpus_arg to 'possible_cpus=N', N = CPUs of ALL sockets.

    threads=True counts logical CPUs (SMBIOS Thread Count, which is what the kernel's possible_cpus counts; with
    SMT, counting only physical cores would leave half of the CPUs offline).  threads=False counts physical cores.
    If the firmware has no usable SMBIOS data, or more than GRUB_CPU_MAX CPUs, the variable stays empty and the
    kernel is started without possible_cpus (its own detection).

    GRUB scripts have no arithmetic, so each socket's count is added to a string of 'x' characters, which is turned
    back into a decimal number by walking 1..GRUB_CPU_MAX until the lengths match.
    """
    byte, word = (37, 46) if threads else (35, 42)      # Thread Count 0x25 / Thread Count 2 0x2E  |  Core Count 0x23 / Core Count 2 0x2A
    smb = 'smbios --type 4 --match ${ouatos_s} '
    L = ['# Written by the %s installer.  Sourced by grub.cfg (41_custom); sets the possible_cpus kernel option from the' % BRAND,
         '# CPU count the firmware reports in the SMBIOS table (all sockets).  GRUB has no arithmetic: the sum is kept as',
         '# a string of "x" characters and converted back to a number below.',
         'insmod smbios',
         'set ouatos_cpus_arg=""',
         'set ouatos_tally=""',
         'set ouatos_seq="%s"' % ' '.join(str(i) for i in range(1, GRUB_CPU_MAX + 1)),
         'for ouatos_s in %s; do' % ' '.join(str(i) for i in range(1, GRUB_CPU_SOCKETS + 1)),
         '  if %s--get-byte %d --set ouatos_t; then' % (smb, byte),
         '    if [ "${ouatos_t}" = 255 ]; then',                       # byte field overflowed: the word field has the value
         '      %s--get-word %d --set ouatos_t' % (smb, word),
         '    fi']
    if threads:
        L += ['    if [ "${ouatos_t}" = 0 ]; then',                    # thread count unknown to the firmware: use the core count
              '      %s--get-byte 35 --set ouatos_t' % smb,
              '    fi']
    L += ['    if [ ${ouatos_t} -gt %d ]; then' % GRUB_CPU_MAX,
          '      set ouatos_tally=""',
          '      break',
          '    fi',
          '    for ouatos_n in ${ouatos_seq}; do',
          '      if [ ${ouatos_n} -gt ${ouatos_t} ]; then',
          '        break',
          '      fi',
          '      set ouatos_tally="${ouatos_tally}x"',
          '    done',
          '  else',
          '    break',
          '  fi',
          'done',
          'set ouatos_pat=""',
          'for ouatos_n in ${ouatos_seq}; do',
          '  set ouatos_pat="${ouatos_pat}x"',
          '  if [ "${ouatos_pat}" = "${ouatos_tally}" ]; then',
          '    set ouatos_cpus_arg="possible_cpus=${ouatos_n}"',
          '    break',
          '  fi',
          'done',
          'unset ouatos_seq ouatos_tally ouatos_pat ouatos_s ouatos_n ouatos_t',
          '']
    return '\n'.join(L)




class Installer:
    def __init__(self, cfg, env, progress=None):
        """progress(step_index, fraction_of_step, message)"""
        self.cfg, self.env = cfg, env
        self._progress = progress or (lambda *a: None)
        self.info = load_media_info(env.media)
        self.osr = self.info['os_release']
        self.parts = []
        self.ch = None
        self.root_dev = None

    def progress(self, step, frac=0.0, msg=''):
        self._progress(step, max(0.0, min(1.0, frac)), msg)

    # -------------------------------------------------------------- driver
    def run(self):
        old_umask = os.umask(0o022)       # files written by the installer itself come out 0644
        try:
            self._run()
        finally:
            os.umask(old_umask)

    def _run(self):
        log('=== ouatos install started: %s -> %s (UEFI) ===' % (system_name(self.osr), self.cfg.disk.path))
        try:
            error = check_username(self.cfg.username, self.info['system_users'], self.info['system_groups'])
            if error:
                raise InstallError(error)
            error = check_hostname(self.cfg.hostname)
            error = error or (check_hash(self.cfg.password_hash) if self.cfg.password_hash is not None
                              else check_password(self.cfg.password))
            if self.cfg.root_password is not None:
                error = error or check_password(self.cfg.root_password)
            if self.cfg.root_password_hash is not None:
                error = error or check_hash(self.cfg.root_password_hash)
            if error:
                raise InstallError(error)
            if not self.env.media.exists():
                raise InstallError('The system image could not be found on the installation medium.')
            if self.cfg.plan is not None:
                bad = self.cfg.plan.problems(int(self.info['installed_bytes'] * 1.3) + 256 * MiB)
                if bad:
                    raise InstallError(bad[0])
            self.step_prepare_disk()
            self.step_make_filesystems()
            self.step_extract()
            self.step_configure()
            self.step_bootloader()
            self.step_finish()
        except InstallError:
            raise
        except diskmgr.DiskError as e:                # a message that is already written for the user
            log('disk error: %s %s' % (e, e.detail))
            raise InstallError(str(e), e.detail)
        except Exception as e:                        # unexpected bug: still tell the user something useful
            log('UNEXPECTED: %r' % (e,))
            import traceback
            log(traceback.format_exc())
            raise InstallError('An unexpected error occurred: %s' % e, traceback.format_exc()[-1500:])
        finally:
            self.cleanup()

    def cleanup(self):
        if self.ch:
            self.ch.__exit__()
            self.ch = None
        sh(['umount', '-R', self.env.target], check=False)

    # -------------------------------------------------------------- 1. partitions
    def step_prepare_disk(self):
        if self.cfg.plan is not None:
            return self._prepare_manual()
        d = self.cfg.disk
        self.progress(0, 0, 'Partitioning %s' % d.path)
        total = d.size // d.lbs
        self.parts = plan_layout(d.size, d.lbs, self.cfg.swap_bytes)
        root = next(p for p in self.parts if p.kind == 'root')
        need = int(self.info['installed_bytes'] * 1.3) + 256 * MiB
        if root.bytes(d.lbs) < need:
            raise InstallError('The disk is too small: %s are needed for the system.' % fmt_size(need))
        log('layout: ' + ', '.join('p%d %s %d-%d' % (p.number, p.kind, p.first, p.last) for p in self.parts))
        if isinstance(self.env.scanner, KernelPartitions):
            validate_disk(d, self.env.media)
        with open(d.path, 'r+b', buffering=0) as f:
            if isinstance(self.env.scanner, KernelPartitions):
                # Linux disk sequence identifies a device across path reuse after hotplug.
                seq = struct.unpack('Q', fcntl.ioctl(f.fileno(), 0x80081280, bytes(8)))[0]
                if str(seq) != d.identity:
                    raise InstallError('The selected disk was replaced. Select the disk again.')
                validate_disk(d, self.env.media)
            zero = bytes(MiB)
            for off in (0, d.size - MiB):                     # old partition tables / signatures
                f.seek(off)
                f.write(zero)
            for off, data in build_gpt(total, d.lbs, self.parts, str(uuid.uuid4())):
                f.seek(off)
                f.write(data)
            os.fsync(f.fileno())
        self.progress(0, 0.5, 'Re-reading the partition table')
        self.env.scanner.rescan(d, self.parts)
        for p in self.parts:                                  # clear stale signatures inside the new partitions
            path = self.env.scanner.path(d, p)
            size = p.bytes(d.lbs)
            with open(path, 'r+b', buffering=0) as f:
                f.write(bytes(MiB))
                f.seek(max(0, size - MiB))
                f.write(bytes(MiB if size >= 2 * MiB else size))
        self.progress(0, 1.0, 'Partition table written')


    # ---- the partition editor's plan: keep / shrink / grow / delete / format / create, then write the table
    def _wipe_zones(self, f, first, last, lbs):
        """Zero the places where file-system, LVM, RAID and Btrfs signatures live, in sectors first..last."""
        start, end = first * lbs, (last + 1) * lbs
        n = end - start
        edge = min(MiB, n)
        zones = [(start, edge), (end - edge, edge)]
        if n > 64 * MiB + 64 * 1024:
            zones.append((start + 64 * MiB, 64 * 1024))           # Btrfs' second superblock
        for off, ln in zones:
            f.seek(off)
            f.write(bytes(ln))

    def _prepare_manual(self):
        d, plan, scanner = self.cfg.disk, self.cfg.plan, self.env.scanner
        tb = self.env.toolbox()
        kernel = isinstance(scanner, KernelPartitions)
        L, total = d.lbs, d.size // d.lbs
        if (plan.size, plan.lbs) != (d.size, d.lbs):
            raise InstallError('The selected disk changed. Start the partitioning again.')
        self.progress(0, 0, 'Checking %s' % d.path)
        self.parts = parts_from_plan(plan)
        root = next(p for p in self.parts if p.kind == 'root')
        need = int(self.info['installed_bytes'] * 1.3) + 256 * MiB
        if root.bytes(L) < need:
            raise InstallError('The system partition is too small: %s are needed for the system.' % fmt_size(need))
        for _lvl, text in plan.changes():
            log('plan: ' + text)
        log('layout: ' + ', '.join('p%d %s %d-%d%s' % (p.number, p.kind, p.first, p.last, ' (kept)' if p.keep else '')
                                   for p in self.parts))
        if kernel:
            validate_disk(d, self.env.media)
        # the disk has to be exactly what the editor showed: kind, disk GUID and every partition's position, type GUID, unique
        # GUID, attributes and name (not only where it starts and ends)
        try:
            cur = diskmgr.read_disk(d.path, d.size, d.lbs)
        except (diskmgr.DiskError, OSError) as e:
            raise InstallError('The partition table could not be read again: %s' % e)
        diff = diskmgr.table_differences(plan.table, cur)
        if diff:
            log('disk changed since it was listed: ' + '; '.join(diff))
            raise InstallError('The partitions on the disk changed after they were listed (%s). Go back and start the '
                               'partitioning again.' % diff[0])
        bad = plan.preservation_errors()
        if bad:                                          # a bug in the editor must never reach the disk
            raise InstallError('Internal error: the plan would alter a partition that is meant to be kept (%s).' % bad[0])
        # a copy of the table as it is now: kept in the live system, copied into the new one, and put back if anything fails
        with open(d.path, 'rb') as f:
            backup = diskmgr.TableBackup.capture(f.fileno(), d.size, d.lbs, meta=dict(disk=d.path, model=d.title()))
        stamp = time.strftime('%Y%m%d-%H%M%S')
        self.table_backup = os.path.join(tempfile.gettempdir(), '%s-partition-table-%s-%s.bin'
                                         % (BRAND, os.path.basename(d.path), stamp))
        backup.save(self.table_backup)
        with open(self.table_backup[:-4] + '.txt', 'w') as f:
            f.write(backup.describe(d.path, cur))
        log('partition table backed up to %s' % self.table_backup)
        # partitions that exist now, as they are now (their device nodes are needed to resize the file systems)
        before = {}
        for o in plan.orig.values():
            q = Part('data', o.first, o.last, o.guid, o.name, o.fs)
            q.number = o.slot
            before[o.slot] = q
        if hasattr(scanner, 'attach'):
            scanner.attach(d, list(before.values()))
        kept = [i for i in plan.items if i.orig and not i.format]
        shrinks = [i for i in kept if i.last < i.orig.last]
        grows = [i for i in kept if i.last > i.orig.last]
        # 1. check every shrink before anything is changed: the data must fit, the file system must be healthy
        for n, i in enumerate(shrinks):
            dev = scanner.path(d, before[i.slot])
            self.progress(0, 0.02 + 0.08 * n / max(1, len(shrinks)), 'Checking %s' % dev)
            o = i.orig
            o.dev = dev
            mn, why = tb.measure(o)
            if mn is None:
                raise InstallError('Partition %d cannot be shrunk: %s' % (i.slot, why))
            if i.bytes(L) < mn:
                raise InstallError('Partition %d is too small for its data: at least %s are needed.' % (i.slot, fmt_size(mn)))
            if i.fs in diskmgr.EXT_FS:
                tb.check_ext(dev)
                est = tb.ext_min_blocks(dev)
                if est and est > i.bytes(L):
                    raise InstallError('Partition %d is too small for its data: at least %s are needed.' % (i.slot, fmt_size(est)))
        # 2. shrink the file systems (the partitions are cut afterwards, so a failure here loses nothing)
        for n, i in enumerate(shrinks):
            dev = scanner.path(d, before[i.slot])
            self.progress(0, 0.1 + 0.35 * n / max(1, len(shrinks)),
                          'Shrinking the %s file system on partition %d' % (diskmgr.fs_title(i.fs), i.slot))
            tb.shrink(i.fs, dev, i.bytes(L))
        # 3. write the table, read it back and compare, then re-read it in the kernel.  From the first byte written on, a
        #    failure puts the saved table back; nothing is wiped until the new table has been verified.
        self.progress(0, 0.5, 'Writing the partition table')
        wrote, grown = False, []
        try:
            with open(d.path, 'r+b', buffering=0) as f:
                if kernel:
                    seq = struct.unpack('Q', fcntl.ioctl(f.fileno(), 0x80081280, bytes(8)))[0]
                    if str(seq) != d.identity:
                        raise InstallError('The selected disk was replaced. Select the disk again.')
                    validate_disk(d, self.env.media)
                wrote = True
                for off, data in build_gpt(total, L, self.parts, plan.disk_guid):
                    f.seek(off)
                    f.write(data)
                os.fsync(f.fileno())
            self._verify_written_table(d, plan)
            self.progress(0, 0.6, 'Re-reading the partition table')
            scanner.rescan(d, self.parts)
            # 4. grow file systems into the space their partitions gained
            by_slot = {p.number: p for p in self.parts}
            for n, i in enumerate(grows):
                self.progress(0, 0.7 + 0.2 * n / max(1, len(grows)),
                              'Growing the %s file system on partition %d' % (diskmgr.fs_title(i.fs), i.slot))
                tb.grow(i.fs, scanner.path(d, by_slot[i.slot]), i.bytes(L))
                grown.append(i.slot)
        except BaseException as e:
            if not wrote:
                raise
            self._roll_back_table(d, backup, before, e, grown)
            raise                                       # unreachable: _roll_back_table raises
        # 5. only now wipe what is going away or being replaced (signatures: a deleted Btrfs or LUKS must not come back to
        #    life inside a new partition, and mkfs does not clear them all)
        self.progress(0, 0.92, 'Clearing old signatures')
        with open(d.path, 'r+b', buffering=0) as f:
            for o in plan.deleted():
                self._wipe_zones(f, o.first, o.last, L)
            os.fsync(f.fileno())
        for i in plan.items:
            if i.format:
                part = next(p for p in self.parts if p.number == i.slot)
                with open(scanner.path(d, part), 'r+b', buffering=0) as f:
                    self._wipe_zones(f, 0, i.sectors - 1, L)
                    os.fsync(f.fileno())
        self.progress(0, 1.0, 'Partition table written')

    def _verify_written_table(self, d, plan):
        """Read the table back from the disk and compare it with what was meant to be written, field by field."""
        try:
            now = diskmgr.read_disk(d.path, d.size, d.lbs)
        except (diskmgr.DiskError, OSError) as e:
            raise InstallError('The new partition table cannot be read back from the disk: %s' % e)
        diff = []
        if now.kind != 'gpt':
            diff.append('no GPT found')
        else:
            if not (now.primary_ok and now.backup_ok):
                diff.append('the %s GPT copy is not valid' % ('backup' if now.primary_ok else 'primary'))
            if now.disk_guid.upper() != plan.disk_guid.upper():
                diff.append('the disk GUID is %s, expected %s' % (now.disk_guid, plan.disk_guid))
            diff += diskmgr.entry_differences(plan.items, now.entries)
        if diff:
            log('written table does not verify: ' + '; '.join(diff))
            raise InstallError('The partition table on the disk is not what was written (%s).' % diff[0])

    def _roll_back_table(self, d, backup, before, error, grown=()):
        """The change failed after the table was touched: put the saved sectors back, check them, tell the kernel.
        Once a file system has been grown the old table must NOT come back (its partition would cut the file system), so
        the new layout stays; it is consistent, only the remaining steps did not happen."""
        text = str(error) if isinstance(error, (InstallError, diskmgr.DiskError)) else 'unexpected error: %s' % error
        detail = getattr(error, 'detail', '')
        if grown:
            log('FAILED after growing partitions %s: the new table is kept (the old one would truncate them)' % list(grown))
            raise InstallError('%s. Partitions %s were already enlarged, so the new partition table was kept (it matches the '
                               'file systems); nothing was lost. The old table is saved in %s.'
                               % (text, ', '.join(map(str, grown)), self.table_backup), detail)
        log('FAILED after the partition table was written (%s): restoring the saved table' % text)
        try:
            with open(d.path, 'r+b', buffering=0) as f:
                backup.restore(f)
        except Exception as e:
            log('RESTORE FAILED: %s' % e)
            raise InstallError('%s. Putting the old partition table back also failed (%s). The saved table is in %s; '
                               'see the instructions in the .txt file next to it.' % (text, e, self.table_backup), detail)
        try:
            if hasattr(self.env.scanner, 'attach'):
                self.env.scanner.attach(d, list(before.values()))
            else:
                self.env.scanner.rescan(d, list(before.values()))
        except Exception as e:                            # the table is back on the disk; the kernel will catch up at the next boot
            log('rescan after restore: %s' % e)
        raise InstallError('%s. The original partition table was put back; file systems that had been shrunk keep their new, '
                           'smaller size and no data was lost.' % text, detail)

    # -------------------------------------------------------------- 2. filesystems
    def step_make_filesystems(self):
        d, tb = self.cfg.disk, self.env.toolbox()
        todo = [p for p in self.parts if not p.keep and p.kind != 'esp']
        for n, p in enumerate(self.parts):
            dev = self.env.scanner.path(d, p)
            if p.kind == 'root':
                self.root_dev = dev
            if p.keep:
                if not p.fs_uuid and p.fs:
                    p.fs_uuid = tb.uuid_of(dev)
                continue
            if p.kind == 'esp':                         # formatted together with the bootloader files (see _install_efi)
                p.fs_uuid = '%04X-%04X' % (uuid.uuid4().int & 0xFFFF, (uuid.uuid4().int >> 16) & 0xFFFF)
                continue
            title = diskmgr.fs_title(p.fs)
            self.progress(1, 0.1 + 0.8 * todo.index(p) / max(1, len(todo)), 'Creating the %s file system' % title
                          if p.fs != 'swap' else 'Creating swap space')
            settable = p.fs in ('ext2', 'ext3', 'ext4', 'btrfs', 'xfs', 'swap')
            want = str(uuid.uuid4()) if settable else None
            made = tb.mkfs(p.fs, dev, p.label, want, size_bytes=p.bytes(d.lbs), lbs=d.lbs, hidden=p.first)
            p.fs_uuid = want or made
            if not p.fs_uuid:
                raise InstallError('The new %s file system on %s could not be identified.' % (title, dev))
        self.progress(1, 1.0, 'File systems ready')

    # -------------------------------------------------------------- 3. extract
    def step_extract(self):
        tgt = self.env.target
        os.makedirs(tgt, exist_ok=True)
        sh(['mount', '-t', 'ext4', '-o', 'noatime', self.root_dev, tgt], what='Mounting the new system')
        src = self.env.media
        if not src.exists():
            raise InstallError('The system image could not be found on the installation medium.', src.describe())
        total = src.payload_size()
        self.progress(2, 0, 'Copying files')
        cmd = ['tar', '-x', '-p', '--numeric-owner', '--xattrs', '--xattrs-include=*', '-C', tgt, '-f', '-']
        log('$ ' + ' '.join(cmd) + '   (fed by a zstd decoder)')
        errf = open('/tmp/ouatos-tar.err', 'wb')
        tp = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=errf)
        last = 0.0
        try:
            with src.open_payload() as f, ZstdFile(f) as decoded:
                while True:
                    chunk = decoded.read(1 << 20)
                    if not chunk:
                        break
                    tp.stdin.write(chunk)
                    now = time.time()
                    if now - last > 0.25:
                        last = now
                        self.progress(2, f.tell() / total, 'Copying files')
            tp.stdin.close()
        except Exception as e:
            tp.kill()
            tp.wait()
            try:
                tp.stdin.close()
            except OSError:
                pass
            errf.close()
            err = Path('/tmp/ouatos-tar.err').read_bytes()[-800:].decode('utf-8', 'replace')
            raise InstallError('Copying the system failed.', '%s\n%s' % (e, err))
        rc = tp.wait()
        errf.close()
        err = Path('/tmp/ouatos-tar.err').read_bytes().decode('utf-8', 'replace')
        if err.strip():
            log('tar: ' + err[-1500:])
        if rc != 0:
            raise InstallError('Copying the system failed (tar exit status %d).' % rc, err[-1500:])
        if not glob.glob(os.path.join(policy.tpath(tgt, 'boot', follow=True), 'vmlinuz-*')) or not os.path.exists(policy.tpath(tgt, 'usr/bin/bash', follow=True)):
            raise InstallError('The copied system looks incomplete.')
        self.progress(2, 1.0, 'System copied')

    # -------------------------------------------------------------- 4. configure
    def _write(self, rel, text):
        path = policy.tpath(self.env.target, rel)          # parents resolved inside the target, the entry itself not followed
        if os.path.lexists(path):
            os.unlink(path)
        with open(path, 'w') as f:
            f.write(text)

    def _mount_data(self):
        """Mount the partitions that have their own mount point (/home ...) before the accounts are created, so the
        new home directory lands on the right partition.  A directory the image does not carry is left to systemd."""
        tgt, d = self.env.target, self.cfg.disk
        extra = [p for p in self.parts if p.mount not in ('', '/', diskmgr.ESP_MOUNT) and p.fs in diskmgr.FSTAB]
        for p in sorted(extra, key=lambda p: p.mount.count('/')):
            path = policy.tpath(tgt, p.mount.lstrip('/'), follow=True)
            if not os.path.isdir(path):
                log('%s is not in the image: it is created and mounted by systemd at boot' % p.mount)
                continue
            self.progress(3, 0.02, 'Mounting %s' % p.mount)
            sh(['mount', '-t', diskmgr.FSTAB[p.fs][0], self.env.scanner.path(d, p), path], what='Mounting %s' % p.mount)

    def _keep_table_backup(self):
        """Copy the saved partition table into the new system (/var/backups) so it survives the reboot."""
        src = getattr(self, 'table_backup', None)
        if not src or not os.path.exists(src):
            return
        rel = 'var/backups'
        if not os.path.isdir(policy.tpath(self.env.target, rel, follow=True)):
            log('/var/backups is not in the image: the partition table backup stays in %s only' % src)
            return
        for ext in ('.bin', '.txt'):
            name = os.path.basename(src)[:-4] + ext
            dst = policy.tpath(self.env.target, rel + '/' + name)
            if os.path.lexists(dst):
                os.unlink(dst)
            shutil.copyfile(src[:-4] + ext, dst)
        log('partition table backup copied to /var/backups/%s' % os.path.basename(src))

    def fstab_text(self):
        """/etc/fstab for the partitions of this installation (no fsck: the target ships no e2fsprogs, so fsck passes stay 0)."""
        fstab = ['# /etc/fstab: static file system information (written by the %s installer).' % BRAND,
                 '# <file system> <mount point> <type> <options> <dump> <pass>']
        for p in self.parts:
            if p.kind == 'root':
                fstab.append('UUID=%s\t/\text4\terrors=remount-ro\t0\t0' % p.fs_uuid)
            elif p.kind == 'esp':
                fstab.append('UUID=%s\t/boot/efi\tvfat\tumask=0077,nofail\t0\t0' % p.fs_uuid)
            elif p.kind == 'swap':
                fstab.append('UUID=%s\tnone\tswap\tsw\t0\t0' % p.fs_uuid)
            elif p.mount and p.fs in diskmgr.FSTAB and p.fs_uuid:
                fstype, opts = diskmgr.FSTAB[p.fs]
                fstab.append('UUID=%s\t%s\t%s\t%s\t0\t0' % (p.fs_uuid, p.mount, fstype, opts))
        return '\n'.join(fstab) + '\n'

    def step_configure(self):
        tgt, cfg = self.env.target, self.cfg
        self._mount_data()
        self.progress(3, 0.05, 'Writing system settings')
        # target's own os-release is the source of truth for names from here on
        try:
            with open(policy.tpath(tgt, 'etc/os-release', follow=True)) as f:
                self.osr = parse_os_release(f.read()) or self.osr
        except OSError:
            pass
        # hostname / hosts
        self._write('etc/hostname', cfg.hostname + '\n')
        try:
            hosts = open(policy.tpath(tgt, 'etc/hosts', follow=True)).read().splitlines()
        except OSError:
            hosts = ['127.0.0.1\tlocalhost', '::1\t\tlocalhost ip6-localhost ip6-loopback']
        hosts = [h for h in hosts if not re.match(r'127\.0\.1\.1\s', h)]
        i = next((k + 1 for k, h in enumerate(hosts) if h.startswith('127.0.0.1')), 0)
        hosts.insert(i, '127.0.1.1\t%s' % cfg.hostname)
        self._write('etc/hosts', '\n'.join(hosts) + '\n')
        self._write('etc/fstab', self.fstab_text())
        self._keep_table_backup()
        if not os.path.isdir(policy.tpath(tgt, 'boot/efi', follow=True)):
            log('WARNING: /boot/efi is missing from the system image; the fstab entry for the EFI system partition '
                'cannot mount until it is created')
        # machine-id: a fresh random ID for this installation
        self.progress(3, 0.3, 'Initialising the machine ID')
        mid = policy.init_machine_id(tgt)
        log('machine-id initialised (%s...)' % mid[:8])
        # Host keys are deliberately absent from the image; generate a unique set for this installation.
        self.progress(3, 0.35, 'Generating OpenSSH host keys')
        self.ch = Chroot(tgt)
        self.ch.__enter__()
        self.ch.run(['/usr/bin/ssh-keygen', '-A'], what='Generating OpenSSH host keys')
        # accounts
        self.progress(3, 0.4, 'Creating the user account')
        try:
            existing = {l.split(':')[0] for l in open(policy.tpath(tgt, 'etc/group', follow=True))}
        except OSError:
            existing = set()
        if 'sudo' not in existing:
            self.ch.run(['/usr/sbin/groupadd', '-r', 'sudo'], what='Creating the sudo group')
            existing.add('sudo')
        groups = [g for g in USER_GROUPS if g in existing]
        # -m creates /home/<user> owned by the user; -U gives the user a new primary group of the same name
        cmd = ['/usr/sbin/useradd', '-m', '-U', '-s', '/bin/bash', '-G', ','.join(groups)]
        fn = clean_fullname(cfg.fullname)
        if fn:
            cmd += ['-c', fn]
        self.ch.run(cmd + [cfg.username], what='Creating the user account')
        creds, hashed = password_batches(cfg)
        self.progress(3, 0.7, 'Setting passwords')
        if creds:
            self.ch.run(['/usr/sbin/chpasswd'], input=creds.encode(), what='Setting the passwords')
        if hashed:
            self.ch.run(['/usr/sbin/chpasswd', '-e'], input=hashed.encode(), what='Setting the passwords')
        if os.path.exists(policy.tpath(tgt, 'usr/bin/dpkg', follow=True)):
            # smoke test: dpkg must be able to open its database and take its lock (output goes to the install log)
            for cmd in (['/usr/bin/dpkg', '--print-architecture'], ['/usr/bin/dpkg', '--audit'],
                        ['/usr/bin/dpkg-query', '-W', '-f=${Package} ${Version}\\n', 'dpkg']):
                r = self.ch.run(cmd, check=False)
                if r.returncode != 0:
                    log('WARNING: %s exited with status %d' % (' '.join(cmd), r.returncode))
        if cfg.skip_nonfree_firmware:
            log('network firmware: skipped (the user chose not to install non-free firmware)')
        else:
            self.install_network_firmware()
        self.progress(3, 1.0, 'User "%s" created' % cfg.username)

    # -------------------------------------------------------------- network firmware
    def install_network_firmware(self):
        """Installs the bundled Debian firmware-* packages that the machine's network adapters need.

        Which adapters are present is read from the kernel's device list and matched against the table on the medium
        (build/firmware.py).  Every package with a matching adapter is installed; if there is none (or no bundle, or
        anything goes wrong) the installation simply carries on without."""
        media = getattr(self.env, 'media', None)
        if media is None:
            return
        staged = []
        try:
            packages = load_firmware_manifest(media)
            if not packages:
                log('network firmware: none on the medium')
                return
            aliases = (getattr(self.env, 'modaliases', None) or hw_modaliases)()
            hits = match_firmware(packages, aliases)
            if not hits:
                log('network firmware: no adapter among %d devices needs one of the %d bundled packages'
                    % (len(aliases), len(packages)))
                return
            tgt = self.env.target
            if not os.path.exists(policy.tpath(tgt, 'usr/bin/dpkg', follow=True)):
                log('network firmware: the new system has no dpkg; skipped')
                return
            self.progress(3, 0.8, 'Installing network firmware')
            todo, installed_pkgs = [], []
            for e, alias in hits:
                log('network firmware: %s %s for device %s' % (e['name'], e['version'], alias))
                if self._fw_up_to_date(e):
                    log('network firmware: %s is already installed in the same or a newer version' % e['name'])
                    installed_pkgs.append(e)
                    continue
                todo.append(e)
            for e in todo:
                staged.append(self._stage_firmware(media, e))
            if staged:
                self.progress(3, 0.85, 'Installing network firmware')
                env = {'DEBIAN_FRONTEND': 'noninteractive'}
                r = self.ch.run(['/usr/bin/dpkg', '-i', '--'] + ['/' + p for p in staged], check=False, env=env, timeout=1800)
                if r.returncode != 0:
                    log('WARNING: dpkg -i of the network firmware exited with status %d; finishing configuration' % r.returncode)
                    self.ch.run(['/usr/bin/dpkg', '--configure', '-a'], check=False, env=env, timeout=1800)
                    installed_pkgs.extend(e for e in todo if self._fw_up_to_date(e))
                else:
                    log('network firmware installed: %s' % ', '.join(e['name'] for e in todo))
                    installed_pkgs.extend(todo)
            mods = match_drivers(installed_pkgs, aliases)
            if mods:
                self._write_network_modules(mods)
        except Exception as e:                      # never stop an installation for the sake of a network card
            log('WARNING: network firmware not installed: %r' % (e,))
        finally:
            for rel in staged:
                try:
                    os.unlink(policy.tpath(self.env.target, rel))
                except OSError:
                    pass

    def _fw_up_to_date(self, e):
        """True when the new system already has this package at the bundled version or newer (never downgrade)."""
        r = self.ch.run(['/usr/bin/dpkg-query', '-W', '--showformat=${db:Status-Abbrev} ${Version}', e['name']], check=False)
        m = re.fullmatch(r'ii\s+(\S+)', (r.output or '').strip()) if r.returncode == 0 else None
        if not m:
            return False
        return self.ch.run(['/usr/bin/dpkg', '--compare-versions', m.group(1), 'ge', e['version']], check=False).returncode == 0

    def _stage_firmware(self, media, e):
        """Copies one .deb from the medium to /tmp of the target (checked against the table); returns its path there."""
        rel = FIRMWARE_STAGE + e['file']
        dst = policy.tpath(self.env.target, rel)
        if os.path.lexists(dst):
            os.unlink(dst)
        h, n = hashlib.sha256(), 0
        try:
            with as_media(media).open_file('firmware/' + e['file']) as src, open(dst, 'wb') as out:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    n += len(chunk)
                    if n > e['size']:
                        break
                    h.update(chunk)
                    out.write(chunk)
        except BaseException:
            if os.path.lexists(dst):
                os.unlink(dst)
            raise
        if n != e['size'] or h.hexdigest() != e['sha256']:
            os.unlink(dst)
            raise InstallError('The network firmware package %s on the medium is damaged.' % e['name'])
        return rel

    def _write_network_modules(self, mods):
        """Write matched network driver modules to /etc/modules-load.d so systemd-modules-load loads them at boot."""
        tgt = self.env.target
        if not os.path.isdir(policy.tpath(tgt, 'etc/modules-load.d', follow=True)):
            log('WARNING: /etc/modules-load.d is missing from the system image; '
                'network drivers not added to boot startup (%s)' % ', '.join(mods))
            return
        self._write(MODULES_LOAD_FILE,
                    '# Written by the %s installer. Loaded at boot by systemd-modules-load.\n%s\n'
                    % (BRAND, '\n'.join(mods)))
        log('network drivers configured for boot: %s' % ', '.join(mods))

    # -------------------------------------------------------------- 5. bootloader
    def _grub_modules(self, platform, wanted):
        have = lambda m: os.path.exists(policy.tpath(self.env.target, 'usr/lib/grub/%s/%s.mod' % (platform, m), follow=True))
        return [m for m in wanted if have(m)]

    def step_bootloader(self):
        tgt, d = self.env.target, self.cfg.disk
        root = next(p for p in self.parts if p.kind == 'root')
        brand = brand_name(self.osr)
        self.progress(4, 0.05, 'Preparing the bootloader')
        self._write('etc/default/grub',
            '# Written by the %s installer.  Run `grub-mkconfig -o /boot/grub/grub.cfg` after changing it.\n'
            'GRUB_DEFAULT=0\nGRUB_TIMEOUT=5\nGRUB_DISTRIBUTOR="%s"\n'
            'GRUB_CMDLINE_LINUX_DEFAULT="quiet loglevel=7 ignore_loglevel systemd.show_status=true nomodeset \\$ouatos_cpus_arg fsck.mode=skip fastboot '
            'module_blacklist=%s"\n'
            % (BRAND, brand, MODULE_BLACKLIST))
        self._write('tmp/ouatos-early.cfg', grub_early_config(root.fs_uuid))
        ch = self.ch
        plat = 'x86_64-efi'
        ch.run(['mkdir', '-p', '/boot/grub/' + plat])        # GRUB's own module directory: part of the bootloader install
        ch.run(['sh', '-c', 'cp /usr/lib/grub/%s/*.mod /usr/lib/grub/%s/*.lst /boot/grub/%s/' % (plat, plat, plat)],
               what='Copying bootloader modules')
        # possible_cpus is decided at every boot by GRUB (firmware CPU count); grub.cfg sources this file (41_custom)
        self._write('boot/grub/custom.cfg', grub_cpu_probe())
        self._install_efi(root)
        self.progress(4, 0.8, 'Creating the boot menu')
        self._grub_cfg(root, brand)
        self.progress(4, 1.0, 'Bootloader installed')

    def _install_efi(self, root):
        d, tgt = self.cfg.disk, self.env.target
        esp = next(p for p in self.parts if p.kind == 'esp')
        mods = self._grub_modules('x86_64-efi', GRUB_EFI_MODS)
        self.progress(4, 0.2, 'Building the UEFI boot image')
        self.ch.run(['/usr/bin/grub-mkimage', '-O', 'x86_64-efi', '-d', '/usr/lib/grub/x86_64-efi',
                     '-o', '/tmp/ouatos-grubx64.efi', '-p', '/boot/grub', '-c', '/tmp/ouatos-early.cfg'] + mods,
                    what='Building the bootloader image')
        with open(policy.tpath(tgt, 'tmp/ouatos-grubx64.efi', follow=True), 'rb') as f:
            efi = f.read()
        self.progress(4, 0.45, 'Writing the EFI system partition')
        dev = self.env.scanner.path(d, esp)
        if esp.keep:
            self._add_to_existing_esp(dev, efi)
        else:
            volid = int(esp.fs_uuid.replace('-', ''), 16)
            with open(dev, 'r+b', buffering=0) as f:
                fs = fatfs.FatFS(f, 0, esp.bytes(d.lbs), d.lbs, label='EFI', volid=volid, fat_bits=32,
                                 hidden_sectors=esp.first)
                fs.write_file('EFI/BOOT/BOOTX64.EFI', efi)          # removable-media path: works on any firmware
                fs.write_file('EFI/%s/grubx64.efi' % BRAND, efi)   # our own entry
                fs.close()
        self.progress(4, 0.6, 'Registering the boot entry')
        r = self.ch.run(['/usr/bin/efibootmgr', '-c', '-d', d.path, '-p', str(esp.number), '-L', BRAND,
                         '-l', '\\EFI\\%s\\grubx64.efi' % BRAND], check=False)
        if r.returncode != 0:
            log('efibootmgr failed; relying on the removable-media boot path (EFI/BOOT/BOOTX64.EFI)')

    def _add_to_existing_esp(self, dev, efi):
        """The EFI system partition was kept (it may hold Windows' or another system's boot files): mount it and add ours."""
        mp = tempfile.mkdtemp(prefix='ouatos-esp-')
        try:
            sh(['mount', '-t', 'vfat', dev, mp], what='Mounting the EFI system partition')
            try:
                self._put_efi(mp, efi)
                os.sync()
            finally:
                if sh(['umount', mp], check=False).returncode != 0:
                    sh(['umount', '-l', mp], check=False)
        finally:
            try:
                os.rmdir(mp)
            except OSError:
                pass

    def _put_efi(self, mp, efi):
        """Add EFI/ouatos/grubx64.efi under `mp`.  The removable-media fallback EFI/BOOT/BOOTX64.EFI is only written when
        it is missing (or is left over from an earlier ouatos): another system may be relying on it."""
        base = Path(mp)
        ours = base / 'EFI' / BRAND
        had_ours = ours.is_dir()
        ours.mkdir(parents=True, exist_ok=True)
        (ours / 'grubx64.efi').write_bytes(efi)
        fb = base / 'EFI' / 'BOOT' / 'BOOTX64.EFI'
        if fb.exists() and not had_ours:
            log('EFI/BOOT/BOOTX64.EFI belongs to another system and was left alone; the boot entry is in the firmware settings')
        else:
            fb.parent.mkdir(parents=True, exist_ok=True)
            fb.write_bytes(efi)

    def _wait_uuid_link(self, root):
        """grub-mkconfig only emits root=UUID=... once udev has published /dev/disk/by-uuid/<uuid>."""
        link = '/dev/disk/by-uuid/' + root.fs_uuid
        if os.path.exists(link) or not os.path.isdir('/run/udev'):
            return
        sh(['udevadm', 'trigger', '--action=change', self.root_dev], check=False)
        sh(['udevadm', 'settle', '--timeout=10'], check=False)
        for _ in range(50):
            if os.path.exists(link):
                return
            time.sleep(0.1)
        log('udev did not publish %s; a fallback boot configuration may be used' % link)

    def _grub_cfg(self, root, brand):
        ch, tgt = self.ch, self.env.target
        ok = False
        self._wait_uuid_link(root)
        r = ch.run(['/usr/sbin/grub-mkconfig', '-o', '/boot/grub/grub.cfg'], check=False)
        try:
            cfg = open(policy.tpath(tgt, 'boot/grub/grub.cfg', follow=True)).read()
            # the linux lines must still carry $ouatos_cpus_arg (set by custom.cfg), or possible_cpus would be silently lost
            ok = (r.returncode == 0 and 'menuentry' in cfg and 'root=UUID=%s' % root.fs_uuid in cfg
                  and 'ouatos_cpus_arg' in cfg)
        except OSError:
            pass
        if ok:
            log('grub.cfg generated by grub-mkconfig')
            if 'custom.cfg' not in cfg:
                # 41_custom is what sources boot/grub/custom.cfg; without it the CPU-count probe would never run
                log('grub.cfg does not source custom.cfg (no 41_custom?); appending the include')
                with open(policy.tpath(tgt, 'boot/grub/grub.cfg', follow=True), 'a') as f:
                    f.write('\n# Added by the %s installer: CPU-count probe for possible_cpus\n'
                            'if [ -f $prefix/custom.cfg ]; then\n  source $prefix/custom.cfg\nfi\n' % BRAND)
            return
        log('grub-mkconfig output unusable; writing a minimal grub.cfg instead')
        kernels = sorted(glob.glob(os.path.join(policy.tpath(tgt, 'boot', follow=True), 'vmlinuz-*')))
        if not kernels:
            raise InstallError('No kernel was found in the installed system.')
        ver = os.path.basename(kernels[-1])[len('vmlinuz-'):]
        name = system_name(self.osr)
        self._write('boot/grub/grub.cfg', (
            '# Minimal configuration written by the %(b)s installer; regenerate with grub-mkconfig.\n'
            'set default=0\nset timeout=5\ninsmod part_gpt\ninsmod ext2\n'
            'search --no-floppy --fs-uuid --set=root %(u)s\n'
            '%(p)s'
            'menuentry \'%(n)s\' {\n  linux /boot/vmlinuz-%(v)s root=UUID=%(u)s ro quiet $ouatos_cpus_arg fsck.mode=skip fastboot nomodeset module_blacklist=%(bl)s\n  initrd /boot/initrd.img-%(v)s\n}\n'
            'menuentry \'%(n)s (recovery mode)\' {\n  linux /boot/vmlinuz-%(v)s root=UUID=%(u)s ro single $ouatos_cpus_arg fsck.mode=skip fastboot nomodeset module_blacklist=%(bl)s\n'
            '  initrd /boot/initrd.img-%(v)s\n}\n') % dict(b=BRAND, u=root.fs_uuid, n=name, v=ver, p=grub_cpu_probe(), bl=MODULE_BLACKLIST))

    # -------------------------------------------------------------- 6. finish
    def step_finish(self):
        tgt = self.env.target
        self.progress(5, 0.1, 'Cleaning up')
        for f in ('tmp/ouatos-early.cfg', 'tmp/ouatos-grubx64.efi'):
            try:
                os.unlink(policy.tpath(tgt, f))
            except OSError:
                pass
        try:
            dst = policy.tpath(tgt, 'var/log/ouatos-install.log')
            if os.path.islink(dst):
                os.unlink(dst)                            # shutil.copy would write THROUGH the link, possibly to the host
            shutil.copy(LOG_FILE, dst)
        except OSError:
            pass
        if self.ch:
            self.ch.__exit__()
            self.ch = None
        self.progress(5, 0.4, 'Writing data to disk')
        os.sync()
        sh(['umount', '-R', tgt], what='Unmounting the new system')
        os.sync()
        self.progress(5, 1.0, 'Done')


# ---------------------------------------------------------------------------
# power
# ---------------------------------------------------------------------------
def power(action):
    os.sync()
    libc = ctypes.CDLL(None, use_errno=True)
    libc.reboot({'reboot': 0x01234567, 'poweroff': 0x4321FEDC}[action])

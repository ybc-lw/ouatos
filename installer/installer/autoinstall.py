#!/usr/bin/env python3
"""Unattended installation: read a configuration file, install, ask nothing (no UI code in here).

The configuration is a plain `key = value` file (see AUTOINSTALL.md) named `autoinstall.conf`. The user puts it in the root
of the *first partition* of the installation USB stick (the EFI system partition that the ISO's hybrid partition table
exposes) after writing the ISO to the stick; installer.py notices it by itself and installs unattended. The file is read
straight from the device (media.RawMedia.read_esp_file, fatread.py): no mount, no kernel vfat driver.

    python3 autoinstall.py check FILE     check a configuration on any computer, without touching a disk

Everything is checked before the first byte is written to a disk; a bad configuration changes nothing.
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diskmgr
import engine
import media as _media
from engine import GiB, MiB, InstallError

CONF_NAMES = ('autoinstall.conf', 'autoinstall.conf.txt')     # the second one: Windows hides ".conf" behind ".txt" in Notepad
MAX_CONF_BYTES = 64 * 1024
DISK_WAIT_SECONDS = 30                  # a disk (USB, slow HBA) may show up a little after boot
FINISH_ACTIONS = ('poweroff', 'reboot')
PARTITIONING = ('erase', 'manual')
MIN_SWAP = 64 * MiB

# every setting that exists; anything else in the file is an error (a typo must not silently mean "no password")
KEYS = ('disk', 'hostname', 'username', 'fullname', 'password', 'password_hash', 'root_password',
        'root_password_hash', 'swap', 'firmware', 'finish', 'partitioning', 'partition')
REPEATABLE = ('partition',)
FS_NAMES = {'fat32': 'vfat', 'fat': 'vfat', 'vfat': 'vfat', 'efi': 'vfat', 'keep': None}


class ConfigError(Exception):
    """The configuration (or the machine) does not allow an unattended installation; nothing was changed."""


# ---------------------------------------------------------------------------
# reading the file
# ---------------------------------------------------------------------------
def parse(text):
    """`key = value` lines -> {key: value}; `partition` may repeat and gives a list. Empty values count as "not set".

    Blank lines and lines that start with # are ignored. A # later in a line is part of the value, so passwords may
    contain it. A value wrapped in matching single or double quotes loses them (keeps leading/trailing spaces).
    """
    values = {}
    for number, raw in enumerate(text.lstrip('\ufeff').splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        key, eq, value = line.partition('=')
        key = key.strip().lower()
        if not eq:
            raise ConfigError('line %d: expected "key = value"' % number)
        if key not in KEYS:
            raise ConfigError('line %d: unknown setting "%s" (known: %s)' % (number, key, ', '.join(KEYS)))
        if key in values and key not in REPEATABLE:
            raise ConfigError('line %d: "%s" is set twice' % (number, key))
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        if key in REPEATABLE:
            values.setdefault(key, []).append(value)
        else:
            values[key] = value
    values = {k: v for k, v in values.items() if v != ''}
    if 'partition' in values:
        values['partition'] = [v for v in values['partition'] if v]
        if not values['partition']:
            del values['partition']
    return values


def parse_swap(value):
    """'auto' -> None (decided from the disk size later), 'none' -> 0, '2G' / '512M' -> bytes."""
    v = value.strip().lower()
    if v == 'auto':
        return None
    if v in ('none', 'no', '0'):
        return 0
    m = re.fullmatch(r'(\d+)\s*(m|mib|g|gib)', v)
    if not m:
        raise ConfigError('swap: use auto, none, or a size such as 512M or 2G')
    size = int(m.group(1)) * (GiB if m.group(2)[0] == 'g' else MiB)
    if size < MIN_SWAP:
        raise ConfigError('swap: at least %d MiB (or "none")' % (MIN_SWAP // MiB))
    return size


def parse_bool(key, value):
    v = value.strip().lower()
    if v in ('yes', 'true', 'on', '1'):
        return True
    if v in ('no', 'false', 'off', '0'):
        return False
    raise ConfigError('%s: use yes or no' % key)


def parse_partition(text):
    """One `partition = ...` line -> {'op': 'delete'|'use'|'new', ...}. Syntax:

        delete N | delete all
        N FS MOUNT [SIZE]       existing partition N: FS is keep or a file system to create (formats it), MOUNT - or a path
        new FS MOUNT SIZE       a new partition in the free space; SIZE is rest (all of the largest free space) or 20G, 512M
    """
    where = 'partition = %s: ' % text
    t = text.split()

    def size(token, allow_rest):
        if token.lower() == 'rest':
            if not allow_rest:
                raise ConfigError(where + '"rest" only works for a new partition')
            return 'rest'
        try:
            n = diskmgr.parse_size(token)
        except ValueError:
            raise ConfigError(where + 'size must look like 512M or 20G')
        if n < MiB:
            raise ConfigError(where + 'size must be at least 1 MiB')
        return n

    def fs_mount(fs, mount):
        fs = fs.lower()
        fs = FS_NAMES[fs] if fs in FS_NAMES else fs
        if mount.lower() in ('-', 'none'):
            mount = ''
        elif not mount.startswith('/'):
            raise ConfigError(where + 'the mount point must be - (none) or a path such as / or /home')
        return fs, mount
    if not t:
        raise ConfigError(where + 'empty')
    word = t[0].lower()
    if word == 'delete':
        if len(t) != 2 or not (t[1].lower() == 'all' or t[1].isdigit()):
            raise ConfigError(where + 'use "delete N" or "delete all"')
        return {'op': 'delete', 'slot': 'all' if t[1].lower() == 'all' else int(t[1]), 'text': text}
    if word == 'new':
        if len(t) != 4:
            raise ConfigError(where + 'use "new FILESYSTEM MOUNT SIZE", for example new ext4 / rest')
        fs, mount = fs_mount(t[1], t[2])
        if fs is None:
            raise ConfigError(where + 'a new partition needs a file system (ext4, fat32, swap, ...)')
        return {'op': 'new', 'fs': fs, 'mount': mount, 'size': size(t[3], True), 'text': text}
    if word.isdigit() and len(t) in (3, 4):
        fs, mount = fs_mount(t[1], t[2])
        return {'op': 'use', 'slot': int(word), 'fs': fs, 'mount': mount,
                'size': size(t[3], False) if len(t) == 4 else None, 'text': text}
    raise ConfigError(where + 'expected "delete N", "N FILESYSTEM MOUNT [SIZE]" or "new FILESYSTEM MOUNT SIZE"')


def settings(values, osr=None, users=(), groups=()):
    """Everything that can be checked without touching the machine -> a dict of clean settings.

    `osr` / `users` / `groups` come from the OS image (default hostname, reserved names); without them only the
    names every system reserves are checked, which is what `autoinstall.py check` has to make do with.
    """
    if not values.get('disk'):
        raise ConfigError('disk: required (auto, or a disk such as /dev/sda)')
    s = {'disk': values['disk']}

    host = (values.get('hostname') or engine.default_hostname(osr or {})).lower()
    err = engine.check_hostname(host)
    if err:
        raise ConfigError('hostname: ' + err)
    s['hostname'] = host

    user = values.get('username', '')
    err = engine.check_username(user, users, groups)
    if err:
        raise ConfigError('username: ' + err)
    s['username'] = user
    s['fullname'] = values.get('fullname', '')

    for plain, hashed, required in (('password', 'password_hash', True),
                                    ('root_password', 'root_password_hash', False)):
        if plain in values and hashed in values:
            raise ConfigError('%s and %s are both set; use one' % (plain, hashed))
        if required and plain not in values and hashed not in values:
            raise ConfigError('%s or %s: required' % (plain, hashed))
        if plain in values:
            err = engine.check_password(values[plain])
            if err:
                raise ConfigError('%s: %s' % (plain, err))
        if hashed in values:
            err = engine.check_hash(values[hashed])
            if err:
                raise ConfigError('%s: %s' % (hashed, err))
        s[plain], s[hashed] = values.get(plain), values.get(hashed)

    mode = values.get('partitioning', 'erase').strip().lower()
    if mode not in PARTITIONING:
        raise ConfigError('partitioning: use %s' % ' or '.join(PARTITIONING))
    ops = [parse_partition(line) for line in values.get('partition', [])]
    if mode == 'erase' and ops:
        raise ConfigError('partition lines need partitioning = manual (the default, erase, uses the whole disk)')
    if mode == 'manual':
        if not ops:
            raise ConfigError('partitioning = manual needs partition lines (a / partition and an EFI partition at /boot/efi)')
        if 'swap' in values:
            raise ConfigError('swap: not used with partitioning = manual; add a line such as "partition = new swap - 2G"')
    s['partitioning'], s['partitions'] = mode, ops
    s['swap'] = parse_swap(values.get('swap', 'auto'))
    s['firmware'] = parse_bool('firmware', values.get('firmware', 'yes'))
    finish = values.get('finish', 'poweroff').strip().lower()
    if finish not in FINISH_ACTIONS:
        raise ConfigError('finish: use %s' % ' or '.join(FINISH_ACTIONS))
    s['finish'] = finish
    return s


def decode(raw):
    if len(raw) > MAX_CONF_BYTES:
        raise ConfigError('the configuration file is too large (%d bytes at most)' % MAX_CONF_BYTES)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        raise ConfigError('the configuration file is not UTF-8 text')


# ---------------------------------------------------------------------------
# finding the file
# ---------------------------------------------------------------------------
def detect(env):
    """Is there a configuration on the installation medium? (Then the installer runs unattended without being told to.)"""
    try:
        return env.media.read_esp_file(CONF_NAMES) is not None
    except _media.MediaError:
        return True                        # it is there but unusable: say so (load() reports it) instead of asking questions
    except (OSError, AttributeError):
        return False


def load(env, path=None):
    """-> (text, where it came from). ConfigError if there is no configuration."""
    if path:
        try:
            with open(path, 'rb') as f:
                return decode(f.read(MAX_CONF_BYTES + 1)), 'file ' + path
        except OSError as e:
            raise ConfigError('cannot read %s: %s' % (path, e.strerror or e))
    try:
        raw = env.media.read_esp_file(CONF_NAMES)
    except (OSError, _media.MediaError) as e:
        raise ConfigError('the configuration on the installation medium cannot be read: %s' % e)
    if raw is None:
        raise ConfigError('no configuration found: the file %s must be in the root of the first partition of the '
                          'installation USB stick (the small EFI system partition)' % CONF_NAMES[0])
    return decode(raw), 'installation medium (%s)' % CONF_NAMES[0]


# ---------------------------------------------------------------------------
# choosing the disk
# ---------------------------------------------------------------------------
def _names(disks):
    return ', '.join('%s (%s)' % (d.path, d.size_text()) for d in disks) or 'none'


def choose_disk(spec, disks):
    """The Disk that `spec` names, or None if it may still show up; ConfigError if it can never be used."""
    usable = [d for d in disks if d.usable]
    if spec.strip().lower() == 'auto':
        if len(usable) == 1:
            return usable[0]
        if not usable:
            return None
        raise ConfigError('disk = auto is ambiguous, %d disks can be used: %s. Name one, for example disk = %s'
                          % (len(usable), _names(usable), usable[0].path))
    path = os.path.realpath(spec) if spec.startswith('/dev/') else spec     # /dev/disk/by-id/... -> /dev/sda
    name = os.path.basename(path)
    disk = next((d for d in disks if d.name == name), None)
    if disk is None:
        return None
    if not disk.usable:
        raise ConfigError('%s cannot be used: %s' % (disk.path, disk.reason))
    return disk


def find_disk(spec, scan, wait=None, sleep=time.sleep):
    """Wait up to `wait` seconds for the disk (they may appear a moment after boot)."""
    wait = DISK_WAIT_SECONDS if wait is None else wait
    disks = []
    for attempt in range(max(1, wait)):
        disks = scan()
        disk = choose_disk(spec, disks)
        if disk:
            return disk
        if attempt + 1 < wait:
            sleep(1)
    if spec.strip().lower() == 'auto':
        raise ConfigError('no disk can be used (found: %s)' % (', '.join(
            '%s: %s' % (d.path, d.reason or 'ok') for d in disks) or 'no disks'))
    raise ConfigError('disk %s was not found (found: %s)' % (spec, _names(disks)))


# ---------------------------------------------------------------------------
# manual partitioning
# ---------------------------------------------------------------------------
def build_plan(disk, ops, env, info):
    """Apply the `partition` lines, in order, to the disk's present partition table -> a checked diskmgr.Plan."""
    table, why = engine.load_table(disk)
    if table is None:
        raise ConfigError('partitioning = manual cannot be used on %s: %s' % (disk.path, why))
    if table.kind == 'mbr' and table.mbr and not any(o['op'] == 'delete' and o['slot'] == 'all' for o in ops):
        raise ConfigError('%s has an old MBR partition table, which can only be replaced as a whole: add the line '
                          '"partition = delete all" to confirm' % disk.path)
    plan = engine.new_plan(disk, table, env)
    L = disk.lbs
    for op in ops:
        try:
            if op['op'] == 'delete':
                items = list(plan.items) if op['slot'] == 'all' else [plan.item(op['slot'])]
                if None in items:
                    raise diskmgr.DiskError('%s has no partition %d' % (disk.path, op['slot']))
                for it in items:
                    plan.delete(it)
            elif op['op'] == 'use':
                it = plan.item(op['slot'])
                if it is None:
                    raise diskmgr.DiskError('%s has no partition %d (it may have been deleted above)' % (disk.path, op['slot']))
                plan.set_use(it, op['fs'], op['mount'])
                if op['size'] is not None:
                    plan.resize(it, op['size'])
            else:
                regions = plan.free_regions()
                if op['size'] == 'rest':
                    region = max(regions, key=lambda r: r[1] - r[0], default=None)
                    size = (region[1] - region[0] + 1) * L if region else 0
                else:
                    size = op['size']
                    region = next((r for r in regions if (r[1] - r[0] + 1) * L >= size), None)
                if region is None:
                    raise diskmgr.DiskError('no free space of %s on %s' % (
                        'any size' if op['size'] == 'rest' else diskmgr.fmt_size(size), disk.path))
                plan.add(region, size, op['fs'], op['mount'])
        except diskmgr.DiskError as e:
            raise ConfigError('partition = %s: %s' % (op['text'], e))
    need = int(info.get('installed_bytes', 0) * 1.3) + 256 * MiB
    bad = plan.problems(need) or plan.preservation_errors()
    if bad:
        raise ConfigError('the partition lines do not make a bootable system: %s' % bad[0])
    return plan


# ---------------------------------------------------------------------------
# the installation
# ---------------------------------------------------------------------------
def _tail(path, n=15):
    try:
        with open(path, errors='replace') as f:
            return ''.join(f.readlines()[-n:]).rstrip()
    except OSError:
        return ''


def run(env, info, text, source='', out=None, scan=None, sleep=time.sleep):
    """Install from configuration `text`. -> (exit status, power action or None).

    0 = installed (the action is what to do now), 1 = not started (configuration or disk problem, nothing was
    changed), 2 = the installation failed half way.
    """
    echo = out or (lambda msg: print(msg, flush=True))

    def out(msg):                                     # the console and the install log (which ends up on the new system)
        echo(msg)
        engine.log(msg)
    osr = info.get('os_release', {})
    name = engine.system_name(osr)
    plan = None
    try:
        conf = settings(parse(text), osr, info.get('system_users', []), info.get('system_groups', []))
        scan = scan or (lambda: engine.list_disks(env.media))
        disk = find_disk(conf['disk'], scan, sleep=sleep)
        if conf['partitioning'] == 'manual':
            swap = 0
            plan = build_plan(disk, conf['partitions'], env, info)
        else:
            swap = engine.default_swap_bytes(disk.size) if conf['swap'] is None else conf['swap']
            engine.plan_layout(disk.size, disk.lbs, swap)         # dry run: "the disk is too small" is found now
    except (ConfigError, InstallError) as e:
        out('Unattended installation not started (nothing was changed): %s' % e)
        return 1, None

    out('\n=== Unattended installation of %s ===' % name)
    rows = [('configuration', source or 'given')]
    if plan is None:
        rows += [('disk', '%s (%s, %s) will be ERASED' % (disk.title(), disk.path, disk.size_text())),
                 ('layout', 'GPT, EFI system partition + ext4 root%s' % (' + swap %s' % engine.fmt_size(swap) if swap else ''))]
    else:
        rows += [('disk', '%s (%s, %s), manual partitioning:' % (disk.title(), disk.path, disk.size_text()))]
    rows += [('computer name', conf['hostname']),
             ('user', '%s (administrator, uses sudo)' % conf['username']),
             ('root account', 'password set' if conf['root_password'] or conf['root_password_hash'] else 'locked'),
             ('firmware', 'installed where a network adapter needs it' if conf['firmware'] else 'not installed'),
             ('when finished', conf['finish'])]
    for label, value in rows:
        out('  %-14s %s' % (label, value))
        if plan is not None and label == 'disk':
            for _level, change in plan.changes():
                out('      ' + change)

    cfg = engine.Config(disk, conf['hostname'], conf['username'], conf['fullname'], conf['password'], swap,
                        root_password=conf['root_password'], skip_nonfree_firmware=not conf['firmware'], plan=plan,
                        password_hash=conf['password_hash'], root_password_hash=conf['root_password_hash'])
    last = [None]

    def progress(step, frac, msg):
        if (step, msg) != last[0]:
            last[0] = (step, msg)
            out('[%d/%d] %s - %s' % (step + 1, len(engine.STEPS), engine.STEPS[step][0], msg))
    try:
        engine.Installer(cfg, env, progress).run()
    except InstallError as e:
        out('Installation failed: %s' % e)
        if getattr(e, 'detail', ''):
            out(e.detail)
        log = _tail(engine.LOG_FILE)
        if log:
            out('--- end of the install log (%s) ---\n%s' % (engine.LOG_FILE, log))
        return 2, None
    out('Unattended installation finished: %s is installed. Next: %s.' % (name, conf['finish']))
    return 0, conf['finish']


def run_from(env, info, path=None, out=None):
    """Find the configuration and install from it -> (exit status, power action or None)."""
    out = out or (lambda msg: print(msg, flush=True))
    try:
        text, source = load(env, path)
    except ConfigError as e:
        out('Unattended installation not started (nothing was changed): %s' % e)
        return 1, None
    return run(env, info, text, source, out)


def main(argv):
    """`autoinstall.py check FILE`: is this configuration acceptable? (what can be known without the target machine)"""
    if len(argv) != 3 or argv[1] != 'check':
        print('usage: autoinstall.py check FILE')
        return 2
    try:
        with open(argv[2], 'rb') as f:
            text = decode(f.read(MAX_CONF_BYTES + 1))
        conf = settings(parse(text))
    except OSError as e:
        print('%s: %s' % (argv[2], e.strerror or e), file=sys.stderr)
        return 1
    except ConfigError as e:
        print('%s: %s' % (argv[2], e), file=sys.stderr)
        return 1
    print('%s: ok (disk = %s, user %s, %s partitioning)' % (argv[2], conf['disk'], conf['username'], conf['partitioning']))
    if conf['password'] or conf['root_password']:
        print('note: passwords are in clear text; password_hash / root_password_hash keep them out of the file')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))

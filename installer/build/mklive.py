"""Assembles the live installer environment (an initramfs) from the ouatos rootfs itself.

The live system is a trimmed copy of the target's own userland (python, util-linux, kmod, udev ...),
the kernel modules the shipped initrd already considers necessary for booting on arbitrary hardware,
the installer, and a private copy of mke2fs (the OS ships no e2fsprogs).
"""
import gzip
import filecmp
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import zlib

BINARIES = '''dash bash sh cat chmod chown chroot cp date dd df dirname basename echo env false head id ln ls mkdir mknod
mktemp mv readlink rm rmdir sleep sort stat sync tail tee touch tr true uname uniq wc seq sed grep find xargs tar gzip
mount umount lsblk blkid findmnt losetup mkswap swapon swapoff wipefs blockdev partx dmesg setsid kmod modprobe insmod
rmmod lsmod depmod modinfo udevadm ldd awk mawk fsck lscpu cmp diff test [ expr sha256sum md5sum tty stty reset
printf realpath du free'''.split()

PY_IGNORE = shutil.ignore_patterns('test', 'tests', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip', 'lib2to3',
                                   'pydoc_data', 'turtle.py', 'config-*', '*.pyc')

EXTRA_MODULES = ['evdev', 'psmouse', 'virtio_input', 'hid-generic', 'usbhid', 'isofs', 'loop', 'sr_mod', 'cdrom',
                 'sd_mod', 'usb-storage', 'uas', 'ext4', 'xhci-pci', 'ehci-pci', 'ohci-pci', 'uhci-hcd', 'nvme',
                 'virtio_blk', 'virtio_scsi', 'ahci', 'ata_piix', 'mmc_block', 'sdhci-pci', 'hid_multitouch',
                 # file systems the partition editor can mount (to resize Btrfs/XFS, to keep an existing EFI partition, to mount
                 # /home and friends before the accounts are created); dependencies come from modules.dep
                 'vfat', 'nls_cp437', 'nls_iso8859_1', 'nls_utf8', 'nls_ascii', 'ntfs3', 'exfat', 'btrfs', 'xfs', 'f2fs',
                 'crc32c_generic', 'libcrc32c', 'xor', 'raid6_pq']

# File-system tools bundled from the build host (the OS image ships none of them).  (name the installer looks for,
# required, package that provides it).  Optional ones are skipped with a warning; the installer then does not offer that file
# system (diskmgr.Toolbox.formats() / can_shrink() look the tools up at run time).
HOST_TOOLS = [
    ('e2fsck', True, 'e2fsprogs'), ('resize2fs', True, 'e2fsprogs'), ('dumpe2fs', True, 'e2fsprogs'),
    ('mkfs.btrfs', False, 'btrfs-progs'), ('btrfs', False, 'btrfs-progs'),
    ('mkfs.xfs', False, 'xfsprogs'), ('xfs_growfs', False, 'xfsprogs'),
    ('mkntfs', False, 'ntfs-3g'), ('ntfsresize', False, 'ntfs-3g'),
    ('mkfs.exfat', False, 'exfatprogs'),
    ('mkfs.f2fs', False, 'f2fs-tools'), ('resize.f2fs', False, 'f2fs-tools'),
    ('mkfs.fat', False, 'dosfstools'), ('fatresize', False, 'fatresize'),
]
HOST_DIRS = ('/usr/local/sbin', '/usr/local/bin', '/usr/sbin', '/usr/bin', '/sbin', '/bin')
INSTALLER_FILES = ('engine.py', 'diskmgr.py', 'partui.py', 'fatfs.py', 'fbgui.py', 'fontspec.py', 'installer.py', 'media.py',
                   'policy.py', 'autoinstall.py', 'fatread.py')


def log(*a):
    print('  ', *a, flush=True)


# ---------------------------------------------------------------------------------- file helpers
def _resolve(rootfs, rel):
    """Resolve symlinks using the image root, never the build host's root."""
    pending, resolved, links = rel.split('/'), [], 0
    while pending:
        part = pending.pop(0)
        if part in ('', '.'):
            continue
        if part == '..':
            if resolved:
                resolved.pop()
            continue
        path = os.path.join(rootfs, *resolved, part)
        if os.path.islink(path):
            links += 1
            if links > 40:
                raise OSError('too many image symlinks: ' + rel)
            target = os.readlink(path)
            if target.startswith('/'):
                resolved = []
            pending = target.split('/') + pending
        else:
            resolved.append(part)
    return '/'.join(resolved)


def _resolve_parent(rootfs, rel):
    d, b = os.path.split(rel)
    return os.path.join(_resolve(rootfs, d), b)


def install_path(rootfs, live, rel, seen=None):
    """Copy one path (following symlink chains, preserving them) from rootfs into live."""
    seen = seen if seen is not None else set()
    rel = _resolve_parent(rootfs, rel.lstrip('/'))
    if rel in seen:
        return rel
    seen.add(rel)
    src, dst = os.path.join(rootfs, rel), os.path.join(live, rel)
    if not os.path.lexists(src):
        raise FileNotFoundError(rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.islink(src):
        tgt = os.readlink(src)
        if not os.path.lexists(dst):
            os.symlink(tgt, dst)
        trel = tgt.lstrip('/') if tgt.startswith('/') else os.path.normpath(os.path.join(os.path.dirname(rel), tgt))
        install_path(rootfs, live, trel, seen)
    elif os.path.isdir(src):
        os.makedirs(dst, exist_ok=True)
    elif not os.path.exists(dst):
        shutil.copy2(src, dst)
    return rel


def is_elf(path):
    try:
        with open(path, 'rb') as f:
            return f.read(4) == b'\x7fELF'
    except OSError:
        return False


def ldd(rootfs, rel):
    """Shared objects needed by an ELF file, as rootfs-relative paths (uses the rootfs's own ldd)."""
    r = subprocess.run(['chroot', rootfs, '/usr/bin/ldd', '/' + rel], capture_output=True, text=True)
    deps = []
    for line in r.stdout.splitlines():
        m = re.search(r'=>\s+(/\S+)', line) or re.match(r'\s*(/\S+)\s+\(0x', line)
        if m:
            deps.append(m.group(1).lstrip('/'))
        elif 'not found' in line:
            raise RuntimeError('%s: unresolved dependency: %s' % (rel, line.strip()))
    return deps


def install_elf(rootfs, live, rel, seen):
    real = install_path(rootfs, live, rel, seen)
    full = os.path.join(rootfs, _resolve(rootfs, real))
    if is_elf(full):
        for d in ldd(rootfs, real):
            install_path(rootfs, live, d, seen)


def find_bin(rootfs, name):
    for d in ('usr/bin', 'usr/sbin'):
        if os.path.lexists(os.path.join(rootfs, d, name)):
            return d + '/' + name
    return None


# ---------------------------------------------------------------------------------- modules
def initrd_modules(rootfs, kver):
    """Module paths (relative to the module dir) that the shipped initrd carries."""
    listing = subprocess.run(['lsinitramfs', os.path.join(rootfs, 'boot/initrd.img-' + kver)],
                             check=True, capture_output=True, text=True).stdout
    pattern = r'(?:usr/)?lib/modules/' + re.escape(kver) + r'/(kernel/.*\.ko(?:\.\w+)?)$'
    return sorted({m.group(1) for line in listing.splitlines()
                   if (m := re.fullmatch(pattern, line.removeprefix('./')))})


def module_closure(rootfs, kver, wanted_paths, extra_names):
    base = os.path.join(rootfs, 'usr/lib/modules', kver)
    dep = {}
    for line in open(os.path.join(base, 'modules.dep')):
        k, _, v = line.strip().partition(':')
        dep[k] = v.split()
    byname = {}
    for k in dep:
        byname.setdefault(re.sub(r'\.ko(\.\w+)?$', '', os.path.basename(k)).replace('-', '_'), k)
    todo = list(wanted_paths)
    for n in extra_names:
        k = byname.get(n.replace('-', '_'))
        if k:
            todo.append(k)
        else:
            log('note: module %s not present in this kernel' % n)
    out = set()
    while todo:
        k = todo.pop()
        if k in out or k not in dep:
            continue
        out.add(k)
        todo += dep[k]
    return sorted(out)


# ---------------------------------------------------------------------------------- cpio
def write_cpio_gz(root, out_path, nodes=(), level=6):
    """newc cpio of `root` (+ device nodes), gzip-compressed, as the kernel expects for an initramfs."""
    comp = zlib.compressobj(level, zlib.DEFLATED, 31)
    ino = [0]
    with open(out_path, 'wb') as out:
        def emit(chunk):
            out.write(comp.compress(chunk))

        def entry(name, mode, data=b'', rdev=(0, 0), mtime=0, nlink=1):
            ino[0] += 1
            nm = name.encode() + b'\0'
            hdr = b'070701' + b''.join(b'%08X' % v for v in (
                ino[0], mode, 0, 0, nlink, mtime, len(data), 0, 0, rdev[0], rdev[1], len(nm), 0))
            emit(hdr + nm + b'\0' * ((-(110 + len(nm))) % 4))
            return len(data)

        def body(data):
            emit(data + b'\0' * ((-len(data)) % 4))

        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            rel = os.path.relpath(dirpath, root)
            if rel != '.':
                st = os.lstat(dirpath)
                entry(rel, st.st_mode, mtime=int(st.st_mtime), nlink=2)
            for fn in sorted(filenames) + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
                p = os.path.join(dirpath, fn)
                name = os.path.normpath(os.path.join(rel, fn))
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode):
                    t = os.readlink(p).encode()
                    entry(name, st.st_mode, t, mtime=int(st.st_mtime))
                    body(t)
                elif stat.S_ISREG(st.st_mode):
                    data = open(p, 'rb').read()
                    entry(name, st.st_mode, data, mtime=int(st.st_mtime))
                    body(data)
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for name, mode, major, minor in nodes:
            entry(name, mode, rdev=(major, minor))
        entry('TRAILER!!!', 0)
        out.write(comp.flush())
    return os.path.getsize(out_path)


# ---------------------------------------------------------------------------------- main assembly
INIT = r'''#!/bin/sh
# ouatos live installer: PID 1 of the initramfs
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export HOME=/root TERM=linux LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1
mount -t proc -o nosuid,nodev,noexec proc /proc
mount -t sysfs -o nosuid,nodev,noexec sysfs /sys
mount -t devtmpfs -o mode=0755,nosuid devtmpfs /dev
mkdir -p /dev/pts /dev/shm
mount -t devpts devpts /dev/pts
mount -t tmpfs -o mode=1777 tmpfs /dev/shm
mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs /run
mount -t tmpfs -o mode=1777 tmpfs /tmp
[ -d /sys/firmware/efi ] && mount -t efivarfs efivarfs /sys/firmware/efi/efivars 2>/dev/null
echo "3 3 1 3" > /proc/sys/kernel/printk 2>/dev/null
mkdir -p /run/iso /mnt/target /run/udev
CMDLINE=$(cat /proc/cmdline)

emergency() {
    echo; echo "*** $1"
    echo "*** Dropping to a shell. 'exit' retries the installer; 'reboot' restarts the computer."
    setsid -c bash </dev/tty1 >/dev/tty1 2>&1 || bash
}

# --- drivers -------------------------------------------------------------------------------
# Three independent routes, so one failing cannot leave us without a disk or CD-ROM:
#  1. udev coldplug (also handles hotplug later)
#  2. a driver for every device alias that sysfs shows (works without udev)
#  3. a fixed list of storage / USB / input drivers, loaded whether or not hardware is announced yet
MEDIA=/opt/ouatos-installer/media.py
BOOTLOG=/run/boot.log
DRIVERS="scsi_mod libata ahci ata_piix ata_generic pata_acpi sr_mod sd_mod cdrom sg virtio_pci virtio_blk virtio_scsi nvme usb_storage uas xhci_pci ehci_pci ohci_pci uhci_hcd usbhid hid_generic psmouse virtio_input mptspi mptsas vmw_pvscsi hv_storvsc sdhci_pci mmc_block isofs evdev"
load_modules() {
    find /sys/devices -name modalias -type f 2>/dev/null | xargs cat 2>/dev/null | sort -u | xargs modprobe -b -a -q 2>/dev/null
}
load_drivers() {
    for m in $DRIVERS; do modprobe -q $m 2>/dev/null; done
}
/usr/lib/systemd/systemd-udevd --daemon --resolve-names=never 2>>$BOOTLOG
udevadm trigger --type=subsystems --action=add 2>>$BOOTLOG
udevadm trigger --type=devices --action=add 2>>$BOOTLOG
udevadm settle --timeout=30 2>>$BOOTLOG
load_modules
load_drivers

case "$CMDLINE" in *ouatos.shell=1*) emergency "ouatos.shell=1 was given";; esac

# The medium is found by scanning every block device for an ISO 9660 volume labelled ouatos_install and
# read straight from the device by the installer: no mount, so no dependence on the kernel's isofs driver.
find_media() {
    for dev in $(python3 $MEDIA find 2>>$BOOTLOG); do
        if python3 $MEDIA check "$dev" >>$BOOTLOG 2>&1; then
            echo "$dev" > /run/media.dev
            return 0
        fi
    done
    return 1
}

diagnose() {
    echo "--- what the installer can see ---"; python3 $MEDIA list
    echo "--- loaded kernel modules: $(wc -l < /proc/modules) ---"; lsmod | head -30
    echo "--- boot log (tail) ---"; tail -12 $BOOTLOG
    echo "--- kernel messages (tail) ---"; dmesg | tail -25
}

tries=0
until find_media; do
    tries=$((tries + 1))
    [ $tries -ge 60 ] && break
    echo "Waiting for the installation medium ($tries)..." >/dev/tty1 2>/dev/null
    [ $((tries % 10)) -eq 0 ] && { python3 $MEDIA list >/dev/tty1 2>&1; load_drivers; }
    udevadm trigger --action=add 2>/dev/null; udevadm settle --timeout=5 2>/dev/null
    load_modules
    sleep 1
done
while [ ! -s /run/media.dev ]; do
    diagnose >/dev/tty1 2>&1
    emergency "The installation medium was not found (looked for an ISO 9660 volume labelled ouatos_install)."
    find_media || true
done

while :; do
    python3 /opt/ouatos-installer/installer.py
    emergency "The installer stopped (exit status $?)."
done
'''

SBIN_REBOOT = '#!/bin/sh\nsync\necho 1 > /proc/sys/kernel/sysrq\necho %s > /proc/sysrq-trigger\n'


def find_host_tool(name, dirs=HOST_DIRS):
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)


class BundleError(Exception):
    """A host program cannot be bundled completely (a library or the loader is missing...)."""


def elf_info(path):
    """(interpreter path or None, [DT_NEEDED sonames]) of a 64-bit little-endian ELF file.

    Read from the file itself rather than from the text `ldd` prints, so a missing library cannot hide in a line the
    parser does not understand.  Raises BundleError if the file is not such an ELF."""
    with open(path, 'rb') as f:
        data = f.read()
    if data[:4] != b'\x7fELF' or len(data) < 64:
        raise BundleError('%s is not an ELF program' % path)
    if data[4] != 2 or data[5] != 1:
        raise BundleError('%s is not a 64-bit little-endian ELF (only those are handled)' % path)
    phoff, = struct.unpack_from('<Q', data, 0x20)
    phentsize, phnum = struct.unpack_from('<HH', data, 0x36)
    loads, interp, dynamic = [], None, None
    for i in range(phnum):
        p_type, _flags, off, vaddr, _paddr, filesz, _memsz, _align = struct.unpack_from('<IIQQQQQQ', data, phoff + i * phentsize)
        if p_type == 1:
            loads.append((vaddr, filesz, off))
        elif p_type == 3:
            interp = data[off:off + filesz].split(b'\0', 1)[0].decode()
        elif p_type == 2:
            dynamic = (off, filesz)
    if dynamic is None:
        return interp, []
    needed, strtab = [], None
    for pos in range(dynamic[0], dynamic[0] + dynamic[1], 16):
        tag, val = struct.unpack_from('<qQ', data, pos)
        if tag == 0:
            break
        if tag == 1:
            needed.append(val)
        elif tag == 5:
            strtab = val

    def file_offset(vaddr):
        for va, size, off in loads:
            if va <= vaddr < va + size:
                return off + (vaddr - va)
        raise BundleError('%s: dynamic string table is not inside a loadable segment' % path)
    if needed and strtab is None:
        raise BundleError('%s: dynamic section has no string table' % path)
    base = file_offset(strtab) if strtab is not None else 0
    return interp, [data[base + o:data.index(b'\0', base + o)].decode() for o in needed]


def host_library_map(hostpath):
    """soname -> host path, from `ldd`.  A library ldd could not find raises BundleError (naming it) instead of being skipped."""
    r = subprocess.run(['ldd', hostpath], capture_output=True, text=True)
    out, missing = {}, []
    for line in r.stdout.splitlines():
        line = line.strip()
        m = re.match(r'(\S+)\s+=>\s+(.*)$', line)
        if m:
            soname, rest = m.group(1), m.group(2)
            if 'not found' in rest:
                missing.append(soname)
                continue
            p = re.match(r'(/\S+)', rest)
            if p:
                out[soname] = p.group(1)
            continue
        m = re.match(r'(/\S+)\s+\(0x', line)               # the loader, listed without "=>"
        if m:
            out[os.path.basename(m.group(1))] = m.group(1)
    if missing:
        raise BundleError('%s needs libraries that are not installed on the build host: %s' % (hostpath, ', '.join(missing)))
    if r.returncode != 0 and not out:
        raise BundleError('ldd failed on %s (exit status %d): %s' % (hostpath, r.returncode, (r.stdout + r.stderr).strip()[:200]))
    return out


def resolve_host_tool(hostpath):
    """Everything needed to run `hostpath` from a private directory: (loader path or None, {name: host path}).

    The libraries come from ldd; the list is then checked against the ELF headers of the program and of every library in
    the closure, so a library ldd did not report, or that is not a regular file, stops the build."""
    interp, needed = elf_info(hostpath)
    if interp is None:
        if needed:
            raise BundleError('%s needs %s but names no program interpreter' % (hostpath, ', '.join(needed)))
        return None, {}                                         # static: nothing else to copy
    if not os.path.exists(interp):
        raise BundleError('the program interpreter %s of %s does not exist on the build host' % (interp, hostpath))
    where = host_library_map(hostpath)
    loader_name = os.path.basename(interp)
    libs = {loader_name: os.path.realpath(interp)}
    todo, seen = list(needed), set()
    while todo:
        so = todo.pop()
        if so in seen or so == loader_name:
            continue
        seen.add(so)
        path = where.get(so)
        if not path:
            raise BundleError('%s needs %s, which `ldd` did not report: refusing to guess' % (hostpath, so))
        real = os.path.realpath(path)
        if not os.path.isfile(real):
            raise BundleError('%s (needed by %s) is not a file: %s' % (so, hostpath, path))
        libs[so] = real
        todo += elf_info(real)[1]
    return interp, libs


def check_private_dir(hl, root_files):
    """Every ELF in the private directory must find all its DT_NEEDED files there (the loader included)."""
    for fn in sorted(set(root_files)):
        _interp, needed = elf_info(os.path.join(hl, fn))
        for so in needed:
            if not os.path.isfile(os.path.join(hl, so)):
                raise BundleError('%s was bundled but its library %s was not' % (fn, so))


def bundle_host_tool(live, name, hostpath, wrapper=None, env=''):
    """Copy a build-host program and every library it needs into /opt/hostlibs and make /usr/local/sbin/<wrapper> start it
    with that private loader.  The program keeps the name the installer asks for (not the symlink target's name): some
    tools are one binary that behaves according to argv[0] (resize.f2fs is fsck.f2fs).

    Everything is resolved and checked before anything is copied; a library that cannot be found, a missing loader or a
    library conflict raises BundleError (naming it) and leaves the live tree untouched.  Libraries opened at run time with
    dlopen() cannot be seen this way; tests/test_bundle.py runs every tool from an otherwise empty chroot for those."""
    hostpath = os.path.realpath(hostpath) if not os.path.isabs(hostpath) else hostpath
    loader, libs = resolve_host_tool(hostpath)
    hl = os.path.join(live, 'opt/hostlibs')
    for so, src in libs.items():                                # a name already bundled must be the same file
        dst = os.path.join(hl, so)
        if os.path.exists(dst) and not filecmp.cmp(src, dst, shallow=False):
            raise BundleError('%s: library %s differs from the one bundled for another tool' % (name, so))
    if os.path.exists(os.path.join(hl, name)) and not filecmp.cmp(os.path.realpath(hostpath), os.path.join(hl, name), shallow=False):
        raise BundleError('%s is already bundled as a different program' % name)
    os.makedirs(hl, exist_ok=True)
    shutil.copy2(os.path.realpath(hostpath), os.path.join(hl, name))
    for so, src in libs.items():
        dst = os.path.join(hl, so)
        if not os.path.exists(dst):
            shutil.copy2(src, dst)
    if loader is not None:
        lp = os.path.join(hl, os.path.basename(loader))
        if not os.path.isfile(lp):
            raise BundleError('the loader %s was not copied for %s' % (os.path.basename(loader), name))
        os.chmod(lp, os.stat(lp).st_mode | 0o111)               # it is started directly: it must be executable
        check_private_dir(hl, [name] + list(libs))
        start = '/opt/hostlibs/%s --library-path /opt/hostlibs /opt/hostlibs/%s' % (os.path.basename(loader), name)
    else:
        start = '/opt/hostlibs/%s' % name
    wrapper = wrapper or name
    os.makedirs(os.path.join(live, 'usr/local/sbin'), exist_ok=True)
    path = os.path.join(live, 'usr/local/sbin', wrapper)
    open(path, 'w').write('#!/bin/sh\n%sexec %s "$@"\n' % (env, start))
    os.chmod(path, 0o755)


def build_live(rootfs, live, kver, installer_dir, font_path, hostmke2fs='/usr/sbin/mke2fs'):
    if os.path.exists(live):
        shutil.rmtree(live)
    os.makedirs(live)
    for link, tgt in (('bin', 'usr/bin'), ('sbin', 'usr/sbin'), ('lib', 'usr/lib'), ('lib64', 'usr/lib64')):
        os.symlink(tgt, os.path.join(live, link))
    for d in ('proc', 'sys', 'dev', 'run', 'tmp', 'mnt', 'root', 'etc', 'var/tmp', 'opt', 'usr/local/sbin', 'usr/local/bin'):
        os.makedirs(os.path.join(live, d), exist_ok=True)
    os.chmod(os.path.join(live, 'tmp'), 0o1777)
    seen = set()

    log('binaries + libraries')
    missing = []
    for b in BINARIES:
        rel = find_bin(rootfs, b)
        if rel:
            install_elf(rootfs, live, rel, seen)
        else:
            missing.append(b)
    log('(not in rootfs, skipped: %s)' % ' '.join(missing))
    for rel in ('usr/lib/systemd/systemd-udevd',):
        install_elf(rootfs, live, rel, seen)
    # udev dlopen()s libkmod to load drivers and engine.py dlopen()s libzstd to unpack rootfs; ldd cannot see dlopen()
    for rel in ('usr/lib/x86_64-linux-gnu/libkmod.so.2', 'usr/lib/x86_64-linux-gnu/libzstd.so.1'):
        install_elf(rootfs, live, rel, seen)

    pyver = os.path.basename(os.path.realpath(os.path.join(rootfs, 'usr/bin/python3')))     # e.g. python3.13
    log('python3 + standard library (%s)' % pyver)
    install_elf(rootfs, live, 'usr/bin/' + pyver, seen)
    install_path(rootfs, live, 'usr/bin/python3', seen)
    shutil.copytree(os.path.join(rootfs, 'usr/lib', pyver), os.path.join(live, 'usr/lib', pyver),
                    symlinks=True, ignore=PY_IGNORE, dirs_exist_ok=True)
    dyn = os.path.join(live, 'usr/lib', pyver, 'lib-dynload')
    for so in sorted(os.listdir(dyn)):
        for d in ldd(rootfs, 'usr/lib/%s/lib-dynload/%s' % (pyver, so)):
            install_path(rootfs, live, d, seen)

    log('udev + modprobe configuration')
    for d in ('usr/lib/udev', 'usr/lib/modprobe.d'):
        shutil.copytree(os.path.join(rootfs, d), os.path.join(live, d), symlinks=True, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('hwdb.bin', 'hwdb.d'))
    for root_, _, files in os.walk(os.path.join(live, 'usr/lib/udev')):
        for f in files:
            p = os.path.join(root_, f)
            if is_elf(p):
                for d in ldd(rootfs, os.path.relpath(p, live)):
                    install_path(rootfs, live, d, seen)
    for f in ('etc/passwd', 'etc/group', 'etc/nsswitch.conf', 'usr/lib/os-release'):
        if os.path.lexists(os.path.join(rootfs, f)):
            install_path(rootfs, live, f, seen)
    os.symlink('../usr/lib/os-release', os.path.join(live, 'etc/os-release'))
    os.symlink('/proc/self/mounts', os.path.join(live, 'etc/mtab'))
    open(os.path.join(live, 'etc/fstab'), 'w').write('')

    log('kernel modules')
    want = initrd_modules(rootfs, kver)
    chosen = module_closure(rootfs, kver, want, EXTRA_MODULES)
    mdir = 'usr/lib/modules/' + kver
    for k in chosen:
        dst = os.path.join(live, mdir, k)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(rootfs, mdir, k), dst)
    for f in ('modules.builtin', 'modules.builtin.modinfo', 'modules.order'):
        shutil.copy2(os.path.join(rootfs, mdir, f), os.path.join(live, mdir, f))
    mnt = os.path.join(rootfs, 'mnt/live')
    os.makedirs(mnt, exist_ok=True)
    subprocess.run(['mount', '--bind', live, mnt], check=True)
    try:
        subprocess.run(['chroot', rootfs, '/usr/sbin/depmod', '-b', '/mnt/live', kver], check=True)
    finally:
        subprocess.run(['umount', mnt], check=True)
        os.rmdir(mnt)
    msize = sum(os.path.getsize(os.path.join(live, mdir, k)) for k in chosen)
    log('%d modules (%.1f MiB)' % (len(chosen), msize / 2**20))

    log('file-system tools (bundled from the build host: the OS image ships no e2fsprogs and friends)')
    try:
        bundle_host_tool(live, 'mke2fs', hostmke2fs, wrapper='mkfs.ext4', env='export MKE2FS_CONFIG=/opt/hostlibs/mke2fs.conf\n')
    except BundleError as e:
        raise SystemExit('cannot bundle mke2fs: %s' % e)
    shutil.copy2('/etc/mke2fs.conf', os.path.join(live, 'opt/hostlibs/mke2fs.conf'))
    got, skipped = ['mke2fs'], []
    for name, required, package in HOST_TOOLS:
        host = find_host_tool(name)
        if not host:
            if required:
                raise SystemExit('build host lacks %s (package %s), which the installer needs' % (name, package))
            skipped.append('%s (%s)' % (name, package))
            continue
        try:
            bundle_host_tool(live, name, host)
        except BundleError as e:
            if required:
                raise SystemExit('cannot bundle %s (package %s): %s' % (name, package, e))
            skipped.append('%s (%s: %s)' % (name, package, e))
            continue
        got.append(name)
    log('bundled: ' + ' '.join(got))
    if skipped:
        log('WARNING: not bundled, so the installer cannot offer the matching file system or resize: ' + ', '.join(skipped))
    hsize = sum(os.path.getsize(os.path.join(live, 'opt/hostlibs', f)) for f in os.listdir(os.path.join(live, 'opt/hostlibs')))
    log('%.1f MiB of tools and libraries' % (hsize / 2**20))

    log('installer')
    idst = os.path.join(live, 'opt/ouatos-installer')
    os.makedirs(idst)
    shutil.copy2(font_path, os.path.join(idst, 'font.bin'))
    for f in INSTALLER_FILES:
        shutil.copy2(os.path.join(installer_dir, f), idst)
    log('pre-compiling Python bytecode')
    mnt = os.path.join(rootfs, 'mnt/live')
    os.makedirs(mnt, exist_ok=True)
    subprocess.run(['mount', '--bind', live, mnt], check=True)
    try:
        for d, shown in (('/mnt/live/usr/lib/' + pyver, '/usr/lib/' + pyver),
                         ('/mnt/live/opt/ouatos-installer', '/opt/ouatos-installer')):
            subprocess.run(['chroot', rootfs, '/usr/bin/python3', '-m', 'compileall', '-q', '-d', shown, d], check=True)
    finally:
        subprocess.run(['umount', mnt], check=True)
        os.rmdir(mnt)
    for name, arg in (('reboot', 'b'), ('poweroff', 'o')):
        p = os.path.join(live, 'usr/local/sbin', name)
        open(p, 'w').write(SBIN_REBOOT % arg)
        os.chmod(p, 0o755)
    open(os.path.join(live, 'init'), 'w').write(INIT)
    os.chmod(os.path.join(live, 'init'), 0o755)
    total = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(live) for f in fs if not os.path.islink(os.path.join(r, f)))
    log('live tree: %.1f MiB' % (total / 2**20))
    return chosen

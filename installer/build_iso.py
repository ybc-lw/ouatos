#!/usr/bin/env python3
"""Builds the ouatos installer ISO from a rootfs .tar.zst.

usage: build_iso.py ROOTFS.tar.zst [OUTPUT.iso] [--work DIR] [--no-firmware] [--firmware-dir DIR]
                    [--firmware-suite SUITE] [--firmware-mirror URL] [--firmware-pkgs PKG,PKG,...]
                    [--kernel-args ARGS]

OUTPUT.iso defaults to ouatos-<VERSION_ID>-installer-amd64.iso in the current directory, where VERSION_ID is read from
the image's /etc/os-release.

Network adapter firmware: unless --no-firmware is given, the Debian firmware-* packages listed in build/firmware.py
are fetched with `apt-get download` from the non-free-firmware component of the suite the image is based on (read from
the image's apt sources, or --firmware-suite) and put on the ISO; the installer installs the ones whose adapters it finds.
--firmware-dir DIR uses .deb files you downloaded yourself instead of the network.

Unattended installation needs no build option: write the ISO to a USB stick, put a file autoinstall.conf into the first
partition of the stick (see AUTOINSTALL.md) and boot it; the installer finds the file and installs without asking.
--kernel-args adds kernel options to every boot entry, e.g. --kernel-args "console=ttyS0,115200n8" to follow a headless
install on a serial port.

Needs root (chroot/mount), Python 3 with Pillow (font atlas), e2fsprogs (mke2fs, e2fsck, resize2fs: bundled into the installer;
the optional btrfs-progs, xfsprogs, ntfs-3g, exfatprogs, f2fs-tools, dosfstools and fatresize are bundled too when installed, and
the installer offers exactly the file systems whose tools it finds), lsinitramfs (initramfs-tools-core), and
no external ISO authoring tools: ISO 9660, El Torito (UEFI), FAT and cpio are written by the code in build/.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, 'installer'), os.path.join(HERE, 'build')]
import engine
import fatfs
import firmware
import gen_font
import isowriter
import mklive
import policy
import rootfs_info

EFI_MODS = ['iso9660', 'fat', 'part_msdos', 'part_gpt', 'search', 'search_label', 'search_fs_file', 'normal',
            'configfile', 'linux', 'boot', 'echo', 'test', 'gzio', 'efi_gop', 'all_video']
# Directories the installer needs in the image: it creates none itself.
REQUIRED_DIRS = ['dev', 'proc', 'sys', 'run', 'tmp', 'boot']
WANTED_DIRS = ['boot/efi', 'etc/modules-load.d']
WANTED_DIR_NOTES = {
    'boot/efi': 'the installed system will have no mount point for the EFI system partition',
    'etc/modules-load.d': 'matched network drivers will not be configured for boot loading',
}
# Embedded configs are read by GRUB's rescue parser: use simple commands only.
EARLY_CFG = ('search --no-floppy --label --set=root %s\n'
             'set prefix=($root)/boot/grub\n')


def step(msg):
    print('\n==> ' + msg, flush=True)


def run(cmd, **kw):
    r = subprocess.run(cmd, **kw)
    if r.returncode:
        raise SystemExit('command failed: %s' % ' '.join(map(str, cmd)))
    return r


def unmount_under(path):
    """Never let a stale bind mount (/dev, /proc ...) inside the work dir be traversed by rmtree."""
    path = os.path.realpath(path)
    mounts = []
    with open('/proc/mounts') as f:
        for line in f:
            mp = line.split()[1].replace('\\040', ' ').replace('\\011', '\t').replace('\\012', '\n').replace('\\134', '\\')
            if mp == path or mp.startswith(path + '/'):
                mounts.append(mp)
    for m in sorted(mounts, key=len, reverse=True):
        subprocess.run(['umount', '-l', m], check=True)


def read_version_id(rootfs):
    """VERSION_ID from the image's /etc/os-release (resolved inside the image, never against the build host)."""
    for rel in ('etc/os-release', 'usr/lib/os-release'):
        try:
            with open(policy.tpath(rootfs, rel, follow=True)) as f:
                version = engine.parse_os_release(f.read()).get('VERSION_ID', '')
        except OSError:
            continue
        if version:
            return version
        break                                   # /etc/os-release exists but has no VERSION_ID: do not guess
    raise SystemExit('the image\'s /etc/os-release has no VERSION_ID; pass OUTPUT.iso explicitly')


def default_iso_name(version_id):
    safe = re.sub(r'[^A-Za-z0-9._+-]', '_', version_id)
    return '%s-%s-installer-amd64.iso' % (engine.BRAND, safe)


def check_image_dirs(rootfs):
    """The installer creates no directories: refuse an image that lacks the ones it works in."""
    def real_dir(rel):
        try:
            return os.path.isdir(policy.tpath(rootfs, rel, follow=True))
        except OSError:
            return False
    missing = [d for d in REQUIRED_DIRS if not real_dir(d)]
    if missing:
        raise SystemExit('the OS image lacks required directories: %s\n'
                         '(build the archive so that it keeps empty directories, owners and modes)'
                         % ', '.join('/' + d for d in missing))
    for d in WANTED_DIRS:
        if not real_dir(d):
            note = WANTED_DIR_NOTES.get(d, 'some features may be unavailable')
            print('\n   *** WARNING: /%s is missing from the image; %s.\n' % (d, note))


KERNEL_ARGS_OK = re.compile(r'[A-Za-z0-9_.,:=/+@ -]*')      # nothing GRUB's script language would interpret


def grub_cfg(sysname, label, kernel_args=''):
    """The boot menu. The first entry installs unattended by itself if the stick holds an autoinstall.conf (installer.py
    looks); "text mode" never does (ouatos.auto=0), so an attended install is always possible."""
    entries = [('Install ' + sysname, ''), ('Install %s (text mode)' % sysname, ' ouatos.text=1 ouatos.auto=0')]
    entries.append(('Debug shell (no installer)', ' ouatos.shell=1'))
    if kernel_args:
        kernel_args = ' ' + kernel_args.strip()
    cfg = ['# Boot menu of the %s installer (generated by build_iso.py)' % engine.BRAND,
           'set timeout=5', 'set default=0', 'insmod all_video', 'insmod font',
           'if loadfont /boot/grub/fonts/unicode.pf2; then',
           '  insmod gfxterm',
           '  set gfxmode=1920x1080,1366x768,1280x720,1024x768,auto',
           '  set gfxpayload=keep',
           '  terminal_output gfxterm',
           'fi', 'set menu_color_normal=light-gray/black', 'set menu_color_highlight=white/blue', '']
    for title, extra in entries:
        cfg += ["menuentry '%s' --class %s {" % (title, engine.BRAND),
                '  linux /boot/vmlinuz quiet loglevel=3%s%s' % (extra, kernel_args),
                '  initrd /boot/initrd.img', '}']
    cfg += ["menuentry 'Restart' {", '  insmod reboot', '  reboot', '}',
            "menuentry 'Power off' {", '  insmod halt', '  halt', '}', '']
    return '\n'.join(cfg)


def parse_args(argv):
    ap = argparse.ArgumentParser(usage='build_iso.py ROOTFS.tar.zst [OUTPUT.iso] [options]', add_help=True,
                                 description=__doc__.split('\n\n')[1] if __doc__ else None)
    ap.add_argument('rootfs', metavar='ROOTFS.tar.zst')
    ap.add_argument('output', metavar='OUTPUT.iso', nargs='?')
    ap.add_argument('--work', default='/tmp/ouatos-build', metavar='DIR', help='scratch directory')
    ap.add_argument('--no-firmware', action='store_true', help='do not put network adapter firmware on the ISO')
    ap.add_argument('--firmware-dir', metavar='DIR', help='use the firmware .deb files in DIR instead of downloading')
    ap.add_argument('--firmware-suite', metavar='SUITE', help='Debian suite to download from (default: from the image)')
    ap.add_argument('--firmware-mirror', metavar='URL', default=firmware.DEFAULT_MIRROR)
    ap.add_argument('--kernel-args', metavar='ARGS', default='',
                    help='kernel options added to every boot entry, e.g. "console=ttyS0,115200n8"')
    ap.add_argument('--firmware-pkgs', metavar='PKG,PKG', default=','.join(firmware.DEFAULT_PACKAGES),
                    help='firmware packages to consider (default: %(default)s)')
    args = ap.parse_intermixed_args(argv)             # options may sit between the two positional arguments, as before
    if not KERNEL_ARGS_OK.fullmatch(args.kernel_args):
        ap.error('--kernel-args: only letters, digits and _ . , : = / + @ - and spaces are allowed')
    return args



def main():
    args = parse_args(sys.argv[1:])
    work, tarball, out_iso = args.work, args.rootfs, args.output
    t0 = time.time()
    rootfs, live, iso_dir, fw_dir = [os.path.join(work, d) for d in ('rootfs', 'live', 'iso', 'firmware-iso')]
    os.makedirs(work, exist_ok=True)
    unmount_under(work)

    step('Reading the OS image (%s)' % tarball)
    info = rootfs_info.make_rootfs_info(tarball)
    osr, kver = info['os_release'], info['kernel']
    sysname, brand = engine.system_name(osr), engine.brand_name(osr)
    label = engine.ISO_LABEL
    print('   system name : %s   (from /usr/lib/os-release; brand "%s")' % (sysname, brand))
    print('   kernel      : %s   installed size: %d MiB' % (kver, info['installed_bytes'] >> 20))
    for f in info.get('lfs_pointers', []):
        print('\n   *** WARNING: %s is a Git LFS pointer file, not the real file (%.1f MiB expected).\n'
              '   *** The image was built without `git lfs pull`; the installed system will contain the stub.\n'
              % (f['path'], (f['expected_bytes'] or 0) / 2**20))

    step('Unpacking the OS image to use its kernel, GRUB, Python and tools')
    if os.path.islink(rootfs):
        os.unlink(rootfs)
    elif os.path.exists(rootfs):
        shutil.rmtree(rootfs)
    os.makedirs(rootfs)
    run(['tar', '--zstd', '-xf', tarball, '-C', rootfs, '--numeric-owner', '--xattrs', '--xattrs-include=*'])
    # tar's --zstd support needs the zstd binary on the build host
    if not os.path.exists(os.path.join(rootfs, 'usr/lib/os-release')):
        raise SystemExit('extraction failed')
    check_image_dirs(rootfs)
    if out_iso is None:
        out_iso = default_iso_name(read_version_id(rootfs))
        print('   output      : %s   (VERSION_ID from /etc/os-release)' % out_iso)

    if args.no_firmware:
        shutil.rmtree(fw_dir, ignore_errors=True)
        print('\n   network firmware: skipped (--no-firmware)')
    else:
        step('Collecting network adapter firmware (Debian %s)' % firmware.COMPONENT)
        shutil.rmtree(fw_dir, ignore_errors=True)
        pkgs = [p for p in args.firmware_pkgs.split(',') if p.strip()]
        bundle = firmware.build_bundle(rootfs, kver, os.path.join(fw_dir, 'firmware'), os.path.join(fw_dir, 'licenses'), work,
                                       names=[p.strip() for p in pkgs], suite=args.firmware_suite,
                                       mirror=args.firmware_mirror, deb_dir=args.firmware_dir)
        print('   %d packages, %.1f MiB' % (len(bundle), sum(e['size'] for e in bundle) / 2**20))

    step('Rendering the installer font atlas')
    gen_font.main(os.path.join(HERE, 'installer', 'font.bin'))

    step('Building the live installer environment')
    mklive.build_live(rootfs, live, kver, os.path.join(HERE, 'installer'))
    if os.path.islink(iso_dir):
        os.unlink(iso_dir)
    elif os.path.exists(iso_dir):
        shutil.rmtree(iso_dir)
    for d in ('boot/grub/fonts', 'ouatos/licenses', 'EFI/BOOT'):
        os.makedirs(os.path.join(iso_dir, d))
    if os.path.isdir(os.path.join(fw_dir, 'firmware')):
        shutil.copytree(os.path.join(fw_dir, 'firmware'), os.path.join(iso_dir, 'ouatos/firmware'))
        for f in os.listdir(os.path.join(fw_dir, 'licenses')):
            shutil.copy2(os.path.join(fw_dir, 'licenses', f), os.path.join(iso_dir, 'ouatos/licenses', f))
    n = mklive.write_cpio_gz(live, os.path.join(iso_dir, 'boot/initrd.img'),
                             [('dev/console', 0o020600, 5, 1), ('dev/null', 0o020666, 1, 3)])
    print('   initramfs: %.1f MiB' % (n / 2**20))
    shutil.copy2(os.path.join(rootfs, 'boot', 'vmlinuz-' + kver), os.path.join(iso_dir, 'boot/vmlinuz'))

    step('Building the UEFI bootloader image with the OS image\'s own GRUB')
    ob = os.path.join(rootfs, 'tmp/ob')
    os.makedirs(ob, exist_ok=True)
    with open(os.path.join(ob, 'early.cfg'), 'w') as f:
        f.write(EARLY_CFG % label)
    gfx = {}
    for plat, fmt, out, mods in (('x86_64-efi', 'x86_64-efi', 'bootx64.efi', EFI_MODS),):
        have = [m for m in mods if os.path.exists(os.path.join(rootfs, 'usr/lib/grub', plat, m + '.mod'))]
        run(['chroot', rootfs, '/usr/bin/grub-mkimage', '-O', fmt, '-d', '/usr/lib/grub/' + plat, '-o', '/tmp/ob/' + out,
             '-p', '/boot/grub', '-c', '/tmp/ob/early.cfg'] + have)
        with open(os.path.join(ob, out), 'rb') as f:
            gfx[out] = f.read()
        d = os.path.join(iso_dir, 'boot/grub', plat)
        os.makedirs(d)
        src = os.path.join(rootfs, 'usr/lib/grub', plat)
        for f in sorted(os.listdir(src)):
            if f.endswith(('.mod', '.lst')):
                shutil.copy2(os.path.join(src, f), d)
        print('   %-14s %6d bytes  (%d modules embedded)' % (out, len(gfx[out]), len(have)))
    shutil.copy2(os.path.join(rootfs, 'usr/share/grub/unicode.pf2'), os.path.join(iso_dir, 'boot/grub/fonts/unicode.pf2'))
    cfg = grub_cfg(sysname, label, kernel_args=args.kernel_args)
    with open(os.path.join(ob, 'grub.cfg'), 'w') as f:
        f.write(cfg)
    run(['chroot', rootfs, '/usr/bin/grub-script-check', '/tmp/ob/grub.cfg'])
    print('   grub.cfg passes grub-script-check')
    with open(os.path.join(iso_dir, 'boot/grub/grub.cfg'), 'w') as f:
        f.write(cfg)

    step('Building the EFI boot image (FAT)')
    efi = gfx['bootx64.efi']
    size = max(4, -(-(len(efi) + 600 * 1024) // (1 << 20))) << 20
    espimg = fatfs.make_fat_image({'EFI/BOOT/BOOTX64.EFI': efi}, size, fat_bits=16, label='OUATOSEFI',
                                  mtime=int(time.time()))
    print('   efi.img: %d MiB FAT16' % (size >> 20))

    step('Collecting installer payload and notices')
    with open(os.path.join(rootfs, 'usr/lib/os-release')) as src_f, \
         open(os.path.join(iso_dir, 'ouatos/os_release'), 'w') as dst_f:
        dst_f.write(src_f.read())
    with open(os.path.join(iso_dir, 'ouatos/rootfsinfo.json'), 'w') as f:
        json.dump(info, f)
    for src, name in (('/usr/share/doc/fonts-dejavu-core/copyright', 'DejaVu-fonts.txt'),
                      ('/usr/share/doc/e2fsprogs/copyright', 'e2fsprogs.txt'),
                      # file-system tools bundled into the installer (only those present on the build host are shipped)
                      ('/usr/share/doc/ntfs-3g/copyright', 'ntfs-3g.txt'),
                      ('/usr/share/doc/btrfs-progs/copyright', 'btrfs-progs.txt'),
                      ('/usr/share/doc/xfsprogs/copyright', 'xfsprogs.txt'),
                      ('/usr/share/doc/exfatprogs/copyright', 'exfatprogs.txt'),
                      ('/usr/share/doc/f2fs-tools/copyright', 'f2fs-tools.txt'),
                      ('/usr/share/doc/dosfstools/copyright', 'dosfstools.txt'),
                      ('/usr/share/doc/fatresize/copyright', 'fatresize.txt'),
                      ('/usr/share/doc/libparted2t64/copyright', 'libparted.txt'),
                      (os.path.join(rootfs, 'usr/share/doc/grub-common/copyright'), 'grub.txt'),
                      (os.path.join(rootfs, 'usr/share/doc/linux-image-%s/copyright' % kver), 'linux-kernel.txt')):
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(iso_dir, 'ouatos/licenses', name))
    with open(os.path.join(iso_dir, 'ouatos/README.txt'), 'w') as f:
        f.write(
            '%s installer medium\n\n'
            'Boots on UEFI machines only (Secure Boot must be off: the bootloader is unsigned) and installs %s.\n'
            'Contents: boot/ (kernel, installer initramfs, GRUB), ouatos/rootfs.tzst (the system that gets installed, your rootfs.tar.zst unchanged).\n'
            'ouatos/firmware/ (if present): Debian non-free-firmware packages for network adapters; the installer installs the\n'
            'ones whose adapters it finds in the machine.\n'
            'Unattended install: put a file autoinstall.conf into the first partition of the USB stick this ISO was written to.\n'
            'Third-party notices: ouatos/licenses/.\n' % (sysname, sysname))

    step('Writing the ISO 9660 image')
    iso = isowriter.ISO(label, sysid='LINUX', publisher=brand, preparer='build_iso.py',
                        app='%s installer' % brand, mtime=int(time.time()))
    iso.mkdir('/boot/grub')
    for root_, dirs, files in os.walk(iso_dir):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(root_, f)
            rel = '/' + os.path.relpath(p, iso_dir)
            iso.add_file(rel, src=p)
    iso.add_file('/boot/grub/efi.img', data=espimg)
    iso.add_file('/EFI/BOOT/BOOTX64.EFI', data=efi)
    iso.add_file('/ouatos/rootfs.tzst', src=tarball)   # ISO-safe name: reads the same with or without Rock Ridge
    r = iso.build(out_iso, efi_boot='/boot/grub/efi.img')
    print('   %s: %.1f MiB, %d sectors, %d directories' % (out_iso, os.path.getsize(out_iso) / 2**20, r['total_sectors'], r['dirs']))
    shutil.rmtree(ob, ignore_errors=True)
    print('\nDone in %.0f s.' % (time.time() - t0))


if __name__ == '__main__':
    main()


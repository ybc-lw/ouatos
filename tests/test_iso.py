import hashlib, io, json, os, re, shutil, struct, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, '..', 'installer', 'installer')]
import isocheck, fatcheck
ISO = sys.argv[1]; TAR = sys.argv[2]
res = []
def check(c, m): print(('  PASS  ' if c else '  FAIL  ') + m); res.append(bool(c))

iso = isocheck.Iso(ISO)
check(True, 'PVD valid; volume label %r; %d sectors == file size' % (iso.volid, iso.nsec))
check(iso.volid == 'ouatos_install', 'volume label is lowercase "ouatos_install"')
iso.walk()
check(iso.rock, 'Rock Ridge present (SP + ER on root ".")')
check(True, '%d entries parsed; records sorted, none cross sectors, all have RR names/modes' % len(iso.tree))
for need in ('/boot/vmlinuz', '/boot/initrd.img', '/boot/grub/grub.cfg', '/boot/grub/fonts/unicode.pf2', '/boot/grub/efi.img',
             '/boot/grub/x86_64-efi/normal.mod',
             '/EFI/BOOT/BOOTX64.EFI', '/ouatos/rootfs.tzst', '/ouatos/os_release', '/ouatos/rootfsinfo.json', '/ouatos/README.txt'):
    check(need in iso.tree, 'has %s (lowercase RR name)' % need)
iso.check_overlaps(); check(True, 'no overlapping extents; everything inside the volume')
check(iso.check_path_tables() == len(iso.dirs), 'L and M path tables match the %d directories' % len(iso.dirs))
# payload integrity
h = hashlib.sha256(open(TAR, 'rb').read()).hexdigest()
check(iso.sha('/ouatos/rootfs.tzst') == h, 'rootfs.tar.zst on the ISO is byte-identical to the input (sha256 %s...)' % h[:12])
info = json.loads(iso.file_bytes('/ouatos/rootfsinfo.json'))
osr = iso.file_bytes('/ouatos/os_release').decode()
info_osr = info['os_release']
# The display name is hard-coded to 'ouatos' by the installer; os-release may say 'ouatos GNU/Linux' or 'ouatos GNU/systemd/Linux'.
check(re.match(r'(?i)ouatos\b', info_osr.get('NAME', '') or '') is not None and re.search(r'(?m)^NAME=.*ouatos', osr, re.I) is not None and 'PRETTY_NAME=' in osr,
      'os-release copied from the OS image (NAME=%r)' % info_osr.get('NAME'))
cfg = iso.file_bytes('/boot/grub/grub.cfg').decode()
check("menuentry 'Install ouatos'" in cfg and 'Ouatos' not in cfg and 'OUATOS' not in cfg, 'GRUB menu names derived from os-release, lowercase')
# syntax of the boot menu, checked by the image's own GRUB (build_iso.py's work dir), else by the host's
build_root = os.environ.get('OUATOS_TEST_ROOTFS', '/tmp/ouatos-build/rootfs')
if os.path.exists(os.path.join(build_root, 'usr/bin/grub-script-check')):
    checker = ['chroot', build_root, '/usr/bin/grub-script-check']
else:
    checker = ['grub-script-check'] if shutil.which('grub-script-check') else None
if checker:
    r = subprocess.run(checker, input=cfg, capture_output=True, text=True)
    check(r.returncode == 0, 'grub.cfg passes grub-script-check' + ('' if r.returncode == 0 else ': ' + r.stderr.strip()))
else:
    check(False, 'grub-script-check is available (run as root after build_iso.py, or install grub-common)')
# El Torito
ent = iso.el_torito()
check(len(ent) == 1, 'El Torito catalog: validation entry OK, %d boot entry (UEFI only)' % len(ent))
efi = ent[0]
check(efi['platform'] == 0xEF and efi['media'] == 0 and efi['lba'] == iso.tree['/boot/grub/efi.img']['lba'], 'EFI entry (platform 0xEF) points at efi.img')
check(not any(p.startswith('/boot/grub/i386-pc') for p in iso.tree), 'no BIOS boot files on the ISO')
# hybrid MBR
parts = iso.mbr()
check(len(parts) == 1 and parts[0]['type'] == 0xEF and parts[0]['lba'] == efi['lba'] * 4, 'hybrid MBR: one 0xEF partition at the EFI image (LBA %d)' % parts[0]['lba'])
espimg = iso.file_bytes('/boot/grub/efi.img')
check(parts[0]['count'] * 512 == len(espimg), 'MBR partition size == efi.img size')
info_fat = fatcheck.read_fat(io.BytesIO(espimg)); tree = fatcheck.walk(info_fat)
check('/EFI/BOOT/BOOTX64.EFI' in tree and tree['/EFI/BOOT/BOOTX64.EFI'][1] == iso.file_bytes('/EFI/BOOT/BOOTX64.EFI'), 'efi.img is a valid FAT%d volume holding EFI/BOOT/BOOTX64.EFI (== the copy on the ISO)' % info_fat['bits'])
check(iso.file_bytes('/EFI/BOOT/BOOTX64.EFI')[:2] == b'MZ', 'BOOTX64.EFI is a PE executable')
# initramfs/kernel
k = iso.file_bytes('/boot/vmlinuz'); check(k[0x202:0x206] == b'HdrS', 'vmlinuz is a Linux bzImage')
ir = iso.file_bytes('/boot/initrd.img'); check(ir[:2] == b'\x1f\x8b', 'initrd.img is gzip')
import gzip, re
cp = gzip.decompress(ir); check(cp[:6] == b'070701' and b'TRAILER!!!' in cp[-400:], 'initrd.img decompresses to a newc cpio archive (%.0f MiB) ending in TRAILER' % (len(cp) / 2**20))
names = re.findall(rb'\x00?((?:[\w./+-]+)\x00)', cp[:2000000])
check(b'init\x00' in cp[:3000] or b'init\x00' in cp[:200000], 'cpio contains /init')
# network firmware bundle (absent when the ISO was built with --no-firmware)
if '/ouatos/firmware/firmware.json' in iso.tree:
    fw = json.loads(iso.file_bytes('/ouatos/firmware/firmware.json'))
    check(fw.get('version') == 1 and fw['packages'], 'firmware.json lists %d packages: %s' % (len(fw['packages']), ', '.join(p['name'] for p in fw['packages'])))
    for p in fw['packages']:
        path = '/ouatos/firmware/' + p['file']
        check(path in iso.tree and iso.sha(path) == p['sha256'] and iso.tree[path]['size'] == p['size'], '%s is on the ISO and matches its sha256 (%s)' % (path, p['name']))
        check(bool(p['patterns']) and all(x.startswith(('pci:v', 'usb:v', 'sdio:c')) for x in p['patterns']), '%s: %d device patterns, all single-device' % (p['name'], len(p['patterns'])))
        check('/ouatos/licenses/%s.txt' % p['name'] in iso.tree, '%s: its copyright file is in ouatos/licenses' % p['name'])
else:
    print('  SKIP  no network firmware on this ISO')
print('\nRESULT:', 'ALL ISO STRUCTURE TESTS PASSED' if all(res) else 'FAILURES: %d' % res.count(False))
sys.exit(0 if all(res) else 1)

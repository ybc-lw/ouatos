
"""Reads the OS image once at build time and records what the installer needs to know."""
import os
import re
import sys
import tarfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'installer'))
from engine import ZstdFile, parse_os_release


def make_rootfs_info(tar_path):
    users, groups, total, osr, kernel = [], [], 0, None, None
    lfs = []  # Git LFS pointer stubs: a sign the image was built without `git lfs pull`

    with ZstdFile(tar_path) as decoded, tarfile.open(fileobj=decoded, mode='r|') as tf:
        for m in tf:
            n = m.name[2:] if m.name.startswith('./') else m.name

            # Detect the kernel version before filtering non-regular files.
            # GNU tar may store one of the kernel's hard-linked paths as a
            # hard-link entry instead of a regular file.
            if n.startswith('boot/vmlinuz-') and (
                m.isreg() or m.islnk() or m.issym()
            ):
                kernel = n[len('boot/vmlinuz-'):]

            data = None

            if m.isreg():
                total += m.size

                if m.size < 400 or n in (
                    'etc/passwd',
                    'etc/group',
                    'usr/lib/os-release',
                ):
                    data = tf.extractfile(m).read()

                if (
                    data is not None
                    and 0 < m.size < 400
                    and data.startswith(b'version https://git-lfs.github.com/spec/v1')
                ):
                    mm = re.search(rb'size (\d+)', data)
                    lfs.append(dict(
                        path='/' + n,
                        expected_bytes=int(mm.group(1)) if mm else None,
                    ))

            if not m.isreg():
                continue

            if n == 'usr/lib/os-release':
                osr = parse_os_release(data.decode())

            elif n == 'etc/passwd':
                users = [
                    line.split(':')[0]
                    for line in data.decode().splitlines()
                    if line.strip()
                ]

            elif n == 'etc/group':
                groups = [
                    line.split(':')[0]
                    for line in data.decode().splitlines()
                    if line.strip()
                ]

        # Consume the remaining compressed data to validate every stream/footer.
        while decoded.read(1 << 20):
            pass

    if not osr:
        raise SystemExit('rootfs has no /usr/lib/os-release')

    if not kernel:
        raise SystemExit('rootfs has no /boot/vmlinuz-* kernel image')

    return dict(
        os_release=osr,
        system_users=users,
        system_groups=groups,
        installed_bytes=total,
        kernel=kernel,
        lfs_pointers=lfs,
        tar_bytes=os.path.getsize(tar_path),
    )


if __name__ == '__main__':
    import json
    print(json.dumps(make_rootfs_info(sys.argv[1]), indent=1))

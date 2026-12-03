"""Script `slim`: shrink the rootfs (old kernels, caches, docs, bytecode, extra boot files)."""
from __future__ import annotations

import os
import re
from pathlib import Path

from core.config import APT_OPTIONS, ROOTFS
from core.fsutil import delete_children, remove_path
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.mounts import mounts_under, unmount_all
from core.process import chroot_run

# Per-home cache locations (relative to /root and every /home/<user>).
HOME_CACHE_DIRS = [
    ".cache",              # pip, corepack (.cache/node/corepack), pnpm, node-gyp, ...
    ".npm/_cacache",
    ".npm/_logs",
    ".node/corepack",      # legacy corepack home
    ".local/share/pnpm/store",
    ".pnpm-store",
]
# System-wide cache locations outside /var/cache.
SYSTEM_CACHE_DIRS = ["usr/local/share/.cache"]

# Documentation directories under usr/share whose contents are removed.
DOC_DIRS = ["usr/share/doc", "usr/share/info", "usr/share/man"]


def _kernel_sort_key(release: str) -> tuple[int, ...]:
    """Sortable version of a kernel release; flavor suffixes such as -amd64 are ignored."""
    version = re.sub(r"(?:-[a-z][a-z0-9]*)+$", "", release)
    return tuple(int(number) for number in re.findall(r"\d+", version))


def step_purge_old_kernels(opts: Options) -> None:
    """Purge every kernel package older than the newest installed kernel."""
    _, output = chroot_run(["dpkg-query", "-W", "-f=${Package}\\n"])
    names = [line.strip() for line in output.splitlines() if line.strip()]

    releases: set[str] = set()
    for name in names:
        match = re.fullmatch(r"linux-image-(\d\S*)", name)
        if match:
            releases.add(re.sub(r"-(?:unsigned|dbg)$", "", match.group(1)))
    if len(releases) < 2:
        log("only one kernel is installed; nothing to purge")
        return
    latest = max(releases, key=lambda r: (_kernel_sort_key(r), r))
    latest_key = _kernel_sort_key(latest)
    log(f"newest kernel: {latest}")

    old_packages = [
        name for name in names
        if (m := re.fullmatch(r"linux-(?:image|headers|modules(?:-extra)?)-(\d\S*)", name))
        and _kernel_sort_key(m.group(1)) < latest_key
    ]
    if not old_packages:
        return

    # The kernel prerm aborts when asked to remove the kernel of the host it runs
    # on; answer that question up front so the purge cannot be blocked by it.
    for name in old_packages:
        if name.startswith("linux-image-"):
            chroot_run([
                "sh", "-c",
                f"echo '{name} {name}/prerm/removing-running-kernel boolean false' | debconf-set-selections",
            ])
    chroot_run(["apt-get", *APT_OPTIONS, "purge", "-y", *old_packages])

    # Remove what the package scripts may have left behind.
    for directory in (ROOTFS / "usr" / "lib" / "modules", ROOTFS / "var" / "lib" / "initramfs-tools"):
        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir()):
            key = _kernel_sort_key(entry.name)
            if key and key < latest_key:
                log(f"removing leftover {entry.relative_to(ROOTFS)}")
                remove_path(entry)


def step_unmount(opts: Options) -> None:
    unmount_all()


def step_purge_caches(opts: Options) -> None:
    homes = [ROOTFS / "root"]
    home_root = ROOTFS / "home"
    if home_root.is_dir() and not home_root.is_symlink():
        homes += sorted(p for p in home_root.iterdir() if p.is_dir() and not p.is_symlink())
    for home in homes:
        if home.is_symlink() or not home.is_dir():
            continue
        for rel in HOME_CACHE_DIRS:
            remove_path(home / rel)
    for rel in SYSTEM_CACHE_DIRS:
        remove_path(ROOTFS / rel)


def step_purge_bytecode(opts: Options) -> None:
    if mounts_under(ROOTFS):
        raise BuildError("rootfs still has mounts")
    removed = 0
    for dirpath, dirnames, filenames in os.walk(ROOTFS, topdown=True, followlinks=False):
        for name in list(dirnames):
            if name == "__pycache__":
                remove_path(Path(dirpath) / name)
                dirnames.remove(name)
                removed += 1
        for name in filenames:
            if name.endswith((".pyc", ".pyo")):
                remove_path(Path(dirpath) / name)
                removed += 1
    log(f"removed {removed} python bytecode entries")


def step_purge_docs(opts: Options) -> None:
    for rel in DOC_DIRS:
        log(f"emptying {rel}")
        delete_children(ROOTFS / rel)


def step_purge_numpy_tests(opts: Options) -> None:
    numpy_dir = ROOTFS / "usr" / "local" / "lib" / "python3.13" / "dist-packages" / "numpy"
    if not numpy_dir.is_dir():
        log("numpy directory not found; nothing to remove")
        return
    removed = 0
    for dirpath, dirnames, _ in os.walk(numpy_dir, topdown=True, followlinks=False):
        if "tests" in dirnames:
            remove_path(Path(dirpath) / "tests")
            dirnames.remove("tests")
            removed += 1
    log(f"removed {removed} numpy tests directories")


def step_prune_boot(opts: Options) -> None:
    """Keep only the newest kernel and initrd; drop *.old links, config and System.map."""
    boot = ROOTFS / "boot"
    if not boot.is_dir():
        raise BuildError(f"missing directory: {boot}")

    releases = [
        entry.name[len("vmlinuz-"):]
        for entry in boot.iterdir()
        if re.fullmatch(r"vmlinuz-\d.*", entry.name)
    ]
    if not releases:
        raise BuildError("no kernel (vmlinuz-*) found in rootfs/boot")
    latest = max(releases, key=lambda r: (_kernel_sort_key(r), r))
    if not (boot / f"initrd.img-{latest}").is_file():
        raise BuildError(f"no initrd.img-{latest} in rootfs/boot for the newest kernel")
    keep = {f"vmlinuz-{latest}", f"initrd.img-{latest}"}
    log(f"keeping kernel {latest}")

    for entry in sorted(boot.iterdir()):
        name = entry.name
        is_kernel_file = re.match(r"(vmlinuz|initrd\.img|config|System\.map)(-|\.old$)", name)
        if is_kernel_file and name not in keep:
            log(f"removing boot/{name}")
            remove_path(entry)

    for name in ("initrd.img.old", "vmlinuz.old"):
        remove_path(ROOTFS / name)

    # Repoint the remaining initrd.img / vmlinuz links at the kept files.
    for directory, prefix in ((ROOTFS, "boot/"), (boot, "")):
        for link, target in (("vmlinuz", f"vmlinuz-{latest}"), ("initrd.img", f"initrd.img-{latest}")):
            path = directory / link
            if path.is_symlink() and os.readlink(path) != prefix + target:
                path.unlink()
                path.symlink_to(prefix + target)


SCRIPT = Script(
    name="slim",
    summary="old kernels, caches, numpy tests, bytecode, docs, boot files",
    steps=[
        Step("purge-old-kernels", "purge old kernel packages, keep the newest", step_purge_old_kernels,
             needs_chroot=True),
        Step("unmount", "unmount everything below rootfs", step_unmount),
        Step("purge-caches", "remove python, pip, npm, pnpm and corepack caches", step_purge_caches),
        Step("purge-numpy-tests", "remove tests directories under numpy", step_purge_numpy_tests),
        Step("purge-bytecode", "remove python bytecode", step_purge_bytecode),
        Step("purge-docs", "empty usr/share/doc, info and man", step_purge_docs),
        Step("prune-boot", "keep only the newest kernel and initrd in boot", step_prune_boot),
    ],
)

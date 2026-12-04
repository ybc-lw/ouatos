"""Filesystem helpers that never follow symlinks out of the rootfs."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from core.config import ROOTFS
from core.log import log
from core.model import BuildError
from core.mounts import mounts_under, unmount_all


def remove_path(path: Path) -> None:
    """Remove a file, symlink or directory tree without following symlinks."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def delete_children(directory: Path) -> None:
    """Delete everything inside directory but keep the directory itself."""
    if not os.path.lexists(directory):
        return
    root = ROOTFS.resolve()
    resolved = directory.resolve()
    if resolved != root and root not in resolved.parents:
        raise BuildError(f"refusing to delete outside rootfs: {directory}")
    if resolved == Path("/"):
        raise BuildError("refusing to delete the host root")
    # Never delete through a live mount: that would hit host files.
    leftover = mounts_under(ROOTFS)
    if leftover:
        raise BuildError("rootfs still has mounts: " + ", ".join(leftover))
    with os.scandir(resolved) as entries:
        children = [Path(entry.path) for entry in entries]
    for child in children:
        remove_path(child)


def wipe_rootfs() -> None:
    unmount_all()
    delete_children(ROOTFS)


def merge_tree(src: Path, dst: Path, skip: frozenset[str] = frozenset()) -> None:
    """Copy src into dst: merge directories, overwrite files and symlinks.

    Destination entries are removed before writing so nothing is ever written
    through a symlink or an existing hard link. Everything is owned by root.
    Metadata of directories that already exist in dst is left untouched.
    """
    if dst.is_symlink() or (os.path.lexists(dst) and not dst.is_dir()):
        remove_path(dst)
    created = not dst.exists()
    dst.mkdir(parents=True, exist_ok=True)
    with os.scandir(src) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        if entry.name in skip:
            continue
        source = Path(entry.path)
        target = dst / entry.name
        if entry.is_symlink():
            remove_path(target)
            os.symlink(os.readlink(source), target)
            os.lchown(target, 0, 0)
        elif entry.is_dir(follow_symlinks=False):
            merge_tree(source, target)
        elif entry.is_file(follow_symlinks=False):
            remove_path(target)
            shutil.copyfile(source, target, follow_symlinks=False)
            os.chown(target, 0, 0)  # chown first: it may clear setuid bits
            shutil.copystat(source, target, follow_symlinks=False)
        else:
            log(f"warning: skipping special file {source}")
    if created:
        os.chown(dst, 0, 0)
        shutil.copystat(src, dst)

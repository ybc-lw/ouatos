"""Script `finalize`: make the rootfs installable (no host identity, empty runtime directories)."""
from __future__ import annotations

import os
from pathlib import Path

from core.config import ROOTFS
from core.fsutil import delete_children, remove_path
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.mounts import mounts_under

# Directories whose contents are removed (the directories themselves stay).
PURGE_DIRS = [
    "sys",
    "dev",
    "proc",
    "tmp",
    "var/tmp",
    "var/cache",
    "var/log",
    "var/lib/apt/lists",
]


def step_remove_openssh_host_keys(opts: Options) -> None:
    """Remove generated OpenSSH host keys so each installation has its own identity."""
    ssh_dir = ROOTFS / "etc" / "ssh"
    if not ssh_dir.is_dir() or ssh_dir.is_symlink():
        log("etc/ssh does not exist or is not a directory; no OpenSSH host keys to remove")
        return
    removed = 0
    for key in sorted(ssh_dir.glob("ssh_host_*")):
        if key.is_file() or key.is_symlink():
            log(f"removing {key.relative_to(ROOTFS)}")
            remove_path(key)
            removed += 1
    if not removed:
        log("no OpenSSH host keys to remove")


def step_remove_machine_id(opts: Options) -> None:
    """Remove generated machine IDs so each installed system gets its own ID."""
    for rel in ("etc/machine-id", "var/lib/dbus/machine-id"):
        target = ROOTFS / rel
        if os.path.lexists(target):
            log(f"removing {rel}")
            remove_path(target)
        else:
            log(f"{rel} does not exist; nothing to remove")


def step_purge_dirs(opts: Options) -> None:
    for rel in PURGE_DIRS:
        log(f"emptying {rel}")
        delete_children(ROOTFS / rel)


def step_purge_dot_cache(opts: Options) -> None:
    """Remove every .cache directory anywhere inside rootfs."""
    if mounts_under(ROOTFS):
        raise BuildError("rootfs still has mounts")
    removed = 0
    for dirpath, dirnames, _ in os.walk(ROOTFS, topdown=True, followlinks=False):
        if ".cache" in dirnames:
            target = Path(dirpath) / ".cache"
            log(f"removing {target.relative_to(ROOTFS)}")
            remove_path(target)
            dirnames.remove(".cache")  # Prune the removed directory from further traversal.
            removed += 1
    log(f"removed {removed} .cache directories")


SCRIPT = Script(
    name="finalize",
    summary="openssh host keys, machine-id, runtime directories",
    steps=[
        Step("remove-openssh-host-keys", "remove generated OpenSSH host keys", step_remove_openssh_host_keys),
        Step("remove-machine-id", "remove etc/machine-id and var/lib/dbus/machine-id", step_remove_machine_id),
        Step("purge-dirs", "empty sys, dev, proc, tmp, var/tmp, var/cache, var/log, var/lib/apt/lists",
             step_purge_dirs),
        Step("purge-dot-cache", "remove all .cache directories in rootfs", step_purge_dot_cache),
    ],
)
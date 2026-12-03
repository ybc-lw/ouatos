"""Mount handling for the chroot."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from core.config import ROOTFS
from core.model import BuildError
from core.process import run


def _unescape_mountinfo(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def mounts_under(root: Path) -> list[str]:
    """Mount points strictly below root, deepest first."""
    prefix = str(root.resolve()) + "/"
    found: set[str] = set()
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            fields = line.split()
            if len(fields) > 4:
                mount_point = _unescape_mountinfo(fields[4])
                if mount_point.startswith(prefix):
                    found.add(mount_point)
    return sorted(found, key=len, reverse=True)


def unmount_all() -> None:
    """Unmount everything mounted below rootfs; fall back to lazy unmount."""
    for _ in range(3):
        targets = mounts_under(ROOTFS)
        if not targets:
            return
        for target in targets:
            result = subprocess.run(
                ["umount", target], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if result.returncode != 0:
                subprocess.run(
                    ["umount", "-l", target], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
    remaining = mounts_under(ROOTFS)
    if remaining:
        raise BuildError("could not unmount: " + ", ".join(remaining))


def prepare_chroot() -> None:
    """Idempotently mount proc/sys/dev inside rootfs."""
    unmount_all()  # start from a known state, e.g. after a killed run
    for sub in ("proc", "sys", "dev", "tmp"):
        (ROOTFS / sub).mkdir(parents=True, exist_ok=True)
    os.chmod(ROOTFS / "tmp", 0o1777)
    run(["mount", "-t", "proc", "proc", ROOTFS / "proc"])
    run(["mount", "-t", "sysfs", "sysfs", ROOTFS / "sys"])
    run(["mount", "--rbind", "/dev", ROOTFS / "dev"])
    # Slave propagation: unmounting inside rootfs can never affect the host.
    run(["mount", "--make-rslave", ROOTFS / "dev"])

"""Checks done before anything is changed, so a missing input fails in seconds."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from core.config import HOST_KEYRING
from core.log import log
from core.model import BuildError, Step
from core.process import run


def require_file(path: Path) -> None:
    if not path.is_file():
        raise BuildError(f"missing file: {path}")


def require_dir(path: Path) -> None:
    if not path.is_dir():
        raise BuildError(f"missing directory: {path}")


def ensure_debootstrap() -> None:
    """Install debootstrap on the host with apt when it is missing."""
    if shutil.which("debootstrap"):
        return
    if not shutil.which("apt-get"):
        raise BuildError("debootstrap is missing and apt-get is not available; install debootstrap manually")
    log("debootstrap not found on the host; installing it with apt-get")
    apt_env = ["env", "DEBIAN_FRONTEND=noninteractive"]
    try:
        run([*apt_env, "apt-get", "update"])
        run([*apt_env, "apt-get", "install", "-y", "--no-install-recommends", "debootstrap"])
    except BuildError as exc:
        raise BuildError(f"could not install debootstrap with apt-get ({exc})") from exc
    if not shutil.which("debootstrap"):
        raise BuildError("debootstrap is still missing after apt-get install")
    # Without recommends the debian keyring may be absent; debootstrap needs it
    # to verify the release signature. Failure here is not fatal (custom keyring).
    if not HOST_KEYRING.exists():
        try:
            run([*apt_env, "apt-get", "install", "-y", "--no-install-recommends", "debian-archive-keyring"])
        except BuildError:
            log("warning: could not install debian-archive-keyring", err=True)


def preflight(steps: list[Step]) -> None:
    """Check the host and the inputs of the steps that are about to run."""
    if os.geteuid() != 0:
        raise BuildError("this program must run as root (for example with sudo)")
    for step in steps:
        if step.check is not None:
            step.check()
    missing = [tool for tool in ("chroot", "mount", "umount", "strip") if not shutil.which(tool)]
    if missing:
        raise BuildError("missing host tools: " + ", ".join(missing))
    if any(step.name == "debootstrap" for step in steps):
        ensure_debootstrap()

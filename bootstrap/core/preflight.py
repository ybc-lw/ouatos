"""Checks done before anything is changed, so a missing input fails in seconds."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from core.model import BuildError, Step


def require_file(path: Path) -> None:
    if not path.is_file():
        raise BuildError(f"missing file: {path}")


def require_dir(path: Path) -> None:
    if not path.is_dir():
        raise BuildError(f"missing directory: {path}")


def preflight(steps: list[Step]) -> None:
    """Check the host and the inputs of the steps that are about to run."""
    if os.geteuid() != 0:
        raise BuildError("this program must run as root (for example with sudo)")
    for step in steps:
        if step.check is not None:
            step.check()
    needed = ["chroot", "mount", "umount", "strip"]
    if any(step.name == "mmdebstrap" for step in steps):
        needed.append("mmdebstrap")
    missing = [tool for tool in needed if not shutil.which(tool)]
    if missing:
        raise BuildError("missing host tools: " + ", ".join(missing))

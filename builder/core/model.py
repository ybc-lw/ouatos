"""Data types shared by build.py and the step scripts."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


class BuildError(Exception):
    """A fatal build error; progress made so far is kept."""


@dataclass
class Options:
    """Build options (none at the moment; kept so every step keeps the same signature)."""

    def as_dict(self) -> dict:
        return {}


@dataclass
class Step:
    """One resumable unit of work."""

    name: str                                   # stable id, also stored in the progress file
    title: str
    func: Callable[[Options], None]
    needs_chroot: bool = False                  # mount proc/sys/dev in rootfs before running
    check: Callable[[], None] | None = None     # preflight: raise BuildError if an input is missing


@dataclass
class Script:
    """A named group of consecutive steps; a script can be run on its own through build.py."""

    name: str
    summary: str
    steps: list[Step] = field(default_factory=list)

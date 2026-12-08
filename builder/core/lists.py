"""Parsing of the apt package list in builder/lists/packages.txt."""
from __future__ import annotations

import re
from pathlib import Path

from core.model import BuildError

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9+.\-]*(?::[a-z0-9\-]+)?")
# A version may end in or contain * (apt version glob, e.g. 7.3.*): apt picks the highest matching version.
_VERSION_RE = re.compile(r"[0-9A-Za-z.+~:*\-]+")


def read_package_list(path: Path) -> list[tuple[str, str | None]]:
    """Parse 'name<TAB>version' lines (dpkg-query -W format) into (name, version)."""
    if not path.is_file():
        raise BuildError(f"missing file: {path}")
    packages: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        name = parts[0]
        version = parts[1] if len(parts) > 1 else None
        if not _NAME_RE.fullmatch(name):
            raise BuildError(f"{path.name}:{number}: invalid package name {name!r}")
        if version is not None and not _VERSION_RE.fullmatch(version):
            raise BuildError(f"{path.name}:{number}: invalid version {version!r}")
        if name in seen:
            continue
        seen.add(name)
        packages.append((name, version))
    if not packages:
        raise BuildError(f"{path.name} lists no packages; fill in {path}")
    return packages

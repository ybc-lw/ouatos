"""Parsing of the two package lists in build/lists/."""
from __future__ import annotations

import re
from pathlib import Path

from core.model import BuildError

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9+.\-]*(?::[a-z0-9\-]+)?")
_VERSION_RE = re.compile(r"[0-9A-Za-z.+~:\-]+")

# A requirement line starts with the distribution name, optionally followed by
# [extras] and a version specifier, an environment marker or "@ url".
_REQ_NAME_RE = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[[^\]]*\]\s*)?(?:$|[<>=!~;@(])")
_PIP_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")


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


def read_pip_list(path: Path) -> list[str]:
    """Return the requirement lines of a pip requirements file.

    Comments, blank lines and pip option lines (those starting with '-') are
    dropped. A missing file is an error; an empty list is fine (nothing to install).
    """
    if not path.is_file():
        raise BuildError(f"missing file: {path}")
    specs: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = _PIP_COMMENT_RE.sub("", raw).strip()
        if line and not line.startswith("-"):
            specs.append(line)
    return specs


def requirement_names(specs: list[str]) -> list[str]:
    """Distribution names of the requirement lines; URLs and paths without a name are skipped."""
    names: list[str] = []
    for spec in specs:
        match = _REQ_NAME_RE.match(spec)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names

"""Console output."""
from __future__ import annotations

import re
import sys

_BRAND_RE = re.compile("ouatos", re.IGNORECASE)


def sanitize(text: str) -> str:
    """Force the project name to lowercase in everything shown to the user."""
    return _BRAND_RE.sub("ouatos", text)


def log(message: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    print(sanitize(message), file=stream, flush=True)

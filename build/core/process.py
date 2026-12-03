"""Running commands on the host and inside the rootfs chroot."""
from __future__ import annotations

import os
import shlex
import signal
import subprocess

from core.config import CHROOT_ENV, ROOTFS
from core.log import log
from core.model import BuildError


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


def run(cmd: list[str], *, check: bool = True, label: str | None = None) -> tuple[int, str]:
    """Run a command, stream its merged output through the logger, return (rc, output)."""
    shown = label or shlex.join(str(c) for c in cmd)
    if len(shown) > 160:
        shown = shown[:157] + "..."
    log(f"$ {shown}")
    proc = subprocess.Popen(
        [str(c) for c in cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
        start_new_session=True,  # lets us kill the whole process group on abort
    )
    lines: list[str] = []
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            log(f"    {line}")
        rc = proc.wait()
    except BaseException:
        _kill_group(proc)
        raise
    if check and rc != 0:
        raise BuildError(f"command failed with exit code {rc}: {shown}")
    return rc, "\n".join(lines)


def chroot_run(
    cmd: list[str], *, check: bool = True, extra_env: dict[str, str] | None = None
) -> tuple[int, str]:
    env = {**CHROOT_ENV, **(extra_env or {})}
    full = [
        "chroot", str(ROOTFS), "/usr/bin/env", "-i",
        *[f"{key}={value}" for key, value in env.items()],
        *cmd,
    ]
    return run(full, check=check, label="chroot: " + shlex.join(cmd))

"""The driver: runs steps in order and keeps the progress file up to date."""
from __future__ import annotations

import time

from core.config import ROOTFS, STATE_FILE
from core.fsutil import wipe_rootfs
from core.log import log
from core.model import BuildError, Options, Step
from core.mounts import prepare_chroot, unmount_all
from core.preflight import preflight
from core.progress import Progress


def run_build(opts: Options, steps: list[Step], selected: list[Step] | None, reset: bool) -> None:
    """Run the whole build (resumable), or only the `selected` steps.

    A selected step always runs, even if it is recorded as done, and runs in
    build order. It invalidates the recorded progress of every later step.
    """
    targeted = selected is not None
    todo = selected if selected is not None else steps
    preflight(todo)
    progress = Progress.load(STATE_FILE)
    order = [step.name for step in steps]

    if targeted:
        if any(step.name == "debootstrap" for step in todo):
            # Bootstrapping wipes rootfs, so nothing recorded before it is valid any more.
            progress.reset(opts.as_dict())
        elif not (ROOTFS / "usr").is_dir():
            raise BuildError("rootfs has not been built yet; run build.py without arguments first")
        elif not progress.options:
            progress.options = opts.as_dict()
    elif reset:
        log("resetting: wiping rootfs and forgetting progress")
        wipe_rootfs()
        progress.reset(opts.as_dict())
    elif progress.completed and progress.options != opts.as_dict():
        raise BuildError("saved progress was made with different options; use --reset to start over")
    elif progress.completed and "debootstrap" in progress.completed and not (ROOTFS / "usr").is_dir():
        log("progress file does not match the rootfs on disk; starting over")
        progress.reset(opts.as_dict())
    elif not progress.completed:
        progress.reset(opts.as_dict())

    total = len(steps)
    started = time.monotonic()
    try:
        for step in todo:
            index = order.index(step.name) + 1
            if not targeted and step.name in progress.completed:
                log(f"[ouatos] [{index}/{total}] {step.title}: already done, skipping")
                continue
            log(f"[ouatos] [{index}/{total}] {step.title}")
            begin = time.monotonic()
            progress.begin(step.name, order)
            if step.needs_chroot:
                prepare_chroot()

            step.func(opts)

            if step.needs_chroot:
                unmount_all()

            progress.mark_done(step.name, order)
            log(f"[ouatos] [{index}/{total}] done in {time.monotonic() - begin:.0f}s")
    finally:
        # Never leave host mounts inside rootfs, even after an error or Ctrl-C.
        try:
            unmount_all()
        except BuildError as exc:
            log(f"warning: {exc}", err=True)

    minutes = (time.monotonic() - started) / 60
    if targeted:
        log(f"[ouatos] {len(todo)} selected step(s) finished ({minutes:.1f} min)")
    else:
        log(f"[ouatos] rootfs build finished: {ROOTFS} ({minutes:.1f} min this run)")

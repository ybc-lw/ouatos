#!/usr/bin/env python3
"""Build the ouatos root filesystem."""
from __future__ import annotations

import argparse
import datetime
import signal
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # keep builder/ free of __pycache__ folders
sys.path.insert(0, str(Path(__file__).resolve().parent))

import scripts  # noqa: E402
from core.config import DEFAULT_SNAPSHOT_DATE, STATE_FILE  # noqa: E402
from core.log import log  # noqa: E402
from core.model import BuildError, Options  # noqa: E402
from core.progress import Progress  # noqa: E402
from core.runner import run_build  # noqa: E402


def print_listing() -> None:
    """Show every script and step, and which steps the progress file records as done."""
    done = set(Progress.load(STATE_FILE).completed)
    width = max(len(step.name) for step in scripts.STEPS)
    for script in scripts.SCRIPTS:
        log(f"{script.name}: {script.summary}")
        for step in script.steps:
            mark = "x" if step.name in done else " "
            log(f"  [{mark}] {step.name:<{width}}  {step.title}")


def _raise_interrupt(signum, frame) -> None:  # noqa: ANN001
    raise KeyboardInterrupt


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ouatos-build",
        description="build the ouatos root filesystem; an interrupted build resumes where it stopped.",
    )
    parser.add_argument(
        "targets", nargs="*", metavar="NAME",
        help="script or step names to run instead of the whole build "
             "(see --list); they run in build order, even if already done",
    )
    parser.add_argument(
        "--list", action="store_true",
        help="list the scripts and steps and exit",
    )
    parser.add_argument(
        "--snapshot-date", default=DEFAULT_SNAPSHOT_DATE, metavar="YYYY-MM-DD",
        help="debian snapshot date to bootstrap from (default: %(default)s)",
    )
    parser.add_argument(
        "--reset", action="store_true",
        help="wipe rootfs and forget saved progress before building",
    )
    args = parser.parse_args(argv)
    try:
        datetime.date.fromisoformat(args.snapshot_date)
    except ValueError:
        parser.error("--snapshot-date must look like 2026-09-18")
    if args.reset and args.targets:
        parser.error("--reset starts the whole build over; it cannot be combined with script or step names")
    try:
        args.selected = scripts.resolve(args.targets) if args.targets else None
    except BuildError as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.list:
        print_listing()
        return 0
    signal.signal(signal.SIGTERM, _raise_interrupt)
    signal.signal(signal.SIGHUP, _raise_interrupt)
    opts = Options(snapshot_date=args.snapshot_date)
    try:
        run_build(opts, scripts.STEPS, args.selected, args.reset)
    except BuildError as exc:
        log(f"error: {exc}", err=True)
        log("progress is saved; run the same command again to resume", err=True)
        return 1
    except KeyboardInterrupt:
        log("interrupted; progress is saved, run the same command again to resume", err=True)
        return 130
    except Exception as exc:  # noqa: BLE001
        log(f"error: unexpected {type(exc).__name__}: {exc}", err=True)
        log("progress is saved; run the same command again to resume", err=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

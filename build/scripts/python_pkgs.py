"""Script `python`: install local wheels, then the configured pip packages."""
from __future__ import annotations

import shutil

from core.config import PIP_PACKAGES, RESOURCES, ROOTFS
from core.fsutil import remove_path
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.process import chroot_run


def step_install_wheels(opts: Options) -> None:
    wheels = sorted(RESOURCES.glob("*.whl"))

    if not wheels:
        log(f"no *.whl found in {RESOURCES}; nothing to install")
        return

    stage = ROOTFS / "tmp" / "ouatos-wheels"
    remove_path(stage)
    stage.mkdir(parents=True)

    for wheel in wheels:
        shutil.copyfile(wheel, stage / wheel.name)

    try:
        chroot_run([
            "python3", "-m", "pip", "install",
            "--break-system-packages",
            "--no-cache-dir",
            "--no-compile",
            "--progress-bar", "off",
            *[f"/tmp/ouatos-wheels/{wheel.name}" for wheel in wheels],
        ])
    finally:
        remove_path(stage)


def step_install_ml_packages(opts: Options) -> None:
    if not PIP_PACKAGES:
        log("PIP_PACKAGES is empty; nothing to install")
        return

    log(f"{len(PIP_PACKAGES)} pip package(s) to install")

    chroot_run([
        "python3", "-m", "pip", "install",
        "--break-system-packages",
        "--no-cache-dir",
        "--no-compile",
        "--progress-bar", "off",
        *PIP_PACKAGES,
    ])


def check_wheels() -> None:
    if not list(RESOURCES.glob("*.whl")):
        raise BuildError(f"no *.whl found in {RESOURCES}")


SCRIPT = Script(
    name="python",
    summary="wheel, pip packages",
    steps=[
        Step(
            "install-wheels",
            "pip install *.whl files inside the chroot",
            step_install_wheels,
            needs_chroot=True,
            check=check_wheels,
        ),
        Step(
            "install-ml-packages",
            "pip install the configured python packages",
            step_install_ml_packages,
            needs_chroot=True,
        ),
    ],
)

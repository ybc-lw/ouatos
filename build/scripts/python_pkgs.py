
"""Script `python`: install the torch wheel, then the pip packages from lists/pip-packages.txt."""
from __future__ import annotations

import shutil

from core.config import PIP_PACKAGES_FILE, RESOURCES, ROOTFS
from core.fsutil import remove_path
from core.lists import read_pip_list
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.process import chroot_run


PIP_STAGE_DIR = "ouatos-pip"  # scratch directory below rootfs/tmp for the pip list


def step_install_torch(opts: Options) -> None:
    wheels = sorted(RESOURCES.glob("torch*.whl"))

    if not wheels:
        raise BuildError(f"no torch*.whl found in {RESOURCES}")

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
            *[
                f"/tmp/ouatos-wheels/{wheel.name}"
                for wheel in wheels
            ],
        ])
    finally:
        remove_path(stage)


def step_install_ml_packages(opts: Options) -> None:
    requirements = read_pip_list(PIP_PACKAGES_FILE)

    if not requirements:
        log(f"{PIP_PACKAGES_FILE.name} lists no packages; nothing to install")
        return

    log(
        f"{len(requirements)} requirement(s) "
        f"from {PIP_PACKAGES_FILE.name}"
    )

    stage = ROOTFS / "tmp" / PIP_STAGE_DIR
    remove_path(stage)
    stage.mkdir(parents=True)

    shutil.copyfile(
        PIP_PACKAGES_FILE,
        stage / PIP_PACKAGES_FILE.name,
    )

    try:
        chroot_run([
            "python3", "-m", "pip", "install",
            "--break-system-packages",
            "--no-cache-dir",
            "--no-compile",
            "--progress-bar", "off",
            "-r",
            f"/tmp/{PIP_STAGE_DIR}/{PIP_PACKAGES_FILE.name}",
        ])
    finally:
        remove_path(stage)


def check_torch_wheels() -> None:
    if not list(RESOURCES.glob("torch*.whl")):
        raise BuildError(f"no torch*.whl found in {RESOURCES}")


def check_pip_packages() -> None:
    read_pip_list(PIP_PACKAGES_FILE)


SCRIPT = Script(
    name="python",
    summary="torch wheel, pip packages",
    steps=[
        Step(
            "install-torch",
            "pip install torch*.whl inside the chroot",
            step_install_torch,
            needs_chroot=True,
            check=check_torch_wheels,
        ),
        Step(
            "install-ml-packages",
            "pip install the packages listed in lists/pip-packages.txt",
            step_install_ml_packages,
            needs_chroot=True,
            check=check_pip_packages,
        ),
    ],
)

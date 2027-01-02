"""Script `python`: install local wheels, then the configured pip packages."""
from __future__ import annotations

import shutil
import sys

from core.config import PIP_PACKAGES, PROJECT_ROOT, RESOURCES, ROOTFS
from core.fsutil import remove_path
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.process import chroot_run, run


def step_install_wheels(opts: Options) -> None:
    # Produce the pure Python wheel from the current source, without build dependencies.
    run([sys.executable, "-B", str(PROJECT_ROOT / "simvllm" / "build_wheel.py")])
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

    # The bundled 2.14 CPU wheel omitted this module, which Dynamo imports
    # during Transformers generation. Restore it from its matching upstream
    # revision (2b3ec34829036a65cd9d1398ea72a0167dc37470).
    if any(w.name == "torch-2.14.0+cpu-cp313-cp313-linux_x86_64.whl" for w in wheels):
        module = ROOTFS / "usr/local/lib/python3.13/dist-packages/torch/_inductor/test_operators.py"
        if not module.exists():
            shutil.copyfile(PROJECT_ROOT / "bootstrap/torch_2_14_test_operators.py", module)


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
    if not (PROJECT_ROOT / "simvllm" / "build_wheel.py").is_file():
        raise BuildError("missing simvllm/build_wheel.py")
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

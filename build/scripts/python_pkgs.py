"""Script `python`: install the torch wheel, then the pip packages from lists/pip-packages.txt."""
from __future__ import annotations

import shutil

from core.config import PIP_PACKAGES_FILE, RESOURCES, ROOTFS
from core.fsutil import remove_path
from core.lists import read_pip_list, requirement_names
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.process import chroot_run

PIP_STAGE_DIR = "ouatos-pip"  # scratch directory below rootfs/tmp for the pip list

# Run inside the chroot after the install. argv[1:] are the distribution names from
# the pip list; each one must be installed and its top-level modules must import.
PIP_IMPORT_CHECK = r'''
import importlib
import importlib.metadata as metadata
import re
import sys


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


modules_of = {}
for module, dists in metadata.packages_distributions().items():
    for dist in dists:
        modules_of.setdefault(canonical(dist), []).append(module)

failures = []
for name in sys.argv[1:]:
    try:
        version = metadata.version(name)
    except metadata.PackageNotFoundError:
        failures.append(f"{name}: not installed")
        continue
    modules = sorted(
        m for m in modules_of.get(canonical(name), [])
        if not m.startswith("_") and m not in ("test", "tests")
    )
    broken = 0
    for module in modules:
        try:
            importlib.import_module(module)
        except Exception as exc:
            broken += 1
            failures.append(f"{name}: import {module} failed: {type(exc).__name__}: {exc}")
    if not broken:
        print(f"{name} {version}: " + ("import ok (" + ", ".join(modules) + ")" if modules else "installed"))
if failures:
    sys.exit("\n".join(failures))
'''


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
            "--break-system-packages",  # global install into the externally managed python
            "--no-cache-dir", "--no-compile", "--progress-bar", "off",
            *[f"/tmp/ouatos-wheels/{wheel.name}" for wheel in wheels],
        ])
    finally:
        remove_path(stage)


def step_install_ml_packages(opts: Options) -> None:
    requirements = read_pip_list(PIP_PACKAGES_FILE)
    if not requirements:
        log(f"{PIP_PACKAGES_FILE.name} lists no packages; nothing to install")
        return
    log(f"{len(requirements)} requirement(s) from {PIP_PACKAGES_FILE.name}")
    stage = ROOTFS / "tmp" / PIP_STAGE_DIR
    remove_path(stage)
    stage.mkdir(parents=True)
    shutil.copyfile(PIP_PACKAGES_FILE, stage / PIP_PACKAGES_FILE.name)
    try:
        chroot_run([
            "python3", "-m", "pip", "install",
            "--break-system-packages",
            "--no-cache-dir", "--no-compile", "--progress-bar", "off",
            "-r", f"/tmp/{PIP_STAGE_DIR}/{PIP_PACKAGES_FILE.name}",
        ])
    finally:
        remove_path(stage)
    chroot_run(["python3", "-c", PIP_IMPORT_CHECK, *requirement_names(requirements)])


def check_torch_wheels() -> None:
    if not list(RESOURCES.glob("torch*.whl")):
        raise BuildError(f"no torch*.whl found in {RESOURCES}")


def check_pip_packages() -> None:
    read_pip_list(PIP_PACKAGES_FILE)  # fails if the file is missing


SCRIPT = Script(
    name="python",
    summary="torch wheel, pip packages",
    steps=[
        Step("install-torch", "pip install torch*.whl inside the chroot", step_install_torch,
             needs_chroot=True, check=check_torch_wheels),
        Step("install-ml-packages", "pip install the packages listed in lists/pip-packages.txt",
             step_install_ml_packages, needs_chroot=True, check=check_pip_packages),
    ],
)


"""Script `verify`: the build's own smoke checks (torch, llama.cpp, tool versions)."""
from __future__ import annotations

import re
import shutil

from core.config import (
    LLAMA_TEST_MODEL,
    PIP_PACKAGES_FILE,
    RESOURCES,
    ROOTFS,
)
from core.fsutil import remove_path
from core.lists import read_pip_list, requirement_names
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.preflight import require_file
from core.process import chroot_run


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
            failures.append(
                f"{name}: import {module} failed: "
                f"{type(exc).__name__}: {exc}"
            )

    if not broken:
        print(
            f"{name} {version}: "
            + (
                "import ok (" + ", ".join(modules) + ")"
                if modules else "installed"
            )
        )

if failures:
    sys.exit("\n".join(failures))
'''


TORCH_CHECK = r'''
import sys
import torch

torch.manual_seed(0)

model = torch.nn.Sequential(
    torch.nn.Linear(8, 16),
    torch.nn.ReLU(),
    torch.nn.Linear(16, 4),
).eval()

x = torch.randn(2, 8)

with torch.inference_mode():
    y = model(x)
    ref = (
        torch.relu(x @ model[0].weight.T + model[0].bias)
        @ model[2].weight.T
        + model[2].bias
    )

if tuple(y.shape) != (2, 4):
    sys.exit(f"unexpected output shape: {tuple(y.shape)}")

if not torch.isfinite(y).all():
    sys.exit("output contains non-finite values")

if not torch.allclose(y, ref, atol=1e-5):
    sys.exit("output does not match the reference computation")

print(
    f"torch {torch.__version__}: "
    f"inference ok, output shape {tuple(y.shape)}"
)
'''


# (display name, command, regex that must match the output)
VERSION_CHECKS = [
    ("node", ["node", "--version"], r"^v\d+\.\d+\.\d+"),
    ("pnpm", ["pnpm", "--version"], r"^\d+\.\d+\.\d+"),
    # llama-server prints "version: <build> (<commit>)", usually on stderr.
    (
        "llama-server",
        ["llama-server", "--version"],
        r"version\W{0,3}v?\d+|\d+\.\d+\.\d+",
    ),
]


def step_check_pip_imports(opts: Options) -> None:
    requirements = read_pip_list(PIP_PACKAGES_FILE)

    if not requirements:
        log(f"{PIP_PACKAGES_FILE.name} lists no packages; nothing to verify")
        return

    chroot_run([
        "python3",
        "-c",
        PIP_IMPORT_CHECK,
        *requirement_names(requirements),
    ])


def check_pip_packages() -> None:
    read_pip_list(PIP_PACKAGES_FILE)


def step_test_torch(opts: Options) -> None:
    chroot_run(["python3", "-c", TORCH_CHECK])


def step_test_llama(opts: Options) -> None:
    model = RESOURCES / LLAMA_TEST_MODEL

    if not model.is_file():
        raise BuildError(f"missing {model}")

    stage = ROOTFS / "tmp" / LLAMA_TEST_MODEL
    remove_path(stage)
    shutil.copyfile(model, stage)

    try:
        _, output = chroot_run([
            "llama-completion",
            "-m", f"/tmp/{LLAMA_TEST_MODEL}",
            "-t", "1",
            "-p", "Hello",
            "-n", "16",
            "--temp", "0",
            "--no-display-prompt",
            "--jinja",
            "-st",
        ])
    finally:
        remove_path(stage)

    if not re.search(
        r"^I don[\u2019']t know\b",
        output,
        re.MULTILINE,
    ):
        raise BuildError("llama.cpp inference produced unexpected output")

    log("llama.cpp: inference ok")


def step_check_versions(opts: Options) -> None:
    failures: list[str] = []

    for name, cmd, pattern in VERSION_CHECKS:
        rc, output = chroot_run(cmd, check=False)

        if rc == 0 and re.search(
            pattern,
            output,
            re.MULTILINE | re.IGNORECASE,
        ):
            log(f"{name}: version check ok")
        else:
            failures.append(name)

    if failures:
        raise BuildError("no version number from: " + ", ".join(failures))


def check_llama_model() -> None:
    require_file(RESOURCES / LLAMA_TEST_MODEL)


SCRIPT = Script(
    name="verify",
    summary="torch and llama.cpp inference, node/pnpm/llama-server versions",
    steps=[
        Step(
            "check-pip-imports",
            "verify pip packages can be imported",
            step_check_pip_imports,
            needs_chroot=True,
            check=check_pip_packages,
        ),
        Step(
            "test-torch",
            "run a torch inference test",
            step_test_torch,
            needs_chroot=True,
        ),
        Step(
            "test-llama",
            "run a llama.cpp inference test",
            step_test_llama,
            needs_chroot=True,
            check=check_llama_model,
        ),
        Step(
            "check-versions",
            "check node, pnpm and llama-server versions",
            step_check_versions,
            needs_chroot=True,
        ),
    ],
)

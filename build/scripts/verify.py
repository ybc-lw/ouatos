"""Script `verify`: the build's own smoke checks (torch, llama.cpp, tool versions)."""
from __future__ import annotations

import re
import shutil

from core.config import LLAMA_TEST_MODEL, RESOURCES, ROOTFS
from core.fsutil import remove_path
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.preflight import require_file
from core.process import chroot_run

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
    ref = torch.relu(x @ model[0].weight.T + model[0].bias) @ model[2].weight.T + model[2].bias
if tuple(y.shape) != (2, 4):
    sys.exit(f"unexpected output shape: {tuple(y.shape)}")
if not torch.isfinite(y).all():
    sys.exit("output contains non-finite values")
if not torch.allclose(y, ref, atol=1e-5):
    sys.exit("output does not match the reference computation")
print(f"torch {torch.__version__}: inference ok, output shape {tuple(y.shape)}")
'''

# (display name, command, regex that must match the output)
VERSION_CHECKS = [
    ("node", ["node", "--version"], r"^v\d+\.\d+\.\d+"),
    ("pnpm", ["pnpm", "--version"], r"^\d+\.\d+\.\d+"),
    # llama-server prints "version: <build> (<commit>)", usually on stderr.
    ("llama-server", ["llama-server", "--version"], r"version\W{0,3}v?\d+|\d+\.\d+\.\d+"),
]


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
    if not re.search(r"^I don[\u2019']t know\b", output, re.MULTILINE):
        raise BuildError("llama.cpp inference produced unexpected output")
    log("llama.cpp: inference ok")


def step_check_versions(opts: Options) -> None:
    failures: list[str] = []
    for name, cmd, pattern in VERSION_CHECKS:
        rc, output = chroot_run(cmd, check=False)
        if rc == 0 and re.search(pattern, output, re.MULTILINE | re.IGNORECASE):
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
        Step("test-torch", "run a torch inference test", step_test_torch, needs_chroot=True),
        Step("test-llama", "run a llama.cpp inference test", step_test_llama, needs_chroot=True,
             check=check_llama_model),
        Step("check-versions", "check node, pnpm and llama-server versions", step_check_versions,
             needs_chroot=True),
    ],
)

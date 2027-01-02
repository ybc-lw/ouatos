#!/usr/bin/env python3
"""Tests of the built root file system (run after bootstrap/build.py, before packaging).

usage: sudo python3 tests/test_rootfs.py [--rootfs DIR] [--resources DIR] [unittest options, e.g. -k torch]

ImageTests only reads rootfs/.  RuntimeTests (pip imports, torch and llama.cpp inference, node / pnpm) runs programs
inside it, on a throw-away overlay: nothing they write (caches, bytecode, the test model) reaches the rootfs, so it
can be packaged right afterwards.  Needs root, chroot, mount and overlayfs.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'bootstrap'))

import core.mounts  # noqa: E402
import core.process  # noqa: E402
from core.config import PIP_PACKAGES, RESOURCES, ROOTFS  # noqa: E402

# includes the wheel-installed packages
PIP_IMPORT_PACKAGES = [*PIP_PACKAGES, "torch", "bitsandbytes", "simvllm"]
LLAMA_TEST_MODEL = "ouatlm-Q4_K_M.gguf"
ROOT_DIR, RESOURCE_DIR = ROOTFS, RESOURCES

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


LLAMA_CHECK = r'''
import re
import sys
import llama_cpp

llm = llama_cpp.Llama(
    model_path=sys.argv[1],
    n_ctx=0,
    n_threads=1,
    verbose=False,
)
result = llm.create_chat_completion(
    messages=[{"role": "user", "content": "Hello"}],
    max_tokens=16,
    temperature=0,
)
output = result["choices"][0]["message"]["content"] or ""
print(output)

if not re.search(r"^I don[\u2019']t know\b", output, re.MULTILINE):
    sys.exit(
        f"llama-cpp-python inference produced unexpected output: {output!r}"
    )

print(f"llama-cpp-python {llama_cpp.__version__}: inference ok")
'''


class ImageTests(unittest.TestCase):
    """What the slim and finalize steps promise.  Read-only."""

    def walk(self):
        return os.walk(ROOT_DIR, followlinks=False)

    def test_required_directories(self):
        for name in ('dev', 'proc', 'sys', 'run', 'tmp', 'boot', 'boot/efi'):
            self.assertTrue((ROOT_DIR / name).is_dir(), name)

    def test_no_machine_identity(self):
        self.assertEqual(list((ROOT_DIR / 'etc/ssh').glob('ssh_host_*')), [])
        for rel in ('etc/machine-id', 'var/lib/dbus/machine-id'):
            self.assertFalse(os.path.lexists(ROOT_DIR / rel), rel)

    def test_runtime_directories_are_empty(self):
        for rel in ('sys', 'dev', 'proc', 'tmp', 'var/tmp', 'var/cache', 'var/log', 'var/lib/apt/lists'):
            directory = ROOT_DIR / rel
            if directory.is_dir() and not directory.is_symlink():
                # device nodes that mmdebstrap creates stay: finalize only removes files, links and directories
                left = [e.name for e in os.scandir(directory)
                        if e.is_symlink() or e.is_file(follow_symlinks=False) or e.is_dir(follow_symlinks=False)]
                self.assertEqual(left, [], rel)

    def test_no_caches_bytecode_or_junk(self):
        bad = []
        for dirpath, dirnames, filenames in self.walk():
            bad += [os.path.join(dirpath, d) for d in dirnames if d in ('.cache', '__pycache__')]
            bad += [os.path.join(dirpath, f) for f in filenames
                    if f.endswith(('.pyc', '.pyo', 'Zone.Identifier')) or f == '.DS_Store' or f.startswith('._')]
        self.assertEqual(bad[:20], [])

    def test_exactly_one_kernel(self):
        kernels = [p.name[len('vmlinuz-'):] for p in (ROOT_DIR / 'boot').glob('vmlinuz-*')]
        self.assertEqual(len(kernels), 1, kernels)
        self.assertTrue((ROOT_DIR / 'boot' / ('initrd.img-' + kernels[0])).is_file())

    def test_no_git_lfs_pointer_stubs(self):
        stubs = []
        for dirpath, _dirs, filenames in self.walk():
            for name in filenames:
                path = os.path.join(dirpath, name)
                if os.path.isfile(path) and not os.path.islink(path) and os.path.getsize(path) < 400:
                    with open(path, 'rb') as handle:
                        if handle.read().startswith(b'version https://git-lfs.github.com/spec/v1'):
                            stubs.append(path)
        self.assertEqual(stubs, [])


class RuntimeTests(unittest.TestCase):
    """Programs run inside the chroot, on an overlay over the rootfs."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.mkdtemp(prefix='ouatos-rootfs-test-')
        cls.addClassCleanup(shutil.rmtree, cls.scratch, True)
        cls.mount('-t', 'tmpfs', 'tmpfs', cls.scratch)
        upper, work, merged = (Path(cls.scratch) / n for n in ('upper', 'work', 'merged'))
        for directory in (upper, work, merged):
            directory.mkdir()
        cls.mount('-t', 'overlay', 'overlay', '-o', f'lowerdir={ROOT_DIR},upperdir={upper},workdir={work}', str(merged))
        cls.merged = merged
        core.mounts.ROOTFS = core.process.ROOTFS = merged      # the build's own chroot helpers, on the overlay
        cls.addClassCleanup(core.mounts.unmount_all)           # cleanups run last-added first
        core.mounts.prepare_chroot()

    @classmethod
    def mount(cls, *args):
        subprocess.run(['mount', *args], check=True)
        cls.addClassCleanup(subprocess.run, ['umount', args[-1]], check=True)

    def chroot(self, *cmd):
        rc, output = core.process.chroot_run(list(cmd), check=False)
        self.assertEqual(rc, 0, output[-2000:])
        return output

    def test_pip_imports(self):
        self.chroot('python3', '-c', PIP_IMPORT_CHECK, *PIP_IMPORT_PACKAGES)

    def test_torch_inference(self):
        self.chroot('python3', '-c', TORCH_CHECK)

    def test_llama_inference(self):
        model = RESOURCE_DIR / LLAMA_TEST_MODEL
        self.assertTrue(model.is_file(), f'missing {model}')
        shutil.copyfile(model, self.merged / 'tmp' / LLAMA_TEST_MODEL)
        self.chroot('python3', '-c', LLAMA_CHECK, f'/tmp/{LLAMA_TEST_MODEL}')

    def test_simvllm_transformers(self):
        self.chroot('python3', '-c', r"""
import tempfile
from transformers import GPT2Config, GPT2LMHeadModel, PreTrainedTokenizerFast
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Whitespace
from vllm import LLM, SamplingParams

with tempfile.TemporaryDirectory() as directory:
    tokens = Tokenizer(WordLevel({'[UNK]': 0, '[EOS]': 1, '[PAD]': 2, 'hello': 3}, unk_token='[UNK]'))
    tokens.pre_tokenizer = Whitespace()
    PreTrainedTokenizerFast(tokenizer_object=tokens, unk_token='[UNK]', eos_token='[EOS]',
                             pad_token='[PAD]').save_pretrained(directory)
    model = GPT2LMHeadModel(GPT2Config(vocab_size=4, n_positions=32, n_embd=16, n_layer=1,
                                       n_head=2, bos_token_id=1, eos_token_id=1, pad_token_id=2))
    model.save_pretrained(directory)
    llm = LLM(directory, dtype='float32', max_model_len=32, n_threads=1)
    weight = llm.backend.model.transformer.h[0].attn.c_attn.weight
    assert weight.equal(model.transformer.h[0].attn.c_attn.weight)
    result = llm.generate('hello', SamplingParams(temperature=0, max_tokens=3, ignore_eos=True))[0]
    assert len(result.outputs[0].token_ids) == 3, result
    print('simvllm Transformers inference ok')
""")

    def test_simvllm_gguf(self):
        model = RESOURCE_DIR / LLAMA_TEST_MODEL
        self.assertTrue(model.is_file(), f'missing {model}')
        shutil.copyfile(model, self.merged / 'tmp' / LLAMA_TEST_MODEL)
        self.assertIn('ouatos GNU/systemd/Linux 1.4.0', self.chroot('vllm', '--version'))
        self.chroot('python3', '-c', r"""
import sys
from vllm import LLM, SamplingParams
llm = LLM(sys.argv[1], max_model_len=32, n_threads=1)
output = llm.generate('once upon a', SamplingParams(temperature=0, max_tokens=4))[0].outputs[0]
assert output.token_ids, output
assert output.finish_reason in ('length', 'stop'), output
print(output.text)
""", f'/tmp/{LLAMA_TEST_MODEL}')

    def test_node_and_pnpm_versions(self):
        for name, pattern in (('node', r'^v\d+\.\d+\.\d+'), ('pnpm', r'^\d+\.\d+\.\d+')):
            with self.subTest(name):
                self.assertRegex(self.chroot(name, '--version'), re.compile(pattern, re.MULTILINE))


def main():
    global ROOT_DIR, RESOURCE_DIR
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0], allow_abbrev=False)
    parser.add_argument('--rootfs', type=Path, default=ROOTFS)
    parser.add_argument('--resources', type=Path, default=RESOURCES)
    args, rest = parser.parse_known_args()
    ROOT_DIR, RESOURCE_DIR = args.rootfs.resolve(), args.resources.resolve()
    if os.geteuid() != 0:
        sys.exit('test_rootfs.py must run as root')
    if not (ROOT_DIR / 'usr').is_dir():
        sys.exit(f'no root file system in {ROOT_DIR}; run bootstrap/build.py first')
    unittest.main(argv=[sys.argv[0], *rest], verbosity=2)


if __name__ == '__main__':
    main()

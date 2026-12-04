"""Paths and constants shared by every part of the build."""
from __future__ import annotations

from pathlib import Path

# builder/ is the directory that holds build.py; the project root is its parent.
BUILD_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BUILD_DIR.parent
ASSETS = PROJECT_ROOT / "assets"
RESOURCES = ASSETS / "resources"      # torch*.whl, llama test model
OVERLAY = ASSETS / "overlay"          # filesystem overlays: etc/, usr/
ROOTFS = PROJECT_ROOT / "rootfs"      # generated output

# The apt package list lives inside builder/ and is meant to be edited.
LISTS_DIR = BUILD_DIR / "lists"
APT_PACKAGES_FILE = LISTS_DIR / "packages.txt"

# Packages installed via pip from PyPI.
PIP_PACKAGES = [
    "accelerate",
    "gguf",
    "huggingface_hub",
    "safetensors",
    "tokenizers",
    "transformers",
]

# Packages verified in check-pip-imports (includes wheel-installed packages).
PIP_IMPORT_PACKAGES = [
    *PIP_PACKAGES,
    "torch",
    "bitsandbytes",
]

# Progress lives inside the __pycache__ folder in the project root.
STATE_DIR = PROJECT_ROOT / "__pycache__"
STATE_FILE = STATE_DIR / "build-progress.json"

SUITE = "trixie"  # Debian 13
ARCH = "amd64"
VARIANT = "minbase"
DEFAULT_SNAPSHOT_DATE = "2026-09-18"

HOST_KEYRING = Path("/usr/share/keyrings/debian-archive-keyring.gpg")

# Environment used for every command executed inside the chroot.
CHROOT_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "TERM": "dumb",
    "DEBIAN_FRONTEND": "noninteractive",
    "DEBCONF_NONACTIVE_SEEN": "true",
    "PIP_ROOT_USER_ACTION": "ignore",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
    # Never wait for a confirmation prompt when corepack downloads pnpm.
    "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
}

APT_OPTIONS = [
    "-o", "Dpkg::Use-Pty=0",
    "-o", "APT::Color=0",
    # Keep files that came from assets/overlay/etc when a package ships the same conffile.
    "-o", "Dpkg::Options::=--force-confdef",
    "-o", "Dpkg::Options::=--force-confold",
]

LLAMA_TEST_MODEL = "ouatlm-Q4_K_M.gguf"

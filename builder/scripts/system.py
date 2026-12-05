"""Script `system`: bootstrap Debian, apply the overlays, install the apt packages."""
from __future__ import annotations

import datetime

from core.config import (
    APT_OPTIONS, APT_PACKAGES_FILE, ARCH, OVERLAY, ROOTFS, SUITE, VARIANT,
)
from core.fsutil import merge_tree, remove_path, wipe_rootfs
from core.lists import read_package_list
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.preflight import require_dir
from core.process import chroot_run, run

SNAPSHOT_MIRROR = "http://snapshot.debian.org/archive/debian/{stamp}/"

# Packages from lists/packages.txt are installed from the latest archive, not the snapshot.
LATEST_SOURCES = (
    f"deb http://deb.debian.org/debian {SUITE} main non-free-firmware\n"
    f"deb http://deb.debian.org/debian {SUITE}-updates main non-free-firmware\n"
    f"deb http://deb.debian.org/debian-security {SUITE}-security main non-free-firmware\n"
)
LATEST_SOURCES_FILE = "/tmp/ouatos-latest.list"  # path as seen inside the chroot

NETWORK_CHECK_HOST = "deb.debian.org"
NETWORK_CHECK_PORT = 80
NETWORK_CHECK_TIMEOUT = 10


def step_debootstrap(opts: Options) -> None:
    if ROOTFS.exists() and any(ROOTFS.iterdir()):
        log("removing the partial rootfs left by an interrupted run")
        wipe_rootfs()
    ROOTFS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.date.fromisoformat(opts.snapshot_date).strftime("%Y%m%dT000000Z")
    mirror = SNAPSHOT_MIRROR.format(stamp=stamp)
    run([
        "debootstrap",
        f"--arch={ARCH}",
        f"--variant={VARIANT}",
        SUITE, str(ROOTFS), mirror,
    ])


def step_copy_etc(opts: Options) -> None:
    merge_tree(OVERLAY / "etc", ROOTFS / "etc", skip=frozenset({"systemd"}))


def step_apt_install(opts: Options) -> None:
    packages = read_package_list(APT_PACKAGES_FILE)
    specs = [
        f"{name}={version}" if version else name
        for name, version in packages
    ]
    log(f"{len(specs)} packages from packages.txt, installed from the latest archive")

    # Use the latest archive for this step only; rootfs/etc/apt is left untouched.
    sources = ROOTFS / LATEST_SOURCES_FILE.lstrip("/")
    sources.write_text(LATEST_SOURCES, encoding="utf-8")
    apt_options = [
        *APT_OPTIONS,
        "-o", f"Dir::Etc::SourceList={LATEST_SOURCES_FILE}",
        "-o", "Dir::Etc::SourceParts=/dev/null",
    ]
    # Keep service start-up scripts from running inside the chroot.
    policy = ROOTFS / "usr" / "sbin" / "policy-rc.d"
    policy.write_text("#!/bin/sh\nexit 101\n", encoding="utf-8")
    policy.chmod(0o755)
    try:
        # Repair a half-configured state left by an interrupted run.
        chroot_run(["dpkg", "--configure", "-a"])
        chroot_run(["apt-get", *apt_options, "update"])
        try:
            chroot_run([
                "apt-get", *apt_options, "install", "-y", "--no-install-recommends", *specs,
            ])
        except BuildError:
            if any(version for _, version in packages):
                log("hint: pinned versions in packages.txt may no longer exist in the latest archive; "
                    "remove the version from packages.txt to install the latest version",
                    err=True)
            raise
    finally:
        remove_path(policy)
        remove_path(sources)


def step_network_check(opts: Options) -> None:
    """Verify chroot DNS resolution and outbound TCP connectivity."""
    script = (
        "import socket; "
        f"s = socket.create_connection(({NETWORK_CHECK_HOST!r}, {NETWORK_CHECK_PORT}), "
        f"timeout={NETWORK_CHECK_TIMEOUT}); "
        "s.close()"
    )
    rc, _ = chroot_run(["python3", "-c", script], check=False)
    if rc != 0:
        raise BuildError(
            f"TCP connection to {NETWORK_CHECK_HOST}:{NETWORK_CHECK_PORT} failed; the network is unusable"
        )
    log(f"network ok: TCP connection to {NETWORK_CHECK_HOST}:{NETWORK_CHECK_PORT} succeeded")


def step_replace_systemd(opts: Options) -> None:
    target = ROOTFS / "etc" / "systemd"
    remove_path(target)
    merge_tree(OVERLAY / "etc" / "systemd", target)


def step_copy_usr(opts: Options) -> None:
    merge_tree(OVERLAY / "usr", ROOTFS / "usr")


def step_git_lfs_install(opts: Options) -> None:
    chroot_run(["git", "lfs", "install", "--system"])


def check_overlay_etc() -> None:
    require_dir(OVERLAY / "etc")


def check_overlay_systemd() -> None:
    require_dir(OVERLAY / "etc" / "systemd")


def check_overlay_usr() -> None:
    require_dir(OVERLAY / "usr")


def check_apt_packages() -> None:
    read_package_list(APT_PACKAGES_FILE)  # fails on a missing, empty or malformed list


SCRIPT = Script(
    name="system",
    summary="debootstrap, overlays, apt packages, git lfs",
    steps=[
        Step("debootstrap", "debootstrap debian 13 minbase amd64 snapshot", step_debootstrap),
        Step("copy-etc", "copy assets/overlay/etc (except systemd) into rootfs/etc", step_copy_etc,
             check=check_overlay_etc),
        Step("apt-install", "install the packages listed in lists/packages.txt from the latest sources",
             step_apt_install, needs_chroot=True, check=check_apt_packages),
        Step("network-check", f"network check: TCP {NETWORK_CHECK_HOST}:{NETWORK_CHECK_PORT}",
             step_network_check, needs_chroot=True),
        Step("replace-systemd", "replace rootfs/etc/systemd with assets/overlay/etc/systemd",
             step_replace_systemd, check=check_overlay_systemd),
        Step("copy-usr", "copy assets/overlay/usr into rootfs/usr", step_copy_usr, check=check_overlay_usr),
        Step("git-lfs-install", "configure git lfs system-wide inside the chroot", step_git_lfs_install,
             needs_chroot=True),
    ],
)

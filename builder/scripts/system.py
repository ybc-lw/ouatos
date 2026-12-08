"""Script `system`: bootstrap Debian with mmdebstrap (only lists/packages.txt), apply the overlays."""
from __future__ import annotations

from core.config import APT_PACKAGES_FILE, ARCH, OVERLAY, ROOTFS, SUITE, VARIANT
from core.fsutil import merge_tree, remove_path, wipe_rootfs
from core.lists import read_package_list
from core.log import log
from core.model import BuildError, Options, Script, Step
from core.preflight import require_dir
from core.process import chroot_run, run

# Debian 13 (trixie), latest archive: main, updates, security, backports. mmdebstrap takes these as its sources.
# backports is NotAutomatic (apt priority 100): nothing comes from it unless packages.txt pins a version that only
# exists there (the 7.3.* kernel) or a dependency of such a package needs it.
SOURCES = (
    f"deb http://deb.debian.org/debian {SUITE} main non-free-firmware",
    f"deb http://deb.debian.org/debian {SUITE}-updates main non-free-firmware",
    f"deb http://deb.debian.org/debian-security {SUITE}-security main non-free-firmware",
    f"deb http://deb.debian.org/debian {SUITE}-backports main non-free-firmware",
)

NETWORK_CHECK_HOST = "deb.debian.org"
NETWORK_CHECK_PORT = 80
NETWORK_CHECK_TIMEOUT = 10


def step_mmdebstrap(opts: Options) -> None:
    """Create rootfs with a single mmdebstrap run that installs only the packages of lists/packages.txt."""
    packages = read_package_list(APT_PACKAGES_FILE)
    specs = [
        f"{name}={version}" if version else name
        for name, version in packages
    ]
    log(f"{len(specs)} packages from packages.txt, installed directly by mmdebstrap")
    if ROOTFS.exists() and any(ROOTFS.iterdir()):
        log("removing the partial rootfs left by an interrupted run")
        wipe_rootfs()
    ROOTFS.mkdir(parents=True, exist_ok=True)
    try:
        run([
            "mmdebstrap",
            f"--architectures={ARCH}",
            f"--variant={VARIANT}",        # custom: nothing but --include (and its dependencies)
            "--format=directory",
            f"--include={','.join(specs)}",
            SUITE, str(ROOTFS), *SOURCES,
        ])
    except BuildError:
        if any(version for _, version in packages):
            log("hint: read the apt error above first. Typical causes: a pinned version no longer exists "
                "(linux-image-amd64 7.3.*: trixie-backports may have moved to a newer kernel series; check "
                "'apt-cache madison linux-image-amd64'), or an unpinned package listed in packages.txt "
                "(e.g. linux-base) is held at its trixie version while the backports kernel needs a newer one: "
                "remove that line so apt takes it as a dependency",
                err=True)
        raise


def step_copy_etc(opts: Options) -> None:
    merge_tree(OVERLAY / "etc", ROOTFS / "etc", skip=frozenset({"systemd"}))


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
    summary="mmdebstrap (packages.txt only), overlays, git lfs",
    steps=[
        Step("mmdebstrap", "mmdebstrap debian 13 amd64 latest archive, installs only lists/packages.txt",
             step_mmdebstrap, check=check_apt_packages),
        Step("copy-etc", "copy assets/overlay/etc (except systemd) into rootfs/etc", step_copy_etc,
             check=check_overlay_etc),
        Step("network-check", f"network check: TCP {NETWORK_CHECK_HOST}:{NETWORK_CHECK_PORT}",
             step_network_check, needs_chroot=True),
        Step("replace-systemd", "replace rootfs/etc/systemd with assets/overlay/etc/systemd",
             step_replace_systemd, check=check_overlay_systemd),
        Step("copy-usr", "copy assets/overlay/usr into rootfs/usr", step_copy_usr, check=check_overlay_usr),
        Step("git-lfs-install", "configure git lfs system-wide inside the chroot", step_git_lfs_install,
             needs_chroot=True),
    ],
)

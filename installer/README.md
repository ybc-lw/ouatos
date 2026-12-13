# ouatos installer ISO — build sources

The installer ISO boots on **UEFI** machines, shows a graphical installer and installs the OS image it carries
(`/ouatos/rootfs.tzst`, byte-identical to the rootfs.tar.zst it was built from). BIOS (legacy) boot is not supported.

The installer finds the medium by scanning every block device for an ISO 9660 volume labelled `ouatos_install` and
reads the payload straight from the device (`installer/media.py`): no mount, so it does not depend on the kernel's
isofs driver, Rock Ridge, blkid or udev. If the medium cannot be found, /init prints diagnostics and opens a shell.

## Building

```bash
sudo python3 build_iso.py rootfs.tar.zst [OUTPUT.iso] [--work DIR]
```

Without `OUTPUT.iso` the file is written to the current directory as

```bash
ouatos-<VERSION_ID>-installer-amd64.iso
```

where `VERSION_ID` is read from the image's `/etc/os-release` (resolved inside the image, so an absolute symlink never
reads the build host's file; `/usr/lib/os-release` is used only if `/etc/os-release` does not exist). If the file has no
`VERSION_ID` the build stops and asks for an explicit `OUTPUT.iso`. Characters other than letters, digits and `._+-` in
`VERSION_ID` become `_`; the name always starts with lowercase `ouatos`. The name is decided right after the image is
unpacked, so a missing `VERSION_ID` fails the build before the ISO is assembled, not at the end.

Needs root, zstd, Pillow, the DejaVu fonts (`fonts-dejavu-core` on Debian/Ubuntu; the installer's font atlas is rendered from them), mke2fs and `lsinitramfs` from initramfs-tools-core. Network firmware (below) also needs `apt-get`,
`debian-archive-keyring` (the image's own copy is used if it has one) and network access to a Debian mirror.

### Network adapter firmware

The ISO carries Debian's non-free firmware for network adapters (`/ouatos/firmware/`). At build time
`build/firmware.py` runs `apt-get download` against the **`non-free-firmware`** component of the Debian suite the image is
based on (read from the image's apt sources, else `VERSION_CODENAME`; override with `--firmware-suite`), in private apt
directories (the build host's own apt configuration is never touched; the signature is checked against
`debian-archive-keyring.gpg`). The packages are `firmware-realtek firmware-iwlwifi firmware-atheros firmware-brcm80211
firmware-bnx2 firmware-bnx2x firmware-qlogic firmware-netronome firmware-misc-nonfree` (`DEFAULT_PACKAGES`; change with
`--firmware-pkgs`). A missing package stops the build; a package that no network driver of the image's kernel uses is left out.

```bash
sudo python3 build_iso.py rootfs.tar.zst                          # download from deb.debian.org
sudo python3 build_iso.py rootfs.tar.zst --firmware-suite trixie --firmware-mirror http://mirror.example/debian
sudo python3 build_iso.py rootfs.tar.zst --firmware-dir ./debs    # use .deb files you fetched yourself (offline build)
sudo python3 build_iso.py rootfs.tar.zst --no-firmware            # no firmware on the ISO
```

Which adapter needs which package is **not typed in anywhere**: it is derived from the image's kernel. For every driver under
`kernel/drivers/net/` the firmware files it asks for (`firmware=` in the module's `.modinfo`, including the modules it
depends on) are looked up in the packages' file lists; the PCI / USB / SDIO IDs of that driver (`modules.alias`) become the
package's match patterns (recorded both per package and per driver in `ouatos/firmware/firmware.json`), together with the
size and sha256 of every `.deb`.
Only patterns that name one vendor *and* one product are used (a class- or vendor-wide pattern would install a package on
every machine with, say, any Intel device). The packages' copyright files go to `ouatos/licenses/`.

## What the installer does
Welcome → Disk → Partitions → Computer name (default `ouatos`) → Root password → Account → Review → Install → Done.
* GPT, whole disk: 512 MiB ESP (FAT32) + ext4 root (+ swap, optional: offered from 12 GiB disks, on by default from 24 GiB).
* Writes the OS to disk, sets `/etc/hostname`, `/etc/hosts`, `/etc/fstab` (UUIDs).
* Asks for a **root password** (own wizard step) and sets it; creates one user (bash) whose primary group is a new group of the same name and who is also in `sudo` (which the
  OS's sudoers already allows), `adm`, `cdrom`, `audio`, `video`, `plugdev` and `users`, as far as the image has these groups
  (`sudo` is created if it is missing). The home directory and its
  ownership come from `useradd -m -U`.
* Initialises `/etc/machine-id` with a fresh random ID for every installation (the rootfs builder removes the file, so it
  is created with the installer's umask, 0644; an existing regular file would be rewritten in place and keep its owner and
  mode) and links `/var/lib/dbus/machine-id` to it.
* Generates a fresh set of OpenSSH host keys (`ssh-keygen -A` in the chroot): the image ships none.
* After the accounts exist, a `dpkg --audit` smoke test runs in the chroot (result in the install log only).
* Installs GRUB for UEFI: `EFI/BOOT/BOOTX64.EFI` + `EFI/ouatos/grubx64.efi` + NVRAM entry; the GRUB modules go to
  `/boot/grub/x86_64-efi`.
* **Kernel command line.** `/etc/default/grub` has `GRUB_CMDLINE_LINUX_DEFAULT` with `quiet loglevel=7 ignore_loglevel
  systemd.show_status=true nomodeset $ouatos_cpus_arg fsck.mode=skip fastboot` and a `module_blacklist=` that keeps the
  GPU drivers (nouveau, nvidia*, amdgpu, radeon, i915, xe, virtio_gpu, vmwgfx, qxl) and the sound drivers (`snd_*`) out
  of the installed system (`engine.MODULE_BLACKLIST`). If `grub-mkconfig` fails, the minimal `grub.cfg` the installer
  writes instead carries the same options.
* **`possible_cpus` is decided at every boot, not at install time.** `/etc/default/grub` has
  `GRUB_CMDLINE_LINUX_DEFAULT="quiet \$ouatos_cpus_arg ..."`, and `/boot/grub/custom.cfg` (sourced by grub.cfg through
  `41_custom`, so it survives `update-grub`) sets `ouatos_cpus_arg=possible_cpus=N`. N is the number of logical CPUs
  that the UEFI firmware reports in the SMBIOS table (type 4 *Processor Information*, summed over all sockets), read
  by GRUB's `smbios` module (`engine.grub_cpu_probe()`). GRUB has no arithmetic, so the sum is kept as a string of `x`
  characters and converted back to a number. If the firmware has no usable SMBIOS data, or more than 1024 CPUs, the
  option is left out and the kernel detects the CPUs itself. `grub_cpu_probe(threads=False)` counts physical cores
  instead of logical CPUs (not the default: with SMT, `possible_cpus` below the logical CPU count leaves CPUs offline).
* **Network firmware, installed only for adapters that are really there.** On the Review page there is a checkbox "Do not install
  non-free firmware (not recommended)" (off by default; the text mode asks the same question, default n, before the erase confirmation); when it is checked the whole step below is skipped and the log says so.
  In *Configuring the system* (after the accounts exist) the installer reads the modalias of every device the kernel found (`/sys/devices/**/modalias`; no driver has to be
  loaded) and matches them against `firmware.json`. Every package with a matching adapter is copied from the medium to
  `/tmp/ouatos-fw-*.deb` of the new system (size and sha256 checked), installed there with one `dpkg -i`, and the files are
  removed. Two adapters of different makers install two packages; no matching adapter, no bundle on the medium, a package
  that is already installed in the same or a newer version, or any failure (damaged file, `dpkg` error) means that nothing is
  installed or the package is skipped, it is written to the install log, and the installation carries on. `dpkg` runs the
  packages' own triggers (`update-initramfs`) inside the chroot. For every matched driver whose firmware package is installed
  (newly or already up-to-date), its kernel module name is written to `/etc/modules-load.d/ouatos-network.conf` so
  `systemd-modules-load` loads it at boot.
* Every displayed name comes from the OS's own `os-release` (`engine.system_name`), and "ouatos" is forced to lowercase.

**The installer creates no directories (apart from GRUB's own `/boot/grub/x86_64-efi`) and sets no ownership or modes
on the system it installs.** Everything that is in the image archive arrives exactly as the archive describes it.
The files it does write (`/etc/hostname`, `/etc/hosts`, `/etc/fstab`, `/etc/machine-id`, `/etc/default/grub`,
`/boot/grub/grub.cfg`, the account databases through `useradd`/`chpasswd`) get their mode from the installer's `umask 022`
or, for existing files, from the image.

## Layout
* `build_iso.py`       – orchestrator (see *Building*)
* `build/isowriter.py`  – ISO 9660 + Rock Ridge + El Torito (UEFI) + hybrid MBR writer (no xorriso needed)
* `build/mklive.py`     – builds the live initramfs from the OS image's own python/util-linux/kmod/udev + kernel modules
* `build/firmware.py`   – fetches the firmware packages and derives the adapter-to-package table from the image's kernel
* `build/gen_font.py`   – pre-renders the glyph atlas used by the framebuffer GUI
* `build/rootfs_info.py` – reads the image once (os-release, kernel, users and groups, installed size, Git LFS stubs)
* `installer/installer/` – `engine.py` (disks, GPT, mkfs, extraction, accounts, GRUB), `fatfs.py` (FAT writer),
                         `fbgui.py` (framebuffer toolkit + evdev input), `installer.py` (wizard + text fallback),
                         `policy.py` (safe paths into the target, machine-id)
* `tests/`             – `test_firmware.py` (offline: real .deb files, fake kernel modules, stub apt, recorded chroot),
                         FAT / GPT / ISO validators, end-to-end engine test on a loop disk, GUI + input tests,
                         `test_vm.py` (QEMU: install the ISO, boot the result; `--guest-checks` also checks the memory
                         budget and the node / pnpm / llama-server versions inside the installed system)

## What the OS image archive must contain
Because the installer fixes nothing, the archive has to be right when it is made:
* **Empty directories, owners, modes, setuid/setgid bits and xattrs are kept.** The installer extracts with
  `tar -x -p --numeric-owner --xattrs --xattrs-include=*`, so create the archive the same way, for example
  `tar --numeric-owner --xattrs --xattrs-include='*' -C rootfs -cpf - . | zstd --ultra -22 -T0 > rootfs.tar.zst`.
* **Directories the installer works in must exist:** `/dev /proc /sys /run` (mounted for the chroot), `/tmp`
  (scratch files), `/boot` with the kernel (`vmlinuz-*`), `/usr/bin/bash`. `build_iso.py` refuses an image that lacks
  `/dev /proc /sys /run /tmp /boot`, and the installer stops with a clear message if a mount point is missing or is a
  symlink or a file.
* `/boot/efi` should exist as the mount point of the ESP (`/etc/fstab` mounts it with `nofail`). If it is missing,
  `build_iso.py` warns, the install log says so, and the installed system simply has no mount point until you create it.
* `/etc/os-release` must contain `VERSION_ID` if you want the default ISO name.
* `/usr/lib/os-release` is the file the installer medium records the system name from; the installed system's own
  `/etc/os-release` is read after extraction.
* `build_iso.py` warns when the archive contains Git LFS pointer stubs (real files that were not fetched).

## Boot menu extras
`Install … (text mode)` and `Debug shell (no installer)` (kernel options `ouatos.text=1`, `ouatos.shell=1`).

## Known limits
UEFI only: the ISO has no BIOS boot code, and the installer always writes an ESP, never a BIOS-boot partition.
Secure Boot must be off (GRUB is unsigned). Automatic whole-disk partitioning only. US keyboard layout.
USB sticks: UEFI boot only (the hybrid MBR exposes the EFI image). Needs ~1 GiB RAM and a disk of at least 4 GiB, and the root partition must hold the unpacked image
x 1.3 + 256 MiB, so an image with torch and models needs a much larger disk.
The OS image ships no e2fsprogs/dosfstools: the installer bundles `mke2fs` from the build host (GPLv2, notice in
`/ouatos/licenses`) and writes FAT itself; fstab disables fsck passes accordingly.

Network firmware: only adapters (PCI, USB, SDIO) whose driver sits under `drivers/net/` are covered; Bluetooth, audio and
GPU firmware are not bundled. Nothing configures the network (no Wi-Fi credentials): the firmware only lets the kernel bring
the adapter up. The firmware is non-free: check the copyright files in `ouatos/licenses/` before redistributing the ISO.

## The target is a foreign file system
Absolute symlinks in the OS image (`/var/run -> /run`, ...) mean something different inside the new system than on the
machine running the installer. All access to the target therefore goes through `policy.tpath(root, rel, follow=False)`,
which resolves every directory component *inside* the target root (absolute links are re-rooted, `..` cannot leave it,
loops raise `ELOOP`) and does not follow the last component unless asked to. `Chroot` refuses to mount over a
symlink or a non-directory, and checks all four mount points before mounting any. `tests/test_policy.py` builds a
target full of absolute links into a simulated host and asserts that the host is byte-for-byte unchanged, and that
`engine.py` calls no `chown`/`chmod`/`mkdir` while configuring the system.

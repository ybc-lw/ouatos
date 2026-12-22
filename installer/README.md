# ouatos installer ISO — build sources

The installer ISO boots on **UEFI** machines, shows a graphical installer and installs the OS image it carries
(`/ouatos/rootfs.tzst`, byte-identical to the rootfs.tar.zst it was built from). BIOS (legacy) boot is not supported.

It can also install **unattended** from a configuration file you drop onto the USB stick, for headless machines and VM
tests (see *Unattended installation* below and [AUTOINSTALL.md](AUTOINSTALL.md)).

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

Needs root, zstd, Pillow, the DejaVu fonts (`fonts-dejavu-core` on Debian/Ubuntu; the installer's font atlas is rendered from them), e2fsprogs (mke2fs, e2fsck, resize2fs) and `lsinitramfs` from initramfs-tools-core. For the other file systems of the partition editor install any of `btrfs-progs`, `xfsprogs`, `ntfs-3g`, `exfatprogs`, `f2fs-tools`, `dosfstools`, `fatresize` on the build host: each one found is bundled (with its libraries), each one missing is reported by the build and simply not offered by the installer. Network firmware (below) also needs `apt-get`,
`debian-archive-keyring` (the image's own copy is used if it has one) and network access to a Debian mirror.

Unattended installation needs no build option (see below). For headless machines `--kernel-args "console=ttyS0,115200n8"`
adds kernel options to every boot entry, e.g. a serial console to follow the install.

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
* **Partitioning** (GPT only, never MBR), two modes on the *Partitions* page (the text installer asks the same question):
  * *Erase disk (automatic)*: 512 MiB ESP (FAT32) + ext4 root (+ swap, optional: offered from 12 GiB disks, on by default from 24 GiB).
  * *Manual*: a graphical list (disk bar + partitions + free space) or, in text mode, a command loop. Per partition you can
    **keep** it untouched, **delete** it (and restore it before installing), **resize** it, **format** it as another file system,
    set its **mount point**, and **create** new partitions in free space. Nothing is written until the Review page is confirmed.
    * *Shrinking* keeps the data: the installer measures what is in use (superblock for ext*/Btrfs/XFS, `ntfsresize --info`,
      `fatresize --info`, `btrfs inspect-internal min-dev-size`) and refuses any size below that plus a safety margin
      (ext 5 % + 64 MiB, NTFS 5 % + 128 MiB, Btrfs 10 % + 128 MiB and never below 256 MiB, the kernel's limit). Windows
      volumes that were hibernated or not shut down cleanly are refused with an explanation. XFS, exFAT and F2FS cannot be
      shrunk (no tool exists); they can be kept, formatted or deleted. The ESP is never resized.
    * *Growing* into free space behind a partition resizes the file system as well (ext*, NTFS, Btrfs, XFS, FAT, F2FS).
    * *Swap*: a swap partition is an ordinary partition here; resize it (it is re-created) or add several.
    * *Formats*: ext4 (the system partition `/` is always a freshly formatted ext4), Btrfs, XFS, NTFS, FAT32, exFAT, F2FS,
      ext3, ext2, swap, offered only when the tool is bundled. Each also has a minimum size (e.g. XFS 300 MiB, Btrfs 109 MiB).
    * *Mount points*: `/` (ext4, formatted), `/boot/efi` (an existing FAT ESP is kept, so Windows' boot files survive and only
      `EFI/ouatos` is added; `EFI/BOOT/BOOTX64.EFI` of another system is not overwritten), `/home`, `/srv`, `/opt`, `/mnt`, or
      any path you type. Other partitions are mounted after the image is unpacked and **before the user is created**, so a
      separate `/home` receives the new home directory; they get `nofail` fstab entries (NTFS/FAT/exFAT: `ntfs3`/`vfat`/`exfat`
      with `uid=1000`).
    * Partition numbers never change: a kept partition stays in its GPT slot (so Windows' boot configuration and existing
      fstab entries remain valid), new partitions take the lowest free slot, and the disk GUID, partition GUIDs, names and
      attribute flags of kept partitions are preserved. The partition table is only rewritten after every shrink has
      succeeded; kept partitions are never written to except by the resize tools.
    * **Before anything is changed** the engine re-reads the disk and compares it with what the editor showed: table type, disk
      GUID, and for every partition its position, type GUID, unique GUID, attribute flags and name. Any difference, even a
      renamed partition, stops the installation with the difference named, and nothing is written.
    * **A backup of the partition table** (the sectors a GPT rewrite overwrites: protective MBR, both headers, both entry
      arrays) is saved to `/tmp/ouatos-partition-table-<disk>-<time>.bin` with a `.txt` that lists the old partitions and
      contains a ready restore script, and both files are copied into the new system's `/var/backups/`.
    * **The new table is read back and compared field by field** (both GPT copies valid, disk GUID, every partition), and
      kept partitions must have left with exactly the type, unique GUID, attributes and name they came with.
    * **If anything fails after the table was touched** (verification, kernel re-read, growing a file system) the saved
      sectors are written back and checked. The one exception: once a file system has been *grown*, the old table would
      truncate it, so the new table stays and the error says so. Nothing is wiped (deleted partitions, partitions that are
      to be formatted) until the new table has been verified and the file systems resized.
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

## Unattended installation

Write the ISO to a USB stick, put a file `autoinstall.conf` into the stick's **first partition**, boot: the installer
finds the file by itself, starts no GUI, asks nothing, installs with the same engine as the wizard, prints the progress
on the console and finishes with `poweroff` (default, so that a stick left in the machine does not reinstall it) or
`reboot`. No special ISO, no second image: the same stick serves any machine, with a different file each time. How to
write the file: [AUTOINSTALL.md](AUTOINSTALL.md).

* **Where the file lives**: the hybrid partition table that makes the ISO bootable from a stick exposes the ISO's EFI
  image as partition 1, a 4 MiB FAT16 volume labelled `OUATOSEFI` that any system can mount and write to (the bytes of the
  ISO inside it change, its ISO 9660 structure does not). `media.RawMedia.read_esp_file` reads the MBR of the
  installation medium and `installer/fatread.py` (read-only FAT12/16/32 with long names) reads the root directory straight
  from the device: no mount, no kernel vfat driver, same as the rest of the medium handling. The names accepted are
  `autoinstall.conf` and `autoinstall.conf.txt`, in any case; larger than 64 KiB is refused. A CD or a plain ISO has no
  such partition, so it always installs interactively.
* **When it runs**: `installer.py` asks `autoinstall.detect()` before it opens any UI, so the default boot entry is
  enough. `ouatos.auto=1` (or `--auto`, `--config=FILE` for development) forces it and then fails loudly if the file is
  missing; `ouatos.auto=0` turns it off, and the *text mode* boot entry has it, so an attended install is always one
  menu choice away.
* **Everything is checked before the first write**: unknown keys, a missing user or password, reserved names, a
  malformed hash, a swap that does not fit, the partition lines, and the disk itself. `disk = auto` picks the only usable
  disk and refuses to guess when there are two; the stick is never a candidate; a disk that is named but has not appeared
  yet is waited for (30 s). A problem prints `Unattended installation not started (nothing was changed): …` and exits
  with status 1 (the live /init then opens its shell). There is no confirmation question: the configuration that names
  the disk is the confirmation. `python3 installer/autoinstall.py check FILE` checks a file on any computer.
* **What it can set**: disk, user (+ full name), password or crypt hash (`password_hash`, applied with `chpasswd -e`) for
  the user and for root (no root password = root stays locked), computer name, swap, firmware, what to do at the end,
  and the partitioning: `erase` (whole disk, ESP + ext4 root, optional swap) or `manual`.
* **Manual partitioning** is the partition editor without the screen: `partition = …` lines (`delete N|all`,
  `N keep MOUNT`, `N FS MOUNT [SIZE]`, `new FS MOUNT SIZE|rest`) are applied in order to the disk's partition table
  through the same `diskmgr.Plan` the GUI and the text editor use, so every rule of the editor holds (a `/` ext4 and an
  EFI partition are required, kept partitions leave unchanged, no shrinking below the data, an old MBR table needs
  `delete all`). The change list is printed before the install starts.
* **Result**: `Unattended installation finished: …` and the power action. A failure after the start prints
  `Installation failed: …` and the tail of the install log, does not power off, and leaves the live /init's shell.
  The configuration summary (never the passwords) is in the install log that is copied to the new system.
* **Secrets**: the file is stored unencrypted on the stick. Use hashes (`openssl passwd -6`) and keep the stick private.

## Layout
* `build_iso.py`       – orchestrator (see *Building*)
* `build/isowriter.py`  – ISO 9660 + Rock Ridge + El Torito (UEFI) + hybrid MBR writer (no xorriso needed)
* `build/mklive.py`     – builds the live initramfs from the OS image's own python/util-linux/kmod/udev + kernel modules
* `build/firmware.py`   – fetches the firmware packages and derives the adapter-to-package table from the image's kernel
* `build/gen_font.py`   – pre-renders the glyph atlas used by the framebuffer GUI
* `build/rootfs_info.py` – reads the image once (os-release, kernel, users and groups, installed size, Git LFS stubs)
* `installer/` – `engine.py` (disks, GPT, mkfs, extraction, accounts, GRUB), `diskmgr.py` (reads GPT and file-system
                         superblocks, the edit plan and its rules, the mkfs / resize tool wrappers), `partui.py` (the manual
                         partitioning screens and the text-mode editor), `fatfs.py` (FAT writer),
                         `fbgui.py` (framebuffer toolkit + evdev input), `installer.py` (wizard + text fallback),
                         `policy.py` (safe paths into the target, machine-id), `autoinstall.py` (unattended installation:
                         configuration parser, disk choice, manual partitions, runner), `fatread.py` (read-only FAT
                         reader for the configuration file on the stick)
* `tests/`             – `test_firmware.py` (offline: real .deb files, fake kernel modules, stub apt, recorded chroot),
                         `test_diskmgr.py` (GPT round trips, edit rules, and a real loop-disk run that shrinks NTFS and ext4 with
                         data in them, keeps others bit-for-bit and creates seven new file systems), `test_partition_gui.py`
                         (the manual screens driven by mouse and keyboard, the text editor), `test_bundle.py` (every bundled tool
                         runs from an otherwise empty chroot),
                         FAT / GPT / ISO validators, end-to-end engine test on a loop disk, GUI + input tests,
                         `test_autoinstall.py` (unattended installation: parser, disk choice, manual plans, runner,
                         start-up detection, boot menu; the configuration file is put into the EFI partition of a real
                         hybrid ISO and read back through the real media code, with `fatadd.py` writing it and
                         `fatcheck.py` validating the FAT), `fatadd.py` (test helper: add a long-named file to a FAT
                         volume),
                         `test_vm.py` (QEMU: install the ISO, boot the result; `--unattended` copies the ISO to a "USB
                         stick" image with an `autoinstall.conf` in its EFI partition, installs from it without answering
                         anything (`--manual-partitions`: manual layout) and checks that the configuration was applied;
                         `--guest-checks` also checks the memory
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
`Install … (text mode)` and `Debug shell (no installer)` (kernel options `ouatos.text=1 ouatos.auto=0`, `ouatos.shell=1`).
The first entry installs unattended by itself when the stick holds an `autoinstall.conf`; *text mode* never does.
`--kernel-args` appends options (e.g. `console=ttyS0,115200n8`) to every entry.

## Known limits
Unattended installation: the configuration file can only be added to a stick (or a disk image) that has the hybrid
partition table, not to a burned CD; a failed unattended install stops in the live shell on
tty1, which on a headless machine is visible only if the console is also on a serial port (`--kernel-args`).
UEFI only: the ISO has no BIOS boot code, and the installer always writes an ESP, never a BIOS-boot partition.
Secure Boot must be off (GRUB is unsigned). US keyboard layout.
Partition editor: GPT only (a disk with an MBR table can only be replaced; a GPT with an unusual layout can only be erased);
existing partitions are never moved (they are shrunk from the end or grown into the space behind them); the system partition
must be ext4 on a partition of its own; resizing NTFS leaves a "check this disk" flag for Windows's next start (normal);
BitLocker, LUKS, LVM and RAID members are recognised and can be kept or deleted but not resized or mounted; mounting NTFS,
exFAT, Btrfs, XFS or F2FS needs the kernel module to be in the ISO and in the installed system's kernel.
USB sticks: UEFI boot only (the hybrid MBR exposes the EFI image). Needs ~1 GiB RAM and a disk of at least 4 GiB, and the root partition must hold the unpacked image
x 1.3 + 256 MiB, so an image with torch and models needs a much larger disk.
The OS image ships no e2fsprogs/dosfstools: the installer bundles `mke2fs`, `e2fsck`, `resize2fs` (and, when present on the build
host, the Btrfs, XFS, NTFS, exFAT, F2FS and FAT tools) with their libraries under `/opt/hostlibs` (the dependency list is read
from the ELF headers and cross-checked with `ldd`: a library that is not found, not reported, or a missing loader stops the build
for a required tool and skips an optional one with the reason; GPL, notices in
`/ouatos/licenses`) and writes FAT itself when `mkfs.fat` is missing; fstab disables fsck passes accordingly.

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

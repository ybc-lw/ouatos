# ouatos

ouatos is a lightweight Linux distribution designed to minimize the resource requirements of machine learning workloads. It comes with pre-installed machine learning software and requires less disk space.

[![License](https://img.shields.io/github/license/ybc-lw/ouatos)](LICENSE)
[![Releases](https://img.shields.io/github/v/release/ybc-lw/ouatos)](https://github.com/ybc-lw/ouatos/releases)
[![CI](https://github.com/ybc-lw/ouatos/actions/workflows/ci.yml/badge.svg)](https://github.com/ybc-lw/ouatos/actions/workflows/ci.yml)

## Included Software

The current system image includes the following software and components:

- **APT (Debian Sources) and dpkg**
- **Git**
- **Node.js and pnpm**
- **OpenBLAS**
- **OpenSSH Server**
- **OpenSSL**
- **Python 3 and pip**
  - PyTorch
  - Accelerate
  - bitsandbytes
  - GGUF
  - Hugging Face Hub
  - llama-cpp-python
  - NumPy
  - Safetensors
  - Transformers
  - Tokenizers
  - A vLLM-compatible inference engine

These builds may exclude GPU-specific libraries, such as CUDA and ROCm components.

### the vLLM-compatible inference engine

An inference engine I developed; it follows the same usage pattern as vLLM, requires significantly less disk space, and similarly provides an OpenAI-compatible API.

## Build

Build the installation ISO with:

```bash
make
```

This automatically builds the root filesystem (`rootfs`) using `bootstrap/build.py`, then creates the installation ISO using `installer/build_iso.py`.

Prebuilt installation images are available on [GitHub Releases](https://github.com/ybc-lw/ouatos/releases).

## Unattended installation

Install on a headless machine (or a test VM) without a screen or keyboard. You write the ISO to a USB stick, drop one
small configuration file onto the stick, and boot: the installer finds the file, installs, and powers off. No special
ISO and no extra image is needed, and the same stick can be re-used with a different file for the next machine.

1. Write the ISO to the USB stick as usual (`dd`, balenaEtcher, Rufus in DD mode).
2. Open the stick's **first partition** (a small FAT volume labelled `OUATOSEFI`) and create `autoinstall.conf` in its
   root. On Linux: `mount /dev/sdX1 /mnt` and edit `/mnt/autoinstall.conf`, or `mcopy -i /dev/sdX1 autoinstall.conf ::`
   without mounting. (`autoinstall.conf.txt` is accepted too, for Windows editors that hide the extension.)
3. Boot the target machine from the stick. The default boot entry installs unattended when the file is there; the
   *text mode* entry always asks, whatever is on the stick. Check the file beforehand with
   `python3 installer/autoinstall.py check autoinstall.conf`.

### Writing the configuration

A plain `key = value` file. Lines starting with `#` are comments (a `#` later in a line belongs to the value, so
passwords may contain it). Unknown keys are an error.

| Key | Default | Meaning |
|---|---|---|
| `disk` | **required** | `auto` (the only usable disk; refused if there are several), or `sda`, `/dev/nvme0n1`, `/dev/disk/by-id/…` |
| `username` | **required** | The administrator account (in `sudo`) |
| `password` or `password_hash` | **one required** | Plain text, or a crypt hash such as `$6$…` (`openssl passwd -6`) |
| `root_password` or `root_password_hash` | root locked | Omit both to leave `root` without a password |
| `hostname` | `ouatos` | |
| `fullname` | none | |
| `partitioning` | `erase` | `erase`: the whole disk, automatic layout. `manual`: see below |
| `swap` | `auto` | Only with `erase`: `auto` (a swap partition on disks of 24 GiB or more), `none`, or a size such as `2G` |
| `firmware` | `yes` | `no` skips the bundled non-free firmware |
| `finish` | `poweroff` | `poweroff` or `reboot` |

```ini
disk = auto
hostname = node-01
username = admin
password_hash = $6$somesalt$0123456789abcdef…
swap = none
```

### Manual partitioning

With `partitioning = manual` the disk is **not** erased: repeated `partition = …` lines are applied in order to the
partitions the disk has now (numbers as in `sda1`, `sda2`, …). The result needs a `/` partition (ext4) and an EFI
partition at `/boot/efi` (FAT32), like in the wizard.

| Line | Effect |
|---|---|
| `partition = delete N` / `delete all` | remove partition N / every partition |
| `partition = N keep MOUNT` | keep partition N and its data; mount it at MOUNT (`-` = not mounted) |
| `partition = N FS MOUNT [SIZE]` | **format** partition N as `ext4`, `fat32`, `swap`, … (optionally resized to SIZE) |
| `partition = new FS MOUNT SIZE` | create a partition in free space; SIZE is `512M`, `20G` or `rest` |

```ini
disk = /dev/sda
username = admin
password_hash = $6$somesalt$0123456789abcdef…
partitioning = manual
partition = 1 keep /boot/efi
partition = new ext4 / 40G
partition = new swap - 4G
partition = new ext4 /home rest
```

The same rules as in the partition editor apply (nothing is shrunk below its data, only GPT is kept; a disk with an
old MBR table needs `delete all`). A line that does not fit is reported with its text and nothing is written.

## Overhead

When idle, the operating system may use approximately **190 MiB of RAM** and **1.4 GiB of disk space**, although actual memory usage can vary depending on the hardware configuration and other system-specific factors.

## Images

![Installer Screenshot](assets/images/installer.png)

## Requirements

- AMD64
- UEFI boot

## Proprietary Software

ouatos may include non-free firmware, depending on whether you use hardware that requires such firmware.

## License

ouatos is released under the MIT License. See LICENSE for the full license text.

# ouatos

ouatos is a lightweight Linux distribution, designed to minimize system resource usage and leave more resources available for running language models.

[![License](https://img.shields.io/github/license/ybc-lw/ouatos)](LICENSE)
[![Releases](https://img.shields.io/github/v/release/ybc-lw/ouatos)](https://github.com/ybc-lw/ouatos/releases)
[![CI](https://github.com/ybc-lw/ouatos/actions/workflows/ci.yml/badge.svg)](https://github.com/ybc-lw/ouatos/actions/workflows/ci.yml)

## Included Software

The current system image includes the following software and components:

- **APT (Debian Sources) and dpkg**
- **Git**
- **llama.cpp**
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
  - NumPy
  - Safetensors
  - Transformers
  - Tokenizers

These builds may exclude GPU-specific libraries, such as CUDA and ROCm components.

## Build

Build the installation ISO with:

```bash
make
```

This automatically builds the root filesystem (`rootfs`) using `bootstrap/build.py`, then creates the installation ISO using `installer/build_iso.py`.

Prebuilt installation images are available on [GitHub Releases](https://github.com/ybc-lw/ouatos/releases).

## Overhead

When idle, the operating system may use approximately **190 MiB of RAM** and **1.3 GiB of disk space**, although actual memory usage can vary depending on the hardware configuration and other system-specific factors.

## Installer

![Installer Screenshot](assets/images/installer.png)

## Requirements

- AMD64
- UEFI boot

## Proprietary Software

ouatos may include non-free firmware, depending on whether you use hardware that requires such firmware.

## License

ouatos is released under the MIT License. See LICENSE for the full license text.

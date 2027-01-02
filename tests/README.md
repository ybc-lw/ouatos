# ouatos tests

All tests of `bootstrap/` and `installer/`. The builds (`bootstrap/build.py`, `installer/build_iso.py`) run none of them.
Commands are run from the repository root.

`run.py` starts every file in its own process, runs the whole group even after a failure and exits with 1 if any file
failed. It refuses to start while a `test_*.py` / `test_*.sh` file is not listed in it: **add a new test there.**

A single file also runs on its own, e.g. `python3 tests/test_gui.py` or
`cd tests && sudo python3 -m unittest -v test_diskmgr`.

## Host requirements
Root (without it some tests are skipped or fail), Python 3 with Pillow, DejaVu fonts, zstd, e2fsprogs, `lsinitramfs`
(initramfs-tools-core), `dpkg-deb`, loop devices, and optionally the file-system tools listed in
`installer/README.md` (tests of a missing tool are skipped). `rootfs` needs overlayfs, `vm` needs QEMU and OVMF
(KVM strongly recommended). `.github/workflows/ci.yml` installs the full set.

## unit
| File | What it covers |
|---|---|
| `test_simvllm.py` | pure Python wheel, version, Python API and HTTP/SSE contracts |
| `test_bootstrap.py` | rootfs builder: step table, resume bookkeeping, package list, deletes that must not leave rootfs, finalize, kernel pruning |
| `test_audit.py` | disk safety, media failures, build metadata |
| `test_integrity.py` | multi-stream archives, failure cleanup |
| `test_safety.py` | busy partition tables and other safety regressions (mocked) |
| `test_diskmgr.py` | GPT round trips, edit rules, a real loop-disk run with NTFS / ext4 / Btrfs data |
| `test_partition_gui.py` | manual partitioning screens and text editor |
| `test_text_confirmation.py` | the confirmation question of the text installer |
| `test_autoinstall.py` | unattended installation: parser, disk choice, manual plans, runner, boot menu, reading the file from a hybrid ISO |
| `test_boot_config.py` | GRUB early configs and boot settings |
| `test_iso_name.py` | default ISO name, required image directories |
| `test_firmware.py` | network firmware bundle and matching (real .deb files, stub apt) |
| `test_bundle.py` | every bundled file-system tool runs from an otherwise empty chroot |
| `test_live_fixture.py` | the media fixture of `test_live.py` |
| `test_fat.py` | FAT16 / FAT32 writer |
| `test_policy.py` | paths into a foreign target, machine-id, no chown / chmod by the installer |
| `test_gui.py`, `test_cursor.py`, `test_input.py` | wizard, pointer and evdev input on a virtual screen |

`test_gui.py` and `test_partition_gui.py` leave screenshots in `/tmp/shots`.

## rootfs
`test_rootfs.py [--rootfs DIR] [--resources DIR]`
* `ImageTests` (read-only): required directories, no SSH host keys or machine-id, empty runtime directories, no caches,
  bytecode or junk files, exactly one kernel, no Git LFS pointer files.
* `RuntimeTests` (in a chroot on a temporary overlay): imports of the pip packages (`PIP_IMPORT_PACKAGES`), torch
  inference, llama.cpp inference with `assets/resources/ouatlm-Q4_K_M.gguf`, `node` and `pnpm` versions.

## image
Needs the ISO, the archive it was built from and the work directory of `build_iso.py` (`--work`, default
`/tmp/ouatos-build`).

| File | What it covers |
|---|---|
| `test_iso.py ISO TAR` | ISO 9660 / Rock Ridge / El Torito / hybrid MBR, payload hash, GRUB menu (incl. `grub-script-check`), firmware |
| `test_media.py ISO TAR` | finding and reading the medium raw, also without Rock Ridge |
| `test_boot_path.sh ISO WORK` | the live `/init`: udev, drivers, finding the medium, starting the installer |
| `test_live.py` | installation using only the tools of the live system |
| `test_engine.py` | two installations onto a loop disk, verified from outside, incl. `dpkg --audit` |

`test_live.py` and `test_engine.py` read `OUATOS_TEST_TAR`, `OUATOS_TEST_LIVE` and `OUATOS_TEST_ISO` (`run.py` sets the
first two).

## vm
`test_vm.py ISO` installs the ISO in QEMU and boots the result; `--guest-checks` checks the memory budget and node / pnpm
inside it; `--unattended [--manual-partitions]` installs from a "USB stick" with `autoinstall.conf` (not run in CI).
node / pnpm are deliberately checked twice: in the rootfs (fails early) and in the installed system.

## Helpers
`fatadd.py` (adds a file to a FAT volume), `fatcheck.py`, `gptcheck.py`, `isocheck.py` (independent validators that share
no code with the writers), `shot.py` (screenshots).

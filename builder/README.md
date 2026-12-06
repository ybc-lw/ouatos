# ouatos rootfs builder — sources

Builds the OS image: a Debian 13 (trixie) `amd64` root file system in `rootfs/`. It is bootstrapped with `debootstrap` from
a dated snapshot, extended with the project's overlays and with apt and pip packages, slimmed down, smoke-tested and
stripped of everything that must be unique per machine. The build is 25 resumable steps in five scripts.
**`builder/build.py` is the only file you run**; every script and every step is started through it.

The result is the `rootfs/` directory. The build does not create an archive (see *Packaging*).

## Building

```
sudo python3 builder/build.py                  # whole build; after an interruption run it again and it resumes
python3 builder/build.py --list                # scripts and steps, [x] = recorded as done (no root needed)
sudo python3 builder/build.py slim verify finalize    # only these scripts
sudo python3 builder/build.py test-torch       # only this step
sudo python3 builder/build.py --reset          # wipe rootfs, forget progress, start over
sudo python3 builder/build.py --snapshot-date 2026-09-18   # debootstrap snapshot (this is the default)
```

Needs root, network access, `chroot`/`mount`/`umount`, `strip` (binutils), and `debootstrap` (installed with `apt-get` if it is missing).
`builder/lists/packages.txt` is the apt package list; the whole build refuses to start if it lists no package. The pip packages are not a file: they are the `PIP_PACKAGES` list in `builder/core/config.py` (see *Inputs*).

**Running part of the build.** Names can be scripts (`system`, `python`, `slim`, `verify`, `finalize`) or single steps, in
any mix. They run in build order, also if they are recorded as done. Because a re-run invalidates the recorded progress of
every step after the selected ones, a plain `build.py` afterwards redoes all of those later steps (after `python`, for example,
that is `slim`, `verify` and `finalize`), which is what you want after anything that ran in the chroot (it can leave caches behind). Unless `debootstrap` is among the selected steps, `rootfs/` must already exist.

## What the build does
* **`system`**
  * `debootstrap` – Debian 13 `minbase` `amd64` from `snapshot.debian.org` at `--snapshot-date`.
  * `copy-etc` – `assets/overlay/etc` into `rootfs/etc`, except `systemd`.
  * `apt-install` – the packages of `builder/lists/packages.txt` with `--no-install-recommends`, from the **latest** Debian
    archive (main, updates, security), not from the snapshot. Only this step uses that source; `rootfs/etc/apt` is not touched.
  * `network-check` – a TCP connection to `deb.debian.org:80` from inside the chroot.
  * `replace-systemd` – `rootfs/etc/systemd` is replaced by `assets/overlay/etc/systemd`.
  * `copy-usr` – `assets/overlay/usr` into `rootfs/usr`.
  * `git-lfs-install` – `git lfs install --system` in the chroot.
* **`python`**
  * `install-wheels` – every `assets/resources/*.whl` (torch, bitsandbytes, ...), installed with pip (`--break-system-packages`).
  * `install-ml-packages` – installs the packages in `PIP_PACKAGES` (`builder/core/config.py`) from PyPI with pip. An empty
    list skips the step.
* **`slim`** – purges kernel packages older than the newest; unmounts; removes pip/npm/pnpm/corepack caches, every `tests`
  directory inside the pip packages (`purge-tests`), Python bytecode, and the contents of `usr/share/doc`, `info` and `man`; keeps only the newest `vmlinuz` and
  `initrd.img` in `/boot` (no `config`, `System.map`, `*.old`); strips debug symbols from ELF executables and libraries.
* **`verify`** – the build's own smoke checks, run in the chroot after `slim`:
  * `check-pip-imports` – verifies that every package in `PIP_IMPORT_PACKAGES` (`builder/core/config.py`) is installed and its
    top-level modules can be imported (skipped if the list is empty). The list is `PIP_PACKAGES` plus the wheel-installed
    `torch` and `bitsandbytes`.
  * `test-torch` – a small torch inference run, compared with a reference computation.
  * `test-llama` – runs `llama-completion` on the test model `ouatlm-Q4_K_M.gguf` and checks the output.
  * `check-versions` – `node`, `pnpm` and `llama-server` must print a version number.
* **`finalize`** – removes the OpenSSH host keys and `etc/machine-id` / `var/lib/dbus/machine-id`, empties `sys`, `dev`,
  `proc`, `tmp`, `var/tmp`, `var/cache`, `var/log` and `var/lib/apt/lists` (the directories themselves stay), and finally
  removes every `.cache` directory (anything `verify` generated) along with every `.DS_Store`, `._*` and
  `*Zone.Identifier` file anywhere in `rootfs/` (`purge-cache-and-junk`).

Steps that need the chroot get `proc`, `sys` and `dev` mounted in `rootfs/` first. Everything is unmounted again after the
run, also after an error or Ctrl-C.

## Inputs
Checked before anything is changed, so a missing input fails in seconds. A plain run checks the inputs of all steps; when
you name scripts or steps, only theirs are checked.
* `builder/lists/packages.txt` – apt packages, one per line, optionally followed by a version to pin (whitespace or TAB, the
  `dpkg-query -W` format). `#` starts a comment. The shipped list deliberately has no versions, so every package comes in the
  version the latest archive has. git, git-lfs, node, pnpm and llama.cpp are deliberately not in this list: they are not
  managed by dpkg and arrive through `assets/overlay/usr` (`copy-usr`), which `git-lfs-install` and `check-versions` rely on.
* `PIP_PACKAGES` in `builder/core/config.py` – the pip packages installed from PyPI, as a Python list of strings. They are
  installed after the wheels, so a package that depends on torch finds it already installed. Use bare distribution names:
  the same names go to `check-pip-imports`, which looks them up by name, so a version pin there would fail the check.
  `PIP_IMPORT_PACKAGES` in the same file is the list that check verifies; add a name there for a package that is installed
  some other way (the wheels).
* `assets/overlay/etc` (with `etc/systemd`) and `assets/overlay/usr` – merged into `rootfs`: directories are merged, files
  and symlinks overwrite, everything ends up owned by root, modes are copied.
* `assets/resources/` – `torch*.whl` and the test model `ouatlm-Q4_K_M.gguf`.

## Progress
After every finished step the build writes `__pycache__/build-progress.json` in the project root. The recorded steps always
form a prefix of the step list, so a plain run continues at the first step that is not recorded. If the saved `--snapshot-date`
differs from the one given, a plain run asks for `--reset` instead of mixing two bases. Step names are stable ids: renaming one
makes it and every later step run again.

## Layout
* `builder/build.py`        – the entry point: argument parsing, `--list`
* `builder/scripts/`        – the build steps, one file per script, in build order
  * `system.py`, `python_pkgs.py` (script `python`), `slim.py`, `verify.py`, `finalize.py`
  * `__init__.py`         – the ordered list of scripts and the name lookup behind `build.py NAME`
* `builder/core/`           – shared machinery
  * `config.py` (paths, suite, snapshot date, chroot environment, `PIP_PACKAGES`, `PIP_IMPORT_PACKAGES`), `model.py` (`Step`, `Script`, `Options`, `BuildError`),
    `process.py` (`run`, `chroot_run`), `mounts.py`, `fsutil.py` (delete and merge helpers that never follow symlinks), `lists.py` (apt list parser),
    `preflight.py`, `progress.py`, `runner.py` (the driver), `log.py`
* `builder/lists/`          – `packages.txt` (apt): the file you edit for system packages; pip packages are set in `core/config.py`
* `assets/`               – `overlay/` (etc, usr) and `resources/` (wheel, test model), inputs of the build
* `rootfs/`               – generated output

To add a step: write `def step_xxx(opts)` in the fitting script, add a `Step(...)` to that script's `SCRIPT`, and give it a
`check=` function if it needs input files. Step and script names must be unique (checked at start-up).

## Packaging
The build leaves `rootfs/` as a directory. The installer ISO's README asks for the image as `rootfs.tar.xz`, made so that
owners, modes and xattrs survive:

```
tar --numeric-owner --xattrs --xattrs-include='*' -C rootfs -cpf - . | xz -T0 > rootfs.tar.xz
```

## Known limits
Debian 13 `amd64` only (`core/config.py`). Needs network access during the build. The base system is pinned to the snapshot,
but the apt packages come from the latest archive and the pip packages are as pinned as `PIP_PACKAGES` makes them (unpinned by default), so two builds
on different days can differ. `purge-tests` only looks in `usr/local/lib/python3.13/dist-packages` and does nothing
if that directory is absent. The build has no test suite of its own besides the `verify` script.

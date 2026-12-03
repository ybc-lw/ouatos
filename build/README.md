# ouatos rootfs build — sources

Builds the OS image: a Debian 13 (trixie) `amd64` root file system in `rootfs/`. It is bootstrapped with `debootstrap` from
a dated snapshot, extended with the project's overlays and with apt and pip packages, smoke-tested, slimmed down and
stripped of everything that must be unique per machine. The build is 22 resumable steps in five scripts.
**`build/build.py` is the only file you run**; every script and every step is started through it.

The result is the `rootfs/` directory. The build does not create an archive (see *Packaging*).

## Building

```
sudo python3 build/build.py                  # whole build; after an interruption run it again and it resumes
python3 build/build.py --list                # scripts and steps, [x] = recorded as done (no root needed)
sudo python3 build/build.py slim finalize    # only these scripts
sudo python3 build/build.py test-torch       # only this step
sudo python3 build/build.py --reset          # wipe rootfs, forget progress, start over
sudo python3 build/build.py --snapshot-date 2026-09-18   # debootstrap snapshot (this is the default)
```

Needs root, network access, `chroot`/`mount`/`umount`, and `debootstrap` (installed with `apt-get` if it is missing).
Fill in `build/lists/packages.txt` first: it ships as an empty placeholder, and the whole build refuses to start while it
lists no package.

**Running part of the build.** Names can be scripts (`system`, `python`, `verify`, `slim`, `finalize`) or single steps, in
any mix. They run in build order, also if they are recorded as done. Because a re-run invalidates the recorded progress of
every later step, a plain `build.py` afterwards redoes `slim` and `finalize`, which is what you want after anything that
ran in the chroot (it can leave caches behind). Unless `debootstrap` is among the selected steps, `rootfs/` must already exist.

## What the build does
* **`system`**
  * `debootstrap` – Debian 13 `minbase` `amd64` from `snapshot.debian.org` at `--snapshot-date`.
  * `copy-etc` – `assets/overlay/etc` into `rootfs/etc`, except `systemd`.
  * `apt-install` – the packages of `build/lists/packages.txt` with `--no-install-recommends`, from the **latest** Debian
    archive (main, updates, security), not from the snapshot. Only this step uses that source; `rootfs/etc/apt` is not touched.
  * `network-check` – a TCP connection to `deb.debian.org:80` from inside the chroot.
  * `replace-systemd` – `rootfs/etc/systemd` is replaced by `assets/overlay/etc/systemd`.
  * `copy-usr` – `assets/overlay/usr` into `rootfs/usr`.
  * `git-lfs-install` – `git lfs install --system` in the chroot.
* **`python`**
  * `install-torch` – every `assets/resources/torch*.whl`, installed with pip (`--break-system-packages`).
  * `install-ml-packages` – `pip install -r build/lists/pip-packages.txt`. Afterwards every listed package must be installed
    and its top-level modules must import. An empty list skips the step.
* **`verify`** – the build's own smoke checks, run in the chroot: a small torch inference, a llama.cpp inference with
  `assets/resources/ouatlm-Q4_K_M.gguf` (the output must contain a line starting with "I don't know"), and the versions of
  `node`, `pnpm` and `llama-server`.
* **`slim`** – purges kernel packages older than the newest; unmounts; removes pip/npm/pnpm/corepack caches, numpy `tests`
  directories, Python bytecode, and the contents of `usr/share/doc`, `info` and `man`; keeps only the newest `vmlinuz` and
  `initrd.img` in `/boot` (no `config`, `System.map`, `*.old`).
* **`finalize`** – removes the OpenSSH host keys and `etc/machine-id` / `var/lib/dbus/machine-id`, then empties `sys`, `dev`,
  `proc`, `tmp`, `var/tmp`, `var/cache`, `var/log` and `var/lib/apt/lists` (the directories themselves stay).

Steps that need the chroot get `proc`, `sys` and `dev` mounted in `rootfs/` first. Everything is unmounted again after the
run, also after an error or Ctrl-C.

## Inputs
Checked before anything is changed, so a missing input fails in seconds. A plain run checks the inputs of all steps; when
you name scripts or steps, only theirs are checked.
* `build/lists/packages.txt` – apt packages, one per line, optionally followed by a version to pin (whitespace or TAB, the
  `dpkg-query -W` format). `#` starts a comment. **Placeholder: replace it with your list.**
* `build/lists/pip-packages.txt` – pip packages in `requirements.txt` syntax (pins allowed, comments allowed; nested `-r`
  files and local paths are not supported). Installed after the torch wheel, so a package that depends on torch finds it already installed.
* `assets/overlay/etc` (with `etc/systemd`) and `assets/overlay/usr` – merged into `rootfs`: directories are merged, files
  and symlinks overwrite, everything ends up owned by root, modes are copied.
* `assets/resources/` – `torch*.whl` and the test model `ouatlm-Q4_K_M.gguf`.

## Progress
After every finished step the build writes `__pycache__/build-progress.json` in the project root. The recorded steps always
form a prefix of the step list, so a plain run continues at the first step that is not recorded. If the saved `--snapshot-date`
differs from the one given, a plain run asks for `--reset` instead of mixing two bases. Step names are stable ids: renaming one
makes it and every later step run again.

## Layout
* `build/build.py`        – the entry point: argument parsing, `--list`
* `build/scripts/`        – the build steps, one file per script, in build order
  * `system.py`, `python_pkgs.py` (script `python`), `verify.py`, `slim.py`, `finalize.py`
  * `__init__.py`         – the ordered list of scripts and the name lookup behind `build.py NAME`
* `build/core/`           – shared machinery
  * `config.py` (paths, suite, snapshot date, chroot environment), `model.py` (`Step`, `Script`, `Options`, `BuildError`),
    `process.py` (`run`, `chroot_run`), `mounts.py`, `fsutil.py` (delete and merge helpers that never follow symlinks), `lists.py` (list parsers),
    `preflight.py`, `progress.py`, `runner.py` (the driver), `log.py`
* `build/lists/`          – `packages.txt` (apt) and `pip-packages.txt` (pip): the two files you edit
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
but the apt packages come from the latest archive and the pip packages are as pinned as your list makes them, so two builds
on different days can differ. `purge-numpy-tests` looks in `usr/local/lib/python3.13/dist-packages/numpy` and does nothing
if that directory is absent. The build has no test suite of its own besides the `verify` script.

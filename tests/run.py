#!/usr/bin/env python3
"""Run the ouatos tests, one process per test file.

usage: sudo python3 tests/run.py unit
       sudo python3 tests/run.py rootfs [--rootfs DIR] [--resources DIR]
       sudo python3 tests/run.py image ISO ROOTFS.tar.zst [--work DIR]
       sudo python3 tests/run.py vm ISO [test_vm.py options]

Every file named test_*.py / test_*.sh must be listed below; the runner refuses to start otherwise, so a new test
cannot be forgotten.  All files of a group run even if one fails; the exit status is 1 if any failed.
"""
import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# unit: needs no built artifact.  UNITTEST files hold unittest cases, SCRIPTS are plain programs.
UNITTEST = ['test_audit', 'test_autoinstall', 'test_boot_config', 'test_bootstrap', 'test_bundle', 'test_diskmgr',
            'test_firmware', 'test_integrity', 'test_iso_name', 'test_live_fixture', 'test_partition_gui',
            'test_safety', 'test_simvllm', 'test_text_confirmation']
SCRIPTS = ['test_cursor.py', 'test_fat.py', 'test_gui.py', 'test_input.py', 'test_policy.py']
ROOTFS = ['test_rootfs.py']
IMAGE = ['test_iso.py', 'test_media.py', 'test_boot_path.sh', 'test_live.py', 'test_engine.py']
VM = ['test_vm.py']


def check_registry():
    listed = [name + '.py' for name in UNITTEST] + SCRIPTS + ROOTFS + IMAGE + VM
    present = [p.name for p in HERE.glob('test_*') if p.suffix in ('.py', '.sh')]
    if sorted(listed) != sorted(present):
        sys.exit('tests/run.py is out of date: not listed %s, listed but missing %s'
                 % (sorted(set(present) - set(listed)), sorted(set(listed) - set(present))))


def run_all(commands, env=None):
    failed = []
    for name, cmd in commands:
        print('\n######## %s' % name, flush=True)
        if subprocess.run(cmd, cwd=HERE, env=env).returncode:
            failed.append(name)
    print('\n%d of %d test files passed' % (len(commands) - len(failed), len(commands)))
    if failed:
        print('FAILED: ' + ' '.join(failed))
    return 1 if failed else 0


def main():
    check_registry()
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0], allow_abbrev=False)
    ap.add_argument('group', choices=('unit', 'rootfs', 'image', 'vm'))
    args, rest = ap.parse_known_args()
    py = [sys.executable, '-B']
    if os.geteuid() != 0:
        print('WARNING: not root; tests that need root are skipped or fail', file=sys.stderr)

    if args.group == 'unit':
        if rest:
            ap.error('unit takes no further arguments')
        subprocess.run(py + [str(HERE.parent / 'installer/build/gen_font.py')], check=True)
        return run_all([(n, py + ['-m', 'unittest', '-v', n]) for n in UNITTEST]
                       + [(n, py + [n]) for n in SCRIPTS])
    if args.group == 'rootfs':
        # paths given on the command line are relative to the caller's directory, not to tests/
        rest = [a if a.startswith('-') else os.path.abspath(a) for a in rest]
        return run_all([(n, py + [n] + rest) for n in ROOTFS])
    if args.group == 'vm':
        return subprocess.run(py + [str(HERE / VM[0])] + rest).returncode

    image = argparse.ArgumentParser(prog='run.py image', allow_abbrev=False)
    image.add_argument('iso')
    image.add_argument('tar')
    image.add_argument('--work', default='/tmp/ouatos-build', help="build_iso.py's work directory")
    opts = image.parse_args(rest)
    iso, tar, work = (os.path.abspath(p) for p in (opts.iso, opts.tar, opts.work))
    for path in (iso, tar, work):
        if not os.path.exists(path):
            image.error('%s does not exist' % path)
    env = dict(os.environ, OUATOS_TEST_TAR=tar, OUATOS_TEST_LIVE=work + '/live', OUATOS_TEST_ROOTFS=work + '/rootfs',
               PYTHONDONTWRITEBYTECODE='1')
    extra = {'test_iso.py': [iso, tar], 'test_media.py': [iso, tar], 'test_boot_path.sh': [iso, work]}
    commands = [(n, (['bash'] if n.endswith('.sh') else py) + [n] + extra.get(n, [])) for n in IMAGE]
    try:
        return run_all(commands, env)
    finally:
        for leftover in ('testdisk.img', 'ouatos-install.log'):      # test_engine.py's 6+ GiB sparse disk
            Path(tempfile.gettempdir(), leftover).unlink(missing_ok=True)


if __name__ == '__main__':
    sys.exit(main())

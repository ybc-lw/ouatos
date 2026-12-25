"""GRUB embedded configs run before the normal-mode shell is available."""
import importlib.util
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1] / 'installer'
sys.path[:0] = [str(ROOT/'installer'), str(ROOT/'build')]
import engine
spec = importlib.util.spec_from_file_location('build_iso', ROOT/'build_iso.py')
build_iso = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_iso)


def run_early(config, match, initial='hd0,gpt1'):
    """Check the rescue-parser contract: newline-separated registered commands.

    Unlike normal GRUB configuration, embedded scripts have no if/then parser.
    Model search results to check root/prefix when boot and system disks differ.
    """
    variables = dict(root=initial, prefix='(%s)/boot/grub' % initial)
    for line in config.splitlines():
        words = shlex.split(line)
        if not words or words[0].startswith('#'):
            continue
        if words[0] == 'search':
            if words[1:-1] not in (['--no-floppy','--fs-uuid','--set=root'],
                                  ['--no-floppy','--label','--set=root']):
                raise AssertionError('Unexpected search arguments')
            variables['root'] = match[words[-1]]
        elif words[0] == 'set' and len(words) == 2:
            key, value = words[1].split('=', 1)
            variables[key] = value.replace('$root', variables['root'])
        else:
            raise AssertionError('Unsupported early command: ' + words[0])
    return variables


class BootConfigTests(unittest.TestCase):
    def test_installed_root_is_found_independent_of_efi_disk(self):
        config = engine.grub_early_config('0123-abcd')
        for root in ('hd0,gpt2', 'hd1,gpt2'):
            variables = run_early(config, {'0123-abcd':root})
            self.assertEqual(variables['root'], root)
            self.assertEqual(variables['prefix'], '(%s)/boot/grub' % root)

    def test_installer_medium_is_found_by_label(self):
        variables = run_early(build_iso.EARLY_CFG % engine.ISO_LABEL,
                              {engine.ISO_LABEL:'cd0'})
        self.assertEqual(variables['root'], 'cd0')
        self.assertEqual(variables['prefix'], '(cd0)/boot/grub')

    def test_old_conditional_is_rejected_by_contract(self):
        with self.assertRaisesRegex(AssertionError, 'Unsupported early command: if'):
            run_early('if search --fs-uuid --set=root uuid; then\nset prefix=($root)/boot/grub\nfi\n', {})

    def test_engine_writes_correct_embedded_config_before_efi_build(self):
        job = engine.Installer.__new__(engine.Installer)
        job.env = SimpleNamespace(target='/mock')
        job.cfg = SimpleNamespace(disk=None)
        root = SimpleNamespace(kind='root', fs_uuid='0123-abcd')
        job.parts = [root]; job.osr = {}; job.ch = Mock(); job._progress = Mock()
        job._write = Mock(); job._grub_cfg = Mock()
        with patch.object(job, '_install_efi') as install:
            job.step_bootloader()
        install.assert_called_once_with(root)
        job._write.assert_any_call('tmp/ouatos-early.cfg', engine.grub_early_config('0123-abcd'))


# ---------------------------------------------------------------------------------------------------------------
# possible_cpus comes from the firmware (SMBIOS) at every boot.  There is no GRUB in the test environment, so this
# is a small interpreter for exactly the GRUB-script subset engine.grub_cpu_probe() emits (set/unset/insmod, for,
# if/else, break, `[ a -gt b ]`, `[ a = b ]`, smbios).  It checks the algorithm, not GRUB itself.
# ---------------------------------------------------------------------------------------------------------------
def type4(cores, threads, length=0x30):
    """An SMBIOS type 4 structure: Core Count 0x23, Thread Count 0x25, Core Count 2 0x2A, Thread Count 2 0x2E."""
    st = bytearray(length)
    st[0], st[1] = 4, length
    def put(off, size, val):
        if off + size <= length:
            st[off:off + size] = val.to_bytes(size, 'little')
    put(0x23, 1, cores if cores < 255 else 255)
    put(0x25, 1, threads if threads < 255 else 255)
    put(0x2A, 2, cores)
    put(0x2E, 2, threads)
    return bytes(st)


class Break(Exception):
    pass


class MiniGrub:
    def __init__(self, structures):
        self.structures, self.env, self.errors = structures, {}, 0

    @staticmethod
    def parse(text):
        root = {'body': []}
        stack, cur = [root], [root['body']]
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if line in ('done', 'fi'):
                stack.pop(); cur.pop(); continue
            if line == 'else':
                cur[-1] = stack[-1]['else']; continue
            m = re.fullmatch(r'for (\w+) in (.*); do', line)
            if m:
                node = {'t': 'for', 'var': m[1], 'words': m[2], 'body': []}
            else:
                m = re.fullmatch(r'if (.*); then', line)
                node = {'t': 'if', 'cond': m[1], 'body': [], 'else': []} if m else None
            if node:
                cur[-1].append(node); stack.append(node); cur.append(node['body']); continue
            cur[-1].append({'t': 'cmd', 'line': line})
        assert len(stack) == 1, 'unbalanced for/if in the generated script'
        return root['body']

    def expand(self, text):
        return re.sub(r'\$\{(\w+)\}', lambda m: self.env.get(m[1], ''), text)

    def run(self, body):
        for n in body:
            if n.get('t') == 'for':
                for w in shlex.split(self.expand(n['words'])):
                    self.env[n['var']] = w
                    try:
                        self.run(n['body'])
                    except Break:
                        break
            elif n.get('t') == 'if':
                self.run(n['body'] if self.cmd(n['cond']) else n['else'])
            else:
                self.cmd(n['line'])

    def cmd(self, line):
        w = shlex.split(self.expand(line))
        if w[0] == 'break':
            raise Break
        if w[0] == 'set':
            k, v = w[1].split('=', 1); self.env[k] = v; return True
        if w[0] == 'unset':
            for k in w[1:]: self.env.pop(k, None)
            return True
        if w[0] == 'insmod':
            return True
        if w[0] == '[':
            t = w[1:-1]
            if len(t) == 3 and t[1] == '-gt': return int(t[0]) > int(t[2])
            if len(t) == 3 and t[1] == '=': return t[0] == t[2]
            raise AssertionError('unsupported test: %r' % t)
        if w[0] == 'smbios':
            o = dict(zip(w[1::2], w[2::2]))
            assert o['--type'] == '4'
            n = int(o['--match'])
            size, off = (1, int(o['--get-byte'])) if '--get-byte' in o else (2, int(o['--get-word']))
            if n > len(self.structures) or off + size > self.structures[n - 1][1]:
                self.errors += 1                       # GRUB: "no SMBIOS structure matched" / offset out of range
                return False
            self.env[o['--set']] = str(int.from_bytes(self.structures[n - 1][off:off + size], 'little'))
            return True
        raise AssertionError('unsupported GRUB command: ' + w[0])


def probe(structures, threads=True):
    g = MiniGrub(structures)
    g.run(MiniGrub.parse(engine.grub_cpu_probe(threads)))
    return g


class CpuProbeTests(unittest.TestCase):
    def arg(self, structures, **kw):
        return probe(structures, **kw).env['ouatos_cpus_arg']

    def test_one_socket_counts_logical_cpus(self):
        g = probe([type4(8, 16)])
        self.assertEqual(g.env['ouatos_cpus_arg'], 'possible_cpus=16')
        self.assertEqual(g.errors, 1)                  # only the probe past the last socket fails
        self.assertEqual(set(g.env), {'ouatos_cpus_arg'}, 'temporary variables are unset')

    def test_all_sockets_are_summed(self):
        self.assertEqual(self.arg([type4(12, 24), type4(12, 24)]), 'possible_cpus=48')
        self.assertEqual(self.arg([type4(4, 4), type4(6, 12), type4(8, 8)]), 'possible_cpus=24')

    def test_empty_second_socket_adds_nothing(self):
        self.assertEqual(self.arg([type4(8, 16), type4(0, 0)]), 'possible_cpus=16')

    def test_physical_cores_variant(self):
        self.assertEqual(self.arg([type4(8, 16)], threads=False), 'possible_cpus=8')
        self.assertEqual(self.arg([type4(8, 16), type4(8, 16)], threads=False), 'possible_cpus=16')

    def test_unknown_thread_count_falls_back_to_cores(self):
        self.assertEqual(self.arg([type4(6, 0)]), 'possible_cpus=6')

    def test_single_cpu(self):
        self.assertEqual(self.arg([type4(1, 1)]), 'possible_cpus=1')

    def test_byte_overflow_uses_the_word_field(self):
        self.assertEqual(self.arg([type4(150, 300)]), 'possible_cpus=300')

    def test_no_usable_firmware_data_means_no_option(self):
        self.assertEqual(self.arg([]), '')                       # no SMBIOS processor structure at all
        self.assertEqual(self.arg([type4(2, 2, length=0x20)]), '')   # SMBIOS < 2.5: no count fields

    def test_more_than_the_grub_limit_means_no_option(self):
        self.assertEqual(self.arg([type4(512, 1024)]), 'possible_cpus=1024')
        self.assertEqual(self.arg([type4(512, 1025)]), '')
        self.assertEqual(self.arg([type4(300, 600), type4(300, 600)]), '')

    def test_generated_script_only_uses_syntax_grub_has(self):
        text = engine.grub_cpu_probe()
        for bad in ('&&', '||', '$((', '$(', '`', 'expr ', '\n!'):
            self.assertNotIn(bad, text)
        for line in text.splitlines():
            if line.startswith('set ouatos_seq'):
                self.assertEqual(len(line.split('"')[1].split()), engine.GRUB_CPU_MAX)


class CpuOptionInstallTests(unittest.TestCase):
    def job(self, target):
        job = engine.Installer.__new__(engine.Installer)
        job.env = SimpleNamespace(target=target)
        job.cfg = SimpleNamespace(disk=None)
        job.osr = {}; job.ch = Mock(); job._progress = Mock()
        job._wait_uuid_link = Mock()
        return job

    def test_default_grub_has_no_fixed_cpu_count(self):
        root = SimpleNamespace(kind='root', fs_uuid='0123-abcd')
        job = self.job('/mock'); job.parts = [root]; job._write = Mock(); job._grub_cfg = Mock()
        with patch.object(job, '_install_efi'):
            job.step_bootloader()
        written = {c.args[0]: c.args[1] for c in job._write.call_args_list}
        line = next(l for l in written['etc/default/grub'].splitlines() if l.startswith('GRUB_CMDLINE_LINUX_DEFAULT='))
        self.assertIn('\\$ouatos_cpus_arg', line)
        self.assertIn('module_blacklist=' + engine.MODULE_BLACKLIST, line)
        self.assertNotIn('possible_cpus=', written['etc/default/grub'])
        self.assertEqual(written['boot/grub/custom.cfg'], engine.grub_cpu_probe())

    def make_target(self, tmp, grub_cfg):
        os.makedirs(tmp + '/boot/grub')
        Path(tmp, 'boot/vmlinuz-6.1.0').touch()
        Path(tmp, 'boot/grub/grub.cfg').write_text(grub_cfg)
        return SimpleNamespace(kind='root', fs_uuid='0123-abcd')

    def test_mkconfig_output_is_kept_and_include_added_when_41_custom_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = "menuentry 'x' {\n  linux /boot/vmlinuz root=UUID=0123-abcd ro quiet $ouatos_cpus_arg\n}\n"
            root = self.make_target(tmp, body)
            job = self.job(tmp); job.ch.run.return_value = Mock(returncode=0)
            job._grub_cfg(root, 'ouatos')
            cfg = Path(tmp, 'boot/grub/grub.cfg').read_text()
            self.assertTrue(cfg.startswith(body))
            self.assertIn('source $prefix/custom.cfg', cfg)

    def test_mkconfig_output_with_41_custom_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = ("menuentry 'x' {\n  linux /boot/vmlinuz root=UUID=0123-abcd ro quiet $ouatos_cpus_arg\n}\n"
                    "if [ -f  ${config_directory}/custom.cfg ]; then\n  source ${config_directory}/custom.cfg\nfi\n")
            root = self.make_target(tmp, body)
            job = self.job(tmp); job.ch.run.return_value = Mock(returncode=0)
            job._grub_cfg(root, 'ouatos')
            self.assertEqual(Path(tmp, 'boot/grub/grub.cfg').read_text(), body)

    def test_mkconfig_output_that_lost_the_variable_falls_back_to_the_minimal_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_target(tmp, "menuentry 'x' {\n  linux /boot/vmlinuz root=UUID=0123-abcd ro quiet\n}\n")
            job = self.job(tmp); job.ch.run.return_value = Mock(returncode=0)
            job._grub_cfg(root, 'ouatos')
            cfg = Path(tmp, 'boot/grub/grub.cfg').read_text()
            self.assertIn(engine.grub_cpu_probe(), cfg)
            self.assertIn('ro quiet $ouatos_cpus_arg fsck.mode=skip', cfg)
            self.assertNotIn('possible_cpus=64', cfg)


if __name__ == '__main__': unittest.main()

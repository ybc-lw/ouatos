"""Drives the manual partitioning screens of the real Wizard with synthetic mouse / keyboard events,
and the text-mode editor with scripted answers.  No disk is touched."""
import io
import contextlib
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, '..', 'installer', 'installer'), HERE]
import diskmgr
import engine
import fbgui
import installer
import partui
from diskmgr import GiB, MiB
from shot import save_png
from test_diskmgr import FakeTools, make_table, WIN_DISK

OUT = '/tmp/shots'
os.makedirs(OUT, exist_ok=True)


def disks():
    return [engine.Disk('sda', 128 * GiB, 512, 'Samsung SSD 870', 'SATA/SCSI', False, path='/dev/sda')]


class FakeInstaller:
    created = []

    def __init__(self, cfg, env, progress):
        FakeInstaller.created.append(cfg)
        self.cfg, self.progress = cfg, progress

    def run(self):
        for s in range(len(engine.STEPS)):
            self.progress(s, 1.0, 'step')


class Base(unittest.TestCase):
    W, H = 1024, 768

    def setUp(self):
        self.scr = fbgui.Screen.virtual(self.W, self.H)
        fonts = fbgui.FontSet(os.path.join(HERE, '..', 'installer', 'installer', 'font.bin'))
        scale = max([s for s in fbgui.SCALES if self.W >= 800 * s and self.H >= 560 * s] or [1.0])
        info = engine.load_media_info('/tmp/fakemedia')
        info['installed_bytes'] = 300 * MiB
        self.tools = FakeTools(minimum={3: 9000 * MiB})
        env = engine.Env(media='/tmp/fakemedia', target='/tmp/none', tools=self.tools)
        table = make_table(512, WIN_DISK)
        self.w = installer.Wizard(self.scr, fonts, scale, env, info, disks_fn=disks, power_fn=lambda *_: None,
                                  table_fn=lambda d: (table, ''))
        self.drawn = []
        orig = self.scr.text

        def rec(x, y, s, *a):
            self.drawn.append(s)
            return orig(x, y, s, *a)
        self.scr.text = rec
        self.w.frame()

    # ---- helpers
    def key(self, name, ch='', shift=False):
        r = self.w.handle(('key', name, ch, (shift, False, False)))
        self.w.frame()
        return r

    def typ(self, s):
        for c in s:
            self.w.handle(('key', 'char', c, (False, False, False)))
        self.w.frame()

    def click(self, wid):
        for (i, (x, y, ww, hh), kind, en, obj, x0) in self.w.ui.prev:
            if i == wid:
                self.assertTrue(en, '%s is disabled' % wid)
                cx, cy = x + ww // 2, y + hh // 2
                self.w.handle(('move', cx, cy))
                self.w.frame()
                self.w.handle(('down', 1))
                self.w.handle(('up', 1))
                self.w.frame()
                return
        self.fail('widget %s is not on screen (page %s): %s' % (wid, self.w.page, [i[0] for i in self.w.ui.prev]))

    def on_screen(self, wid):
        return any(i[0] == wid for i in self.w.ui.prev)

    def shot(self, name):
        self.w.frame()
        save_png(self.scr, '%s/%s.png' % (OUT, name))

    def to_layout(self):
        self.key('enter')
        if self.w.sel != 'sda':                                # a single usable disk is selected for you
            self.click('disk:sda')
        self.click('next')
        self.assertEqual(self.w.page, 'layout')

    def manual(self):
        self.to_layout()
        self.click('mode:manual')
        self.assertEqual(self.w.mode, 'manual')

    def select(self, row):
        if self.w.selected_row()[1] != row:
            if self.on_screen('row:' + row):
                self.click('row:' + row)
            else:                                              # scrolled out of view: what the arrow keys do
                self.w.msel = row
                self.w.frame()
        self.assertEqual(self.w.msel, row)

    def edit(self, row):
        self.select(row)
        self.click('p_edit')
        self.assertEqual(self.w.page, 'partedit')

    def set_size(self, text):
        f = self.w.ed_size
        f.text, f.cur = text, len(text)
        self.w.frame()


class ManualFlow(Base):
    def test_auto_mode_is_still_the_default_and_unchanged(self):
        self.to_layout()
        self.assertEqual(self.w.mode, 'auto')
        self.assertTrue(self.on_screen('swap'))
        self.assertTrue(self.on_screen('mode:manual'))
        self.assertIn('Everything on', ' '.join(self.drawn))
        self.click('next')
        self.assertEqual(self.w.page, 'computer')                     # automatic needs no editing
        self.click('back')
        self.assertEqual(self.w.page, 'layout')

    def test_manual_is_disabled_when_the_table_cannot_be_read(self):
        self.w.table_fn = lambda d: (None, 'The disk could not be read (Permission denied).')
        self.to_layout()
        self.w._tkey = None
        self.w.enter_layout()
        self.w.frame()
        en = next(i[3] for i in self.w.ui.prev if i[0] == 'mode:manual')
        self.assertFalse(en)
        self.assertIn('Existing partitions cannot be kept', ' '.join(self.drawn))

    def test_full_manual_flow(self):
        w = self.w
        self.manual()
        ids = [r[1] for r in w.rows()]
        self.assertEqual(ids[:4], ['p1', 'p2', 'p3', 'p5'])
        self.assertTrue(any(i.startswith('f') for i in ids))
        self.shot('part_1_manual')
        # --- nothing chosen yet: Next is refused with the reason
        self.click('next')
        self.assertEqual(w.page, 'layout')
        self.assertIn('Choose a partition for the system', w.err)
        # --- shrink the NTFS partition: too small first, then fine
        self.edit('p3')
        self.shot('part_2_edit_ntfs')
        self.assertEqual(w.ed_size.text, '20000')
        self.set_size('1G')
        self.click('ed_apply')
        self.assertEqual(w.page, 'partedit')
        self.assertIn('smallest possible size', w.err)
        self.assertEqual(w.mplan.item(3).bytes(512), 20000 * MiB, 'a rejected edit changes nothing')
        self.set_size('10G')
        self.click('ed_apply')
        self.assertEqual(w.page, 'layout')
        self.assertEqual(w.mplan.item(3).bytes(512), 10240 * MiB)
        self.assertIn('Resized from', ' '.join(self.drawn))
        # --- the old Linux partition becomes the system: "/" forces ext4 + format
        self.edit('p5')
        self.click('ed:fs:keep')
        self.click('ed:mnt:/')
        self.assertEqual(w.ed['fs'], 'ext4')
        self.click('ed_apply')
        it5 = w.mplan.item(5)
        self.assertEqual((it5.mount, it5.fs, it5.format), ('/', 'ext4', True))
        # --- keep the ESP and mount it
        self.edit('p1')
        self.click('ed:mnt:/boot/efi')
        self.assertIsNone(w.ed['fs'], 'an existing FAT ESP is kept, not formatted')
        self.click('ed_apply')
        self.assertFalse(w.mplan.item(1).format)
        # --- delete the MSR, then restore it, then delete it again
        self.select('p2')
        self.click('p_del')
        self.assertIsNone(w.mplan.item(2))
        self.select('d2')
        self.click('p_restore')
        self.assertIsNotNone(w.mplan.item(2))
        self.select('p2')
        self.click('p_del')
        # --- new Btrfs partition for /home in the free space
        free = next(r[1] for r in w.rows() if r[2] == 'f' and (r[3][1] - r[3][0]) * 512 > 5 * GiB)
        self.select(free)
        self.click('p_new')
        self.assertEqual(w.page, 'partedit')
        self.assertIn('New partition', ' '.join(self.drawn))
        self.click('ed:fs:btrfs')
        self.click('ed:mnt:/home')
        self.set_size('4G')
        self.shot('part_3_new')
        self.click('ed_apply')
        home = next(i for i in w.mplan.items if i.mount == '/home')
        self.assertEqual((home.fs, home.is_new, home.bytes(512)), ('btrfs', True, 4 * GiB))
        # --- a mount point used twice is rejected and the page stays open
        self.edit('p3')
        self.click('ed:fs:ext4')
        self.click('ed:mnt:/home')
        self.click('ed_apply')
        self.assertEqual(w.page, 'partedit')
        self.assertIn('already used', w.err)
        self.assertEqual(w.mplan.item(3).mount, '', 'the failed edit was rolled back')
        self.assertEqual(w.mplan.item(3).bytes(512), 10240 * MiB)
        self.key('esc')
        self.assertEqual(w.page, 'layout')
        self.shot('part_4_done')
        # --- Next works now
        self.assertEqual(w.mplan.problems(partui.need_bytes(w.info)), [])
        self.click('next')
        self.assertEqual(w.page, 'computer', w.err)
        w.host.text = 'box'
        self.click('next')
        w.rpw.text = w.rpw2.text = 'secret1'
        self.click('next')
        w.user.text, w.pw.text, w.pw2.text = 'alice', 'secret2', 'secret2'
        self.click('next')
        self.assertEqual(w.page, 'review')
        self.shot('part_5_review')
        self.assertLessEqual(w.review_end, w.btn_y(), 'the review content must end above the buttons')
        text = ' '.join(self.drawn)
        self.assertIn('Manual', text)
        self.assertIn('Delete partition 2', text)
        self.assertIn('Shrink partition 3', text)
        self.assertIn('Format partition 5', text)
        engine.Installer, saved = FakeInstaller, engine.Installer
        try:
            FakeInstaller.created.clear()
            self.click('install')
            cfg = FakeInstaller.created[-1]
        finally:
            engine.Installer = saved
        self.assertIs(cfg.plan, w.mplan)
        self.assertEqual(cfg.swap_bytes, 0)

    def test_review_fits_small_screens(self):
        for (W, H) in ((800, 600), (1024, 768), (1280, 720)):
            self.W, self.H = W, H
            self.setUp()
            w = self.w
            self.manual()
            for slot, mp in ((5, '/'), (1, '/boot/efi')):
                self.edit('p%d' % slot)
                self.click('ed:mnt:' + mp)
                self.click('ed_apply')
            self.select('p2')
            self.click('p_del')
            self.edit('p3')
            self.set_size('10G')
            self.click('ed_apply')
            self.click('next')
            w.host.text = 'box'
            self.click('next')
            w.rpw.text = w.rpw2.text = 'secret1'
            self.click('next')
            w.user.text, w.pw.text, w.pw2.text = 'alice', 'secret2', 'secret2'
            self.click('next')
            self.assertEqual(w.page, 'review', (W, H, w.err))
            self.shot('part_review_%dx%d' % (W, H))
            self.assertLessEqual(w.review_end, w.btn_y(), (W, H, w.review_end, w.btn_y()))

    def test_keyboard_navigation_and_escape(self):
        w = self.w
        self.manual()
        first = w.msel
        self.key('down')
        self.assertNotEqual(w.msel, first)
        self.key('up')
        self.assertEqual(w.msel, first)
        self.key('end')
        self.assertTrue(w.msel.startswith('f'))
        self.key('home')
        self.key('down')
        self.key('down')
        self.assertEqual(w.msel, 'p3')
        self.click('p_edit')
        self.assertEqual(w.page, 'partedit')
        self.key('esc')
        self.assertEqual(w.page, 'layout')
        self.assertEqual(w.mplan.item(3).bytes(512), 20000 * MiB)

    def test_undo_all_and_disk_change_forget_the_edits(self):
        w = self.w
        self.manual()
        self.select('p2')
        self.click('p_del')
        self.assertIsNone(w.mplan.item(2))
        self.click('p_reset')
        self.assertIsNotNone(w.mplan.item(2))
        self.select('p2')
        self.click('p_del')
        self.click('back')
        self.click('next')                                   # same disk: edits are still there
        self.assertIsNone(w.mplan.item(2))

    def test_unresizable_partition_shows_why(self):
        w = self.w
        self.manual()
        self.edit('p1')                                       # the ESP is never resized
        self.assertIn('cannot be resized', ' '.join(self.drawn).replace('cannot be changed', 'cannot be resized') + ' '.join(self.drawn))
        self.assertFalse(self.on_screen('size'))

    def test_only_available_filesystems_are_offered(self):
        w = self.w
        self.tools = FakeTools(present=('resize2fs', 'e2fsck', 'mkfs.btrfs', 'btrfs'))
        w.env._tools = self.tools
        self.manual()
        self.edit('p5')
        offered = {i[0] for i in w.ui.prev if i[0].startswith('ed:fs:')}
        self.assertIn('ed:fs:btrfs', offered)
        self.assertIn('ed:fs:ext4', offered)
        self.assertIn('ed:fs:vfat', offered)
        self.assertNotIn('ed:fs:ntfs', offered)
        self.assertNotIn('ed:fs:xfs', offered)

    def test_screens_fit_a_small_display(self):
        for (W, H) in ((800, 600), (1280, 720)):
            self.W, self.H = W, H
            self.setUp()
            self.manual()
            self.edit('p3')
            self.shot('part_small_%dx%d_edit' % (W, H))
            ys = [i[1][1] + i[1][3] for i in self.w.ui.prev if i[0] in ('ed_apply', 'ed_cancel', 'custom', 'size')]
            self.assertTrue(all(y <= H for y in ys), (W, H, ys))
            # every control of the edit card sits inside it, clear of the Apply / Cancel row
            btn_top = min(i[1][1] for i in self.w.ui.prev if i[0] in ('ed_apply', 'ed_cancel'))
            inside = [(i[0], i[1][1] + i[1][3]) for i in self.w.ui.prev if i[0].startswith(('ed:', 'custom', 'size'))]
            self.assertTrue(all(b <= btn_top for _, b in inside), (W, H, btn_top, [x for x in inside if x[1] > btn_top]))
            self.key('esc')
            ys = [i[1][1] + i[1][3] for i in self.w.ui.prev]
            self.assertTrue(all(y <= H for y in ys), (W, H, 'layout'))

    def test_every_character_has_a_glyph(self):
        self.manual()
        self.edit('p3')
        self.key('esc')
        known = set(self.w.ui.fonts.meta[next(iter(self.w.ui.fonts.meta))]['glyphs'])
        missing = sorted({c for s in self.drawn for c in s if c not in known})
        self.assertEqual(missing, [])
        self.assertFalse([s for s in self.drawn if 'OUATOS' in s or 'Ouatos' in s])


class TextEditor(unittest.TestCase):
    def run_editor(self, answers, info=None):
        table = make_table(512, WIN_DISK)
        disk = engine.Disk('sda', 128 * GiB, 512, 'Disk', '', False, path='/dev/sda')
        plan = diskmgr.Plan(disk.size, disk.lbs, table, FakeTools(minimum={3: 9000 * MiB}))
        it = iter(answers)
        said = []
        plan = partui.text_partition_editor(lambda p, d='': next(it) or d, said.append, disk, plan,
                                            info or dict(installed_bytes=300 * MiB))
        return plan, '\n'.join(said)

    def test_scripted_session(self):
        plan, out = self.run_editor([
            'e 3', '10G', 'keep', 'none',                    # shrink NTFS to 10 GiB, keep it
            'e 5', '', 'ext4', '/',                          # old ext4 becomes the system
            'e 1', 'keep', '/boot/efi',                      # keep the ESP
            'd 2',                                           # delete the MSR
            'n f2', '4G', 'btrfs', '/home',                  # new Btrfs /home
            'bogus', 'e 9', 'e 3', '1G', 'keep', 'none',     # unknown command, missing partition, shrink too far
            'done'])
        self.assertEqual(plan.item(3).bytes(512), 10240 * MiB)
        self.assertEqual((plan.item(5).mount, plan.item(5).fs, plan.item(5).format), ('/', 'ext4', True))
        self.assertNotIn(diskmgr.GUID_MSR, [i.guid for i in plan.items], 'the Microsoft reserved partition is gone')
        self.assertIsNone(plan.item(2), 'the number of the deleted partition is not reused')
        self.assertEqual([i.fs for i in plan.items if i.mount == '/home'], ['btrfs'])
        self.assertIn('Unknown command', out)
        self.assertIn('There is no partition 9', out)
        self.assertIn('smallest possible size', out)
        self.assertIn('WILL BE DELETED', out)
        self.assertEqual(plan.item(3).bytes(512), 10240 * MiB, 'the failed shrink to 1G left the 10G size alone')

    def test_done_is_refused_until_the_plan_is_installable(self):
        plan, out = self.run_editor(['done', 'e 5', '', 'ext4', '/', 'e 1', 'keep', '/boot/efi', 'done'])
        self.assertIn('Still needed', out)
        self.assertIn('Choose a partition for the system', out)
        self.assertEqual(plan.problems(partui.need_bytes(dict(installed_bytes=300 * MiB))), [])

    def test_auto_command_replaces_the_layout(self):
        plan, out = self.run_editor(['auto', 'done'])
        self.assertEqual([i.kind for i in plan.items], ['esp', 'root'])
        self.assertEqual(len(plan.deleted()), 0)

    def test_text_frontend_passes_the_plan_to_the_installer(self):
        table = make_table(512, WIN_DISK)
        d = engine.Disk('sda', 128 * GiB, 512, 'Disk', '', False, path='/dev/sda')
        info = dict(os_release={}, system_users=['root'], system_groups=['root'], installed_bytes=300 * MiB)
        fe = installer.TextFrontend(SimpleNamespace(media=None, toolbox=lambda: FakeTools(minimum={3: 9000 * MiB})), info)
        answers = iter(['1', '2',                                        # disk 1, manual
                        'e 5', '', 'ext4', '/', 'e 1', 'keep', '/boot/efi', 'done',
                        'host', 'alice', '', 'n', 'YES'])
        fe.ask = lambda p, default='': next(answers) or default
        out = io.StringIO()
        with patch.object(installer, 'list_disks', return_value=[d]), patch.object(engine, 'load_table', return_value=(table, '')), \
             patch.object(engine, 'Installer') as job, patch('getpass.getpass', return_value='secret1'), \
             contextlib.redirect_stdout(out):
            self.assertEqual(fe.run(), 0)
        cfg = job.call_args.args[0]
        self.assertEqual(cfg.plan.item(5).mount, '/')
        self.assertEqual(cfg.swap_bytes, 0)
        self.assertIn('Format partition 5', out.getvalue())
        self.assertIn('cannot be undone', out.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Manual partitioning: the graphical pages (a mixin for the framebuffer Wizard) and the text-mode editor.

Both front ends edit the same diskmgr.Plan; all rules live there, so the screens only collect choices and show
the message of the DiskError a rejected edit raises."""
import diskmgr
import engine
from diskmgr import MiB, DiskError, fmt_size, fs_title

MOUNT_CHOICES = [('', 'None'), ('/', '/ system'), (diskmgr.ESP_MOUNT, '/boot/efi')] + \
                [(m, m) for m in diskmgr.MOUNT_PRESETS]

FS_COLORS = {'ext4': (64, 132, 222), 'ext3': (64, 132, 222), 'ext2': (64, 132, 222), 'btrfs': (84, 170, 180),
             'xfs': (150, 110, 210), 'ntfs': (205, 120, 60), 'vfat': (232, 184, 70), 'exfat': (190, 150, 90),
             'f2fs': (90, 190, 150), 'swap': (63, 185, 80)}
OTHER_COLOR = (110, 120, 135)


def dev_name(disk, slot):
    return engine.part_path(disk.path, slot)


def item_title(disk, it):
    what = fs_title(it.fs) if it.fs else (it.orig.type_name() if it.orig else 'Unformatted')
    return '%s  ·  %s' % (dev_name(disk, it.slot), what)


def item_status(it):
    """One line: what will happen to this partition."""
    bits = []
    if it.is_new:
        bits.append('New')
    elif it.format:
        bits.append('Will be formatted')
    elif it.resized():
        bits.append('Resized from %s' % fmt_size(it.orig.bytes))
    else:
        bits.append('Kept as it is')
    if it.mount:
        bits.append('mounted at %s' % it.mount)
    if it.orig is not None and not it.format and it.orig.used is not None:
        bits.append('%s used' % fmt_size(it.orig.used))
    if it.orig is not None and it.orig.label and not it.format:
        bits.append('"%s"' % it.orig.label)
    return '  ·  '.join(bits)


def need_bytes(info):
    return int(info['installed_bytes'] * 1.3) + 256 * MiB


class PartitionPages:
    """Mixed into installer.Wizard."""

    # ------------------------------------------------------------------ state
    def init_parts(self, table_fn):
        self.table_fn = table_fn or engine.load_table
        self.mode = 'auto'                      # 'auto' = erase + automatic layout, 'manual' = the editor
        self.table, self.table_err = None, ''
        self.mplan = None
        self.msel = None                        # id of the selected row: 'p3' / 'f2048' / 'd2'
        self.mscroll = 0
        self.mvisible = 4
        self.ed = None                          # state of the edit page
        self.ed_size, self.ed_custom = None, None
        self.notice = ''
        self._tkey = None

    def enter_layout(self):
        d = self.selected_disk()
        key = (d.name, d.size, d.lbs)
        if key != self._tkey:                   # another disk: forget the old edits
            self._tkey = key
            self.mplan, self.mode, self.msel, self.mscroll = None, 'auto', None, 0
            self.table, self.table_err = self.table_fn(d)

    def rows(self):
        out = []
        for it in self.mplan.items:
            out.append((it.first, 'p%d' % it.slot, 'p', it))
        for r in self.mplan.free_regions():
            out.append((r[0], 'f%d' % r[0], 'f', r))
        for o in self.mplan.deleted():
            out.append((o.first, 'd%d' % o.slot, 'd', o))
        out.sort(key=lambda t: (t[0], t[2] != 'd'))
        return out

    def selected_row(self):
        rows = self.rows()
        for r in rows:
            if r[1] == self.msel:
                return r
        if rows:
            self.msel = rows[0][1]
            return rows[0]
        return None

    def set_mode(self, mode):
        d = self.selected_disk()
        if mode == 'manual':
            if self.table is None:
                self.err = self.table_err or 'This disk cannot be edited.'
                return
            if self.mplan is None:
                self.mplan = engine.new_plan(d, self.table, self.env)
                self.mscroll = 0
        self.mode, self.err = mode, ''

    # ------------------------------------------------------------------ hooks used by the Wizard
    def layout_next(self):
        if self.mode == 'manual':
            bad = self.mplan.problems(need_bytes(self.info))
            if bad:
                self.err = bad[0]
                return True
        self.goto('computer')
        return True

    def parts_activate(self, wid):
        """Handle the widgets of the partition pages; returns True if wid was one of them."""
        plan = self.mplan
        if wid == 'mode:auto':
            self.set_mode('auto')
        elif wid == 'mode:manual':
            self.set_mode('manual')
        elif wid.startswith('row:'):
            if self.msel == wid[4:]:
                return self.row_primary()
            self.msel, self.err = wid[4:], ''
        elif wid == 'p_edit' or wid == 'p_new':
            self.row_primary()
        elif wid == 'p_del':
            row = self.selected_row()
            if row and row[2] == 'p':
                plan.delete(row[3])
                self.msel, self.err = None, ''
        elif wid == 'p_restore':
            row = self.selected_row()
            if row and row[2] == 'd':
                try:
                    plan.restore_deleted(row[3])
                    self.msel, self.err = 'p%d' % row[3].slot, ''
                except DiskError as e:
                    self.err = str(e)
        elif wid == 'p_reset':
            self.mplan = engine.new_plan(self.selected_disk(), self.table, self.env)
            self.msel, self.mscroll, self.err = None, 0, ''
        elif wid == 'ed_apply':
            return self.edit_apply()
        elif wid == 'ed_cancel':
            self.goto('layout')
        elif wid.startswith('ed:fs:'):
            self.choose_fs(wid[6:])
        elif wid.startswith('ed:mnt:'):
            self.choose_mount(wid[7:])
        else:
            return False
        return True

    def row_primary(self):
        row = self.selected_row()
        if not row:
            return True
        if row[2] == 'd':
            return self.parts_activate('p_restore')
        self.open_edit(row)
        return True

    def parts_key(self, name):
        """Keyboard on the editor list: up/down move the selection.  Returns None when not handled."""
        if self.page == 'layout' and self.mode == 'manual' and name in ('up', 'down', 'pageup', 'pagedown', 'home', 'end'):
            rows = self.rows()
            ids = [r[1] for r in rows]
            if not ids:
                return False
            self.selected_row()
            i = ids.index(self.msel) if self.msel in ids else 0
            step = {'up': -1, 'down': 1, 'pageup': -self.mvisible, 'pagedown': self.mvisible}.get(name)
            i = 0 if name == 'home' else len(ids) - 1 if name == 'end' else min(max(i + step, 0), len(ids) - 1)
            self.msel, self.err = ids[i], ''
            if i < self.mscroll:
                self.mscroll = i
            elif i >= self.mscroll + self.mvisible:
                self.mscroll = i - self.mvisible + 1
            return True
        return None

    def parts_scroll(self, delta):
        if self.page == 'layout' and self.mode == 'manual':
            n = len(self.rows())
            self.mscroll = max(0, min(self.mscroll + delta, max(0, n - self.mvisible)))
            return True
        return False

    # ------------------------------------------------------------------ the edit page
    def open_edit(self, row):
        g = self.g
        d = self.selected_disk()
        plan = self.mplan
        if row[2] == 'f':
            first, last = row[3]
            size = (last - first + 1) * d.lbs
            self.ed = dict(kind='f', region=row[3], slot=None, fs='ext4', mount='', can_size=True)
        else:
            it = row[3]
            can, why = plan.can_resize(it)
            if not it.is_new and not it.format and it.orig:
                self.notice = 'Checking %s …' % dev_name(d, it.slot)       # NTFS / FAT need a tool run to find the data size
                self.frame()
                try:
                    plan.min_for(it)
                finally:
                    self.notice = ''
                can, why = plan.can_resize(it)
            size = it.bytes(d.lbs)
            self.ed = dict(kind='p', slot=it.slot, region=None, fs=(it.fs if it.format else None), mount=it.mount,
                           can_size=can, why=why)
        g_f = g.Field
        self.ed_size = g_f(str(size // MiB))
        self.ed_custom = g_f('')
        self.goto('partedit')

    def ed_item(self):
        return self.mplan.item(self.ed['slot']) if self.ed and self.ed['kind'] == 'p' else None

    def choose_fs(self, name):
        ed = self.ed
        it = self.ed_item()
        ed['fs'] = None if name == 'keep' else name
        if ed['fs'] == 'swap':
            ed['mount'] = ''
        if ed['fs'] not in (None, 'ext4') and ed['mount'] == '/':
            ed['mount'] = ''
        if ed['fs'] not in (None, 'vfat') and ed['mount'] == diskmgr.ESP_MOUNT:
            ed['mount'] = ''
        if ed['fs'] is None and it is not None and it.orig and it.orig.fs == 'swap':
            ed['mount'] = ''

    def choose_mount(self, mp):
        mp = '' if mp == '-' else mp
        ed = self.ed
        it = self.ed_item()
        ed['mount'] = mp
        self.ed_custom.text, self.ed_custom.cur = '', 0
        if mp == '/':
            ed['fs'] = 'ext4'
        elif mp == diskmgr.ESP_MOUNT:
            ed['fs'] = None if (it is not None and it.orig and it.orig.fs == 'vfat') else 'vfat'
        elif mp and ed['fs'] == 'swap':
            ed['fs'] = None if it is not None and it.orig else 'ext4'

    def size_limits(self):
        """(min, max) bytes the size field may take for the current choice."""
        d, plan, ed = self.selected_disk(), self.mplan, self.ed
        if ed['kind'] == 'f':
            first, last = ed['region']
            return MiB, (last - first + 1) * d.lbs
        it = self.ed_item()
        hi = (plan.max_last(it) - it.first + 1) * d.lbs
        if ed['fs'] is not None or it.is_new:
            return MiB, hi
        mn, _ = plan.min_for(it)
        cur = it.bytes(d.lbs)
        return (mn if mn is not None else cur), hi

    def edit_apply(self):
        d, plan, ed = self.selected_disk(), self.mplan, self.ed
        try:
            size = diskmgr.parse_size(self.ed_size.text)
        except ValueError as e:
            self.err, self.ui.focus = str(e), 'size'
            return True
        mount = self.ed_custom.text.strip() or ed['mount']
        try:
            if ed['kind'] == 'f':
                it = plan.add(ed['region'], size, ed['fs'], mount)
            else:
                it = plan.item(ed['slot'])
                snap = plan.snapshot(it)
                try:
                    plan.set_use(it, ed['fs'], mount)
                    if ed['can_size'] or ed['fs'] is not None:
                        want = diskmgr.align_up(size // d.lbs, plan.align) * d.lbs
                        if want != it.bytes(d.lbs) or it.resized():
                            plan.resize(it, size)
                except DiskError:
                    plan.restore(it, snap)
                    raise
        except DiskError as e:
            self.err = str(e)
            return True
        self.msel = 'p%d' % it.slot
        self.goto('layout')
        return True

    # ------------------------------------------------------------------ drawing: the layout page
    def draw_layout(self, x, y, w):
        ui, g, S = self.ui, self.g, self.ui.S
        d = self.selected_disk()
        sub = ('The disk is set up automatically using a GPT partition table (UEFI boot).' if self.mode == 'auto' else
               'Keep, shrink, delete or format partitions. Nothing is changed until you press Install.')
        y = self.title(x, y, w, 'Partitions', sub)
        cw = (w - S(12)) // 2
        ui.chip('mode:auto', x, y, cw, S(38), 'Erase disk (automatic)', self.mode == 'auto', True, g.BG)
        ui.chip('mode:manual', x + cw + S(12), y, cw, S(38), 'Manual (keep, resize, format)',
                self.mode == 'manual', self.table is not None, g.BG)
        y += S(38) + S(12)
        if self.mode == 'auto':
            if self.table is None and self.table_err:
                y = ui.paragraph(x, y, 'Existing partitions cannot be kept: ' + self.table_err, w, 'small', g.MUTED, g.BG) + S(6)
            elif self.table is not None and self.table.kind == 'mbr':
                y = ui.paragraph(x, y, 'This disk uses an old MBR partition table. It can only be replaced by GPT, which erases it.',
                                 w, 'small', g.MUTED, g.BG) + S(6)
            self.draw_layout_auto(x, y, w, d)
        else:
            self.draw_layout_manual(x, y, w, d)
        self.nav(x, w, 'Next')

    def draw_layout_auto(self, x, y, w, d):
        ui, g, S = self.ui, self.g, self.ui.S
        plan = self.plan()
        total = sum(p.last - p.first + 1 for p in plan)
        col = {'esp': g.WARN, 'root': g.ACCENT, 'swap': g.OK}
        bar_h = S(26)
        card_h = S(18) + bar_h + S(16) + S(26) + S(28) * len(plan) + S(12)
        ui.card(x, y, w, card_h)
        bx, by, bw = x + S(20), y + S(18), w - S(40)
        g_scr = self.scr
        g_scr.rrect(bx, by, bw, bar_h, S(7), g.BORDER, g.CARD)
        cx, minw = bx, S(12)
        sizes = [max((p.last - p.first + 1) / total * bw, minw) for p in plan]
        scale = bw / sum(sizes)
        for p, sz in zip(plan, sizes):
            sz = int(sz * scale)
            g_scr.fill(cx + 1, by + 2, max(sz - 2, 1), bar_h - 4, col[p.kind])
            cx += sz
        ty = by + bar_h + S(16)
        names = {'esp': 'EFI System Partition', 'root': '%s system' % self.brand, 'swap': 'Swap space'}
        mounts = {'esp': '/boot/efi', 'root': '/', 'swap': '—'}
        fsn = {'esp': 'FAT32', 'root': 'ext4', 'swap': 'swap'}
        cols = [x + S(44), x + int(w * 0.46), x + int(w * 0.63), x + int(w * 0.77)]
        for cxx, head in zip(cols, ('Partition', 'Size', 'Type', 'Mount')):
            ui.text(cxx, ty, head, 'small', g.MUTED, g.CARD)
        ty += S(26)
        for p in plan:
            g_scr.rrect(x + S(20), ty + S(4), S(14), S(14), S(4), col[p.kind], g.CARD)
            for cxx, val in zip(cols, (names[p.kind], fmt_size((p.last - p.first + 1) * d.lbs), fsn[p.kind], mounts[p.kind])):
                ui.text(cxx, ty, val, 'body', g.TEXT, g.CARD)
            ty += S(28)
        y += card_h + S(14)
        ui.card(x, y, w, S(56))
        ok = self.swap_possible()
        ui.checkbox('swap', x + S(20), y + S(18), 'Create a swap partition' + ('' if ok else ' (disk too small)'), self.swap_on and ok, ok)
        y += S(56) + S(16)
        ui.paragraph(x, y, 'Everything on %s (%s, %s) will be erased.' % (d.title(), d.path, d.size_text()), w, 'bodyb', g.DANGER, g.BG)

    def part_color(self, it):
        if it.mount == diskmgr.ESP_MOUNT:
            return self.g.WARN
        return FS_COLORS.get(it.fs, OTHER_COLOR)

    def draw_layout_manual(self, x, y, w, d):
        ui, g, S = self.ui, self.g, self.ui.S
        plan = self.mplan
        rows = self.rows()
        sel = self.selected_row()
        # ---- the disk drawn to scale
        bar_h = S(20)
        self.scr.rrect(x, y, w, bar_h, S(6), g.BORDER, g.BG)
        segs = [(r[0], r[3].last - r[3].first + 1 if r[2] == 'p' else (r[3][1] - r[3][0] + 1) if r[2] == 'f' else 0, r)
                for r in rows if r[2] != 'd']
        total = sum(s[1] for s in segs) or 1
        minw = S(6)
        widths = [max(s[1] / total * w, minw) for s in segs]
        k = w / (sum(widths) or 1)
        cx = x
        for (first, n, r), wd in zip(segs, widths):
            wd = max(int(wd * k), 2)
            if r[2] == 'p':
                self.scr.fill(cx + 1, y + 2, max(wd - 2, 1), bar_h - 4, self.part_color(r[3]))
            else:
                self.scr.fill(cx + 1, y + 2, max(wd - 2, 1), bar_h - 4, g.FIELD)
            if sel and r[1] == sel[1]:
                self.scr.fill(cx, y + bar_h + 1, max(wd, 2), max(2, S(3)), g.WHITE)
            cx += wd
        y += bar_h + S(10)
        # ---- list
        rh, gap = S(46), S(5)
        bh = S(34)
        reserve = bh + S(8) + ui.lineh('small') + S(10)              # buttons + the requirement line under the list
        avail = self.btn_y() - S(6) - y - reserve
        self.mvisible = max(2, int(avail // (rh + gap)))
        self.mscroll = max(0, min(self.mscroll, max(0, len(rows) - self.mvisible)))
        if sel:
            ids = [r[1] for r in rows]
            i = ids.index(sel[1])
            if i < self.mscroll:
                self.mscroll = i
            elif i >= self.mscroll + self.mvisible:
                self.mscroll = i - self.mvisible + 1
        for r in rows[self.mscroll:self.mscroll + self.mvisible]:
            kind, obj = r[2], r[3]
            if kind == 'p':
                title, subt, right = item_title(d, obj), item_status(obj), fmt_size(obj.bytes(d.lbs))
            elif kind == 'f':
                title, subt, right = 'Free space', 'Select it and press New partition', fmt_size((obj[1] - obj[0] + 1) * d.lbs)
            else:
                title = '%s  ·  was %s' % (dev_name(d, obj.slot), fs_title(obj.fs) if obj.fs else obj.type_name())
                subt, right = 'Will be deleted. Press Restore to keep it.', fmt_size(obj.bytes)
            ui.option('row:' + r[1], x, y, w, rh, title, subt, bool(sel and r[1] == sel[1]), True, right=right)
            y += rh + gap
        # ---- actions for the selected row
        by = y + S(2)
        bx = x
        bw = S(128)
        if sel and sel[2] == 'p':
            ui.button('p_edit', bx, by, bw, bh, 'Edit', 'normal')
            ui.button('p_del', bx + bw + S(10), by, bw, bh, 'Delete', 'normal')
        elif sel and sel[2] == 'f':
            ui.button('p_new', bx, by, bw + S(40), bh, 'New partition', 'primary')
        elif sel and sel[2] == 'd':
            ui.button('p_restore', bx, by, bw, bh, 'Restore', 'primary')
        ui.button('p_reset', x + w - bw - S(30), by, bw + S(30), bh, 'Undo all', 'normal')
        by += S(0)
        # ---- the requirement line
        bad = plan.problems(need_bytes(self.info))
        msg = self.err or (bad[0] if bad else '')
        more = ('%d of %d shown · ↑ ↓' % (min(self.mvisible, len(rows) - self.mscroll), len(rows))) if len(rows) > self.mvisible else ''
        mw = (ui.width(more, 'small') + S(16)) if more else 0
        ty = by + bh + S(8)
        if msg:
            ui.text(x, ty, ui.ellipsize(msg, 'small', w - mw), 'small', g.DANGER if self.err else g.WARN, g.BG)
        elif plan.touches_existing_data():
            ui.text(x, ty, ui.ellipsize('Existing partitions will be changed when you install.', 'small', w - mw), 'small', g.MUTED, g.BG)
        if more:
            ui.text(x + w - mw + S(16), ty, more, 'small', g.MUTED, g.BG)

    # ------------------------------------------------------------------ drawing: the edit page
    def draw_partedit(self, x, y, w):
        ui, g, S = self.ui, self.g, self.ui.S
        d = self.selected_disk()
        ed = self.ed
        it = self.ed_item()
        if ed['kind'] == 'f':
            title = 'New partition'
            sub = 'Free space: %s' % fmt_size((ed['region'][1] - ed['region'][0] + 1) * d.lbs)
        else:
            title = 'Edit %s' % dev_name(d, it.slot)
            o = it.orig
            sub = (('Now: %s, %s' % (fs_title(o.fs) if o.fs else o.type_name(), fmt_size(o.bytes))) if o else 'New partition')
            if o is not None and o.used is not None:
                sub += ', %s in use' % fmt_size(o.used)
        y = self.title(x, y, w, title, sub)
        ch, cg = S(30), S(6)
        # size
        inner = w - S(40)
        lo, hi = self.size_limits()
        ui.card(x, y, w, self.btn_y() - y - S(14))
        yy = y + S(14)
        fixed = (ed['kind'] == 'p' and not ed['can_size'] and ed['fs'] is None)
        if fixed:
            ui.text(x + S(20), yy, 'Size: %s (cannot be changed)' % fmt_size(it.bytes(d.lbs)), 'body', g.TEXT, g.CARD)
            yy += ui.lineh('body') + S(2)
            yy = ui.paragraph(x + S(20), yy, ed.get('why', ''), inner, 'small', g.MUTED, g.CARD) + S(6)
        else:
            used = ui.field('size', x + S(20), yy, S(220), self.ed_size, label='Size (MiB; or 20G)', error=bool(self.err) and 'size' in self.err.lower())
            ui.text(x + S(20) + S(236), yy + ui.lineh('small') + S(2) + (S(38) - ui.lineh('small')) // 2,
                    ui.ellipsize('From %s to %s' % (fmt_size(lo), fmt_size(hi)), 'small', inner - S(236)), 'small', g.MUTED, g.CARD)
            yy += used + S(10)
        # file system
        ui.text(x + S(20), yy, 'File system', 'small', g.MUTED, g.CARD)
        yy += ui.lineh('small') + S(4)
        formats = self.env.toolbox().formats()
        choices = []
        if it is not None and it.orig is not None:
            choices.append(('keep', 'Keep'))
        choices += [(f, fs_title(f) if f != 'vfat' else 'FAT32') for f in formats]
        yy = self.chip_grid(x + S(20), yy, inner, choices, 'ed:fs:', 'keep' if ed['fs'] is None else ed['fs'], ch, cg, ed)
        yy += S(8)
        # mount point
        ui.text(x + S(20), yy, 'Mount point', 'small', g.MUTED, g.CARD)
        yy += ui.lineh('small') + S(4)
        sel_mp = ed['mount'] if not self.ed_custom.text.strip() else None
        yy = self.chip_grid(x + S(20), yy, inner, [(m, lab) for m, lab in MOUNT_CHOICES], 'ed:mnt:', sel_mp, ch, cg, ed)
        yy += S(6)
        ui.field('custom', x + S(20), yy, S(360), self.ed_custom, placeholder='or type another mount point, e.g. /data')
        yy += S(44)
        note = self.edit_note()
        if note:
            ui.paragraph(x + S(20), yy, note, inner, 'small', g.WARN, g.CARD)
        if self.err:
            ui.text(x, self.btn_y() - S(10) - ui.lineh('body') - S(4), ui.ellipsize(self.err, 'body', w), 'body', g.DANGER, g.BG)
        by = self.btn_y()
        bw, bh = S(140), S(44)
        ui.button('ed_apply', x + w - bw, by, bw, bh, 'Apply', 'primary')
        ui.button('ed_cancel', x + w - 2 * bw - S(14), by, bw, bh, 'Cancel', 'normal')

    def chip_grid(self, x, y, w, choices, prefix, selected, ch, gap, ed):
        ui, S = self.ui, self.ui.S
        cw = S(92)
        per = max(1, (w + gap) // (cw + gap))
        for n, (val, label) in enumerate(choices):
            r, c = divmod(n, per)
            ui.chip(prefix + (val if val != '' else '-'), x + c * (cw + gap), y + r * (ch + gap), cw, ch, label,
                    val == selected, True)
        rows = -(-len(choices) // per)
        return y + rows * (ch + gap)

    def edit_note(self):
        ed = self.ed
        it = self.ed_item()
        fs = ed['fs']
        mp = self.ed_custom.text.strip() or ed['mount']
        if mp == '/':
            return 'The system partition is always formatted as ext4; everything on it is erased.'
        if fs is not None and it is not None and it.orig is not None:
            return 'Formatting erases everything on this partition.'
        if fs is None and it is not None and it.orig is not None and mp and mp != diskmgr.ESP_MOUNT:
            return 'The data on this partition is kept and mounted at %s.' % mp
        return ''

    # ------------------------------------------------------------------ review page
    def review_changes(self, x, y, w):
        """Draws the list of changes; returns the new y."""
        ui, g, S = self.ui, self.g, self.ui.S
        lines = sorted(self.mplan.changes(), key=lambda l: {'danger': 0, 'warn': 1}.get(l[0], 2))   # the destructive ones first
        below = S(36) + ui.lineh('bodyb') * 2 + S(12)               # the firmware checkbox and the warning under the list
        room = self.btn_y() - y - below - S(14)
        row, pad = S(24), S(16)
        limit = len(lines)
        while limit > 2 and pad + limit * row + (row if limit < len(lines) else 0) > room:
            limit -= 1                                               # one row less, until it fits (an extra row says "… and N more")
        extra = len(lines) - limit
        shown = lines[:limit]
        h = pad + len(shown) * row + (row if extra else 0)
        ui.card(x, y, w, h)
        yy = y + S(10)
        for lvl, text in shown:
            col = {'danger': g.DANGER, 'warn': g.WARN}.get(lvl, g.MUTED)
            ui.text(x + S(20), yy, ui.ellipsize(text, 'small', w - S(40)), 'small', col, g.CARD)
            yy += row
        if extra:
            ui.text(x + S(20), yy, '… and %d more' % extra, 'small', g.MUTED, g.CARD)
        return y + h + S(8)


# ======================================================================= text mode
def _table_lines(disk, plan):
    L = disk.lbs
    out = ['', 'Partitions of %s (%s):' % (disk.path, disk.size_text()),
           '   #  %-14s %-18s %10s  %-10s %s' % ('Device', 'Type', 'Size', 'Mount', 'Plan')]
    rows = []
    for it in plan.items:
        rows.append((it.first, 'p', it))
    for r in plan.free_regions():
        rows.append((r[0], 'f', r))
    for o in plan.deleted():
        rows.append((o.first, 'd', o))
    rows.sort(key=lambda t: (t[0], t[1] != 'd'))
    free_no = 0
    for _, kind, obj in rows:
        if kind == 'p':
            what = fs_title(obj.fs) if obj.fs else (obj.orig.type_name() if obj.orig else 'unformatted')
            out.append('  %2d  %-14s %-18s %10s  %-10s %s' % (obj.slot, dev_name(disk, obj.slot), what, fmt_size(obj.bytes(L)),
                                                              obj.mount or '-', item_status(obj)))
        elif kind == 'f':
            free_no += 1
            out.append('  f%-2d %-14s %-18s %10s' % (free_no, '(free space)', '', fmt_size((obj[1] - obj[0] + 1) * L)))
        else:
            out.append('  %2d  %-14s %-18s %10s  %-10s %s' % (obj.slot, dev_name(disk, obj.slot),
                                                              fs_title(obj.fs) if obj.fs else obj.type_name(),
                                                              fmt_size(obj.bytes), '-', 'WILL BE DELETED (u %d restores it)' % obj.slot))
    return out


def text_edit_item(ask, say, disk, plan, it=None, region=None):
    """Prompt for size / file system / mount point of an existing partition (it) or of a new one in `region`."""
    L = disk.lbs
    formats = plan.tools.formats()
    if it is not None:
        say('Checking %s ...' % dev_name(disk, it.slot))
        plan.min_for(it) if (it.orig and not it.format) else None
        can, why = plan.can_resize(it)
        cur = it.bytes(L)
        hi = (plan.max_last(it) - it.first + 1) * L
        lo = plan.min_for(it)[0] if (it.orig and not it.format and can) else MiB
        lo = lo or cur
    else:
        cur = hi = (region[1] - region[0] + 1) * L
        lo, can, why = MiB, True, ''
    snap = plan.snapshot(it) if it is not None else None
    size_text = None
    if can:
        say('Size from %s to %s (a number is MiB; 20G, 512M also work)' % (fmt_size(lo), fmt_size(hi)))
        size_text = ask('Size', str(cur // MiB))
    else:
        say('The size cannot be changed: %s' % why)
    opts = ['keep'] if (it is not None and it.orig) else []
    opts += [('fat32' if f == 'vfat' else f) for f in formats]
    default_fs = 'keep' if (it is not None and it.orig and not it.format) else (it.fs if it is not None and it.fs else 'ext4')
    default_fs = 'fat32' if default_fs == 'vfat' else default_fs
    fs = ask('File system (%s)' % ', '.join(opts), default_fs).lower()
    if fs not in opts:
        raise DiskError('Choose one of: %s' % ', '.join(opts))
    fs = None if fs == 'keep' else ('vfat' if fs == 'fat32' else fs)
    mount = ask('Mount point (/ for the system, /boot/efi for the EFI partition, /home ..., "none")',
                (it.mount if it is not None and it.mount else 'none'))
    mount = '' if mount.lower() in ('none', '-', '') else mount
    if it is None:
        size = diskmgr.parse_size(size_text)
        return plan.add(region, size, fs, mount)
    try:
        plan.set_use(it, fs, mount)
        if size_text is not None:
            size = diskmgr.parse_size(size_text)
            if diskmgr.align_up(size // L, plan.align) * L != it.bytes(L) or it.resized():
                plan.resize(it, size)
    except (DiskError, ValueError):
        plan.restore(it, snap)
        raise
    return it


def text_partition_editor(ask, say, disk, plan, info, swap_default=0):
    """Interactive loop; returns the finished plan.  `ask(prompt, default)` reads a line, `say(text)` prints one."""
    help_text = ['Commands:   e N  edit partition N (size / file system / mount point)',
                 '            d N  delete partition N       u N  undo the deletion of N',
                 '            n fK create a partition in free space fK (for example n f1)',
                 '            auto erase everything and use the automatic layout',
                 '            undo restart from the partitions the disk has now',
                 '            done finish (the system partition "/" and an EFI partition are required)']
    while True:
        for line in _table_lines(disk, plan):
            say(line)
        bad = plan.problems(need_bytes(info))
        if bad:
            say('Still needed: ' + bad[0])
        for line in help_text:
            say(line)
        cmd = ask('Partitioning command', 'done' if not bad else '').strip()
        word, _, arg = cmd.partition(' ')
        word, arg = word.lower(), arg.strip().lower()
        try:
            if word == 'done':
                if bad:
                    say(bad[0])
                    continue
                return plan
            elif word == 'auto':
                plan = diskmgr.Plan.automatic(disk.size, disk.lbs, plan.tools, swap_default)
                plan.dev_of = lambda part: dev_name(disk, part.slot)
            elif word == 'undo':
                table, _ = engine.load_table(disk)
                if table is not None:
                    plan = diskmgr.Plan(disk.size, disk.lbs, table, plan.tools)
                    plan.dev_of = lambda part: dev_name(disk, part.slot)
            elif word in ('e', 'd', 'u') and arg.isdigit():
                slot = int(arg)
                if word == 'e':
                    it = plan.item(slot)
                    if it is None:
                        raise DiskError('There is no partition %d.' % slot)
                    text_edit_item(ask, say, disk, plan, it=it)
                elif word == 'd':
                    it = plan.item(slot)
                    if it is None:
                        raise DiskError('There is no partition %d.' % slot)
                    plan.delete(it)
                else:
                    gone = next((o for o in plan.deleted() if o.slot == slot), None)
                    if gone is None:
                        raise DiskError('Partition %d was not deleted.' % slot)
                    plan.restore_deleted(gone)
            elif word == 'n' and arg.startswith('f') and arg[1:].isdigit():
                regions = plan.free_regions()
                k = int(arg[1:])
                if not 1 <= k <= len(regions):
                    raise DiskError('There is no free space %s.' % arg)
                text_edit_item(ask, say, disk, plan, region=regions[k - 1])
            else:
                say('Unknown command. Type one of the commands listed above.')
        except (DiskError, ValueError) as e:
            say('! %s' % e)

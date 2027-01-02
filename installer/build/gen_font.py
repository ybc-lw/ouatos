#!/usr/bin/env python3
"""Pre-renders anti-aliased glyph bitmaps so the live installer needs no font rasteriser.

Output: build/font.bin  (zlib-compressed: JSON header + concatenated 8-bit alpha bitmaps)
Fonts: DejaVu Sans / Sans Bold / Sans Mono (free licence, see LICENSE-DejaVu.txt)
"""
import json
import os
import struct
import subprocess
import sys
import zlib

from PIL import Image, ImageDraw, ImageFont

FILES = {'sr': 'DejaVuSans.ttf', 'sb': 'DejaVuSans-Bold.ttf', 'mr': 'DejaVuSansMono.ttf'}
# Where distributions put the DejaVu files (Debian/Ubuntu, Fedora, Arch, openSUSE, ...)
FONT_DIRS = ['/usr/share/fonts/truetype/dejavu', '/usr/share/fonts/dejavu', '/usr/share/fonts/dejavu-sans-fonts',
             '/usr/share/fonts/dejavu-sans-mono-fonts', '/usr/share/fonts/TTF', '/usr/share/fonts/truetype']
INSTALL_HINT = ('the DejaVu fonts are needed to render the installer font: install fonts-dejavu-core (Debian/Ubuntu), '
                'dejavu-sans-fonts and dejavu-sans-mono-fonts (Fedora), or ttf-dejavu (Arch)')
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'installer'))
from fontspec import NAMED, SCALES, CHARS


FAMILY = {'DejaVuSans.ttf': 'DejaVu Sans:style=Book', 'DejaVuSans-Bold.ttf': 'DejaVu Sans:style=Bold',
          'DejaVuSansMono.ttf': 'DejaVu Sans Mono:style=Book'}


def find_font(name):
    """Full path of the DejaVu file `name` (e.g. DejaVuSans.ttf). Only that exact file name is accepted, so a
    look-alike font can never be used silently: the glyph atlas must come from DejaVu."""
    for d in FONT_DIRS:
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    try:                                               # elsewhere, if fontconfig knows the file
        p = subprocess.run(['fc-match', '-f', '%{file}', FAMILY[name]], capture_output=True, text=True,
                           check=False).stdout.strip()
        if os.path.basename(p) == name and os.path.isfile(p):
            return p
    except (OSError, KeyError):                        # fontconfig not installed
        pass
    raise SystemExit('font %s not found in %s; %s' % (name, ', '.join(FONT_DIRS), INSTALL_HINT))


DEFAULT_OUTPUT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'build', 'font.bin'))


def main(out=DEFAULT_OUTPUT):
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    wanted = sorted({(kind, round(base * s)) for kind, base in NAMED.values() for s in SCALES})
    header, blob = {}, bytearray()
    paths = {kind: find_font(FILES[kind]) for kind in sorted({k for k, _ in wanted})}
    for kind, px in wanted:
        font = ImageFont.truetype(paths[kind], px)
        asc, desc = font.getmetrics()
        glyphs = {}
        for ch in CHARS:
            adv = int(round(font.getlength(ch)))
            im = Image.new('L', (px * 4, px * 4), 0)
            ImageDraw.Draw(im).text((px, px * 2), ch, font=font, fill=255, anchor='ls')
            bb = im.getbbox()
            if bb is None:
                glyphs[ch] = [adv, 0, 0, 0, 0, 0]
                continue
            g = im.crop(bb)
            off = len(blob)
            blob += g.tobytes()
            glyphs[ch] = [adv, bb[0] - px, bb[1] - px * 2, g.width, g.height, off]
        header['%s%d' % (kind, px)] = dict(asc=asc, desc=desc, glyphs=glyphs)
    hj = json.dumps(header, separators=(',', ':')).encode()
    raw = b'OFNT1' + struct.pack('<I', len(hj)) + hj + bytes(blob)
    with open(out, 'wb') as f:
        f.write(zlib.compress(raw, 9))
    print('font atlas: %d font sizes, %d glyphs each, %.1f KiB compressed' % (
        len(header), len(CHARS), os.path.getsize(out) / 1024))


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_OUTPUT)

"""One visual language for every tool: colors, fonts, and image-based ttk styles (rounded, light and dark).

Plain ttk draws square, flat widgets. Here every button, field, card, checkbox and scrollbar thumb is an
anti-aliased image element generated with Pillow at the screen's DPI. On a theme change the same images are
repainted in place, so styles never need to be recreated.
"""
import math
import sys
import tkinter as tk
from collections import OrderedDict
from tkinter import ttk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageFilter, ImageTk

_WIN32_CHROME_DLLS = None
_COLOR_CHIP_CACHE_LIMIT = 256


def _win32_chrome_dlls():
    global _WIN32_CHROME_DLLS
    if _WIN32_CHROME_DLLS is None:
        import ctypes as ct
        from ctypes import wintypes as win

        user32 = ct.WinDLL('user32')
        user32.GetParent.argtypes = (win.HWND,)
        user32.GetParent.restype = win.HWND
        user32.SetWindowPos.argtypes = (win.HWND, win.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, win.UINT)
        user32.SetWindowPos.restype = win.BOOL
        dwmapi = ct.WinDLL('dwmapi')
        dwmapi.DwmSetWindowAttribute.argtypes = (win.HWND, win.DWORD, ct.c_void_p, win.DWORD)
        dwmapi.DwmSetWindowAttribute.restype = ct.c_long
        _WIN32_CHROME_DLLS = (user32, dwmapi)
    return _WIN32_CHROME_DLLS

# Warm neutral greys with near-black ink. Blue marks selection and focus only; the main action is an ink-coloured
# button. Light sidebar in the same family as the window, with the active tool on a raised white pill.
PALETTES = {
    'light': dict(
        canvas='#f5f5f3', surface='#ffffff', subtle='#f2f2ef', track='#e9e9e5', hover='#eaeae6', field='#f3f3f0',
        border='#e8e8e4', strong_border='#d5d5cf', text='#181816', muted='#686862', faint='#9c9c94',
        accent='#2b6fd6', accent_hover='#225db8', accent_soft='#eaf1fc', accent_soft_hover='#dde8fa', accent_text='#ffffff',
        primary='#181816', primary_hover='#333330', primary_text='#ffffff',
        image_bg='#181816', sidebar='#efefec', sidebar_hover='#e6e6e2', sidebar_active='#ffffff',
        sidebar_text='#55554f', sidebar_title='#181816', sidebar_muted='#8f8f88', seg_active='#ffffff',
        danger='#c4442a', danger_soft='#fbece9', success='#247447', success_soft='#e8f4ec',
        warning='#9f6900', warning_soft='#fcf3de',
        shadow=(20, 20, 18, 20), card_shadow=(20, 20, 18, 12), pill_shadow=(20, 20, 18, 22),
        paper_shadow=(20, 20, 18, 26),
    ),
    'dark': dict(
        canvas='#171716', surface='#20201e', subtle='#272724', track='#2a2a27', hover='#31312d', field='#2a2a27',
        border='#2d2d29', strong_border='#40403b', text='#eeeeec', muted='#9f9f97', faint='#6d6d66',
        accent='#6098ea', accent_hover='#7eacf0', accent_soft='#1c2b40', accent_soft_hover='#243650', accent_text='#ffffff',
        primary='#eeeeec', primary_hover='#ffffff', primary_text='#171716',
        image_bg='#111110', sidebar='#121211', sidebar_hover='#1e1e1c', sidebar_active='#282825',
        sidebar_text='#a5a59d', sidebar_title='#f0f0ee', sidebar_muted='#676760', seg_active='#353531',
        danger='#ef6e55', danger_soft='#351d18', success='#4fb37a', success_soft='#1a2e22',
        warning='#d9a23a', warning_soft='#312814',
        shadow=(0, 0, 0, 78), card_shadow=(0, 0, 0, 56), pill_shadow=(0, 0, 0, 96),
        paper_shadow=(0, 0, 0, 120),
    ),
}
for _palette in PALETTES.values():
    _palette['preview'] = _palette['canvas']  # previews sit directly on the canvas

SCALES = ('90%', '100%', '110%', '125%', '150%')
SS = 4  # supersampling for anti-aliased shapes


def ui_family(root, language='zh'):
    root = root._root()
    if not hasattr(root, '_ui_font_families'):
        root._ui_font_families = frozenset(tkfont.families(root))
    families = root._ui_font_families
    latin = ('Segoe UI Variable Text', 'Segoe UI') if sys.platform == 'win32' else ('SF Pro Text', 'Helvetica Neue') if sys.platform == 'darwin' else ()
    for name in (latin if language == 'en' else ()) + (('Microsoft YaHei UI', 'Microsoft YaHei') if sys.platform == 'win32' else
                 ('PingFang SC', 'Hiragino Sans GB') if sys.platform == 'darwin' else
                 ('Noto Sans CJK SC', 'WenQuanYi Micro Hei')):
        if name in families:
            return name
    return tkfont.nametofont('TkDefaultFont', root).actual('family')


def rgba(color, alpha=255):
    if isinstance(color, tuple):
        return color
    color = color.lstrip('#')
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4)) + (alpha,)


def _render_rounded_raw(size, radius, fill=None, outline=None, width=1, shadow=None, inset=0, accent_bar=None):
    w, h = size
    im = Image.new('RGBA', (w * SS, h * SS), (0, 0, 0, 0))
    box = (inset * SS, inset * SS, (w - inset) * SS - 1, (h - inset) * SS - 1)
    if shadow:
        color, blur, dy = shadow
        layer = Image.new('RGBA', im.size, (0, 0, 0, 0))
        ImageDraw.Draw(layer).rounded_rectangle((box[0], box[1] + dy * SS, box[2], box[3] + dy * SS), radius * SS, fill=rgba(color))
        im = Image.alpha_composite(im, layer.filter(ImageFilter.GaussianBlur(blur * SS)))
    draw = ImageDraw.Draw(im)
    if fill or outline:
        draw.rounded_rectangle(box, radius * SS, fill=rgba(fill) if fill else None,
                               outline=rgba(outline) if outline else None, width=round(width * SS) if outline else 0)
    if accent_bar:
        color, bar = accent_bar
        draw.rounded_rectangle((box[0], box[1] + radius * SS, box[0] + bar * SS, box[3] - radius * SS), bar * SS // 2, fill=rgba(color))
    return im.resize((w, h), Image.Resampling.LANCZOS)


def rounded(size, radius, fill=None, outline=None, width=1, shadow=None, inset=0, accent_bar=None):
    """Anti-aliased rounded rectangle on a transparent canvas.

    Large 9-slice tiles (e.g. 450x450 cards and 230x230 button bodies) supersample only their corners and
    edges, then expand the uniform middle strips — ~30x faster at high DPI while pixel-identical at corners.
    """
    w, h = size
    blur_pad = math.ceil(shadow[1] * 3.5 + abs(shadow[2])) if shadow else 0
    edge = math.ceil(radius + inset + blur_pad + width + 3)
    band = 4
    mw = 2 * edge + band if (accent_bar is None and w > 2 * edge + band + 8) else w
    mh = 2 * edge + band if (accent_bar is None and h > 2 * edge + band + 8) else h
    small = _render_rounded_raw((mw, mh), radius, fill, outline, width, shadow, inset, accent_bar)
    if (mw, mh) == (w, h):
        return small
    if mw < w:
        wide = Image.new('RGBA', (w, mh), (0, 0, 0, 0))
        wide.paste(small.crop((0, 0, edge, mh)), (0, 0))
        wide.paste(small.crop((edge, 0, edge + band, mh)).resize((w - 2 * edge, mh), Image.Resampling.NEAREST), (edge, 0))
        wide.paste(small.crop((mw - edge, 0, mw, mh)), (w - edge, 0))
        small = wide
    if mh < h:
        tall = Image.new('RGBA', (w, h), (0, 0, 0, 0))
        tall.paste(small.crop((0, 0, w, edge)), (0, 0))
        tall.paste(small.crop((0, edge, w, edge + band)).resize((w, h - 2 * edge), Image.Resampling.NEAREST), (0, edge))
        tall.paste(small.crop((0, mh - edge, w, mh)), (0, h - edge))
        small = tall
    return small


class Theme:
    """Owns named fonts, styles and generated images. Views subscribe to repaint their plain tk widgets."""

    def __init__(self, root, mode='light', scale='100%'):
        self.root = root
        self.mode = mode if mode in PALETTES else 'light'
        self.scale = scale if scale in SCALES else '100%'
        self.listeners = []
        # Fonts are in points and follow the screen DPI by themselves; pixel sizes need this factor.
        self.dpi = max(1.0, root.winfo_fpixels('1i') / 96)
        self.family = ui_family(root)
        base = 13 if sys.platform == 'darwin' else 10
        self.base_sizes = dict(body=base, small=base - 1, bold=base, section=base + 1, h1=base + 6,
                               h2=base + 2, brand=base + 1, nav=base, mono=base, mono_small=base - 1,
                               mono_metric=base + 5, caps=base - 2)
        self.fonts = {}
        mono_fam = 'Consolas' if sys.platform == 'win32' else 'SF Mono' if sys.platform == 'darwin' else 'DejaVu Sans Mono'
        if mono_fam == 'SF Mono' and mono_fam not in getattr(root._root(), '_ui_font_families', ()):
            mono_fam = 'Menlo'
        for name, size in self.base_sizes.items():
            weight = 'bold' if name in ('bold', 'section', 'h1', 'h2', 'brand', 'caps', 'mono_metric') else 'normal'
            fam = mono_fam if name.startswith('mono') else self.family
            self.fonts[name] = tkfont.Font(root, family=fam, size=size, weight=weight)
        self.style = ttk.Style(root)
        self.style.theme_use('clam')
        self.images = {}
        self._chip_lru = OrderedDict()
        self._shape_cache = {}
        self._applied_shape_key = None
        self.elements_ready = False

    @property
    def c(self):
        return PALETTES[self.mode]

    @property
    def factor(self):
        return int(self.scale.rstrip('%')) / 100

    def px(self, value):
        """Pixels for a size designed at 96 DPI and 100% UI scale."""
        return max(1, round(value * self.factor * self.dpi))

    def pad(self, *values):
        return tuple(round(v * self.dpi) for v in values)

    def d(self, value):
        """DPI-only pixels (image elements keep their size when the UI scale changes)."""
        return max(1, round(value * self.dpi))

    def subscribe(self, callback, owner=None):
        self.listeners.append(callback)

        def unsubscribe():
            try:
                self.listeners.remove(callback)
            except ValueError:
                pass

        target = owner if isinstance(owner, tk.Misc) else getattr(callback, '__self__', None)
        if isinstance(target, tk.Misc) and target is not self.root:
            def _on_destroy(event):
                if event.widget is target:
                    unsubscribe()

            try:
                target.bind('<Destroy>', _on_destroy, add='+')
            except tk.TclError:
                pass
        return unsubscribe

    def set(self, mode=None, scale=None):
        if mode in PALETTES:
            self.mode = mode
        if scale in SCALES:
            self.scale = scale
        self.apply()

    def set_language(self, language):
        """English uses a Latin UI font; Chinese uses a CJK font."""
        self.family = ui_family(self.root, language)
        for name, font in self.fonts.items():
            if not name.startswith('mono'):
                font.configure(family=self.family)

    # ---------- generated images ----------
    def image(self, name, pil):
        """Create or repaint (same size) a named PhotoImage."""
        if name in self.images and self.images[name].width() == pil.width and self.images[name].height() == pil.height:
            self.images[name].paste(pil)
        else:
            self.images[name] = ImageTk.PhotoImage(pil, master=self.root)
        return self.images[name]

    def _shapes(self):
        """name -> PIL image for every image element, in the current palette."""
        c, d = self.c, self.d
        r = d(8)
        # ttk tiles the stretchable centre of an image element. A tiny centre means thousands of alpha-blended
        # draws per card; a large centre keeps it to a handful.
        n = 2 * r + 200
        clear = None
        shapes = {}

        def box(fill=None, outline=None, width=1, radius=r, size=n, **kw):
            return rounded((size, size), radius, fill, outline, d(width) if outline else 1, **kw)
        # Buttons: (normal, hover, pressed, disabled). Borderless filled shapes; only header buttons, which sit on the
        # grey canvas, keep a hairline so they stay visible there.
        raised = dict(shadow=(c['shadow'], 0.9 * self.dpi, 0.4 * self.dpi), inset=max(3, d(4)))
        variants = {
            'Btn': (box(c['field']), box(c['hover']), box(c['strong_border']), box(c['subtle'])),
            'HeadBtn': (box(c['surface'], c['border']), box(c['subtle'], c['border']), box(c['hover'], c['border']),
                        box(c['canvas'], c['border'])),
            'Accent': (box(c['primary']), box(c['primary_hover']), box(c['primary_hover']), box(c['strong_border'])),
            'SoftAccent': (box(c['accent_soft']), box(c['accent_soft_hover']), box(c['accent_soft_hover']), box(c['subtle'])),
            'Ghost': (box(clear), box(c['hover']), box(c['strong_border']), box(clear)),
            'Seg': (box(clear), box(c['hover']), box(c['hover']), box(clear)),
            'SegActive': (box(c['seg_active'], c['strong_border'] if self.mode == 'dark' else c['border'], **raised),) * 4,
            'Nav': (box(clear), box(c['sidebar_hover']), box(c['sidebar_hover']), box(clear)),
            'NavActive': (box(c['sidebar_active'], c['border'] if self.mode == 'dark' else c['border'], **raised),) * 4,
            'SidebarBtn': (box(c['sidebar_hover']), box(c['hover']), box(c['hover']), box(c['sidebar_hover'])),
        }
        for key, images in variants.items():
            for state, im in zip(('normal', 'hover', 'pressed', 'disabled'), images):
                shapes[f'{key}.{state}'] = im
        # Fields (including Invalid outline for live form feedback)
        shapes['Field.normal'] = box(c['field'])
        shapes['Field.hover'] = box(c['hover'])
        shapes['Field.focus'] = box(c['surface'], c['accent'], width=1.4)
        shapes['Field.disabled'] = box(c['subtle'])
        shapes['Field.invalid'] = box(c['field'], c['danger'], width=1.4)
        shapes['SideField.normal'] = box(c['sidebar_hover'])
        shapes['SideField.hover'] = box(c['hover'])
        # Containers: Apple-inspired soft-elevated white cards, borderless embedded list fields, rounded KPI tiles,
        # and centered floating preview toolbar capsules.
        cr, sh = d(12), d(7)
        card_sh = (c['card_shadow'], 1.6 * self.dpi, 0.7 * self.dpi)
        shapes['Card'] = rounded((2 * (cr + sh) + 400,) * 2, cr, c['surface'], c['border'], d(1), shadow=card_sh, inset=sh)
        shapes['Track'] = box(c['track'], radius=d(9), size=2 * d(9) + 200)
        shapes['ListField'] = box(c['surface'], radius=d(4))
        tr = d(9)
        shapes['Tile'] = rounded((2 * tr + 160,) * 2, tr, c['subtle'], c['border'] if self.mode == 'dark' else None, d(1))
        for badge_key, fill_key in (('BadgeOk', 'success_soft'), ('BadgeWarn', 'warning_soft'),
                                    ('BadgeErr', 'danger_soft'), ('BadgeInfo', 'accent_soft')):
            shapes[badge_key] = rounded((2 * tr + 160,) * 2, d(8), c[fill_key])
        pr, psh = d(10), d(5)
        pill_sh = (c['pill_shadow'], 1.3 * self.dpi, 0.6 * self.dpi)
        shapes['FloatPill'] = rounded((2 * (pr + psh) + 280, 2 * (pr + psh) + 80), pr, c['surface'],
                                      c['strong_border'] if self.mode == 'dark' else c['border'], d(1),
                                      shadow=pill_sh, inset=psh)
        # Treeview heading bottom hairline (clean flat divider without vertical grid clutter).
        hh = max(16, d(24))
        hd = Image.new('RGBA', (64, hh), rgba(c['surface']))
        ImageDraw.Draw(hd).line([(0, hh - 1), (63, hh - 1)], fill=rgba(c['border']), width=max(1, d(1)))
        shapes['Heading.normal'] = hd
        hd_h = Image.new('RGBA', (64, hh), rgba(c['subtle']))
        ImageDraw.Draw(hd_h).line([(0, hh - 1), (63, hh - 1)], fill=rgba(c['border']), width=max(1, d(1)))
        shapes['Heading.hover'] = hd_h
        # Checkbox / radio indicators
        s = d(16)
        shapes['Check.off'] = rounded((s, s), d(4), c['field'], c['strong_border'], d(1.1))
        shapes['Check.hover'] = rounded((s, s), d(4), c['field'], c['accent'], d(1.1))
        on = rounded((s, s), d(4), c['accent'])
        tick = ImageDraw.Draw(on)
        tick.line([(s * .26, s * .52), (s * .43, s * .69), (s * .75, s * .33)], fill=rgba(c['accent_text']), width=max(2, d(2)), joint='curve')
        shapes['Check.on'] = on
        shapes['Check.disabled'] = rounded((s, s), d(4), c['subtle'], c['border'], d(1))
        # Minimalist Apple-style pill toggle switches (4x supersampled).
        tw, th = d(32), d(18)

        def _toggle(track_fill, knob_fill, track_outline=None, active=False):
            im = Image.new('RGBA', (tw * SS, th * SS), (0, 0, 0, 0))
            g = ImageDraw.Draw(im)
            pad_px = max(SS, round(2.2 * self.dpi * SS))
            g.rounded_rectangle((0, 0, tw * SS - 1, th * SS - 1), (th * SS) // 2,
                                fill=rgba(track_fill),
                                outline=rgba(track_outline) if track_outline else None,
                                width=round(1.0 * self.dpi * SS) if track_outline else 0)
            kd = th * SS - 2 * pad_px
            kx = (tw * SS - pad_px - kd) if active else pad_px
            ky = pad_px
            # Subtle knob shadow
            sh_layer = Image.new('RGBA', im.size, (0, 0, 0, 0))
            ImageDraw.Draw(sh_layer).ellipse((kx, ky + SS, kx + kd, ky + kd + SS), fill=(0, 0, 0, 48))
            im = Image.alpha_composite(im, sh_layer.filter(ImageFilter.GaussianBlur(1.0 * SS)))
            ImageDraw.Draw(im).ellipse((kx, ky, kx + kd, ky + kd), fill=rgba(knob_fill))
            return im.resize((tw, th), Image.Resampling.LANCZOS)

        knob_on = '#ffffff'
        knob_off = '#ffffff' if self.mode == 'light' else '#d4d4ce'
        shapes['Toggle.off'] = _toggle(c['strong_border'] if self.mode == 'light' else '#3a3a35', knob_off, active=False)
        shapes['Toggle.hover'] = _toggle(c['faint'] if self.mode == 'light' else '#4a4a44', knob_off, active=False)
        shapes['Toggle.on'] = _toggle(c['accent'], knob_on, active=True)
        shapes['Toggle.on_hover'] = _toggle(c['accent_hover'], knob_on, active=True)
        shapes['Toggle.disabled'] = _toggle(c['subtle'], c['border'], track_outline=c['border'], active=False)
        # Scrollbar thumbs (vertical + horizontal rounded pills)
        t = d(5)
        shapes['Thumb.normal'] = rounded((t + 2, 2 * t + 200), max(2, t // 2), c['strong_border'])
        shapes['Thumb.hover'] = rounded((t + 2, 2 * t + 200), max(2, t // 2), c['faint'])
        shapes['HThumb.normal'] = rounded((2 * t + 200, t + 2), max(2, t // 2), c['strong_border'])
        shapes['HThumb.hover'] = rounded((2 * t + 200, t + 2), max(2, t // 2), c['faint'])
        # Combobox chevron
        a = d(16)
        chevron = Image.new('RGBA', (a * SS, a * SS), (0, 0, 0, 0))
        ImageDraw.Draw(chevron).line([(a * SS * .3, a * SS * .42), (a * SS * .5, a * SS * .62), (a * SS * .7, a * SS * .42)],
                                     fill=rgba(c['muted']), width=round(1.5 * self.dpi * SS), joint='curve')
        shapes['Chevron'] = chevron.resize((a, a), Image.Resampling.LANCZOS)
        side = Image.new('RGBA', chevron.size, (*rgba(c['sidebar_text'])[:3], 0))
        side.putalpha(chevron.getchannel('A'))
        shapes['SideChevron'] = side.resize((a, a), Image.Resampling.LANCZOS)
        # Variants that sit on a different background need their own copy (see flattening below).
        for new, old in (('HeadAccent', 'Accent'), ('CanvasGhost', 'Ghost'), ('PillGhost', 'Ghost'),
                         ('PillActive', 'SegActive')):
            for state in ('normal', 'hover', 'pressed', 'disabled'):
                shapes[f'{new}.{state}'] = shapes[f'{old}.{state}']
        shapes['CardTrack'] = shapes['Track']
        shapes['PageThumb.normal'], shapes['PageThumb.hover'] = shapes['Thumb.normal'], shapes['Thumb.hover']
        shapes['PageHThumb.normal'], shapes['PageHThumb.hover'] = shapes['HThumb.normal'], shapes['HThumb.hover']
        # PillGhost uses compact radius & soft hover on pure surface so it never crowds FloatPill's rounded edge.
        pill_r = d(6)
        shapes['PillGhost.normal'] = box(clear, radius=pill_r)
        shapes['PillGhost.hover'] = box(c['subtle'], radius=pill_r)
        shapes['PillGhost.pressed'] = box(c['hover'], radius=pill_r)
        shapes['PillGhost.disabled'] = box(clear, radius=pill_r)
        shapes['PillActive.normal'] = box(c['accent_soft'], radius=pill_r)
        shapes['PillActive.hover'] = box(c['accent_soft_hover'], radius=pill_r)
        shapes['PillActive.pressed'] = box(c['accent_soft_hover'], radius=pill_r)
        shapes['PillActive.disabled'] = box(c['subtle'], radius=pill_r)
        # Pre-composite every shape onto the colour it always sits on. Opaque images are drawn with a plain blit;
        # images with transparency are blended in software by Tk on every repaint.
        backgrounds = {'Btn': 'surface', 'HeadBtn': 'canvas', 'Accent': 'surface', 'HeadAccent': 'canvas',
                       'SoftAccent': 'surface', 'Ghost': 'surface', 'CanvasGhost': 'canvas',
                       'PillGhost': 'surface', 'PillActive': 'surface',
                       'Seg': 'track', 'SegActive': 'track',
                       'Nav': 'sidebar', 'NavActive': 'sidebar', 'SidebarBtn': 'sidebar', 'Field': 'surface',
                       'SideField': 'sidebar', 'Card': 'canvas', 'Track': 'canvas', 'CardTrack': 'surface',
                       'ListField': 'surface', 'Tile': 'surface', 'FloatPill': 'canvas', 'Heading': 'surface',
                       'BadgeOk': 'surface', 'BadgeWarn': 'surface', 'BadgeErr': 'surface', 'BadgeInfo': 'surface',
                       'Check': 'surface', 'Toggle': 'surface', 'Thumb': 'surface', 'PageThumb': 'canvas',
                       'HThumb': 'surface', 'PageHThumb': 'canvas',
                       'Chevron': 'field', 'SideChevron': 'sidebar_hover'}
        # Deduplicate identical source RGBA + background pairs before flattening.
        flat_memo = {}
        out = {}
        for name, im in shapes.items():
            bg = backgrounds[name.split('.')[0]]
            memo_key = (id(im), bg)
            if memo_key not in flat_memo:
                flat_memo[memo_key] = self.flat(im, bg)
            out[name] = flat_memo[memo_key]
        return out

    def flat(self, image, background):
        """Composite an RGBA image onto a palette colour, giving an opaque RGB image."""
        base = Image.new('RGBA', image.size, rgba(self.c[background]))
        return Image.alpha_composite(base, image).convert('RGB')

    def _create_elements(self, img):
        s = self.style
        r = self.d(8)
        cr, sh = self.d(12), self.d(7)
        pr, psh = self.d(10), self.d(5)
        tr = self.d(9)

        def element(name, prefix, border, sticky='nsew', states=('disabled', 'pressed', 'hover')):
            mapping = {'hover': 'active !disabled', 'pressed': 'pressed !disabled', 'disabled': 'disabled', 'focus': 'focus',
                       'on': 'selected', 'off': '!selected'}
            spec = [(mapping[st], img[f'{prefix}.{st}']) for st in states]
            s.element_create(name, 'image', img[f'{prefix}.normal'] if f'{prefix}.normal' in img else img[prefix], *spec,
                             border=border, padding=self.d(1), sticky=sticky, width=2 * border + 2, height=2 * border + 2)
        for key in ('Btn', 'HeadBtn', 'Accent', 'HeadAccent', 'SoftAccent', 'Ghost', 'CanvasGhost', 'PillGhost',
                    'PillActive', 'Seg', 'SegActive', 'Nav', 'NavActive', 'SidebarBtn'):
            b = r + self.d(5) if key in ('SegActive', 'NavActive') else (self.d(6) + 2 if key in ('PillGhost', 'PillActive') else r + 2)
            element(f'{key}.bg', key, b)
        s.element_create('Field.bg', 'image', img['Field.normal'], ('disabled', img['Field.disabled']),
                         ('focus', img['Field.focus']), ('active', img['Field.hover']), border=r + 2, padding=self.d(2), sticky='nsew',
                         width=2 * r + 6, height=2 * r + 6)
        s.element_create('FieldInvalid.bg', 'image', img['Field.invalid'], ('disabled', img['Field.disabled']),
                         ('focus', img['Field.invalid']), ('active', img['Field.invalid']), border=r + 2, padding=self.d(2), sticky='nsew',
                         width=2 * r + 6, height=2 * r + 6)
        s.element_create('SideField.bg', 'image', img['SideField.normal'], ('active', img['SideField.hover']), border=r + 2,
                         padding=self.d(2), sticky='nsew', width=2 * r + 6, height=2 * r + 6)
        s.element_create('Card.bg', 'image', img['Card'], border=cr + sh + 2, padding=sh + self.d(1), sticky='nsew',
                         width=2 * (cr + sh) + 6, height=2 * (cr + sh) + 6)
        s.element_create('FloatPill.bg', 'image', img['FloatPill'], border=pr + psh + 1,
                         padding=(psh + self.d(4), psh + self.d(2)), sticky='nsew',
                         width=2 * (pr + psh) + 4, height=2 * (pr + psh) + 4)
        s.element_create('Track.bg', 'image', img['Track'], border=self.d(9) + 2, padding=self.d(1), sticky='nsew',
                         width=2 * self.d(9) + 6, height=2 * self.d(9) + 6)
        s.element_create('CardTrack.bg', 'image', img['CardTrack'], border=self.d(9) + 2, padding=self.d(1), sticky='nsew',
                         width=2 * self.d(9) + 6, height=2 * self.d(9) + 6)
        s.element_create('ListField.bg', 'image', img['ListField'], border=self.d(4) + 2, padding=0, sticky='nsew',
                         width=2 * self.d(4) + 6, height=2 * self.d(4) + 6)
        s.element_create('Tile.bg', 'image', img['Tile'], border=tr + 2, padding=self.d(1), sticky='nsew',
                         width=2 * tr + 6, height=2 * tr + 6)
        for badge_key in ('BadgeOk', 'BadgeWarn', 'BadgeErr', 'BadgeInfo'):
            s.element_create(f'{badge_key}.bg', 'image', img[badge_key], border=self.d(8) + 2, padding=self.d(1),
                             sticky='nsew', width=2 * self.d(8) + 6, height=2 * self.d(8) + 6)
        s.element_create('Heading.bg', 'image', img['Heading.normal'], ('active', img['Heading.hover']),
                         border=(1, 1, 1, max(2, self.d(2))), sticky='nsew')
        s.element_create('Check.indicator', 'image', img['Check.off'], ('disabled', img['Check.disabled']),
                         ('selected', img['Check.on']), ('active', img['Check.hover']), sticky='')
        s.element_create('Toggle.indicator', 'image', img['Toggle.off'], ('disabled', img['Toggle.disabled']),
                         ('selected active', img['Toggle.on_hover']), ('selected', img['Toggle.on']),
                         ('active', img['Toggle.hover']), sticky='')
        s.element_create('Thumb.v', 'image', img['Thumb.normal'], ('active', img['Thumb.hover']), ('pressed', img['Thumb.hover']),
                         border=(0, self.d(5) // 2 + 1), sticky='ns', width=self.d(5) + 2, height=self.d(5) + 6)
        s.element_create('PageThumb.v', 'image', img['PageThumb.normal'], ('active', img['PageThumb.hover']),
                         ('pressed', img['PageThumb.hover']), border=(0, self.d(5) // 2 + 1), sticky='ns',
                         width=self.d(5) + 2, height=self.d(5) + 6)
        s.element_create('Thumb.h', 'image', img['HThumb.normal'], ('active', img['HThumb.hover']),
                         ('pressed', img['HThumb.hover']), border=(self.d(5) // 2 + 1, 0), sticky='ew',
                         width=self.d(5) + 6, height=self.d(5) + 2)
        s.element_create('PageThumb.h', 'image', img['PageHThumb.normal'], ('active', img['PageHThumb.hover']),
                         ('pressed', img['PageHThumb.hover']), border=(self.d(5) // 2 + 1, 0), sticky='ew',
                         width=self.d(5) + 6, height=self.d(5) + 2)
        s.element_create('Chevron.downarrow', 'image', img['Chevron'], sticky='e')
        s.element_create('SideChevron.downarrow', 'image', img['SideChevron'], sticky='e')

        def button_layout(element_name):
            return [(element_name, {'sticky': 'nsew', 'children': [
                ('Button.padding', {'sticky': 'nsew', 'children': [('Button.label', {'sticky': 'nsew'})]})]})]
        styles = {'TButton': 'Btn', 'Compact.TButton': 'Btn', 'Head.TButton': 'HeadBtn', 'Accent.TButton': 'Accent',
                  'HeadAccent.TButton': 'HeadAccent', 'SoftAccent.TButton': 'SoftAccent',
                  'Ghost.TButton': 'Ghost', 'PreviewTool.TButton': 'CanvasGhost',
                  'PillTool.TButton': 'PillGhost', 'PillActive.TButton': 'PillActive',
                  'Seg.TButton': 'Seg', 'SegActive.TButton': 'SegActive', 'PreviewSeg.TButton': 'Seg',
                  'PreviewSegActive.TButton': 'SegActive', 'Nav.TButton': 'Nav', 'NavActive.TButton': 'NavActive',
                  'SidebarSmall.TButton': 'SidebarBtn', 'NavIcon.TButton': 'Nav', 'NavIconActive.TButton': 'NavActive',
                  'SideToggle.TButton': 'Nav'}
        for style, key in styles.items():
            s.layout(style, button_layout(f'{key}.bg'))
        s.layout('Link.TButton', [('Button.padding', {'sticky': 'nsew', 'children': [('Button.label', {'sticky': 'nsew'})]})])
        for prefix, bg in (('', 'Field.bg'), ('Invalid.', 'FieldInvalid.bg')):
            s.layout(f'{prefix}TEntry', [(bg, {'sticky': 'nsew', 'children': [
                ('Entry.padding', {'sticky': 'nsew', 'children': [('Entry.textarea', {'sticky': 'nsew'})]})]})])
            s.layout(f'{prefix}TSpinbox', [(bg, {'sticky': 'nsew', 'children': [
                ('null', {'side': 'right', 'sticky': '', 'children': [
                    ('Spinbox.uparrow', {'side': 'top', 'sticky': 'e'}), ('Spinbox.downarrow', {'side': 'bottom', 'sticky': 'e'})]}),
                ('Spinbox.padding', {'sticky': 'nsew', 'children': [('Spinbox.textarea', {'sticky': 'nsew'})]})]})])
        for prefix, field, arrow in (('', 'Field.bg', 'Chevron.downarrow'), ('Sidebar.', 'SideField.bg', 'SideChevron.downarrow')):
            s.layout(f'{prefix}TCombobox', [(field, {'sticky': 'nsew', 'children': [
                (arrow, {'side': 'right', 'sticky': 'ns'}),
                ('Combobox.padding', {'expand': '1', 'sticky': 'nsew', 'children': [('Combobox.textarea', {'sticky': 'nsew'})]})]})])
        for kind in ('Checkbutton', 'Radiobutton'):
            s.layout(f'T{kind}', [(f'{kind}.padding', {'sticky': 'nsew', 'children': [
                ('Check.indicator', {'side': 'left', 'sticky': ''}),
                (f'{kind}.label', {'side': 'left', 'sticky': 'nsew'})]})])
        s.layout('Switch.TCheckbutton', [('Checkbutton.padding', {'sticky': 'nsew', 'children': [
            ('Toggle.indicator', {'side': 'left', 'sticky': ''}),
            ('Checkbutton.label', {'side': 'left', 'sticky': 'nsew'})]})])
        for orient, sticky in (('Vertical', 'ns'), ('Horizontal', 'ew')):
            for prefix, v_thumb, h_thumb in (('', 'Thumb.v', 'Thumb.h'), ('Page.', 'PageThumb.v', 'PageThumb.h')):
                thumb = v_thumb if orient == 'Vertical' else h_thumb
                s.layout(f'{prefix}{orient}.TScrollbar', [(f'{orient}.Scrollbar.trough', {'sticky': sticky, 'children': [
                    (thumb, {'expand': '1', 'sticky': 'nsew'})]})])
        for name, element_name in (('Card.TFrame', 'Card.bg'), ('FloatPill.TFrame', 'FloatPill.bg'),
                                   ('Track.TFrame', 'Track.bg'), ('CardTrack.TFrame', 'CardTrack.bg'),
                                   ('ListField.TFrame', 'ListField.bg'), ('Tile.TFrame', 'Tile.bg'),
                                   ('BadgeOk.TFrame', 'BadgeOk.bg'), ('BadgeWarn.TFrame', 'BadgeWarn.bg'),
                                   ('BadgeErr.TFrame', 'BadgeErr.bg'), ('BadgeInfo.TFrame', 'BadgeInfo.bg')):
            s.layout(name, [(element_name, {'sticky': 'nsew'})])
        s.layout('Treeview.Heading', [('Heading.bg', {'sticky': 'nsew', 'children': [
            ('Treeheading.padding', {'sticky': 'nsew', 'children': [
                ('Treeheading.image', {'side': 'right', 'sticky': ''}),
                ('Treeheading.text', {'sticky': 'we'})]})]})])
        s.layout('Treeview.Item', [('Treeitem.padding', {'sticky': 'nsew', 'children': [
            ('Treeitem.image', {'side': 'left', 'sticky': ''}),
            ('Treeitem.focus', {'side': 'left', 'sticky': '', 'children': [('Treeitem.text', {'side': 'left', 'sticky': ''})]})]})])
        s.layout('Treeview', [('ListField.bg', {'sticky': 'nsew', 'children': [
            ('Treeview.padding', {'sticky': 'nsew', 'children': [('Treeview.treearea', {'sticky': 'nsew'})]})]})])

    def apply(self):
        c, s, px, d = self.c, self.style, self.px, self.d
        for name, size in self.base_sizes.items():
            target_size = max(7, round(size * self.factor))
            if self.fonts[name].cget('size') != target_size:
                self.fonts[name].configure(size=target_size)
        f = self.fonts
        shape_key = (self.mode, self.dpi)
        if shape_key != self._applied_shape_key or not self.elements_ready:
            if shape_key not in self._shape_cache:
                self._shape_cache[shape_key] = self._shapes()
            shapes = self._shape_cache[shape_key]
            images = {name: self.image(name, im) for name, im in shapes.items()}
            if not self.elements_ready:
                self._create_elements(images)
                self.elements_ready = True
            self.paint_icons()
            self._applied_shape_key = shape_key
        flat = dict(bordercolor=c['surface'], lightcolor=c['surface'], darkcolor=c['surface'])
        s.configure('.', background=c['surface'], foreground=c['text'], font=f['body'], troughcolor=c['surface'],
                    focuscolor=c['accent'], selectbackground=c['accent_soft'], selectforeground=c['text'],
                    insertcolor=c['text'], **flat)
        # Containers
        s.configure('TFrame', background=c['surface'])
        for name, color in (('Canvas', 'canvas'), ('Preview', 'canvas'), ('Subtle', 'subtle'), ('Sidebar', 'sidebar'),
                            ('Divider', 'border'), ('SidebarDivider', 'sidebar_active')):
            s.configure(f'{name}.TFrame', background=c[color])
        s.configure('Card.TFrame', background=c['canvas'])
        s.configure('FloatPill.TFrame', background=c['canvas'])
        s.configure('Track.TFrame', background=c['canvas'])
        s.configure('CardTrack.TFrame', background=c['surface'])
        s.configure('ListField.TFrame', background=c['surface'])
        s.configure('Tile.TFrame', background=c['surface'])
        for badge_key, bg_key, fg_key in (('BadgeOk', 'success_soft', 'success'),
                                          ('BadgeWarn', 'warning_soft', 'warning'),
                                          ('BadgeErr', 'danger_soft', 'danger'),
                                          ('BadgeInfo', 'accent_soft', 'accent')):
            s.configure(f'{badge_key}.TFrame', background=c['surface'])
            s.configure(f'{badge_key}.TLabel', background=c[bg_key], foreground=c[fg_key], font=f['bold'])
            s.configure(f'{badge_key}Sub.TLabel', background=c[bg_key], foreground=c['text'], font=f['small'])
        # Labels
        s.configure('TLabel', background=c['surface'], foreground=c['text'])
        s.configure('Mono.TLabel', background=c['surface'], foreground=c['text'], font=f['mono'])
        s.configure('MonoSmall.TLabel', background=c['surface'], foreground=c['muted'], font=f['mono_small'])
        s.configure('Title.TLabel', background=c['canvas'], foreground=c['text'], font=f['h1'])
        s.configure('Sub.TLabel', background=c['canvas'], foreground=c['muted'], font=f['small'])
        s.configure('H2.TLabel', font=f['h2'])
        s.configure('Section.TLabel', font=f['section'], foreground=c['text'])
        s.configure('Muted.TLabel', foreground=c['muted'])
        s.configure('Hint.TLabel', foreground=c['muted'], font=f['small'])
        s.configure('Subtle.TLabel', background=c['subtle'], foreground=c['muted'], font=f['small'])
        s.configure('Preview.TLabel', background=c['canvas'], foreground=c['muted'], font=f['small'])
        s.configure('PreviewEmpty.TLabel', background=c['canvas'], foreground=c['faint'], font=f['h2'])
        s.configure('Brand.TLabel', background=c['sidebar'], foreground=c['sidebar_title'], font=f['brand'])
        s.configure('SidebarMuted.TLabel', background=c['sidebar'], foreground=c['sidebar_muted'], font=f['caps'])
        s.configure('Status.TLabel', background=c['canvas'], foreground=c['muted'], font=f['small'], padding=(px(6), px(4)))
        for kind, color in (('Dot', c['faint']), ('DotOk', c['success']), ('DotError', c['danger']), ('DotBusy', c['accent'])):
            s.configure(f'{kind}.TLabel', background=c['canvas'], foreground=color, font=f['small'], padding=(px(18), px(4), 0, px(4)))
        for kind in ('ok', 'error', 'busy'):
            s.configure(f'Status{kind.title()}.TLabel', background=c['canvas'], foreground=c['text'], font=f['small'], padding=(px(6), px(4)))
        # Buttons: the image is the body; 'background' is the colour around its rounded corners.
        base = dict(relief='flat', focusthickness=0, anchor='center', padding=(px(12), px(6)))
        for style, bg, fg in (('TButton', 'surface', 'text'), ('Compact.TButton', 'surface', 'text'),
                              ('Head.TButton', 'canvas', 'text'), ('Accent.TButton', 'surface', 'primary_text'),
                              ('HeadAccent.TButton', 'canvas', 'primary_text'),
                              ('SoftAccent.TButton', 'surface', 'accent'),
                              ('Ghost.TButton', 'surface', 'muted'),
                              ('PreviewTool.TButton', 'canvas', 'muted'),
                              ('PillTool.TButton', 'surface', 'muted'),
                              ('PillActive.TButton', 'surface', 'accent'),
                              ('Seg.TButton', 'track', 'muted'),
                              ('SegActive.TButton', 'track', 'text'), ('PreviewSeg.TButton', 'track', 'muted'),
                              ('PreviewSegActive.TButton', 'track', 'text')):
            s.configure(style, background=c[bg], foreground=c[fg], **base)
            s.map(style, foreground=[('disabled', c['faint'])] + ([('active', c['text'])] if fg == 'muted' else []),
                  background=[('active', c[bg])])
        s.configure('Compact.TButton', padding=(px(6), px(5)))
        for style in ('Accent.TButton', 'HeadAccent.TButton', 'SoftAccent.TButton', 'SegActive.TButton',
                      'PreviewSegActive.TButton', 'PillActive.TButton'):
            s.configure(style, font=f['bold'])
        for style in ('Seg.TButton', 'SegActive.TButton', 'PreviewSeg.TButton', 'PreviewSegActive.TButton',
                      'PreviewTool.TButton', 'Ghost.TButton'):
            s.configure(style, padding=(px(10), px(5)))
        for style in ('PillTool.TButton', 'PillActive.TButton'):
            s.configure(style, padding=(px(9), px(4)), font=f['small'] if style == 'PillTool.TButton' else f['bold'])
        s.configure('Link.TButton', background=c['surface'], foreground=c['accent'], padding=(px(2), px(2)), relief='flat')
        s.map('Link.TButton', background=[('active', c['surface'])], foreground=[('active', c['accent_hover'])])
        for style, fg, fnt in (('Nav.TButton', c['sidebar_text'], f['nav']),
                               ('NavActive.TButton', c['sidebar_title'], f['bold'])):
            s.configure(style, background=c['sidebar'], foreground=fg, anchor='w', padding=(px(13), px(9)), font=fnt, relief='flat')
            s.map(style, background=[('active', c['sidebar'])], foreground=[('active', c['sidebar_title'])])
        for style, fg in (('NavIcon.TButton', c['sidebar_text']), ('NavIconActive.TButton', c['sidebar_title'])):
            s.configure(style, background=c['sidebar'], foreground=fg, anchor='center', padding=(px(11), px(9)), relief='flat')
            s.map(style, background=[('active', c['sidebar'])])
        s.configure('SideToggle.TButton', background=c['sidebar'], foreground=c['sidebar_muted'], anchor='center', padding=(px(7), px(7)), relief='flat')
        s.map('SideToggle.TButton', background=[('active', c['sidebar'])], foreground=[('active', c['sidebar_title'])])
        s.configure('Tooltip.TLabel', background=c['text'], foreground=c['canvas'], font=f['small'], padding=(px(10), px(5)))
        s.configure('SidebarSmall.TButton', background=c['sidebar'], foreground=c['sidebar_text'], padding=(px(10), px(6)), font=f['small'])
        s.map('SidebarSmall.TButton', background=[('active', c['sidebar'])], foreground=[('active', c['sidebar_title'])])
        # Fields
        for name in ('TEntry', 'Invalid.TEntry', 'TCombobox', 'TSpinbox', 'Invalid.TSpinbox'):
            s.configure(name, background=c['surface'], fieldbackground=c['field'], foreground=c['text'], insertcolor=c['text'],
                        padding=(px(10), px(6)), insertwidth=max(1, d(1)))
            s.map(name, foreground=[('disabled', c['faint']), ('readonly', c['text'])], background=[('readonly', c['surface'])],
                  fieldbackground=[('readonly', c['field'])],
                  selectbackground=[('readonly', c['field']), ('!disabled', c['accent_soft'])],
                  selectforeground=[('!disabled', c['text'])])
        for spin_name in ('TSpinbox', 'Invalid.TSpinbox'):
            s.configure(spin_name, arrowcolor=c['muted'], arrowsize=px(9), bordercolor=c['field'], lightcolor=c['field'], darkcolor=c['field'])
            s.map(spin_name, background=[('active', c['field']), ('!disabled', c['field'])])
        s.configure('Sidebar.TCombobox', background=c['sidebar'], foreground=c['sidebar_text'], fieldbackground=c['sidebar_hover'],
                    padding=(px(9), px(4)))
        s.map('Sidebar.TCombobox', foreground=[('readonly', c['sidebar_text'])], fieldbackground=[('readonly', c['sidebar_hover'])],
              background=[('readonly', c['sidebar'])], selectbackground=[('readonly', c['sidebar_hover'])],
              selectforeground=[('readonly', c['sidebar_text'])])
        self.root.option_add('*TCombobox*Listbox.background', c['surface'])
        self.root.option_add('*TCombobox*Listbox.foreground', c['text'])
        self.root.option_add('*TCombobox*Listbox.selectBackground', c['accent_soft'])
        self.root.option_add('*TCombobox*Listbox.selectForeground', c['text'])
        self.root.option_add('*TCombobox*Listbox.font', f['body'])
        self.root.option_add('*TCombobox*Listbox.borderWidth', 0)
        self.root.option_add('*TCombobox*Listbox.relief', 'flat')
        for name in ('TCheckbutton', 'TRadiobutton', 'Switch.TCheckbutton'):
            s.configure(name, background=c['surface'], foreground=c['text'], padding=(0, px(3)), indicatormargin=0)
            s.map(name, background=[('active', c['surface'])], foreground=[('disabled', c['faint'])])
        # Lists
        s.configure('Treeview', background=c['surface'], fieldbackground=c['surface'], foreground=c['text'],
                    rowheight=px(30), borderwidth=0, relief='flat', font=f['body'], padding=0)
        s.map('Treeview', background=[('selected', c['accent_soft'])], foreground=[('selected', c['text'])])
        s.configure('Treeview.Heading', background=c['surface'], foreground=c['muted'], relief='flat', font=f['caps'],
                    padding=(px(5), px(6)), bordercolor=c['surface'], lightcolor=c['surface'], darkcolor=c['surface'])
        s.map('Treeview.Heading', background=[('active', c['subtle'])])
        # Scrollbars, separators, progress
        for prefix, trough in (('', 'surface'), ('Page.', 'canvas')):
            s.configure(f'{prefix}Vertical.TScrollbar', troughcolor=c[trough], background=c[trough], bordercolor=c[trough],
                        lightcolor=c[trough], darkcolor=c[trough], gripcount=0, relief='flat', width=d(8))
            s.configure(f'{prefix}Horizontal.TScrollbar', troughcolor=c[trough], background=c[trough], bordercolor=c[trough],
                        lightcolor=c[trough], darkcolor=c[trough], gripcount=0, relief='flat', width=d(8))
        s.configure('TSeparator', background=c['border'])
        s.configure('Horizontal.TProgressbar', troughcolor=c['border'], background=c['accent'], bordercolor=c['border'],
                    lightcolor=c['accent'], darkcolor=c['accent'], thickness=px(4))
        self.root.configure(background=c['canvas'])
        self.sync_window_chrome(self.root)
        for callback in list(self.listeners):
            bound = getattr(callback, '__self__', None)
            if isinstance(bound, tk.Misc):
                try:
                    exists = bool(bound.winfo_exists())
                except tk.TclError:
                    exists = False
                if not exists:
                    try:
                        self.listeners.remove(callback)
                    except ValueError:
                        pass
                    continue
            try:
                callback()
            except tk.TclError:
                try:
                    self.listeners.remove(callback)
                except ValueError:
                    pass

    def sync_window_chrome(self, window):
        """Match native Windows 10/11 or macOS Aqua title-bar colour to the active light/dark theme."""
        if window is None or not window.winfo_exists():
            return
        if sys.platform == 'darwin':
            if not window.winfo_ismapped():
                return
            try:
                window.update_idletasks()
                appearance = 'darkaqua' if self.mode == 'dark' else 'aqua'
                window.tk.call('::tk::unsupported::MacWindowStyle', 'appearance', str(window), appearance)
            except tk.TclError:
                pass
            return
        if sys.platform != 'win32':
            return
        try:
            import ctypes
            user32, dwmapi = _win32_chrome_dlls()
            wid = int(window.winfo_id())
            hwnd = user32.GetParent(wid) or wid
            dark = ctypes.c_int(1 if self.mode == 'dark' else 0)
            if dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark)) != 0:
                dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark), ctypes.sizeof(dark))
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
        except Exception:
            pass

    # ---------- small line icons ----------
    def paint_icons(self):
        size = self.d(16)
        for name in ('home', 'pan', 'zoom', 'minus', 'plus', 'fit', 'gear', 'upload', 'up', 'down', 'trash',
                     'copy', 'refresh', 'more', 'undo', 'redo', 'sun', 'moon', 'help', 'keyboard', 'folder'):
            self.image(f'icon.{name}', self.draw_icon(name, size, self.c['muted']))
        for name in ('sun', 'moon', 'gear', 'help', 'keyboard'):
            self.image(f'icon.side.{name}', self.draw_icon(name, self.d(16), self.c['sidebar_text']))
        self.image('icon.help.faint', self.draw_icon('help', self.d(14), self.c['faint']))
        self.image('icon.upload.muted', self.draw_icon('upload', self.d(22), self.c['muted']))
        self.image('icon.upload.accent', self.draw_icon('upload', self.d(22), self.c['accent']))
        for name in ('collapse', 'expand'):
            self.image(f'icon.side.{name}', self.draw_icon(name, self.d(16), self.c['sidebar_muted']))
        # Pure monochrome 1.5px vector line icons for sidebar tools and empty-state badges.
        nav_sz = self.d(18)
        empty_sz = self.d(26)
        for tool in ('xrd', 'rietveld', 'tem', 'uvvis', 'nmr', 'gcms', 'csvplot'):
            self.image(f'icon.nav.{tool}', self.draw_icon(f'tool.{tool}', nav_sz, self.c['sidebar_muted']))
            self.image(f'icon.nav.{tool}.active', self.draw_icon(f'tool.{tool}', nav_sz, self.c['sidebar_title']))
            self.image(f'icon.empty.{tool}', self.draw_icon(f'tool.{tool}', empty_sz, self.c['muted']))

    def icon(self, name):
        return self.images[f'icon.{name}']

    @staticmethod
    def draw_icon(name, size, color):
        s = size * SS
        im = Image.new('RGBA', (s, s), (0, 0, 0, 0))
        g = ImageDraw.Draw(im)
        w = max(SS, round(s * 0.085))
        col = rgba(color)
        if name == 'home':
            g.line([(s * .16, s * .5), (s * .5, s * .19), (s * .84, s * .5)], fill=col, width=w, joint='curve')
            g.line([(s * .28, s * .42), (s * .28, s * .81), (s * .72, s * .81), (s * .72, s * .42)], fill=col, width=w, joint='curve')
        elif name == 'pan':
            for (x0, y0, x1, y1) in ((.5, .14, .5, .86), (.14, .5, .86, .5)):
                g.line([(s * x0, s * y0), (s * x1, s * y1)], fill=col, width=w)
            for tip, a, b in (((.5, .12), (.39, .24), (.61, .24)), ((.5, .88), (.39, .76), (.61, .76)),
                              ((.12, .5), (.24, .39), (.24, .61)), ((.88, .5), (.76, .39), (.76, .61))):
                g.line([(s * a[0], s * a[1]), (s * tip[0], s * tip[1]), (s * b[0], s * b[1])], fill=col, width=w, joint='curve')
        elif name == 'zoom':
            g.ellipse((s * .15, s * .15, s * .63, s * .63), outline=col, width=w)
            g.line([(s * .57, s * .57), (s * .85, s * .85)], fill=col, width=round(w * 1.2))
        elif name in ('minus', 'plus'):
            g.line([(s * .22, s * .5), (s * .78, s * .5)], fill=col, width=w)
            if name == 'plus':
                g.line([(s * .5, s * .22), (s * .5, s * .78)], fill=col, width=w)
        elif name == 'gear':
            g.ellipse((s * .35, s * .35, s * .65, s * .65), outline=col, width=w)
            g.ellipse((s * .22, s * .22, s * .78, s * .78), outline=col, width=max(SS, round(w * 0.78)))
            for i in range(8):
                ang = i * math.pi / 4
                r0, r1 = s * .27, s * .42
                g.line([(s * .5 + r0 * math.cos(ang), s * .5 + r0 * math.sin(ang)),
                        (s * .5 + r1 * math.cos(ang), s * .5 + r1 * math.sin(ang))], fill=col, width=round(w * 1.15))
        elif name in ('collapse', 'expand'):
            sign = -1 if name == 'collapse' else 1
            for dx in (-.11, .11):
                cx = s * (.5 + dx)
                g.line([(cx - sign * s * .1, s * .3), (cx + sign * s * .1, s * .5), (cx - sign * s * .1, s * .7)],
                       fill=col, width=w, joint='curve')
        elif name == 'fit':
            for (ax, ay), (dx, dy) in (((.16, .16), (1, 1)), ((.84, .16), (-1, 1)), ((.16, .84), (1, -1)), ((.84, .84), (-1, -1))):
                g.line([(s * ax, s * (ay + dy * .24)), (s * ax, s * ay), (s * (ax + dx * .24), s * ay)], fill=col, width=w, joint='curve')
        elif name == 'upload':
            g.line([(s * .18, s * .62), (s * .18, s * .82), (s * .82, s * .82), (s * .82, s * .62)], fill=col, width=w, joint='curve')
            g.line([(s * .5, s * .64), (s * .5, s * .18)], fill=col, width=w)
            g.line([(s * .31, s * .37), (s * .5, s * .18), (s * .69, s * .37)], fill=col, width=w, joint='curve')
        elif name in ('up', 'down'):
            tip_y = .20 if name == 'up' else .80
            arm_y = .40 if name == 'up' else .60
            g.line([(s * .5, s * .20), (s * .5, s * .80)], fill=col, width=w)
            g.line([(s * .28, s * arm_y), (s * .5, s * tip_y), (s * .72, s * arm_y)], fill=col, width=w, joint='curve')
        elif name == 'trash':
            g.line([(s * .20, s * .27), (s * .80, s * .27)], fill=col, width=w)
            g.line([(s * .38, s * .27), (s * .38, s * .16), (s * .62, s * .16), (s * .62, s * .27)], fill=col, width=w, joint='curve')
            g.line([(s * .28, s * .27), (s * .32, s * .84), (s * .68, s * .84), (s * .72, s * .27)], fill=col, width=w, joint='curve')
        elif name == 'copy':
            rad = round(s * .09)
            g.rounded_rectangle((s * .34, s * .34, s * .84, s * .84), rad, outline=col, width=w)
            g.line([(s * .66, s * .30), (s * .66, s * .18), (s * .18, s * .18), (s * .18, s * .66), (s * .30, s * .66)],
                   fill=col, width=w, joint='curve')
        elif name == 'refresh':
            g.arc((s * .18, s * .18, s * .82, s * .82), 35, 325, fill=col, width=w)
            g.line([(s * .66, s * .18), (s * .82, s * .32), (s * .64, s * .38)], fill=col, width=w, joint='curve')
        elif name == 'more':
            dr = s * .07
            for cx in (.24, .50, .76):
                g.ellipse((s * cx - dr, s * .5 - dr, s * cx + dr, s * .5 + dr), fill=col)
        elif name in ('undo', 'redo'):
            flip = name == 'redo'
            fx = (lambda v: 1.0 - v) if flip else (lambda v: v)
            pts = [(s * fx(x), s * y) for x, y in ((.22, .42), (.60, .42), (.74, .47), (.80, .59), (.75, .72), (.62, .77), (.42, .77))]
            g.line(pts, fill=col, width=w, joint='curve')
            g.line([(s * fx(.38), s * .26), (s * fx(.20), s * .42), (s * fx(.38), s * .58)], fill=col, width=w, joint='curve')
        elif name == 'sun':
            g.ellipse((s * .32, s * .32, s * .68, s * .68), outline=col, width=w)
            for i in range(8):
                ang = i * math.pi / 4
                g.line([(s * (.5 + .29 * math.cos(ang)), s * (.5 + .29 * math.sin(ang))),
                        (s * (.5 + .41 * math.cos(ang)), s * (.5 + .41 * math.sin(ang)))], fill=col, width=w)
        elif name == 'moon':
            # Clean crescent via mask subtraction
            mask = Image.new('L', (s, s), 0)
            mg = ImageDraw.Draw(mask)
            mg.ellipse((s * .17, s * .17, s * .83, s * .83), fill=255)
            mg.ellipse((s * .35, s * .10, s * .94, s * .69), fill=0)
            inner = Image.new('L', (s, s), 0)
            ig = ImageDraw.Draw(inner)
            ig.ellipse((s * .17 + w, s * .17 + w, s * .83 - w, s * .83 - w), fill=255)
            ig.ellipse((s * .35 - w * .85, s * .10 - w * .85, s * .94 + w * .85, s * .69 + w * .85), fill=0)
            from PIL import ImageChops
            ring = ImageChops.subtract(mask, inner)
            layer = Image.new('RGBA', (s, s), (*col[:3], 0))
            layer.putalpha(ImageChops.multiply(ring, Image.new('L', (s, s), col[3])))
            im = Image.alpha_composite(im, layer)
        elif name == 'help':
            g.ellipse((s * .14, s * .14, s * .86, s * .86), outline=col, width=w)
            g.arc((s * .37, s * .28, s * .63, s * .52), 190, 30, fill=col, width=w)
            g.line([(s * .59, s * .47), (s * .50, s * .55), (s * .50, s * .60)], fill=col, width=w, joint='curve')
            dr = s * .048
            g.ellipse((s * .5 - dr, s * .71 - dr, s * .5 + dr, s * .71 + dr), fill=col)
        elif name == 'keyboard':
            g.rounded_rectangle((s * .12, s * .25, s * .88, s * .75), round(s * .10), outline=col, width=w)
            dr = s * .038
            for ry in (.41, .52):
                for rx in (.27, .42, .58, .73):
                    g.ellipse((s * rx - dr, s * ry - dr, s * rx + dr, s * ry + dr), fill=col)
            g.line([(s * .32, s * .63), (s * .68, s * .63)], fill=col, width=max(SS, round(w * .85)))
        elif name == 'folder':
            g.line([(s * .14, s * .28), (s * .38, s * .28), (s * .47, s * .38), (s * .86, s * .38),
                    (s * .86, s * .78), (s * .14, s * .78), (s * .14, s * .28)], fill=col, width=w, joint='curve')
        elif name == 'tool.xrd':
            # Minimal stacked powder diffraction patterns
            g.line([(s * .12, s * .50), (s * .28, s * .50), (s * .35, s * .17), (s * .42, s * .50),
                    (s * .58, s * .50), (s * .64, s * .30), (s * .70, s * .50), (s * .88, s * .50)],
                   fill=col, width=w, joint='curve')
            g.line([(s * .12, s * .80), (s * .88, s * .80)], fill=col, width=max(SS, round(w * .85)))
            for rx, top in ((.35, .60), (.52, .67), (.64, .63), (.77, .70)):
                g.line([(s * rx, s * .80), (s * rx, s * top)], fill=col, width=w)
        elif name == 'tool.rietveld':
            # Minimalist isometric crystal unit cell (hexagonal outline + inner lattice axes)
            cx, cy, rad = s * .50, s * .50, s * .37
            pts = [(cx + rad * math.cos(math.radians(-90 + 60 * i)),
                    cy + rad * math.sin(math.radians(-90 + 60 * i))) for i in range(6)]
            g.polygon(pts, outline=col, width=w)
            for idx in (1, 3, 5):
                g.line([(cx, cy), pts[idx]], fill=col, width=max(SS, round(w * .82)))
            dr = s * .065
            g.ellipse((cx - dr, cy - dr, cx + dr, cy + dr), fill=col)
        elif name == 'tool.tem':
            # Nanoparticles + crisp scale bar
            g.ellipse((s * .18, s * .20, s * .48, s * .50), outline=col, width=w)
            g.ellipse((s * .52, s * .18, s * .74, s * .40), outline=col, width=w)
            g.ellipse((s * .44, s * .40, s * .66, s * .62), outline=col, width=w)
            g.line([(s * .18, s * .78), (s * .82, s * .78)], fill=col, width=round(w * 1.15))
            g.line([(s * .18, s * .70), (s * .18, s * .86)], fill=col, width=max(SS, round(w * .85)))
            g.line([(s * .82, s * .70), (s * .82, s * .86)], fill=col, width=max(SS, round(w * .85)))
        elif name == 'tool.uvvis':
            # Two smooth overlapping absorption bands
            c1, c2 = [], []
            for k in range(29):
                t = k / 28
                x = s * (.12 + .76 * t)
                y1 = s * (.79 - .56 * math.exp(-((t - .34) / .16) ** 2))
                y2 = s * (.79 - .44 * math.exp(-((t - .68) / .18) ** 2))
                c1.append((x, y1))
                c2.append((x, y2))
            g.line(c1, fill=col, width=w, joint='curve')
            g.line(c2, fill=col, width=max(SS, round(w * .82)), joint='curve')
            g.line([(s * .12, s * .80), (s * .88, s * .80)], fill=col, width=max(SS, round(w * .72)))
        elif name == 'tool.nmr':
            # Sharp multiplet peaks (triplet + singlet) with baseline
            pts = [(.10, .74), (.25, .74), (.29, .46), (.33, .74), (.38, .22), (.43, .74),
                   (.47, .46), (.51, .74), (.67, .74), (.72, .30), (.77, .74), (.90, .74)]
            g.line([(s * x, s * y) for x, y in pts], fill=col, width=w, joint='curve')
            for rx in (.20, .50, .80):
                g.line([(s * rx, s * .74), (s * rx, s * .83)], fill=col, width=max(SS, round(w * .75)))
        elif name == 'tool.gcms':
            # Open L-axis with sharp chromatographic peaks
            g.line([(s * .16, s * .18), (s * .16, s * .80), (s * .88, s * .80)], fill=col, width=max(SS, round(w * .90)), joint='curve')
            pts = [(.18, .76), (.28, .76), (.33, .42), (.38, .76), (.48, .76), (.53, .22),
                   (.58, .76), (.67, .76), (.72, .50), (.77, .76), (.86, .76)]
            g.line([(s * x, s * y) for x, y in pts], fill=col, width=w, joint='curve')
        elif name == 'tool.csvplot':
            # Clean XY axes with multi-point line/scatter data curve
            g.line([(s * .16, s * .18), (s * .16, s * .82), (s * .86, s * .82)], fill=col, width=max(SS, round(w * .88)), joint='curve')
            pts = [(.24, .68), (.43, .46), (.61, .56), (.80, .28)]
            g.line([(s * x, s * y) for x, y in pts], fill=col, width=max(SS, round(w * .88)), joint='curve')
            dr = s * .065
            for rx, ry in pts:
                g.ellipse((s * rx - dr, s * ry - dr, s * rx + dr, s * ry + dr), fill=col)
        return im.resize((size, size), Image.Resampling.LANCZOS)

    def paper_shadow(self, w, h):
        """Soft gallery sheet elevation behind a w×h figure, pre-composited onto the canvas colour."""
        m = max(6, self.d(12))
        blur = 2.6 * self.dpi
        dy = 1.2 * self.dpi
        edge = self.c['border'] if self.mode == 'light' else self.c['strong_border']
        sheet = rounded((w + 2 * m, h + 2 * m), max(1, self.d(2)), self.c['surface'], edge, max(1, self.d(1)),
                        shadow=(self.c['paper_shadow'], blur, dy), inset=m - 1)
        return self.flat(sheet, 'canvas'), m

    def contrast(self, color, background='#ffffff'):
        """WCAG contrast ratio between two colors (1 = identical, 21 = black on white)."""
        def luminance(value):
            channels = [v / 65535 for v in self.root.winfo_rgb(value)]
            channels = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
            return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
        try:
            a, b = luminance(color), luminance(background)
        except tk.TclError:
            return 21.0
        return (max(a, b) + 0.05) / (min(a, b) + 0.05)

    def color_chip(self, color, faded=False, kind='sample'):
        """Curve-color chip for lists (or a 3-stick badge when kind='card')."""
        try:
            rgb = tuple(v // 257 for v in self.root.winfo_rgb(color))
        except tk.TclError:
            rgb = (128, 128, 128)
        name = f'chip.{kind}.{rgb}.{faded}.{self.mode}'
        if name in self.images:
            if name in self._chip_lru:
                self._chip_lru.move_to_end(name)
            return self.images[name]
        w, h, ring = self.d(24), self.d(14), max(1, round(1.5 * self.dpi))
        alpha = 90 if faded else 255
        if kind == 'card':
            bg = rgba(self.c['subtle'], alpha)
            bd = rgba(self.c['strong_border'], alpha)
            chip = rounded((w, h), self.d(4), bg, bd, 1)
            stick_im = Image.new('RGBA', (w * SS, h * SS), (0, 0, 0, 0))
            g = ImageDraw.Draw(stick_im)
            ink = (*rgba(self.c['text'])[:3], alpha)
            sw = max(SS, round(w * SS * 0.08))
            by = round(h * SS * 0.80)
            for rx, top in ((0.28, 0.44), (0.50, 0.18), (0.72, 0.34)):
                x = round(w * SS * rx)
                g.line([(x, by), (x, round(h * SS * top))], fill=ink, width=sw)
            g.line([(round(w * SS * 0.18), by), (round(w * SS * 0.82), by)], fill=ink, width=max(2, sw // 2))
            chip.alpha_composite(stick_im.resize((w, h), Image.Resampling.LANCZOS))
        else:
            if self.mode == 'dark':
                lum = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255
                halo = (255, 255, 255, 130 if lum < 0.14 else 58)
            else:
                halo = (0, 0, 0, 34)
            ring_px = max(1, round(1.0 * self.dpi))
            chip = rounded((w, h), self.d(4), (*rgb, alpha), (*halo[:3], round(halo[3] * alpha / 255)), ring_px)
        pad = Image.new('RGBA', (w + self.d(6), h), (0, 0, 0, 0))
        pad.alpha_composite(chip, (self.d(6), 0))
        self.images[name] = ImageTk.PhotoImage(pad, master=self.root)
        self._chip_lru[name] = None
        while len(self._chip_lru) > _COLOR_CHIP_CACHE_LIMIT:
            old, _ = self._chip_lru.popitem(last=False)
            self.images.pop(old, None)
        return self.images[name]

    # ---------- plain tk widgets ----------
    def paint_listbox(self, widget):
        c = self.c
        widget.configure(background=c['surface'], foreground=c['text'], selectbackground=c['accent_soft'],
                         selectforeground=c['text'], highlightthickness=0, borderwidth=0,
                         activestyle='none', font=self.fonts['body'])

    def readable(self, color):
        """Display version of a data color with enough contrast on the list background (data is unchanged)."""
        try:
            r, g, b = (v / 65535 for v in self.root.winfo_rgb(color))
            br, bg, bb = (v / 65535 for v in self.root.winfo_rgb(self.c['surface']))
        except tk.TclError:
            return self.c['text']

        def luminance(r, g, b):
            f = lambda v: v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
            return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
        target = 1.0 if self.mode == 'dark' else 0.0
        mixed = [r, g, b]
        for step in range(11):
            t = step / 10
            mixed = [v + (target - v) * t for v in (r, g, b)]
            a, b2 = luminance(*mixed), luminance(br, bg, bb)
            if (max(a, b2) + 0.05) / (min(a, b2) + 0.05) >= 4.0:
                break
        return '#%02x%02x%02x' % tuple(round(v * 255) for v in mixed)

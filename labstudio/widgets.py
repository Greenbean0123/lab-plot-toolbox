"""Reusable building blocks shared by all four tools.

Visual structure: views sit on a soft 'canvas' colour; settings are grouped in white rounded cards
(section()); previews float on the canvas, figures on a bordered sheet of paper (fit_figure()).
"""
import io
import math
import os
import subprocess
import sys
import tempfile
import tkinter as tk
from pathlib import Path
from tkinter import ttk, colorchooser
from uuid import uuid4

from PIL import Image, ImageTk

from . import paths
from .i18n import T


def write_csv_atomic(path, text):
    path = Path(path)
    writer = getattr(paths, 'atomic_write_text', None)
    if writer is not None:
        writer(path, text, encoding='utf-8-sig')
        return
    temporary = path.with_name(f'.labstudio-csv-{uuid4().hex}')
    stream = temporary.open('xb')
    try:
        with stream:
            stream.write(text.encode('utf-8-sig'))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def copy_plot_image(view, content):
    dpi = 300
    with io.BytesIO() as png:
        if isinstance(content, Image.Image):
            content.save(png, format='PNG', dpi=(dpi, dpi))
        else:
            width, height = content.get_size_inches() * dpi
            if width * height > 100_000_000:
                raise ValueError(T('导出图片超过 1 亿像素，请减小尺寸或 DPI。'))
            content.savefig(png, format='png', dpi=dpi, facecolor='white')
        if sys.platform == 'win32':
            png.seek(0)
            with Image.open(png) as image, io.BytesIO() as dib:
                image.convert('RGB').save(dib, format='DIB', dpi=(dpi, dpi))
                _copy_dib(view.winfo_toplevel().winfo_id(), dib.getvalue())
        elif sys.platform == 'darwin':
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'plot.png'
                path.write_bytes(png.getvalue())
                subprocess.run(
                    ['osascript', '-e', 'on run argv',
                     '-e', 'set the clipboard to (read (POSIX file (item 1 of argv)) as «class PNGf»)',
                     '-e', 'end run', str(path)],
                    check=True, capture_output=True, timeout=10)
        else:
            view.clipboard_clear()
            view.clipboard_append(png.getvalue(), type='image/png')
    view.app.status(T('图片已复制到剪贴板'), 'ok')


def _copy_dib(hwnd, dib):
    import ctypes as ct
    from ctypes import wintypes as win

    user = ct.WinDLL('user32', use_last_error=True)
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    user.OpenClipboard.argtypes, user.OpenClipboard.restype = (win.HWND,), win.BOOL
    user.EmptyClipboard.argtypes, user.EmptyClipboard.restype = (), win.BOOL
    user.SetClipboardData.argtypes, user.SetClipboardData.restype = (win.UINT, win.HANDLE), win.HANDLE
    user.CloseClipboard.argtypes, user.CloseClipboard.restype = (), win.BOOL
    kernel.GlobalAlloc.argtypes, kernel.GlobalAlloc.restype = (win.UINT, ct.c_size_t), win.HGLOBAL
    kernel.GlobalFree.argtypes, kernel.GlobalFree.restype = (win.HGLOBAL,), win.HGLOBAL
    kernel.GlobalLock.argtypes, kernel.GlobalLock.restype = (win.HGLOBAL,), ct.c_void_p
    kernel.GlobalUnlock.argtypes, kernel.GlobalUnlock.restype = (win.HGLOBAL,), win.BOOL

    memory = kernel.GlobalAlloc(0x0002, len(dib))  # GMEM_MOVEABLE
    if not memory:
        raise ct.WinError(ct.get_last_error())
    try:
        pointer = kernel.GlobalLock(memory)
        if not pointer:
            raise ct.WinError(ct.get_last_error())
        try:
            ct.memmove(pointer, dib, len(dib))
        finally:
            kernel.GlobalUnlock(memory)
        if not user.OpenClipboard(hwnd):
            raise ct.WinError(ct.get_last_error())
        try:
            if not user.EmptyClipboard() or not user.SetClipboardData(8, memory):  # CF_DIB
                raise ct.WinError(ct.get_last_error())
            memory = None  # the clipboard owns the handle after SetClipboardData succeeds
        finally:
            user.CloseClipboard()
    finally:
        if memory:
            kernel.GlobalFree(memory)


class ScrollPanel(ttk.Frame):
    """Vertical scrolling container. Mouse-wheel routing is installed once by the shell."""

    def __init__(self, parent, theme, padding=(11, 6, 9, 20)):
        super().__init__(parent, style='Canvas.TFrame')
        self.theme = theme
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.bar = ttk.Scrollbar(self, orient='vertical', command=self.canvas.yview, style='Page.Vertical.TScrollbar')
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side='left', fill='both', expand=True)
        self.body = ttk.Frame(self.canvas, padding=theme.pad(*padding), style='Canvas.TFrame')
        self.window = self.canvas.create_window(0, 0, anchor='nw', window=self.body)
        self.body.bind('<Configure>', lambda e: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>', lambda e: self.canvas.itemconfigure(self.window, width=e.width))
        self._remainder = 0.0
        theme.subscribe(self.paint)
        self.paint()

    def _on_scroll(self, first, last):
        # Hide the scrollbar entirely when everything fits.
        if float(first) <= 0 and float(last) >= 1:
            self.bar.pack_forget()
        elif not self.bar.winfo_ismapped():
            self.bar.pack(side='right', fill='y', before=self.canvas, padx=(0, self.theme.d(3)))
        self.bar.set(first, last)

    def paint(self):
        self.canvas.configure(background=self.theme.c['canvas'])

    def wheel(self, event):
        if self.body.winfo_reqheight() <= self.canvas.winfo_height():
            return
        if getattr(event, 'num', None) in (4, 5):
            steps = -1 if event.num == 4 else 1
        else:
            self._remainder -= event.delta / (1 if sys.platform == 'darwin' else 120)
            steps = math.trunc(self._remainder)
            self._remainder -= steps
        if steps:
            self.canvas.yview_scroll(steps * 2, 'units')

    def scroll_to_top(self):
        self.canvas.yview_moveto(0)


def install_wheel_router(root):
    """Scroll whichever ScrollPanel is under the pointer; never let the wheel change a dropdown value."""
    def route(event):
        widget = root.winfo_containing(event.x_root, event.y_root)
        if widget is None:
            return
        if isinstance(widget, (tk.Listbox, tk.Text)) or widget.winfo_class() == 'Treeview':
            return  # These scroll themselves.
        while widget is not None:
            if isinstance(widget, ScrollPanel):
                widget.wheel(event)
                return 'break'
            handler = getattr(widget, 'wheel_handler', None)
            if handler is not None:
                return handler(event)
            widget = getattr(widget, 'master', None)

    def route_and_stop(event):
        route(event)
        return 'break'

    for sequence in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
        root.bind_all(sequence, route)
        for cls in ('TCombobox', 'TSpinbox', 'Invalid.TSpinbox'):
            root.bind_class(cls, sequence, route_and_stop)


class Segmented(ttk.Frame):
    """Tab switcher drawn on a canvas: a white pill marks the selected tab; keyboard Left/Right supported.

    Pages are stacked in one grid cell and only raised on switch, so a switch never re-lays out or
    redraws page content.
    """
    DURATION = 160

    def __init__(self, parent, theme, on_change=None):
        super().__init__(parent, style='Canvas.TFrame')
        self.theme, self.on_change = theme, on_change
        self.titles, self.pages, self.items = [], [], []
        self.current, self.hover = None, None
        self.pill_x, self._anim, self._images = 0.0, None, {}
        self._geom_key = None
        self._focused = False
        d = theme.d
        self.bar = tk.Canvas(self, highlightthickness=0, borderwidth=0, height=self._height(), cursor='hand2', takefocus=1)
        self.bar.pack(fill='x', padx=d(18), pady=(d(2), d(6)))
        self.holder = ttk.Frame(self, style='Canvas.TFrame')
        self.holder.pack(fill='both', expand=True)
        self.holder.rowconfigure(0, weight=1)
        self.holder.columnconfigure(0, weight=1)
        self.bar.bind('<Configure>', lambda e: self.redraw())
        self.bar.bind('<Button-1>', self.click)
        self.bar.bind('<Motion>', lambda e: self.set_hover(self.index_at(e.x)))
        self.bar.bind('<Leave>', lambda e: self.set_hover(None))
        self.bar.bind('<FocusIn>', lambda e: self._set_focus(True))
        self.bar.bind('<FocusOut>', lambda e: self._set_focus(False))
        self.bar.bind('<Left>', lambda e: self._step(-1))
        self.bar.bind('<Right>', lambda e: self._step(1))
        self.bar.bind('<Home>', lambda e: self.titles and self.select(0))
        self.bar.bind('<End>', lambda e: self.titles and self.select(len(self.titles) - 1))
        theme.subscribe(lambda: self.redraw(force=True), owner=self)

    def _set_focus(self, focused):
        self._focused = focused
        self.redraw(force=True)

    def _step(self, delta):
        if self.titles and self.current is not None:
            self.select((self.current + delta) % len(self.titles))
        return 'break'

    # ---------- geometry ----------
    def _height(self):
        return self.theme.fonts['bold'].metrics('linespace') + 2 * self.theme.d(4) + self.theme.px(12)

    def _segment(self):
        return max(1, self.bar.winfo_width()) / max(1, len(self.titles))

    def _target(self, index):
        return index * self._segment() + self.theme.d(4)

    def index_at(self, x):
        if not self.titles:
            return None
        return max(0, min(len(self.titles) - 1, int(x // self._segment())))

    # ---------- drawing ----------
    def redraw(self, force=False):
        """Rebuild images for the current size and theme (resize, theme or scale change)."""
        if not self.bar.winfo_exists():
            return
        from .theme import rounded
        c, d = self.theme.c, self.theme.d
        height = self._height()
        if int(self.bar.cget('height')) != height:
            self.bar.configure(height=height)
        width = self.bar.winfo_width()
        self.bar.configure(background=c['canvas'])
        if width < 10 or not self.titles:
            self.bar.delete('all')
            self.items = []
            self._geom_key = None
            return
        key = (width, height, self.theme.mode, len(self.titles), self._focused)
        inset = d(4)
        seg = self._segment()
        if force or key != self._geom_key:
            self._geom_key = key
            outline = c['accent'] if self._focused else None
            self._images['track'] = ImageTk.PhotoImage(
                self.theme.flat(rounded((width, height), d(9), c['track'], outline=outline, width=d(1.2)), 'canvas'),
                master=self.bar)
            pill = rounded((max(4, round(seg - 2 * inset)) + 6, height - 2 * inset + 6), d(7), c['seg_active'],
                           outline=c['strong_border'] if self.theme.mode == 'dark' else c['border'],
                           shadow=(c['shadow'], 0.9, 0.4), inset=3)
            self._images['pill'] = ImageTk.PhotoImage(self.theme.flat(pill, 'track'), master=self.bar)
        self.bar.delete('all')
        self.items = []
        self.bar.create_image(0, 0, anchor='nw', image=self._images['track'])
        if self._anim is None and self.current is not None:
            self.pill_x = self._target(self.current)
        self.pill = self.bar.create_image(self.pill_x - 3, inset - 3, anchor='nw', image=self._images['pill'])
        for i, title in enumerate(self.titles):
            self.items.append(self.bar.create_text((i + .5) * seg, height / 2, text=title))
        self.restyle()

    def restyle(self):
        c, f = self.theme.c, self.theme.fonts
        for i, item in enumerate(self.items):
            active = i == self.current
            color = c['text'] if active or i == self.hover else c['muted']
            self.bar.itemconfigure(item, fill=color, font=f['bold'] if active else f['body'])

    def set_hover(self, index):
        if index != self.hover:
            self.hover = index
            self.restyle()

    # ---------- behaviour ----------
    def add(self, title):
        page = ScrollPanel(self.holder, self.theme)
        page.grid(row=0, column=0, sticky='nsew')  # all pages share one cell; the current one is raised
        self.pages.append(page)
        self.titles.append(title)
        if self.current is None:
            self.select(0, animate=False)
        else:
            self.pages[self.current].tkraise()
        self.redraw(force=True)
        return page.body

    def click(self, event):
        self.bar.focus_set()
        index = self.index_at(event.x)
        if index is not None:
            self.select(index)

    def select(self, index, animate=True):
        """Switch at once. The pill jumps rather than slides so the page answers immediately."""
        if self.current == index:
            return
        self.current = index
        self.restyle()
        if self._anim is not None:
            self.bar.after_cancel(self._anim)
            self._anim = None
        if self.items:
            self.pill_x = self._target(index)
            self.bar.coords(self.pill, self.pill_x - 3, self.theme.d(4) - 3)
            self.bar.update_idletasks()
        self.show_page(index)

    def show_page(self, index):
        from .app import LabStudio
        page = self.pages[index]
        if not page.winfo_manager():
            page.grid()
        page.tkraise()
        LabStudio.flush_paint(self.holder)
        if self.on_change:
            self.on_change(index)


class PreviewSwitch(ttk.Frame):
    """Compact pill switch for preview modes."""

    def __init__(self, parent, options, command, theme=None):
        super().__init__(parent, style='Track.TFrame', padding=theme.d(3) if theme else 3)
        self.command = command
        self.buttons = {}
        for value, text in options:
            b = ttk.Button(self, text=text, width=0, style='PreviewSeg.TButton', command=lambda v=value: self.command(v))
            b.pack(side='left')
            self.buttons[value] = b

    def set(self, value):
        for key, button in self.buttons.items():
            button.configure(style='PreviewSegActive.TButton' if key == value else 'PreviewSeg.TButton')


def styled_menu(parent, theme):
    """Build a crisp flat tk.Menu matching the active light or dark palette."""
    c = theme.c
    kw = dict(tearoff=False, font=theme.fonts['body'], background=c['surface'], foreground=c['text'],
              activebackground=c['accent_soft'], activeforeground=c['text'],
              disabledforeground=c['faint'], relief='flat', borderwidth=1, activeborderwidth=0)
    try:
        menu = tk.Menu(parent, selectcolor=c['accent'], **kw)
    except tk.TclError:
        menu = tk.Menu(parent, tearoff=False)
    return menu


def _populate_menu(menu, theme, items):
    for item in items:
        if item is None:
            menu.add_separator()
            continue
        if item[0] == 'submenu':
            _, label, subitems = item
            sub = styled_menu(menu, theme)
            if subitems:
                _populate_menu(sub, theme, subitems)
                menu.add_cascade(label=label, menu=sub)
            else:
                menu.add_command(label=label, state='disabled')
            continue
        if len(item) == 2:
            label, cmd = item
            enabled = True
        else:
            label, cmd, enabled = item
        menu.add_command(label=label, command=cmd, state='normal' if enabled else 'disabled')


def section(parent, title, hint=None, first=False, tip=None):
    """A soft-elevated rounded card with a heading (and optional '?' hover tooltip); returns the body frame."""
    theme = _theme_of(parent)
    d = theme.d if theme else (lambda v: v)
    card = ttk.Frame(parent, style='Card.TFrame', padding=(d(18), d(13), d(18), d(16)))
    card.pack(fill='x', pady=(0 if first else d(1), d(4)))
    if tip and theme is not None:
        head = ttk.Frame(card)
        head.pack(fill='x', pady=(0, d(8)))
        ttk.Label(head, text=title, style='Section.TLabel').pack(side='left', anchor='w')
        badge = ttk.Label(head, image=theme.icon('help.faint'), cursor='question_arrow')
        badge.pack(side='right', padx=(d(6), 0))
        Tooltip(badge, tip, side='top')
    else:
        ttk.Label(card, text=title, style='Section.TLabel').pack(anchor='w', pady=(0, d(8)))
    if hint:
        globals()['hint'](card, hint, pady=(0, d(8)))
    body = ttk.Frame(card)
    body.pack(fill='x')
    return body


def _theme_of(widget):
    top = widget.winfo_toplevel()
    return getattr(top, 'theme', None)


def hint(parent, text, pady=(8, 0)):
    label = ttk.Label(parent, text=text, style='Hint.TLabel', justify='left', wraplength=200)
    label.pack(fill='x', pady=pady)
    label.bind('<Configure>', lambda e: label.configure(wraplength=max(120, e.width - 4)))
    return label


def mark_valid(widget, valid=True):
    """Toggle a red outline on an Entry or Spinbox without interrupting typing."""
    if widget is None or not widget.winfo_exists():
        return
    cls = widget.winfo_class()
    if cls == 'TEntry':
        target = 'TEntry' if valid else 'Invalid.TEntry'
    elif cls == 'TSpinbox':
        target = 'TSpinbox' if valid else 'Invalid.TSpinbox'
    else:
        return
    if str(widget.cget('style') or cls) != target:
        widget.configure(style=target)


class Form(ttk.Frame):
    """Two-column label / control grid with consistent spacing."""

    def __init__(self, parent, theme, label_width=13):
        super().__init__(parent)
        self.theme = theme
        self.row = 0
        self.label_width = label_width
        self.columnconfigure(1, weight=1)
        self.pack(fill='x')
        self.gap = theme.d(4)

    def _label(self, text):
        ttk.Label(self, text=text, width=-self.label_width, style='Muted.TLabel').grid(
            row=self.row, column=0, sticky='w', padx=(0, self.theme.d(10)), pady=self.gap)

    def _place(self, widget):
        widget.grid(row=self.row, column=1, sticky='ew', pady=self.gap)
        self.row += 1
        return widget

    def entry(self, text, var, width=10):
        self._label(text)
        return self._place(ttk.Entry(self, textvariable=var, width=width))

    def spin(self, text, var, low, high, step):
        self._label(text)
        return self._place(ttk.Spinbox(self, textvariable=var, from_=low, to=high, increment=step, width=10))

    def combo(self, text, var, values):
        self._label(text)
        return self._place(ttk.Combobox(self, textvariable=var, values=list(values), state='readonly', width=10))

    def choice(self, text, var, options):
        """Readonly dropdown that shows friendly text but stores the internal value in var."""
        self._label(text)
        options = [(value, T(label)) for value, label in options]
        to_text = dict(options)
        to_value = {label: value for value, label in options}
        shown = tk.StringVar(self, value=to_text.get(var.get(), var.get()))
        box = ttk.Combobox(self, textvariable=shown, values=[label for _, label in options], state='readonly', width=10)
        box.bind('<<ComboboxSelected>>', lambda e: var.set(to_value.get(shown.get(), shown.get())))
        var.trace_add('write', lambda *_: shown.set(to_text.get(var.get(), var.get())))
        box._shown = shown
        return self._place(box)

    def pair(self, text, var_a, var_b, separator='–'):
        self._label(text)
        box = ttk.Frame(self)
        box.columnconfigure(0, weight=1)
        box.columnconfigure(2, weight=1)
        e1 = ttk.Entry(box, textvariable=var_a, width=5)
        e1.grid(row=0, column=0, sticky='ew')
        ttk.Label(box, text=separator, style='Muted.TLabel').grid(row=0, column=1, padx=self.theme.d(5))
        e2 = ttk.Entry(box, textvariable=var_b, width=5)
        e2.grid(row=0, column=2, sticky='ew')
        box.entries = (e1, e2)
        return self._place(box)

    def color(self, text, var, title=None, presets=None, resolver=None):
        self._label(text)
        outer = ttk.Frame(self)
        outer.columnconfigure(1, weight=1)
        swatch = ColorSwatch(outer, self.theme, var, title or text, resolver=resolver)
        swatch.grid(row=0, column=0, padx=(0, self.theme.d(8)))
        entry = ttk.Entry(outer, textvariable=var, width=8)
        entry.grid(row=0, column=1, sticky='ew')
        strip = None
        if presets:
            strip = PresetColorBar(outer, self.theme, var, presets)
            strip.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(self.theme.d(4), 0))

        def set_enabled(enabled):
            entry.state(['!disabled'] if enabled else ['disabled'])
            swatch.set_enabled(enabled)
            if strip is not None:
                strip.set_enabled(enabled)

        outer.entry = entry
        outer.swatch = swatch
        outer.set_enabled = set_enabled
        return self._place(outer)

    def check(self, text, var, command=None):
        widget = ttk.Checkbutton(self, text='  ' + text, variable=var, command=command)
        widget.grid(row=self.row, column=0, columnspan=2, sticky='w', pady=self.gap)
        widget.bind('<Configure>', lambda e: None)
        self.row += 1
        return widget

    def switch(self, text, var, command=None, *, onvalue=None, offvalue=None):
        """Apple-style right-aligned pill toggle switch supporting BooleanVar or StringVar ('Yes'/'No')."""
        self._label(text)
        if isinstance(var, tk.BooleanVar) and onvalue is None and offvalue is None:
            onvalue, offvalue = True, False
        else:
            onvalue = 'Yes' if onvalue is None else onvalue
            offvalue = 'No' if offvalue is None else offvalue
        holder = ttk.Frame(self)
        toggle = ttk.Checkbutton(holder, style='Switch.TCheckbutton', variable=var,
                                 onvalue=onvalue, offvalue=offvalue, command=command, cursor='hand2')
        toggle.pack(side='right')
        holder.toggle = toggle
        return self._place(holder)

    def widget(self, text, widget):
        if text:
            self._label(text)
            return self._place(widget)
        widget.grid(row=self.row, column=0, columnspan=2, sticky='ew', pady=self.gap)
        self.row += 1
        return widget


class ColorSwatch(tk.Label):
    """Clickable and keyboard-focusable rounded color chip bound to a StringVar."""

    def __init__(self, parent, theme, var, title='Color', size=26, resolver=None):
        super().__init__(parent, borderwidth=0, highlightthickness=0, cursor='hand2', takefocus=1)
        self.theme, self.var, self.title, self.size = theme, var, title, theme.d(size)
        self.resolver = resolver
        self._focused = False
        self._enabled = True
        self.photo = None
        self.bind('<Button-1>', self.pick)
        self.bind('<Return>', self.pick)
        self.bind('<space>', self.pick)
        self.bind('<FocusIn>', lambda e: self._set_focus(True))
        self.bind('<FocusOut>', lambda e: self._set_focus(False))
        var.trace_add('write', lambda *_: self.paint())
        theme.subscribe(self.paint)
        self.paint()

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.configure(cursor='hand2' if self._enabled else '', takefocus=1 if self._enabled else 0)
        self.paint()

    def _set_focus(self, focused):
        self._focused = focused
        self.paint()

    def _resolved(self):
        raw = self.var.get().strip()
        if not raw:
            return ''
        candidate = self.resolver(raw) if self.resolver else raw
        try:
            rgb = self.winfo_rgb(candidate)
            return candidate if candidate.startswith('#') else '#%02x%02x%02x' % tuple(v // 257 for v in rgb)
        except tk.TclError:
            return None

    def paint(self):
        if not self.winfo_exists():
            return
        from .theme import rounded
        c, s = self.theme.c, self.size
        color = self._resolved()
        if not self._enabled or color == '':
            fill, outline = c['subtle'], c['border']
        elif color is None:
            fill, outline = c['subtle'], c['danger']
        else:
            fill, outline = color, (c['accent'] if self._focused else c['strong_border'])
        image = rounded((s, s), self.theme.d(6), fill, outline, self.theme.d(1.5 if self._focused and self._enabled else 1))
        self.photo = ImageTk.PhotoImage(image, master=self)
        self.configure(image=self.photo, background=c['surface'])

    def pick(self, _=None):
        if not self._enabled:
            return
        resolved = self._resolved()
        initial = resolved if resolved else '#000000'
        chosen = colorchooser.askcolor(initial, title=self.title, parent=self.winfo_toplevel())[1]
        if chosen:
            self.var.set(chosen)


class PresetColorBar(tk.Canvas):
    """Row of clickable colour-blind-safe preset chips that set a StringVar."""

    def __init__(self, parent, theme, var, presets):
        # presets: [(value_to_store, hex_color), ...]
        self.theme, self.var, self.presets = theme, var, list(presets)
        self._enabled = True
        h = theme.d(18)
        super().__init__(parent, height=h, highlightthickness=0, borderwidth=0, cursor='hand2')
        self.bind('<Configure>', lambda e: self.redraw())
        self.bind('<Button-1>', self.click)
        var.trace_add('write', lambda *_: self.redraw())
        theme.subscribe(self.redraw)

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.configure(cursor='hand2' if self._enabled else '')
        self.redraw()

    def redraw(self):
        if not self.winfo_exists():
            return
        from .theme import rounded
        c, d = self.theme.c, self.theme.d
        self.configure(background=c['surface'])
        self.delete('all')
        self._chip_photos = []
        w = max(1, self.winfo_width())
        h = max(1, self.winfo_height())
        n = len(self.presets)
        if not n or w < 10:
            return
        gap = d(4)
        chip_w = max(d(12), min(d(26), round((w - gap * (n - 1)) / n)))
        cur = self.var.get().strip().lower()
        alpha = 255 if self._enabled else 95
        for i, (val, hx) in enumerate(self.presets):
            x0 = i * (chip_w + gap)
            selected = self._enabled and cur in (val.lower(), hx.lower())
            rgb = tuple(int(hx.lstrip('#')[k:k + 2], 16) for k in (0, 2, 4))
            outline = c['accent'] if selected else c['strong_border']
            im = rounded((chip_w, h - 2), d(4), (*rgb, alpha), outline, d(1.6 if selected else 1))
            ph = ImageTk.PhotoImage(im, master=self)
            self._chip_photos.append(ph)
            self.create_image(x0, 1, anchor='nw', image=ph)

    def click(self, event):
        if not self._enabled:
            return
        n = len(self.presets)
        if not n:
            return
        d = self.theme.d
        w = max(1, self.winfo_width())
        gap = d(4)
        chip_w = max(d(12), min(d(26), round((w - gap * (n - 1)) / n)))
        idx = int(event.x // (chip_w + gap))
        if 0 <= idx < n:
            self.var.set(self.presets[idx][0])


class Dialog(tk.Toplevel):
    """Themed modal dialog. Subclasses fill self.body and implement apply() -> bool."""

    def __init__(self, parent, theme, title, ok_text=None):
        super().__init__(parent.winfo_toplevel())
        self.withdraw()
        self.theme = theme
        self.result = None
        self.title(title)
        self.transient(parent.winfo_toplevel())
        self.configure(background=theme.c['surface'])
        self.resizable(False, False)
        outer = ttk.Frame(self, padding=theme.pad(26, 22, 26, 20))
        outer.pack(fill='both', expand=True)
        self.body = ttk.Frame(outer)
        self.body.pack(fill='both', expand=True)
        buttons = ttk.Frame(outer)
        buttons.pack(fill='x', pady=(theme.d(22), 0))
        ttk.Button(buttons, text=ok_text or T('确定'), style='Accent.TButton', command=self.ok).pack(side='right')
        ttk.Button(buttons, text=T('取消'), command=self.cancel).pack(side='right', padx=theme.d(8))
        self.extra_buttons = buttons
        self.bind('<Return>', lambda e: self.ok())
        self.bind('<Escape>', lambda e: self.cancel())
        self.protocol('WM_DELETE_WINDOW', self.cancel)

    def show(self):
        self.update_idletasks()
        master = self.master
        min_y = 32 if sys.platform == 'darwin' else 0
        x = master.winfo_rootx() + (master.winfo_width() - self.winfo_reqwidth()) // 2
        y = master.winfo_rooty() + max(40, (master.winfo_height() - self.winfo_reqheight()) // 3)
        self.geometry(f'+{max(0, x)}+{max(min_y, y)}')
        self.deiconify()
        self.theme.sync_window_chrome(self)
        self.grab_set()
        self.focus_set()
        self.wait_window()
        return self.result

    def ok(self):
        try:
            if self.apply() is False:
                return
        except ValueError as error:
            from tkinter import messagebox
            messagebox.showerror(self.title(), str(error), parent=self)
            return
        self.destroy()

    def cancel(self):
        self.result = None
        self.destroy()

    def apply(self):
        return True


class AskString(Dialog):
    def __init__(self, parent, theme, title, prompt, initial=''):
        super().__init__(parent, theme, title)
        ttk.Label(self.body, text=prompt).pack(anchor='w', pady=(0, theme.d(8)))
        self.var = tk.StringVar(self, value=initial)
        entry = ttk.Entry(self.body, textvariable=self.var, width=42)
        entry.pack(fill='x')
        entry.select_range(0, 'end')
        self.after(50, entry.focus_set)

    def apply(self):
        value = self.var.get().strip()
        if not value:
            return False
        self.result = value


def ask_string(parent, theme, title, prompt, initial=''):
    return AskString(parent, theme, title, prompt, initial).show()


class ToolLayout:
    """Header (title + actions) above a resizable split: settings cards on the left, preview on the right."""

    def __init__(self, view, theme, title, subtitle, controls_width=390):
        self.view = view
        self.theme = theme
        self.controls_width = controls_width
        self._last_factor = theme.factor
        view.configure(style='Canvas.TFrame')
        header = ttk.Frame(view, padding=theme.pad(18, 18, 20, 10), style='Canvas.TFrame')
        header.pack(fill='x')
        self.header = header
        # Actions are packed first so they keep their full width; the subtitle wraps or hides when cramped.
        self.actions = ttk.Frame(header, style='Canvas.TFrame')
        self.actions.pack(side='right', anchor='center', padx=theme.pad(12, 0))
        titles = ttk.Frame(header, style='Canvas.TFrame')
        titles.pack(side='left', fill='x', expand=True)
        self.titles = titles
        ttk.Label(titles, text=title, style='Title.TLabel').pack(anchor='w')
        sub = ttk.Label(titles, text=subtitle, style='Sub.TLabel', wraplength=400, justify='left')
        sub.pack(anchor='w', fill='x', pady=(theme.d(2), 0))
        self.sub = sub
        self._sub_visible = True
        header.bind('<Configure>', self._adapt_header)
        sub.bind('<Configure>', self._adapt_subtitle)
        # Razor-thin 1 px hairline divider between settings and preview; brightens to accent under the pointer.
        self.split = tk.PanedWindow(view, orient='horizontal', sashwidth=max(1, round(theme.dpi)), sashrelief='flat',
                                    opaqueresize=False, borderwidth=0, showhandle=False, sashcursor='sb_h_double_arrow',
                                    proxyrelief='flat', proxyborderwidth=0)
        self._sash_hover = False
        self.split.bind('<Motion>', self._hover_sash, add='+')
        self.split.bind('<Leave>', lambda e: self._set_sash_hover(False), add='+')
        self.split.bind('<Configure>', self._adapt_split, add='+')
        self.split.pack(fill='both', expand=True, padx=(0, theme.d(16)), pady=(0, theme.d(8)))
        self.controls = ttk.Frame(self.split, style='Canvas.TFrame')
        self.preview = ttk.Frame(self.split, style='Preview.TFrame')
        self.split.add(self.controls, minsize=theme.px(290), width=theme.px(controls_width), stretch='never')
        self.split.add(self.preview, minsize=theme.px(300), stretch='always')
        theme.subscribe(self.paint)
        self.paint()

    def _adapt_header(self, event=None):
        if event is not None and event.widget is not self.header:
            return
        if not self.sub.winfo_exists():
            return
        hw = self.header.winfo_width()
        if hw <= 50:
            return
        avail = hw - self.actions.winfo_reqwidth() - self.theme.d(64)
        threshold = self.theme.px(210 if self._sub_visible else 240)
        should_show = avail >= threshold
        if should_show and not self._sub_visible:
            self.sub.pack(anchor='w', fill='x', pady=(self.theme.d(2), 0))
            self._sub_visible = True
        elif not should_show and self._sub_visible:
            self.sub.pack_forget()
            self._sub_visible = False

    def _adapt_subtitle(self, event):
        if self._sub_visible and event.width > 40:
            target = max(120, event.width - 4)
            if abs(int(self.sub.cget('wraplength')) - target) > 2:
                self.sub.configure(wraplength=target)

    def _apply_pane_widths(self, force_width=False):
        if not self.split.winfo_exists():
            return
        sw = self.split.winfo_width()
        target_ctrl = self.theme.px(self.controls_width)
        min_ctrl = self.theme.px(290)
        min_prev = self.theme.px(300)
        if sw > 120 and sw < target_ctrl + min_prev:
            min_ctrl = min(min_ctrl, max(160, int(sw * 0.44)))
            min_prev = min(min_prev, max(160, int(sw * 0.40)))
            target_ctrl = max(min_ctrl, min(target_ctrl, int(sw * 0.52)))
            force_width = True
        try:
            if force_width:
                self.split.paneconfigure(self.controls, minsize=min_ctrl, width=target_ctrl)
            else:
                self.split.paneconfigure(self.controls, minsize=min_ctrl)
            self.split.paneconfigure(self.preview, minsize=min_prev)
        except tk.TclError:
            pass

    def _adapt_split(self, event=None):
        if event is not None and event.widget is not self.split:
            return
        self._apply_pane_widths(force_width=False)

    def paint(self):
        if not self.split.winfo_exists():
            return
        c = self.theme.c
        self.split.configure(background=c['accent'] if self._sash_hover else c['border'], proxybackground=c['accent'])
        if self.theme.factor != self._last_factor:
            self._last_factor = self.theme.factor
            self._apply_pane_widths(force_width=True)
            self._adapt_header()

    def _hover_sash(self, event):
        self._set_sash_hover(bool(self.split.identify(event.x, event.y)))

    def _set_sash_hover(self, value):
        if value != self._sash_hover:
            self._sash_hover = value
            self.paint()

    def action(self, text, command, accent=False, *, icon=None, tooltip=None, style=None):
        kw = {'style': style or ('HeadAccent.TButton' if accent else 'Head.TButton')}
        if icon is not None:
            kw['image'] = self.theme.icon(icon) if isinstance(icon, str) else icon
            if text:
                kw['compound'] = 'left'
        button = ttk.Button(self.actions, text=(' ' + text if icon and text else text), width=0, command=command, **kw)
        button.pack(side='right', padx=(self.theme.d(6), 0))
        if tooltip:
            Tooltip(button, tooltip, side='top')
        return button

    def menu_action(self, text, items, *, accent=False, icon=None, tooltip=None, style=None):
        """Compact dropdown button opening a themed popup menu right beneath itself."""
        button = None

        def open_menu():
            if button is None or not button.winfo_exists():
                return
            resolved = items() if callable(items) else items
            menu = styled_menu(button, self.theme)
            _populate_menu(menu, self.theme, resolved)
            x = button.winfo_rootx()
            y = button.winfo_rooty() + button.winfo_height() + self.theme.d(4)
            try:
                menu.tk_popup(x, y)
            finally:
                menu.grab_release()

        button = self.action(text, open_menu, accent=accent, icon=icon, tooltip=tooltip, style=style)
        return button


def button_row(parent, buttons, pady=(0, 6), equal=True):
    """Buttons of equal width in one row. buttons: [(text, command), ...]"""
    theme = _theme_of(parent)
    gap = theme.d(6 if len(buttons) >= 3 else 8) if theme else 6
    style = 'Compact.TButton' if len(buttons) >= 3 else 'TButton'
    row = ttk.Frame(parent)
    row.pack(fill='x', pady=tuple(theme.d(v) for v in pady) if theme else pady)
    for i, (text, command) in enumerate(buttons):
        ttk.Button(row, text=text, width=0, style=style, command=command).grid(
            row=0, column=i, sticky='ew', padx=(0 if i == 0 else gap, 0))
        row.columnconfigure(i, weight=1, uniform='buttons' if equal else None)
    return row


def bind_context_menu(widget, handler):
    """Bind secondary/context click across Windows, Linux (<Button-3>) and macOS Aqua (<Button-2>, Control-Click)."""
    widget.bind('<Button-3>', handler)
    if sys.platform == 'darwin':
        widget.bind('<Button-2>', handler)
        widget.bind('<Control-Button-1>', handler)


def bind_option_vertical(widget, on_move_key):
    """Bind Alt+Up/Down (and macOS Option+Up/Down) for keyboard list reordering."""
    widget.bind('<Alt-Up>', lambda e: on_move_key(-1))
    widget.bind('<Alt-Down>', lambda e: on_move_key(1))
    if sys.platform == 'darwin':
        for seq, step in (('<Option-Up>', -1), ('<Option-Down>', 1)):
            try:
                widget.bind(seq, lambda e, s=step: on_move_key(s))
            except tk.TclError:
                pass


def enable_tree_reorder(tree, on_reorder, skip_columns=('#1',), on_delete=None, on_move_key=None):
    """Add drag-to-reorder and keyboard Delete / Alt(Option)+Up / Alt(Option)+Down to a flat Treeview."""
    state = {'drag': None, 'moved': False}
    tree._reorder_dragged = False

    def start(event):
        row = tree.identify_row(event.y)
        col = tree.identify_column(event.x)
        state['drag'], state['moved'] = None, False
        tree._reorder_dragged = False
        if not row or col in skip_columns:
            return
        state['drag'] = row

    def motion(event):
        drag = state['drag']
        if not drag or not tree.exists(drag):
            return
        target = tree.identify_row(event.y)
        if target and target != drag:
            tree.move(drag, '', tree.index(target))
            tree.configure(cursor='fleur')
            state['moved'] = True
            tree._reorder_dragged = True

    def end(_=None):
        drag, moved = state['drag'], state['moved']
        state['drag'], state['moved'] = None, False
        tree.configure(cursor='')
        if drag and moved:
            tree._reorder_dragged = True
            try:
                on_reorder(list(tree.get_children()))
            finally:
                tree.after_idle(lambda: setattr(tree, '_reorder_dragged', False) if tree.winfo_exists() else None)
        else:
            tree._reorder_dragged = False

    tree.bind('<ButtonPress-1>', start, add='+')
    tree.bind('<B1-Motion>', motion, add='+')
    tree.bind('<ButtonRelease-1>', end, add='+')
    if on_delete is not None:
        tree.bind('<Delete>', lambda e: on_delete())
        tree.bind('<BackSpace>', lambda e: on_delete())
    if on_move_key is not None:
        bind_option_vertical(tree, on_move_key)


class PlotToolbar(ttk.Frame):
    """Centered floating capsule toolbar for matplotlib plots: reset, pan, zoom, optional copy, and cursor readout."""

    def __init__(self, parent, theme, canvas, *, on_copy=None):
        super().__init__(parent, style='Preview.TFrame')
        from matplotlib.backends.backend_tkagg import NavigationToolbar2Tk
        message = tk.StringVar(self, value='')

        class Hidden(NavigationToolbar2Tk):
            def set_message(self, text):
                message.set(text.replace('\n', '  '))

        self.nav = Hidden(canvas, parent, pack_toolbar=False)  # never packed; provides pan/zoom logic
        self.buttons = {}
        d = theme.d
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=0)
        self.columnconfigure(2, weight=1)
        pill = ttk.Frame(self, style='FloatPill.TFrame', padding=(d(12), d(6)))
        pill.grid(row=0, column=1, pady=(d(2), d(2)))
        self.pill = pill
        inner = ttk.Frame(pill, style='TFrame')
        inner.pack(fill='both', expand=True)
        for key, text, command in (('home', T('复位'), self.home), ('pan', T('平移'), lambda: self.mode('pan')),
                                   ('zoom', T('框选'), lambda: self.mode('zoom'))):
            button = ttk.Button(inner, text=' ' + text, width=0, image=theme.icon(key), compound='left',
                                style='PillTool.TButton', command=command)
            button.pack(side='left', padx=(0, d(2)))
            self.buttons[key] = button
        Tooltip(self.buttons['home'], T('复位视图'), side='top')
        Tooltip(self.buttons['zoom'], T('框选放大'), side='top')
        if on_copy is not None:
            ttk.Frame(inner, style='Divider.TFrame', width=1).pack(side='left', fill='y', padx=d(6), pady=d(3))
            copy_btn = ttk.Button(inner, text=' ' + T('复制'), width=0, image=theme.icon('copy'), compound='left',
                                  style='PillTool.TButton', command=on_copy)
            copy_btn.pack(side='left')
            Tooltip(copy_btn, T('复制高清图片到剪贴板'), side='top')
            self.buttons['copy'] = copy_btn
        readout = ttk.Label(self, textvariable=message, style='Preview.TLabel', font=theme.fonts['mono_small'], anchor='e')
        readout.grid(row=0, column=2, sticky='e', padx=(d(8), d(6)))

    def reset_history(self):
        """Clear old zoom history after a full figure rebuild while keeping the toolbar alive."""
        self.nav._nav_stack.clear()
        self.nav.push_current()

    def home(self):
        self.nav.home()

    def mode(self, name):
        getattr(self.nav, name)()
        active = str(self.nav.mode).lower()
        for key in ('pan', 'zoom'):
            self.buttons[key].configure(style='PillActive.TButton' if key in active else 'PillTool.TButton')


def figure_canvas(figure, master):
    """Matplotlib canvas where one figure pixel is one screen pixel; fit_figure sizes it."""
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    canvas = FigureCanvasTkAgg(figure, master=master)
    widget = canvas.get_tk_widget()
    widget.unbind('<Map>')  # Skip matplotlib's high-DPI enlargement so the preview matches the export.
    widget.configure(highlightthickness=0, borderwidth=0)
    return canvas


def fit_figure(canvas, stage, width_in, height_in, theme=None):
    """Show the whole figure at its export proportions, as large as the stage allows, on a crisp sheet."""
    if not stage.winfo_exists():
        return None
    widget = canvas.get_tk_widget()
    if not widget.winfo_exists():
        return None
    margin = theme.d(20) if theme else 0
    aw, ah = stage.winfo_width() - 2 * margin, stage.winfo_height() - 2 * margin
    if aw < 10 or ah < 10 or width_in <= 0 or height_in <= 0:
        return None
    dpi = min(aw / width_in, ah / height_in)
    w, h = max(1, round(width_in * dpi)), max(1, round(height_in * dpi))
    figure = canvas.figure
    figure.set_dpi(dpi)
    figure.set_size_inches(width_in, height_in, forward=False)
    if theme is not None:
        shadow = getattr(stage, '_shadow', None)
        if shadow is None or not shadow.winfo_exists():
            shadow = stage._shadow = tk.Label(stage, borderwidth=0, highlightthickness=0)
            stage._shadow_key = None
        key = (w, h, theme.mode)
        if stage._shadow_key != key:
            image, m = theme.paper_shadow(w, h)
            shadow._photo = ImageTk.PhotoImage(image, master=stage)
            shadow.configure(image=shadow._photo, background=theme.c['canvas'])
            stage._shadow_key = key
        shadow.place(relx=.5, rely=.5, anchor='center')
        shadow.lower(widget)
    widget.place(relx=.5, rely=.5, anchor='center', width=w, height=h)
    canvas.draw_idle()
    return dpi


class Tooltip:
    """Small label shown beside a widget while the pointer is over it."""

    def __init__(self, widget, text, side='right'):
        self.widget, self.text, self.side, self.window, self.job = widget, text, side, None, None
        widget.bind('<Enter>', self.schedule, add='+')
        widget.bind('<Leave>', self.hide, add='+')
        widget.bind('<ButtonPress>', self.hide, add='+')

    def schedule(self, _=None):
        self.cancel()
        self.job = self.widget.after(350, self.show)

    def cancel(self):
        if self.job is not None:
            self.widget.after_cancel(self.job)
            self.job = None

    def show(self):
        self.job = None
        if self.window is not None or not self.widget.winfo_exists():
            return
        self.window = tk.Toplevel(self.widget)
        self.window.wm_overrideredirect(True)
        label = ttk.Label(self.window, text=self.text, style='Tooltip.TLabel', wraplength=280, justify='left')
        label.pack()
        self.window.update_idletasks()
        w = self.widget
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        lw, lh = label.winfo_reqwidth(), label.winfo_reqheight()
        if self.side == 'right':
            x = w.winfo_rootx() + w.winfo_width() + 8
            y = w.winfo_rooty() + (w.winfo_height() - lh) // 2
        else:
            x = w.winfo_rootx() + (w.winfo_width() - lw) // 2
            y = w.winfo_rooty() - lh - 6
        min_y = 32 if sys.platform == 'darwin' else 4
        x = max(4, min(sw - lw - 4, x))
        y = max(min_y, min(sh - lh - 4, y))
        self.window.wm_geometry(f'+{x}+{y}')

    def hide(self, _=None):
        self.cancel()
        if self.window is not None:
            self.window.destroy()
            self.window = None


class EmptyState(ttk.Frame):
    """Centered preview placeholder card with monochrome icon badge, quick actions and drop guidance."""

    def __init__(self, parent, theme, title, actions=(), icon=None):
        super().__init__(parent, style='Card.TFrame', padding=theme.pad(36, 30))
        self.theme = theme
        self._icon_source = icon
        self._icon_photo = None
        self._icon_label = None
        self.action_buttons = []
        if icon is not None:
            self._icon_label = ttk.Label(self)
            self._icon_label.pack(pady=(0, theme.d(14)))
            self._render_icon()
            theme.subscribe(self._render_icon, owner=self)
        ttk.Label(self, text=title, style='H2.TLabel', justify='center', wraplength=theme.px(340)).pack()
        ttk.Label(self, text=T('支持将文件或文件夹直接拖入窗口打开'), style='Hint.TLabel', justify='center').pack(
            pady=(theme.d(6), theme.d(18) if actions else 0))
        if actions:
            row = ttk.Frame(self)
            row.pack()
            for i, (label, cmd, primary) in enumerate(actions):
                btn = ttk.Button(row, text=label, width=0, style='Accent.TButton' if primary else 'TButton',
                                 command=cmd)
                btn.pack(side='left', padx=(0 if i == 0 else theme.d(8), 0))
                self.action_buttons.append(btn)

    def _render_icon(self):
        if self._icon_label is None or not self._icon_label.winfo_exists():
            return
        if isinstance(self._icon_source, str):
            from .theme import rounded
            bs = self.theme.px(52)
            bg = rounded((bs, bs), self.theme.d(14), self.theme.c['subtle'], self.theme.c['border'],
                         max(1, self.theme.d(1)))
            glyph = self.theme.draw_icon(f'tool.{self._icon_source}', self.theme.px(26), self.theme.c['muted'])
            offset = (bs - glyph.width) // 2
            bg.alpha_composite(glyph, (offset, offset))
            self._icon_photo = ImageTk.PhotoImage(self.theme.flat(bg, 'surface'), master=self)
            self._icon_label.configure(image=self._icon_photo)
        elif isinstance(self._icon_source, Image.Image):
            s = self.theme.px(36)
            self._icon_photo = ImageTk.PhotoImage(self._icon_source.resize((s, s), Image.Resampling.LANCZOS), master=self)
            self._icon_label.configure(image=self._icon_photo)
        else:
            self._icon_photo = self._icon_source
            self._icon_label.configure(image=self._icon_photo)


class ShortcutDialog(tk.Toplevel):
    """Compact keyboard shortcut reference modal (Ctrl+/ or ⌘/)."""

    def __init__(self, app):
        super().__init__(app)
        self.withdraw()
        self.app = app
        self.theme = app.theme
        self.title(T('快捷键'))
        self.transient(app)
        self.resizable(False, False)
        d = self.theme.d
        outer = ttk.Frame(self, style='Canvas.TFrame', padding=(d(18), d(16), d(18), d(16)))
        outer.pack(fill='both', expand=True)
        ttk.Label(outer, text=T('快捷键'), style='H2.TLabel', background=self.theme.c['canvas']).pack(
            anchor='w', padx=d(6), pady=(0, d(8)))
        card = ttk.Frame(outer, style='Card.TFrame', padding=(d(18), d(12), d(18), d(12)))
        card.pack(fill='both', expand=True)
        mac = sys.platform == 'darwin'
        mod = '⌘' if mac else 'Ctrl+'
        from .app import TOOLS
        rows = [
            (f'{mod}O', T('打开文件或项目')),
            (f'{mod}S', T('保存项目或导出图片')),
            ('⇧⌘C' if mac else 'Ctrl+Shift+C', T('复制高清图片')),
            ('⌘R' if mac else 'F5', T('刷新预览')),
            (f'{mod}Z', T('撤销')),
            ('⇧⌘Z' if mac else 'Ctrl+Y', T('重做')),
            (f'{mod}1 – {len(TOOLS)}', T('切换工具')),
            (f'{mod},', T('打开设置')),
            (f'{mod}/', T('显示此快捷键列表')),
        ]
        card.columnconfigure(1, weight=1)
        for i, (keys, desc) in enumerate(rows):
            if i:
                ttk.Frame(card, style='Divider.TFrame', height=1).grid(
                    row=2 * i - 1, column=0, columnspan=2, sticky='ew', pady=d(4))
            ttk.Label(card, text=desc).grid(row=2 * i, column=0, sticky='w', padx=(0, d(28)), pady=d(2))
            badge = ttk.Frame(card, style='Tile.TFrame', padding=(d(8), d(2)))
            badge.grid(row=2 * i, column=1, sticky='e', pady=d(2))
            ttk.Label(badge, text=keys, style='Subtle.TLabel', font=self.theme.fonts['mono_small']).pack()
        self.configure(background=self.theme.c['canvas'])
        self.bind('<Escape>', lambda e: self.destroy())
        self.bind('<FocusOut>', lambda e: None)
        self.update_idletasks()
        min_y = 32 if mac else 0
        x = app.winfo_rootx() + (app.winfo_width() - self.winfo_reqwidth()) // 2
        y = app.winfo_rooty() + max(24, (app.winfo_height() - self.winfo_reqheight()) // 3)
        self.geometry(f'+{max(0, x)}+{max(min_y, y)}')
        self.deiconify()
        self.theme.sync_window_chrome(self)
        self.focus_set()


class DropZone(tk.Canvas):
    """Clickable dashed drop target that highlights when files are dragged over the window."""

    def __init__(self, parent, theme, title, subtitle='', command=None, height=110):
        self.theme = theme
        self.title = title
        self.subtitle = subtitle
        self.command = command
        self._hovered = False
        self._drag_active = False
        self._active_prompt = None
        self._bg_photo = None
        super().__init__(parent, height=theme.px(height), highlightthickness=0, borderwidth=0,
                         cursor='hand2' if command else 'arrow')
        self.bind('<Configure>', lambda e: self.redraw())
        if command is not None:
            self.bind('<Button-1>', lambda e: command())
            self.bind('<Enter>', lambda e: self._set_hover(True))
            self.bind('<Leave>', lambda e: self._set_hover(False))
        theme.subscribe(self.redraw)

    def _set_hover(self, value):
        if self._hovered != value:
            self._hovered = value
            self.redraw()

    def set_drag_active(self, active, prompt=None):
        active = bool(active)
        if self._drag_active != active or self._active_prompt != prompt:
            self._drag_active = active
            self._active_prompt = prompt if active else None
            self.redraw()

    def redraw(self):
        if not self.winfo_exists():
            return
        from .theme import rounded
        c, d, f = self.theme.c, self.theme.d, self.theme.fonts
        self.configure(background=c['surface'])
        self.delete('all')
        w, h = self.winfo_width(), self.winfo_height()
        if w < 24 or h < 24:
            return
        fill = c['accent_soft'] if self._drag_active else (c['hover'] if self._hovered else c['subtle'])
        im = rounded((w, h), d(8), fill)
        self._bg_photo = ImageTk.PhotoImage(im, master=self)
        self.create_image(0, 0, anchor='nw', image=self._bg_photo)
        pad = d(5)
        outline = c['accent'] if (self._drag_active or self._hovered) else c['strong_border']
        self.create_rectangle(pad, pad, w - pad - 1, h - pad - 1, outline=outline,
                              width=max(1, d(1.6 if self._drag_active else 1.1)), dash=(max(3, d(5)), max(2, d(4))))
        icon = self.theme.icon('upload.accent' if self._drag_active else 'upload.muted')
        prompt = self._active_prompt or self.title
        show_sub = bool(self.subtitle) and not self._active_prompt
        ic_item = self.create_image(w / 2, 0, anchor='n', image=icon)
        ib = self.bbox(ic_item) or (0, 0, 0, d(22))
        ih = ib[3] - ib[1]
        t_item = self.create_text(w / 2, ih + d(8), anchor='n', text=prompt,
                                  fill=c['accent'] if self._drag_active else c['text'],
                                  font=f['bold'] if self._drag_active else f['small'],
                                  width=max(80, w - d(28)), justify='center')
        tb = self.bbox(t_item) or (0, ih + d(8), 0, ih + d(26))
        total_h = tb[3]
        s_item = None
        if show_sub:
            s_item = self.create_text(w / 2, tb[3] + d(6), anchor='n', text=self.subtitle, fill=c['muted'],
                                      font=f['small'], width=max(80, w - d(28)), justify='center')
            sb = self.bbox(s_item) or (0, tb[3] + d(6), 0, tb[3] + d(24))
            total_h = sb[3]
        dy = max(d(10), (h - total_h) / 2)
        for item in (ic_item, t_item, s_item):
            if item is not None:
                self.move(item, 0, dy)


class DropBanner(tk.Canvas):
    """Floating top-center pill shown while external files are dragged over the main window."""

    def __init__(self, parent, theme):
        self.theme = theme
        self._prompt = None
        self._visible = False
        self._bg_photo = None
        super().__init__(parent, width=theme.px(440), height=theme.px(58), highlightthickness=0, borderwidth=0)
        theme.subscribe(self.redraw)

    def show_prompt(self, prompt=None):
        if not self.winfo_exists():
            return
        if self._prompt != prompt or not self._visible:
            self._prompt = prompt
            self._visible = True
            self.redraw()
            self.place(relx=0.5, y=self.theme.px(14), anchor='n')
            tk.Misc.lift(self)

    def hide_banner(self):
        self._prompt = None
        self._visible = False
        if self.winfo_exists():
            self.place_forget()

    def redraw(self):
        if not self.winfo_exists():
            return
        from .theme import rounded
        c, d, px, f = self.theme.c, self.theme.d, self.theme.px, self.theme.fonts
        w, h = px(460), px(58)
        self.configure(width=w, height=h, background=c['canvas'])
        self.delete('all')
        im = rounded((w, h), d(12), c['accent_soft'], c['accent'], d(2))
        self._bg_photo = ImageTk.PhotoImage(im, master=self)
        self.create_image(0, 0, anchor='nw', image=self._bg_photo)
        self.create_image(d(28), h / 2, anchor='center', image=self.theme.icon('upload.accent'))
        headline = self._prompt or T('松开鼠标即可导入文件')
        self.create_text(d(50), h * 0.36, anchor='w', text=headline, fill=c['accent'], font=f['bold'])
        self.create_text(d(50), h * 0.68, anchor='w',
                         text=T('拖入图谱、卡片、TEM 图片、光谱、GC-MS (.D/CSV)、CSV 或 Bruker 文件夹即可直接加载'),
                         fill=c['muted'], font=f['small'], width=w - d(64))


"""Main window: sidebar navigation, shared appearance and status bar. Tools load on first use."""
import importlib
import os
import sys
import tkinter as tk
import traceback
from pathlib import Path
from threading import Condition, Lock
from tkinter import ttk, messagebox

from PIL import Image, ImageTk

from .async_tasks import TaskRunner
from .dnd import enable_file_drop
from . import paths as _paths
from .paths import APP_VERSION, ASSETS, Preferences
from . import state_sync
from .theme import Theme
from .widgets import install_wheel_router, Tooltip, DropBanner, ShortcutDialog
from .i18n import T, LANGUAGES, app_name, get_language, set_language

NAV_GLIDE_MS = 180  # kept for backward compatibility
SIDEBAR_SLIDE_MS = 220  # sidebar collapse / expand
_WIN32_USER32 = None
_UNDO_EXCLUDED_CLASSES = ('TEntry', 'TSpinbox', 'Invalid.TEntry', 'Invalid.TSpinbox', 'TCombobox', 'Entry', 'Text')


def _canonical_tool(key):
    helper = getattr(_paths, 'canonical_tool', None)
    if callable(helper):
        return helper(key)
    if not key:
        return None
    norm = str(key).strip().lower()
    return 'rietveld' if norm == 'xrefine' else norm


def _win32_user32():
    global _WIN32_USER32
    if _WIN32_USER32 is None:
        import ctypes as ct
        from ctypes import wintypes as win

        user32 = ct.WinDLL('user32')
        user32.SendMessageW.argtypes = (win.HWND, win.UINT, win.WPARAM, win.LPARAM)
        user32.SendMessageW.restype = ct.c_ssize_t
        user32.RedrawWindow.argtypes = (win.HWND, ct.c_void_p, win.HRGN, win.UINT)
        user32.RedrawWindow.restype = win.BOOL
        _WIN32_USER32 = user32
    return _WIN32_USER32

TOOLS = [
    # key, nav label, nav caption, module, class
    ('xrd', 'XRD', '堆叠图谱 · 标准卡片', 'labstudio.xrd.view', 'XRDView'),
    ('rietveld', 'Rietveld', '粉末精修 · 定量物相', 'labstudio.rietveld.view', 'RietveldView'),
    ('tem', 'TEM', '标尺 · 粒径分布', 'labstudio.tem.view', 'TEMView'),
    ('uvvis', 'UV-Vis', '吸收光谱 · 归一化', 'labstudio.uvvis.view', 'UVVisView'),
    ('nmr', 'NMR', '堆叠谱图 · 自动定标', 'labstudio.nmr.view', 'NMRView'),
    ('gcms', 'GC-MS', '色谱对比 · 质谱查看', 'labstudio.gcms.view', 'GCMSView'),
    ('csvplot', 'CSV', '通用表格 · 灵活绘图', 'labstudio.csvplot.view', 'CSVPlotView'),
]


class LabStudio(tk.Tk):
    def __init__(self, initial_tool=None):
        super().__init__()
        self.withdraw()
        self.prefs = Preferences()
        set_language(self.prefs.get('language', 'en'))
        self.title(app_name())
        self.tk.call('tk', 'appname', 'Lab Plot Toolbox')
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.dpi = d = max(1.0, self.winfo_fpixels('1i') / 96)
        self.theme = Theme(self, self.prefs.get('theme', 'light'), self.prefs.get('scale', '100%'))
        self.theme.set_language(get_language())
        w, h = min(round(1480 * d), sw - 80), min(round(940 * d), sh - 110)
        min_y = 32 if sys.platform == 'darwin' else 0
        self.geometry(f'{w}x{h}+{max(0, (sw - w) // 2)}+{max(min_y, (sh - h) // 3)}')
        self._apply_minsize()
        self.icons = {}
        self._icon_sources = {}
        self._icon_scale_key = None
        icon_path = ASSETS / 'app.png'
        if icon_path.is_file():
            src = Image.open(icon_path).convert('RGBA')
            self._icon_sources['app'] = src
            self.icons['app'] = ImageTk.PhotoImage(src.resize((64, 64), Image.Resampling.LANCZOS), master=self)
            if not (sys.platform == 'darwin' and getattr(sys, 'frozen', False)):
                try:
                    self.iconphoto(True, self.icons['app'])
                except tk.TclError:
                    pass
        for key, *_ in TOOLS:
            p = ASSETS / f'{key}.png'
            if p.is_file():
                self._icon_sources[key] = Image.open(p).convert('RGBA')
        from .update.manager import UpdateManager
        self.updates = UpdateManager(self)
        self.tasks = TaskRunner(self)
        self._active_tem_outputs = set()
        self._tem_output_condition = Condition(Lock())
        self.views, self.nav_buttons = {}, {}
        self._restoring_snapshots = {}
        self.current = None
        self.sidebar_expanded = bool(self.prefs.get('sidebar_expanded', True))
        self._sidebar_factor = self.theme.factor
        self._status_job = None
        self.theme.apply()  # creates the elements and icons once before building
        self.build()
        if sys.platform == 'darwin':
            self.build_mac_menubar()
        install_wheel_router(self)
        self.protocol('WM_DELETE_WINDOW', self.request_close)
        for mod in (('<Control-', '<Command-') if sys.platform == 'darwin' else ('<Control-',)):
            self.bind_all(f'{mod}o>', lambda e: self.shortcut('shortcut_open'))
            self.bind_all(f'{mod}s>', lambda e: self.shortcut('shortcut_save'))
            self.bind_all(f'{mod}Shift-KeyPress-C>', lambda e: self.shortcut('copy_image'))
            self.bind_all(f'{mod}comma>', self.open_settings)
            self.bind_all(f'{mod}slash>', self.open_shortcuts)
            self.bind_all(f'{mod}z>', self._shortcut_undo)
            self.bind_all(f'{mod}y>', self._shortcut_redo)
            self.bind_all(f'{mod}Z>', self._shortcut_redo)
            for idx, (tool_key, *_) in enumerate(TOOLS, 1):
                self.bind_all(f'{mod}Key-{idx}>', lambda e, k=tool_key: self.show(k))
        if sys.platform == 'darwin':
            self.bind_all('<Command-r>', lambda e: self.shortcut('shortcut_refresh'))
        self.bind_all('<F5>', lambda e: self.shortcut('shortcut_refresh'))
        self.report_callback_exception = self.callback_error
        self.deiconify()
        self.theme.sync_window_chrome(self)
        try:
            self._drop_cleanup = enable_file_drop(self, self.on_file_drop, on_drag_state=self.on_file_drag_state)
        except TypeError:
            self._drop_cleanup = enable_file_drop(self, self.on_file_drop)
        self.after(1000, self.updates.start)
        self.after(30, lambda: self.show(initial_tool or self.prefs.get('tool', TOOLS[0][0])))

    def _apply_minsize(self):
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        d = self.dpi
        scale_boost = max(1.0, min(1.25, self.theme.factor))
        self.minsize(min(round(1000 * d * scale_boost), sw - 80), min(round(600 * d * scale_boost), sh - 110))

    def _ensure_scaled_icons(self):
        key = (self.dpi, self.theme.factor)
        if self._icon_scale_key == key:
            return
        self._icon_scale_key = key
        if 'app' in self._icon_sources:
            bs = self.theme.px(24)
            self.icons['brand'] = ImageTk.PhotoImage(self._icon_sources['app'].resize((bs, bs), Image.Resampling.LANCZOS), master=self)
        icon_size = self.theme.px(22)
        for tool_key, *_ in TOOLS:
            if tool_key in self._icon_sources:
                self.icons[tool_key] = ImageTk.PhotoImage(
                    self._icon_sources[tool_key].resize((icon_size, icon_size), Image.Resampling.LANCZOS), master=self)

    def _on_theme_changed(self):
        if self.theme.factor != self._sidebar_factor:
            self._sidebar_factor = self.theme.factor
            self._apply_minsize()
            if self._sidebar_job is None:
                self.build_sidebar(animate=False)
        else:
            self.highlight_nav(animate=False)
            self._sync_sidebar_dock()

    # ---------- layout ----------
    def build(self):
        pad = self.theme.pad
        self._sidebar_factor = self.theme.factor
        # The sidebar is an overlay placed above a same-width placeholder in the layout. Animating the overlay's width
        # only clips it; the rest of the window is laid out once, when the animation ends.
        self.sidebar_space = ttk.Frame(self, style='Canvas.TFrame', width=1)
        self.sidebar_space.pack(side='left', fill='y')
        self.sidebar_space.pack_propagate(False)
        ttk.Frame(self, style='Divider.TFrame', width=1).pack(side='left', fill='y')
        self.sidebar = ttk.Frame(self, style='Sidebar.TFrame')
        self.sidebar_inner, self._sidebar_width, self._sidebar_job = None, 0, None
        self._swap_job = None
        self._deferred = {}  # hidden tool -> figure refit to run when it is shown again
        self.build_sidebar()
        self.theme.subscribe(self._on_theme_changed)
        # Main area
        main = ttk.Frame(self, style='Canvas.TFrame')
        main.pack(side='left', fill='both', expand=True)
        self.main = main
        self.status_var = tk.StringVar(self, value=T('就绪'))
        status_row = ttk.Frame(main, style='Canvas.TFrame')
        status_row.pack(side='bottom', fill='x', padx=(0, pad(12)))
        ttk.Frame(main, style='Divider.TFrame', height=1).pack(side='bottom', fill='x')
        self.status_dot = ttk.Label(status_row, text='●', style='Dot.TLabel')
        self.status_dot.pack(side='left')
        self.status_label = ttk.Label(status_row, textvariable=self.status_var, style='Status.TLabel', anchor='w')
        self.status_label.pack(side='left', fill='x', expand=True)
        # Shown only when a newer signed release is available.
        self.update_button = ttk.Button(status_row, width=0, style='HeadAccent.TButton', command=lambda: self.updates.install())
        self.show_update_button(self.updates.release)
        self.stage = ttk.Frame(main, style='Canvas.TFrame')
        self.stage.pack(fill='both', expand=True)
        self.stage.rowconfigure(0, weight=1)
        self.stage.columnconfigure(0, weight=1)
        self.drop_banner = DropBanner(main, self.theme)
        self.sidebar.lift()

    def _sync_sidebar_dock(self):
        btn = getattr(self, 'theme_toggle_button', None)
        if btn is not None and btn.winfo_exists():
            icon_key = 'side.sun' if self.theme.mode == 'dark' else 'side.moon'
            btn.configure(image=self.theme.icon(icon_key))

    def build_sidebar(self, animate=False):
        """Compact monochrome sidebar: single-line tool rows with vector icons and a bottom utility dock."""
        pad, expanded = self.theme.pad, self.sidebar_expanded
        self._ensure_scaled_icons()
        # Each layout gets its own overlay window, so the old and new sidebars can slide over one another.
        old_overlay = self.sidebar if self.sidebar_inner is not None else None
        overlay = ttk.Frame(self, style='Sidebar.TFrame') if old_overlay is not None else self.sidebar
        inner = ttk.Frame(overlay, style='Sidebar.TFrame')
        self.nav_buttons = {}
        self.nav_indicator = None
        self._indicator_y, self._indicator_job = None, None
        top = ttk.Frame(inner, style='Sidebar.TFrame', padding=pad(16, 18, 10, 16) if expanded else pad(10, 16, 10, 14))
        top.pack(fill='x')
        toggle = ttk.Button(top, width=0, image=self.theme.icon('side.collapse' if expanded else 'side.expand'),
                            style='SideToggle.TButton', command=self.toggle_sidebar)
        Tooltip(toggle, T('收起侧栏') if expanded else T('展开侧栏'))
        if expanded:
            toggle.pack(side='right', anchor='center', padx=(pad(4)[0], 0))
            if 'brand' in self.icons:
                ttk.Label(top, image=self.icons['brand'], style='Brand.TLabel').pack(side='left', padx=pad(0, 8))
            names = ttk.Frame(top, style='Sidebar.TFrame')
            names.pack(side='left', fill='x', expand=True)
            ttk.Label(names, text=app_name(), style='Brand.TLabel').pack(anchor='w')
            ttk.Label(names, text=f'v{APP_VERSION}', style='SidebarMuted.TLabel').pack(anchor='w')
            ttk.Label(inner, text=T('工具'), style='SidebarMuted.TLabel', padding=pad(20, 6, 0, 6)).pack(fill='x')
        else:
            if 'brand' in self.icons:
                ttk.Label(top, image=self.icons['brand'], style='Brand.TLabel').pack(pady=pad(0, 10))
            toggle.pack()
        for key, label, caption, _, _ in TOOLS:
            if expanded:
                button = ttk.Button(inner, text=f'  {label}', width=0, image=self.theme.icon(f'nav.{key}'),
                                    compound='left', style='Nav.TButton', command=lambda k=key: self.show(k))
            else:
                button = ttk.Button(inner, width=0, image=self.theme.icon(f'nav.{key}'), style='NavIcon.TButton',
                                    command=lambda k=key: self.show(k))
            Tooltip(button, f'{label} · {T(caption)}')
            button.pack(fill='x', padx=pad(10) if expanded else pad(8), pady=pad(1))
            self.nav_buttons[key] = button

        # Bottom utility dock: Settings, one-click Light/Dark toggle, and keyboard shortcuts.
        dock = ttk.Frame(inner, style='Sidebar.TFrame')
        dock.pack(side='bottom', fill='x', pady=pad(0, 10))
        ttk.Frame(dock, style='Divider.TFrame', height=1).pack(fill='x', padx=pad(12 if expanded else 10), pady=pad(0, 8))
        theme_icon = self.theme.icon('side.sun' if self.theme.mode == 'dark' else 'side.moon')
        if expanded:
            row = ttk.Frame(dock, style='Sidebar.TFrame', padding=pad(10, 0, 10, 0))
            row.pack(fill='x')
            gear = ttk.Button(row, text='  ' + T('设置'), width=0, image=self.theme.icon('side.gear'), compound='left',
                              style='Nav.TButton', command=self.open_settings)
            gear.pack(side='left', fill='x', expand=True)
            Tooltip(gear, T('设置') + ('  (⌘,)' if sys.platform == 'darwin' else '  (Ctrl+,)'))
            kbd = ttk.Button(row, width=0, image=self.theme.icon('side.keyboard'),
                             style='SideToggle.TButton', command=self.open_shortcuts)
            kbd.pack(side='right', padx=(pad(2)[0], 0))
            Tooltip(kbd, T('快捷键') + ('  (⌘/)' if sys.platform == 'darwin' else '  (Ctrl+/)'))
            tbtn = ttk.Button(row, width=0, image=theme_icon, style='SideToggle.TButton', command=self.toggle_theme)
            tbtn.pack(side='right', padx=(pad(2)[0], 0))
            Tooltip(tbtn, T('切换深色 / 浅色外观'))
        else:
            tbtn = ttk.Button(dock, width=0, image=theme_icon, style='NavIcon.TButton', command=self.toggle_theme)
            tbtn.pack(fill='x', padx=pad(8), pady=pad(1))
            Tooltip(tbtn, T('切换深色 / 浅色外观'))
            gear = ttk.Button(dock, width=0, image=self.theme.icon('side.gear'), style='NavIcon.TButton',
                              command=self.open_settings)
            gear.pack(fill='x', padx=pad(8), pady=pad(1))
            Tooltip(gear, T('设置'))
        self.settings_button = gear
        self.theme_toggle_button = tbtn
        self.sidebar_inner = inner
        self.highlight_nav(animate=False)
        self.update_idletasks()
        width = max(inner.winfo_reqwidth(), self.theme.px(184)) if expanded else max(inner.winfo_reqwidth(), self.theme.px(58))
        start = self._sidebar_width or width
        inner.place(x=0, y=0, relheight=1, width=width)

        def settle():
            if old_overlay is not None and old_overlay.winfo_exists():
                self.cancel_timers_of([old_overlay])
                old_overlay.destroy()
            self.sidebar = overlay
            overlay.place(x=0, y=0, relheight=1, width=width)
            overlay.lift()
            main = getattr(self, 'main', None)
            if main is None:
                self.sidebar_space.configure(width=width)
            else:
                self.freeze(main, True)
                try:
                    self.sidebar_space.configure(width=width)
                    self.update_idletasks()
                finally:
                    self.freeze(main, False)
            self._sidebar_width, self._sidebar_job = width, None
            self.after_idle(lambda: self.move_indicator(animate=False))
        if not animate or old_overlay is None or start == width:
            settle()
            return
        expanding = width > start
        mover, span = (overlay, width) if expanding else (old_overlay, start)
        if expanding:
            overlay.place(x=-span, y=0, relheight=1, width=span)
            overlay.lift()
        else:
            overlay.place(x=0, y=0, relheight=1, width=width)
            overlay.lift()
            old_overlay.lift()
        import time
        began = time.perf_counter()

        def step():
            t = min(1.0, (time.perf_counter() - began) * 1000 / SIDEBAR_SLIDE_MS)
            eased = 1 - (1 - t) ** 3
            x = -span * (1 - eased) if expanding else -span * eased
            mover.place(x=round(x), y=0, relheight=1, width=span)
            if t < 1:
                self._sidebar_job = self.after(8, step)
            else:
                settle()
        step()

    def highlight_nav(self, animate=True):
        expanded = self.sidebar_expanded
        for key, button in self.nav_buttons.items():
            if not button.winfo_exists():
                continue
            active = key == self.current
            button.configure(
                image=self.theme.icon(f'nav.{key}.active' if active else f'nav.{key}'),
                style=('NavActive.TButton' if active else 'Nav.TButton') if expanded else
                      ('NavIconActive.TButton' if active else 'NavIcon.TButton'))

    def move_indicator(self, animate=True):
        """Retained as a safe no-op: active state is communicated cleanly by the raised pill alone."""
        self._indicator_job = None

    def _instantiate_view(self, spec):
        key, _, _, module_name, class_name = spec
        view = getattr(importlib.import_module(module_name), class_name)(self.stage, self)
        snap = self._restoring_snapshots.get(key)
        if snap is not None:
            try:
                state_sync.restore_view_state(key, view, snap)
            except Exception:
                try:
                    view.close()
                finally:
                    self.cancel_timers_of([view])
                    view.destroy()
                raise
            del self._restoring_snapshots[key]
        return view

    def schedule_preload(self):
        """Build the other tools in the background after start-up, so the first switch to them is instant."""
        if getattr(self, '_preload_job', None) is None:
            self._preload_job = self.after(1200, self.preload_next)

    def preload_next(self):
        self._preload_job = None
        missing = [spec for spec in TOOLS if spec[0] not in self.views]
        if not missing or self._swap_job is not None or self._sidebar_job is not None:
            if missing:
                self._preload_job = self.after(600, self.preload_next)
            return
        spec = missing[0]
        try:
            view = self._instantiate_view(spec)
        except Exception:
            traceback.print_exc()
            return
        self.views[spec[0]] = view
        current = self.views.get(self.current)
        view.grid(row=0, column=0, sticky='nsew')
        if current is not None:
            view.lower(current)
        self.update_idletasks()
        if len(missing) > 1:
            self._preload_job = self.after(400, self.preload_next)

    def toggle_sidebar(self):
        if self._sidebar_job is not None:
            return
        self.sidebar_expanded = not self.sidebar_expanded
        self.prefs.set('sidebar_expanded', self.sidebar_expanded)
        self.build_sidebar(animate=True)

    def show_update_button(self, release):
        button = getattr(self, 'update_button', None)
        if button is None or not button.winfo_exists():
            return
        if release:
            button.configure(text=T('更新到 {version}').format(version=release['version']))
            button.pack(side='right', padx=self.theme.pad(0, 4), pady=self.theme.pad(2))
        else:
            button.pack_forget()

    def toggle_theme(self, _=None):
        self.set_theme('light' if self.theme.mode == 'dark' else 'dark')

    def open_shortcuts(self, _=None):
        window = getattr(self, 'shortcuts_window', None)
        if window is not None and window.winfo_exists():
            window.lift()
            window.focus_set()
            return
        self.shortcuts_window = ShortcutDialog(self)

    def open_settings(self, _=None):
        window = getattr(self, 'settings_window', None)
        if window is not None and window.winfo_exists():
            window.lift()
            window.focus_set()
            return
        from .settings import SettingsWindow
        self.settings_window = SettingsWindow(self)

    # ---------- navigation ----------
    def show(self, key):
        key = _canonical_tool(key)
        if key not in {t[0] for t in TOOLS}:
            key = TOOLS[0][0]
        if key == self.current:
            return
        first_time = key not in self.views
        switching = not first_time and self.views.get(self.current) is not None
        self.current = key
        self.highlight_nav(animate=False)
        if switching:
            self.flush_paint(self.sidebar)
        self.prefs.set('tool', key)
        if key not in self.views:
            spec = next(t for t in TOOLS if t[0] == key)
            self.status(T('正在加载 {tool} 工具…').format(tool=spec[1]), 'busy', timeout=None)
            self.config(cursor='watch')
            self.update_idletasks()
            try:
                self.views[key] = self._instantiate_view(spec)
            except Exception as error:
                self.config(cursor='')
                traceback.print_exc()
                messagebox.showerror(app_name(), T('{tool} 工具加载失败：\n{error}').format(tool=spec[1], error=error))
                self.status(T('加载失败'), 'error')
                self.current = None
                return
            finally:
                self.config(cursor='')
            self.status(T('就绪'))
        view = self.views[key]
        self.title(f'{app_name()} · {T(view.TITLE)}')
        if self._swap_job is not None:
            self.after_cancel(self._swap_job)
            self._swap_job = None

        def swap():
            self._swap_job = None
            if not view.winfo_manager():
                view.grid(row=0, column=0, sticky='nsew')
            view.tkraise()
            if switching:
                self.flush_paint(self.stage)
            refit = self._deferred.pop(view, None)
            if refit is not None:
                refit()
            if hasattr(view, 'on_show'):
                view.on_show()
        swap()
        if first_time:
            self.schedule_preload()

    @staticmethod
    def flush_paint(widget):
        """Paint pending changes now instead of when Windows gets round to it."""
        import _tkinter
        widget.update_idletasks()
        if sys.platform == 'win32':
            try:
                _win32_user32().RedrawWindow(int(widget.winfo_id()), None, None, 0x0100 | 0x0080)
            except Exception:
                pass
        while widget.tk.dooneevent(_tkinter.WINDOW_EVENTS | _tkinter.DONT_WAIT):
            pass
        widget.update_idletasks()

    def defer_if_hidden(self, view, callback):
        current = self.views.get(self.current)
        if current is None or current is view:
            return False
        self._deferred[view] = callback
        return True

    @staticmethod
    def freeze(widget, frozen):
        """Windows: suspend painting of a widget tree, then repaint it in one pass."""
        if sys.platform != 'win32':
            return
        try:
            hwnd = int(widget.winfo_id())
            user32 = _win32_user32()
            user32.SendMessageW(hwnd, 0x000B, 0 if frozen else 1, 0)  # WM_SETREDRAW
            if not frozen:
                user32.RedrawWindow(hwnd, None, None, 0x0001 | 0x0004 | 0x0080 | 0x0100)
        except Exception:
            pass

    def shortcut(self, name):
        view = self.views.get(self.current)
        if view is not None and hasattr(view, name):
            getattr(view, name)()
            return 'break'

    def _shortcut_undo(self, event=None):
        widget = getattr(event, 'widget', None) if event is not None else self.focus_get()
        if widget is not None and widget.winfo_class() in _UNDO_EXCLUDED_CLASSES:
            return
        view = self.views.get(self.current)
        if view is not None and hasattr(view, 'undo'):
            view.undo()
            return 'break'

    def _shortcut_redo(self, event=None):
        widget = getattr(event, 'widget', None) if event is not None else self.focus_get()
        if widget is not None and widget.winfo_class() in _UNDO_EXCLUDED_CLASSES:
            return
        view = self.views.get(self.current)
        if view is not None and hasattr(view, 'redo'):
            view.redo()
            return 'break'

    def send_to_rietveld(self, sample_path, cif_paths=(), wavelength=None):
        self.show('rietveld')
        view = self.views.get('rietveld')
        if view is not None:
            view.load_from_xrd(sample_path, cif_paths, wavelength=wavelength)

    send_to_xrefine = send_to_rietveld

    # ---------- drag and drop ----------
    def on_file_drag_state(self, active, x_root=None, y_root=None):
        view = self.views.get(self.current)
        prompt = None
        if view is not None and hasattr(view, 'on_file_drag'):
            prompt = view.on_file_drag(active, x_root, y_root)
        if active:
            self.drop_banner.show_prompt(prompt)
        else:
            self.drop_banner.hide_banner()

    def _dispatch_view_drop(self, view, paths, x_root=None, y_root=None):
        if view is None or not hasattr(view, 'handle_drop'):
            return False
        try:
            return bool(view.handle_drop(paths, x_root=x_root, y_root=y_root))
        except TypeError:
            return bool(view.handle_drop(paths))

    def on_file_drop(self, paths, x_root=None, y_root=None):
        self.on_file_drag_state(False)
        paths = [Path(p) for p in paths if p]
        if not paths:
            return
        if any(p.is_file() and (p.suffix.lower() in {'.instprm', '.prm', '.xye', '.xra'}
                               or p.name.lower().endswith(('.rietveld.json', '.xrefine.json'))) for p in paths):
            self.show('rietveld')
            rietveld_view = self.views.get('rietveld')
            if self._dispatch_view_drop(rietveld_view, paths, x_root, y_root):
                return
            if rietveld_view is None:
                names = ', '.join(p.name for p in paths[:3]) + ('…' if len(paths) > 3 else '')
                self.status(T('当前工具不支持拖入的文件格式：{names}').format(names=names), 'error')
            return
        view = self.views.get(self.current)
        if self._dispatch_view_drop(view, paths, x_root, y_root):
            return
        # Do not misroute or overwrite the error message if the active view recognized a file and rejected it.
        supports = getattr(view, '_is_supported_drop', None)
        if callable(supports) and any(supports(p) for p in paths):
            return
        # Smart routing when dropped files belong unambiguously to another tool.
        exts = {p.suffix.lower() for p in paths if p.is_file()}
        has_dir = any(p.is_dir() for p in paths)
        target = None
        if exts and exts <= {'.tif', '.tiff'}:
            target = 'tem'
        elif exts and exts <= {'.ms'}:
            target = 'gcms'
        elif has_dir and any(p.suffix.lower() == '.d' or any(p.glob('*.[dD]')) for p in paths if p.is_dir()):
            target = 'gcms'
        elif exts and exts <= {'.cif', '.xy', '.pdf', '.asc'}:
            target = 'xrd'
        elif has_dir and any((p / 'acqus').is_file() or any(p.glob('*/acqus')) or any(p.glob('*/*/acqus')) for p in paths if p.is_dir()):
            target = 'nmr'
        if target and target != self.current:
            self.show(target)
            target_view = self.views.get(target)
            if self._dispatch_view_drop(target_view, paths, x_root, y_root):
                return
        names = ', '.join(p.name for p in paths[:3]) + ('…' if len(paths) > 3 else '')
        self.status(T('当前工具不支持拖入的文件格式：{names}').format(names=names), 'error')

    # ---------- language ----------
    def _prepare_views_for_rebuild(self):
        try:
            state_sync.prepare_views_for_rebuild(self.views)
        except Exception:
            traceback.print_exc()

    def change_language(self, lang):
        if lang == get_language() or lang not in LANGUAGES:
            return
        self._prepare_views_for_rebuild()
        snapshots = self._capture_snapshots()
        self.prefs.set('language', lang)
        set_language(lang)
        self.updates.refresh_language()
        self.rebuild(snapshots=snapshots)

    def _capture_snapshots(self):
        snapshots = dict(getattr(self, '_restoring_snapshots', {}) or {})
        snapshots.update(state_sync.capture_all_views(self.views))
        return snapshots

    def rebuild(self, preserve_state=True, *, snapshots=None):
        """Recreate every widget in the active language while preserving open data and settings."""
        tool = self.current
        if snapshots is None:
            if preserve_state:
                self._prepare_views_for_rebuild()
            snapshots = self._capture_snapshots() if preserve_state else {}
        self.tasks.cancel()
        for view in self.views.values():
            if hasattr(view, 'close'):
                try:
                    view.close()
                except Exception:
                    traceback.print_exc()
        self.cancel_animations()
        if self._status_job is not None:
            self.after_cancel(self._status_job)
            self._status_job = None
        if sys.platform == 'darwin':
            try:
                self.configure(menu='')
            except tk.TclError:
                pass
        self.cancel_timers_of(self.winfo_children())
        for child in self.winfo_children():
            child.destroy()
        self.views, self.nav_buttons, self.current = {}, {}, None
        self._restoring_snapshots = snapshots
        self.theme.listeners.clear()
        self.theme.set_language(get_language())
        self.theme.apply()
        self.build()
        if sys.platform == 'darwin':
            self.build_mac_menubar()
        self.title(app_name())
        self.show(tool or TOOLS[0][0])

    def _emit_focus_event(self, virtual_event):
        target = self.focus_get()
        if target is not None:
            target.event_generate(virtual_event)

    def build_mac_menubar(self):
        """Native macOS top screen menu bar plus Apple menu Settings (⌘,) and Quit (⌘Q) hooks."""
        for cmd_name, callback in (('tk::mac::ShowPreferences', self.open_settings),
                                   ('tk::mac::Quit', self.request_close)):
            try:
                self.createcommand(cmd_name, callback)
            except tk.TclError:
                pass
        menubar = tk.Menu(self)
        try:
            apple = tk.Menu(menubar, name='apple', tearoff=False)
            menubar.add_cascade(menu=apple)
        except tk.TclError:
            pass

        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label=T('打开…'), accelerator='Command-O', command=lambda: self.shortcut('shortcut_open'))
        file_menu.add_command(label=T('保存 / 导出…'), accelerator='Command-S', command=lambda: self.shortcut('shortcut_save'))
        file_menu.add_command(label=T('复制图片'), accelerator='Shift-Command-C', command=lambda: self.shortcut('copy_image'))
        menubar.add_cascade(label=T('文件'), menu=file_menu)

        edit_menu = tk.Menu(menubar, tearoff=False)
        edit_menu.add_command(label=T('撤销'), accelerator='Command-Z', command=self._shortcut_undo)
        edit_menu.add_command(label=T('重做'), accelerator='Shift-Command-Z', command=self._shortcut_redo)
        edit_menu.add_separator()
        for label, accel, virt in ((T('剪切'), 'Command-X', '<<Cut>>'), (T('复制'), 'Command-C', '<<Copy>>'),
                                   (T('粘贴'), 'Command-V', '<<Paste>>'), (T('全选'), 'Command-A', '<<SelectAll>>')):
            edit_menu.add_command(label=label, accelerator=accel, command=lambda v=virt: self._emit_focus_event(v))
        menubar.add_cascade(label=T('编辑'), menu=edit_menu)

        view_menu = tk.Menu(menubar, tearoff=False)
        view_menu.add_command(label=T('刷新预览'), accelerator='Command-R', command=lambda: self.shortcut('shortcut_refresh'))
        view_menu.add_command(label=T('切换侧边栏'), command=self.toggle_sidebar)
        view_menu.add_separator()
        for idx, (tool_key, label, *_) in enumerate(TOOLS, 1):
            view_menu.add_command(label=label, accelerator=f'Command-{idx}', command=lambda k=tool_key: self.show(k))
        menubar.add_cascade(label=T('视图'), menu=view_menu)

        try:
            win_menu = tk.Menu(menubar, name='window', tearoff=False)
        except tk.TclError:
            win_menu = tk.Menu(menubar, tearoff=False)
        win_menu.add_command(label=T('最小化'), accelerator='Command-M', command=self.iconify)
        win_menu.add_command(label=T('缩放窗口'), command=lambda: self.state('zoomed'))
        menubar.add_cascade(label=T('窗口'), menu=win_menu)

        self.configure(menu=menubar)
        self._menubar = menubar

    # ---------- appearance ----------
    def set_theme(self, mode):
        self.theme.set(mode=mode)
        self.prefs.set('theme', self.theme.mode)

    def set_scale(self, scale):
        self.theme.set(scale=scale)
        self.prefs.set('scale', self.theme.scale)

    # ---------- status ----------
    def status(self, text, kind='info', timeout=8000):
        """kind: info | ok | error | busy. Messages fade back to 'Ready' after timeout ms."""
        if self._status_job is not None:
            self.after_cancel(self._status_job)
            self._status_job = None
        self.status_var.set(text)
        style = {'ok': 'StatusOk.TLabel', 'error': 'StatusError.TLabel', 'busy': 'StatusBusy.TLabel'}.get(kind, 'Status.TLabel')
        self.status_label.configure(style=style)
        self.status_dot.configure(style={'ok': 'DotOk.TLabel', 'error': 'DotError.TLabel', 'busy': 'DotBusy.TLabel'}.get(kind, 'Dot.TLabel'))
        if timeout:
            self._status_job = self.after(timeout, lambda: self.status(T('就绪'), timeout=None))
        if kind == 'busy':
            self.update_idletasks()

    def callback_error(self, exc, value, tb):
        traceback.print_exception(exc, value, tb)
        messagebox.showerror(app_name(), T('发生错误：\n{error}').format(error=value))

    def cancel_timers_of(self, widgets):
        """Cancel Tk timers whose callbacks belong to widgets about to be destroyed."""
        names, stack = set(), list(widgets)
        while stack:
            widget = stack.pop()
            names.update(getattr(widget, '_tclCommands', None) or ())
            stack.extend(widget.winfo_children())
        if not names:
            return
        for job in self.tk.splitlist(self.tk.call('after', 'info')):
            try:
                script = self.tk.splitlist(self.tk.call('after', 'info', job))[0]
            except tk.TclError:
                continue
            if any(word in names for word in self.tk.splitlist(script)):
                self.tk.call('after', 'cancel', job)

    def cancel_animations(self):
        for name in ('_swap_job', '_sidebar_job', '_indicator_job', '_preload_job'):
            job = getattr(self, name, None)
            if job is not None:
                self.after_cancel(job)
                setattr(self, name, None)

    def request_close(self):
        if state_sync.has_unsaved_work(self.views, self._restoring_snapshots):
            if not messagebox.askyesno(T('退出确认'), T('当前有打开的数据或未导出的修改，确定要退出吗？'), parent=self):
                return
        self.close()

    def close(self):
        self.cancel_animations()
        self.tasks.close()
        if getattr(self, '_drop_cleanup', None) is not None:
            self._drop_cleanup()
            self._drop_cleanup = None
        self.updates.stop()
        for view in self.views.values():
            if hasattr(view, 'close'):
                try:
                    view.close()
                except Exception:
                    traceback.print_exc()
        self.cancel_timers_of(self.winfo_children())
        for job in self.tk.splitlist(self.tk.call('after', 'info')):
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
        if sys.platform == 'darwin':
            for cmd_name in ('tk::mac::ShowPreferences', 'tk::mac::Quit'):
                try:
                    self.deletecommand(cmd_name)
                except tk.TclError:
                    pass
            try:
                self.configure(menu='')
            except tk.TclError:
                pass
        self.destroy()


def main():
    if os.name == 'nt':
        try:
            import ctypes as ct
            shcore = ct.WinDLL('shcore')
            shcore.SetProcessDpiAwareness.argtypes = (ct.c_int,)
            shcore.SetProcessDpiAwareness.restype = ct.c_long
            shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    tool = sys.argv[1] if len(sys.argv) > 1 else None
    LabStudio(tool).mainloop()

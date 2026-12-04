"""Settings window, opened from the sidebar footer (or Ctrl+, / ⌘,). Every change applies immediately."""
import os
import subprocess
import sys
import tkinter as tk
from tkinter import ttk

from .i18n import T, LANGUAGES, get_language, app_name
from .paths import APP_VERSION, data_directory
from .theme import SCALES
from .widgets import section, Form, Tooltip


class SettingsWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.withdraw()
        self.app = app
        self.theme = app.theme  # section() looks up .theme on the toplevel
        self.title(T('设置'))
        self.transient(app)
        self.resizable(False, False)
        d, px = self.theme.d, self.theme.px
        outer = ttk.Frame(self, style='Canvas.TFrame', padding=(d(18), d(16), d(18), d(16)))
        outer.pack(fill='both', expand=True)
        head = ttk.Frame(outer, style='Canvas.TFrame')
        head.pack(fill='x', padx=d(6), pady=(0, d(8)))
        ttk.Label(head, text=T('设置'), style='Title.TLabel').pack(side='left')
        ttk.Label(head, text=T('修改即时生效'), style='Sub.TLabel').pack(side='right', anchor='s', pady=(0, d(3)))

        # 1. Appearance & Language (compact grouped rows)
        body = section(outer, T('外观与语言'), first=True,
                       tip=T('切换语言会重新载入界面，已打开的数据和设置会自动保留。'))
        form = Form(body, self.theme, label_width=13)
        track = ttk.Frame(form, style='CardTrack.TFrame', padding=d(3))
        self.mode_buttons = {}
        for i, (mode, label) in enumerate((('light', T('浅色')), ('dark', T('深色')))):
            button = ttk.Button(track, text=label, width=0, style='Seg.TButton', command=lambda m=mode: self.set_mode(m))
            button.grid(row=0, column=i, sticky='nsew')
            track.columnconfigure(i, weight=1, uniform='mode')
            self.mode_buttons[mode] = button
        form.widget(T('主题'), track)
        self.scale = tk.StringVar(self, value=self.theme.scale)
        box = form.combo(T('界面大小'), self.scale, SCALES)
        box.bind('<<ComboboxSelected>>', lambda e: self._on_scale())
        self.language = tk.StringVar(self, value=LANGUAGES[get_language()])
        lbox = form.combo('Language / 语言', self.language, LANGUAGES.values())
        lbox.bind('<<ComboboxSelected>>', lambda e: self.change_language())

        # 2. Updates & Data Storage (combined sleek row card)
        body = section(outer, T('更新与存储'),
                       tip=T('更新包经过数字签名验证，下载、安装和重启前都会先征求你的同意。偏好设置保存在下方目录，不会写入程序文件夹。'))
        updates = app.updates
        uform = Form(body, self.theme, label_width=13)
        self.auto_update = tk.BooleanVar(self, value=updates.automatic)
        uform.switch(T('启动时自动检查'), self.auto_update,
                     command=lambda: updates.set_automatic(self.auto_update.get()))
        urow = ttk.Frame(body)
        urow.pack(fill='x', pady=(d(6), d(2)))
        self.update_status = ttk.Label(urow, textvariable=updates.status, style='Hint.TLabel',
                                       wraplength=px(240), justify='left')
        self.update_status.pack(side='left', fill='x', expand=True, padx=(0, d(10)))
        ttk.Button(urow, text=T('检查更新'), width=0, command=lambda: updates.check(manual=True)).pack(side='right')

        ttk.Frame(body, style='Divider.TFrame', height=1).pack(fill='x', pady=d(10))

        srow = ttk.Frame(body)
        srow.pack(fill='x')
        data_path = str(data_directory())
        sinfo = ttk.Frame(srow)
        sinfo.pack(side='left', fill='x', expand=True, padx=(0, d(10)))
        ttk.Label(sinfo, text=T('数据目录'), style='Muted.TLabel').pack(anchor='w')
        self.path_label = ttk.Label(sinfo, text=data_path, style='MonoSmall.TLabel',
                                    wraplength=px(240), justify='left')
        self.path_label.pack(anchor='w', pady=(d(2), 0))
        Tooltip(self.path_label, data_path, side='top')
        ttk.Button(srow, text=' ' + T('打开'), width=0, image=self.theme.icon('folder'), compound='left',
                   command=self.open_data).pack(side='right', anchor='center')

        # 3. Minimal About strip
        about = section(outer, T('关于'))
        arow = ttk.Frame(about)
        arow.pack(fill='x')
        ttk.Label(arow, text=app_name(), style='TLabel', font=self.theme.fonts['bold']).pack(side='left')
        ttk.Label(arow, text=f'v{APP_VERSION}  ·  MIT', style='MonoSmall.TLabel').pack(side='right')
        ttk.Label(about, text=T('XRD · Rietveld · TEM · UV-Vis · NMR  (Greenbean0123)'),
                  style='Hint.TLabel', wraplength=px(360), justify='left').pack(anchor='w', pady=(d(4), 0))

        self.bind('<Escape>', lambda e: self.destroy())
        self._unsub_theme = self.theme.subscribe(self.paint, owner=self)
        self.paint()
        self._fit_geometry()
        self.deiconify()
        self.theme.sync_window_chrome(self)
        self.focus_set()

    def _fit_geometry(self):
        self.update_idletasks()
        app = self.app
        min_y = 32 if sys.platform == 'darwin' else 0
        x = app.winfo_rootx() + (app.winfo_width() - self.winfo_reqwidth()) // 2
        y = app.winfo_rooty() + max(20, (app.winfo_height() - self.winfo_reqheight()) // 3)
        self.geometry(f'+{max(0, x)}+{max(min_y, y)}')

    def _on_scale(self):
        self.app.set_scale(self.scale.get())
        if self.winfo_exists():
            self.update_status.configure(wraplength=self.theme.px(240))
            self.path_label.configure(wraplength=self.theme.px(240))
            self._fit_geometry()

    def paint(self):
        if not self.winfo_exists():
            return
        self.configure(background=self.theme.c['canvas'])
        self.theme.sync_window_chrome(self)
        for mode, button in self.mode_buttons.items():
            button.configure(style='SegActive.TButton' if mode == self.theme.mode else 'Seg.TButton')

    def set_mode(self, mode):
        self.app.set_theme(mode)

    def change_language(self):
        lang = next(k for k, v in LANGUAGES.items() if v == self.language.get())
        if lang != get_language():
            self.destroy()
            self.app.change_language(lang)

    def open_data(self):
        folder = data_directory()
        folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == 'win32':
            os.startfile(str(folder))
        else:
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(folder)])

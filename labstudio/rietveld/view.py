"""Powder refinement workbench and interactive crystal preview."""
import math
import re
import time
import tkinter as tk
from copy import deepcopy
from pathlib import Path
from threading import Event
from tkinter import filedialog, messagebox, ttk

from matplotlib.figure import Figure
from PIL import ImageTk

from ..i18n import T, T_short, get_language
from ..widgets import (DropZone, EmptyState, Form, PlotToolbar, PreviewSwitch, Segmented, ToolLayout,
                       button_row, copy_plot_image, figure_canvas, fit_figure, hint, mark_valid, section)
from . import core, structure3d


PATTERNS = {'.csv', '.xy', '.xye', '.xra', '.dat', '.txt', '.asc'}
PATTERN_GLOB = ' '.join('*' + suffix for suffix in sorted(PATTERNS))
INSTRUMENT_FILES = {'.instprm', '.prm'}
PRESETS = (
    ('cu_kalpha', 'Cu Kα 双波长'), ('cu_ka1', 'Cu Kα₁'), ('mo_kalpha', 'Mo Kα'),
    ('co_kalpha', 'Co Kα'), ('synchrotron', '同步辐射'),
)
WEIGHT_MODES = (
    ('auto', '自动 (文件 σ / 泊松)'),
    ('poisson', '泊松计数 (√Y)'),
    ('unit', '等权重 (w = 1)'),
)
INSTRUMENT_FIELDS = (
    ('wavelength1', 'λ₁ (Å)'), ('wavelength2', 'λ₂ (Å)'), ('kalpha_ratio', 'λ₂ / λ₁ 强度比'),
    ('u', 'U'), ('v', 'V'), ('w', 'W'), ('x', 'X'), ('y', 'Y'), ('sh_l', 'SH/L'),
    ('zero', '零点偏移 (°)'), ('displacement', '样品位移'),
)
CELL_FIELDS = ('a', 'b', 'c', 'alpha', 'beta', 'gamma')
CELL_LABELS = ('a (Å)', 'b (Å)', 'c (Å)', 'α (°)', 'β (°)', 'γ (°)')
VIEWS = {'iso': 'Iso', 'a': 'a [100]', 'b': 'b [010]', 'c': 'c [001]', '111': '[111]'}
MODES = {'rietveld': 'Rietveld', 'lebail': 'Le Bail'}
METRICS = {'rwp': 'Rwp (%)', 'rp': 'Rp (%)', 'rexp': 'Rexp (%)', 'gof': 'GOF (χ²)'}
STAGE_TITLES = {'S0': '比例因子与背景', 'S1': '零点、样品位移与晶胞', 'S2': '峰形、尺寸与微应变',
                'S3': '择优取向', 'S4': '原子坐标', 'S5': '热参数 (Uiso)', 'Joint': '联合精修'}
GATE_REASONS = {
    'Scale and background fitted': '已拟合比例因子与背景',
    'No selected parameters': '未选中可精修参数',
    'No refinement cycles requested': '精修循环数为零',
    'Rwp improved': 'Rwp 降低',
    'No improvement within the physical limits': '在物理约束内未降低 Rwp',
}
PLOT_DEFAULTS = dict(title='', width_cm='18', height_cm='11.5', font_size='10', subtract_bkg=False,
                     show_phase_curves=False, zoom_min='', zoom_max='')
FIT_TASK = 'rietveld_fit'
PROJECT_SUFFIX = '.rietveld.json'
PROJECT_SUFFIXES = ('.rietveld.json', '.xrefine.json')


def _is_project_path(path):
    helper = getattr(core, 'is_project_file', None)
    if callable(helper):
        return bool(helper(path))
    return Path(path).name.lower().endswith(PROJECT_SUFFIXES)
HISTORY_LIMIT = 25
EXPORT_DPI = 300
PIXEL_LIMIT = 100_000_000
NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
INTERVAL = re.compile(rf'\s*({NUMBER})\s*[-–—:]\s*({NUMBER})\s*')


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def _optional_number(text):
    return _finite(text) if text.strip() else None


def _positive(text):
    value = _finite(text)
    if value <= 0:
        raise ValueError
    return value


def _nonnegative(text):
    value = _finite(text)
    if value < 0:
        raise ValueError
    return value


def _background_order(text):
    value = int(text)
    if not 0 <= value <= 30:
        raise ValueError
    return value


def _instrument_for_wavelength(wavelength):
    lam = _positive(wavelength)
    if 1.539 <= lam <= 1.545:
        instrument = core.default_instrument('cu_kalpha')
        instrument.update(wavelength1=lam, wavelength2=1.54439, kalpha_ratio=0.5)
        return instrument
    if 0.707 <= lam <= 0.715:
        instrument = core.default_instrument('mo_kalpha')
        instrument['wavelength1'] = lam
        return instrument
    if 1.787 <= lam <= 1.794:
        instrument = core.default_instrument('co_kalpha')
        instrument['wavelength1'] = lam
        return instrument
    instrument = core.default_instrument('cu_ka1')
    instrument.update(wavelength1=lam, wavelength2=None, kalpha_ratio=0.0)
    return instrument


def _instrument_matches(left, right):
    keys = (set(left) | set(right)) - {'warnings'}
    return (all(left.get(k) == right.get(k) for k in keys)
            and not left.get('warnings') and not right.get('warnings'))


def _phase_source_key(phase):
    path = phase.get('path')
    if not path:
        return None
    try:
        resolved = str(Path(path).resolve())
    except OSError:
        resolved = str(path)
    return resolved, int(phase.get('block_index', 0))


def _angles_match(first, second, tol=1e-4):
    return all(abs(((float(a) - float(b) + 180.0) % 360.0) - 180.0) <= tol for a, b in zip(first, second))


def _site_with_occ(name, occ):
    if occ is not None and math.isfinite(occ) and occ < 0.999:
        return f'{name} ({occ:.3g})'
    return name


def _exclusions(text):
    ranges = []
    for part in re.split('[,，;；]', text.strip()) if text.strip() else ():
        match = INTERVAL.fullmatch(part)
        if not match:
            raise ValueError
        low, high = map(_finite, match.groups())
        if low >= high:
            raise ValueError
        ranges.append([low, high])
    return ranges


def _hkl(text):
    values = [int(value) for value in re.split(r'[\s,，]+', text.strip(' ()'))]
    if len(values) != 3 or not any(values):
        raise ValueError
    return values


def _display(value, sigma=None, digits=4):
    if value is None or not math.isfinite(value):
        return '—'
    text = f'{value:.{digits}f}'
    if sigma is not None and math.isfinite(sigma):
        text += f' ± {sigma:.{digits}f}'
    return text


def _check(value):
    return '●' if value else '○'


class _FitToken:
    """Stop the engine without cancelling delivery of its accepted result."""

    def __init__(self, runner_token, stop):
        self.runner_token = runner_token
        self.stop = stop

    @property
    def cancelled(self):
        return self.stop.is_set() or self.runner_token.cancelled

    def progress(self, value, message=''):
        if not self.cancelled:
            self.runner_token.progress(value, message)


class RietveldView(ttk.Frame):
    TITLE = 'Rietveld 粉末精修'

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app, self.theme = app, app.theme
        self.project = core.default_project()
        self.pattern = self.result = self.project_path = None
        self.history, self.future = [], []
        self._revision = self._serial = self._saved_revision = 0
        self._saved_plot = dict(PLOT_DEFAULTS)
        self.selected_phase_id = None
        self.preview_mode = 'rietveld'
        self.angles, self.zoom = structure3d.preset_angles(), 1.0
        self.vars = {}
        self._inputs, self._plot_fields = {}, {}
        self._lock_during_fit, self._phase_controls = [], []
        self._trees, self._flow_bars = [], []
        self._syncing = False
        self._input_job = self._plot_job = self._resize_job = self._crystal_job = None
        self._fit_stop = self._drag = self._scene = self._scene_key = self._crystal_photo = None
        self._geometry_open = True
        self.fit_buttons, self.step_buttons = [], []

        layout = ToolLayout(self, self.theme, T(self.TITLE), T('粉末衍射精修、定量物相分析与晶体结构查看'),
                            controls_width=442)
        self.fit_buttons.append(layout.action(T('开始精修 (Fit)'), self.toggle_fit, accent=True))
        self.step_buttons.append(layout.action(T('单步阶段'), self.step_fit))
        self.project_menu_button = layout.menu_action(T('项目 ▾'), self._project_menu_items)
        self.pages = Segmented(layout.controls, self.theme)
        self.pages.pack(fill='both', expand=True)
        self.build_data(self.pages.add(T_short('数据与仪器')))
        self.build_phases(self.pages.add(T_short('物相与原子')))
        self.build_diagnostics(self.pages.add(T_short('精修与诊断')))
        self.build_export(self.pages.add(T_short('图形与导出')))
        self.build_preview(layout.preview)
        self.demo_button = self.empty.action_buttons[0]
        self._lock_during_fit.append(self.demo_button)
        self._sync_inputs()
        self._refresh()
        self.theme.subscribe(self.paint, owner=self)
        self.paint()

    def _project_menu_items(self):
        idle = self._fit_stop is None
        has_data = bool(self._has_data() or self.project_path)
        has_result = self.result is not None
        has_phase = self._phase() is not None
        prefs = getattr(self.app, 'prefs', None)
        recent_fn = getattr(prefs, 'recent', None)
        recents = recent_fn('rietveld_projects') if callable(recent_fn) else []
        recent_items = [(Path(p).name, lambda path=p: self.open_project(path), idle) for p in recents]
        if recent_items and callable(getattr(prefs, 'clear_recent', None)):
            recent_items.extend([None, (T('清空最近记录'), lambda: prefs.clear_recent('rietveld_projects'))])
        return [
            (T('打开项目…'), self.open_project, idle),
            (T('保存项目…'), self.save_project, idle and has_data),
            ('submenu', T('最近打开'), recent_items),
            None,
            (T('PbSO₄ 示例'), self.load_demo, idle),
            None,
            (T('导出精修图…'), self.export_figure, has_result),
            (T('导出精修 CIF…'), self.export_cif, has_phase),
            (T('导出全部结果表 (CSV)…'), self.export_results, has_result),
            (T('复制图片'), self.copy_image, has_result or has_phase),
        ]

    def _remember_project(self, path):
        remember = getattr(getattr(self.app, 'prefs', None), 'remember_recent', None)
        if callable(remember):
            remember('rietveld_projects', path)

    def _var(self, key, value):
        var_type = tk.BooleanVar if isinstance(value, bool) else tk.StringVar
        self.vars[key] = var_type(self, value=value)
        return self.vars[key]

    def _input(self, key, label, var, widget, parse=lambda value: value):
        self._inputs[key] = (label, var, widget, parse)
        self._lock_during_fit.append(widget)
        var.trace_add('write', self._schedule_inputs)
        if isinstance(widget, (ttk.Entry, ttk.Spinbox)) and not isinstance(widget, ttk.Combobox):
            widget.bind('<Return>', lambda e: self._apply_inputs(report=True))

    def _entry(self, form, key, label, parse=_finite):
        var = tk.StringVar(self)
        self._input(key, label, var, form.entry(label, var), parse)

    def _field_pair(self, form, label, start, end):
        low, high = tk.StringVar(self), tk.StringVar(self)
        pair = form.pair(label, low, high)
        self._input(start, label, low, pair.entries[0], _finite)
        self._input(end, label, high, pair.entries[1], _finite)

    def build_data(self, page):
        data = section(page, T('衍射数据'), first=True,
                       tip=T('剔除区间格式例如 28.1–28.6, 44.0–45.2。支持直接将衍射谱、CIF、.instprm/.prm 或项目文件拖入窗口。'))
        self.drop = DropZone(data, self.theme, T('导入衍射谱…'), T('CSV / XY / XYE / XRA / DAT / TXT / ASC'),
                             self.import_pattern, height=62)
        self.drop.pack(fill='x')
        self.pattern_info = tk.StringVar(self)
        hint(data, '').configure(textvariable=self.pattern_info)
        form = Form(data, self.theme, label_width=13)
        self._field_pair(form, T('拟合范围 2θ (°)'), 'xmin', 'xmax')
        label = T('统计权重')
        var = tk.StringVar(self)
        self._input('weight_mode', label, var, form.choice(label, var, WEIGHT_MODES))
        self._entry(form, 'exclude', T('剔除区间 (°)'), _exclusions)

        instrument = section(page, T('仪器参数'), tip=T('单波长仪器可将 λ₂ 留空。导入 .instprm/.prm 可自动标定仪器峰宽。'))
        form = Form(instrument, self.theme, label_width=13)
        self.preset = tk.StringVar(self)
        preset = form.choice(T('仪器模板'), self.preset, PRESETS)
        preset.bind('<<ComboboxSelected>>', self._select_preset, add='+')
        self._lock_during_fit.append(preset)
        button = ttk.Button(form, text=T('导入 .instprm/.prm…'), command=self.import_instrument)
        self._lock_during_fit.append(button)
        form.widget('', button)
        parsers = {'wavelength1': _positive, 'wavelength2': lambda text: _positive(text) if text.strip() else None,
                   'kalpha_ratio': _nonnegative, 'sh_l': _nonnegative}
        for key, label in INSTRUMENT_FIELDS:
            self._entry(form, key, T(label), parsers.get(key, _finite))
        for key, label in (('refine_zero', T('精修零点偏移')),
                           ('refine_displacement', T('精修样品位移')),
                           ('refine_instrument_uvw', T('精修仪器峰宽 (U/V/W/SH/L)'))):
            var = tk.BooleanVar(self)
            self._input(key, label, var, form.check(label, var))
        self.instrument_warning = tk.StringVar(self)
        self.instrument_warning_label = hint(instrument, '')
        self.instrument_warning_label.configure(textvariable=self.instrument_warning, style='RietveldWarning.TLabel')
        self.instrument_warning_label.pack_forget()

        background = section(page, T('背景模型'))
        form = Form(background, self.theme, label_width=13)
        label = T('背景类型')
        var = tk.StringVar(self)
        self._input('background', label, var, form.choice(label, var, (('chebyshev', 'Chebyshev'),
                                                                       ('whittaker', 'Whittaker'))))
        label = T('Chebyshev 阶数')
        var = tk.StringVar(self)
        self._input('order', label, var, form.spin(label, var, 0, 24, 1), _background_order)
        self._entry(form, 'log_lambda', T('Whittaker 平滑度 log λ'))

    def _layout_tree(self, tree, columns, horizontal):
        heading_font = self.theme.fonts['caps']
        small_font = self.theme.fonts['small']
        pad = self.theme.px(18)
        last_index = len(columns) - 1
        for index, (key, title, width) in enumerate(columns):
            text_w = max(heading_font.measure(title), small_font.measure(title)) + pad
            col_w = max(self.theme.px(width), text_w)
            min_w = col_w if horizontal else max(self.theme.px(min(width, 40)), text_w)
            stretch = (not horizontal) or (index == last_index)
            tree.column(key, width=col_w, minwidth=min_w, stretch=stretch, anchor='center')

    def _tree(self, parent, columns, height, *, selectmode='browse', horizontal=False):
        columns = tuple(columns)
        frame = ttk.Frame(parent)
        frame.pack(fill='x')
        frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(frame, show='headings', columns=[key for key, _, _ in columns],
                            height=height, selectmode=selectmode)
        tree.grid(row=0, column=0, sticky='ew')
        scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        scroll.grid(row=0, column=1, sticky='ns')
        tree.configure(yscrollcommand=scroll.set)
        if horizontal:
            hbar = ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
            hbar.grid(row=1, column=0, sticky='ew')
            tree.configure(xscrollcommand=hbar.set)
        for key, title, _ in columns:
            tree.heading(key, text=title)
        self._layout_tree(tree, columns, horizontal)
        self._trees.append((tree, columns, horizontal))
        return tree

    def build_phases(self, page):
        phases = section(page, T('物相列表'), first=True,
                         tip=T('质量分数 wt% 在已启用的 Rietveld 晶相内归一化（不含 Le Bail 与非晶相）。'))
        self.phase_tree = self._tree(phases, (
            ('enabled', T('启用'), 45), ('name', T('物相'), 88), ('spacegroup', T('空间群'), 67),
            ('mode', T('模式'), 69), ('weight', T('wt% ± σ'), 81),
        ), 4, horizontal=True)
        self.phase_tree.bind('<<TreeviewSelect>>', self._phase_selected)
        self.phase_tree.bind('<Button-1>', self._phase_click)
        self.phase_tree.bind('<space>', self._toggle_phase_key)
        row = button_row(phases, [(T('添加 CIF'), self.add_cif), (T('移除'), self.remove_phase)], pady=(8, 4))
        add, remove = row.winfo_children()
        add.configure(style='SoftAccent.TButton')
        self._lock_during_fit.append(add)
        self._phase_controls.append(remove)
        form = Form(phases, self.theme)
        self.phase_mode = tk.StringVar(self)
        mode = form.choice(T('精修模式'), self.phase_mode, MODES.items())
        mode.bind('<<ComboboxSelected>>', lambda e: self._edit_phase(mode=self.phase_mode.get()), add='+')
        self._phase_controls.append(mode)
        self.warning = tk.StringVar(self)
        self.warning_label = hint(phases, '')
        self.warning_label.configure(textvariable=self.warning, style='RietveldWarning.TLabel')

        cell = section(page, T('晶胞与择优取向'))
        lattice = ttk.Frame(cell)
        lattice.pack(fill='x')
        lattice.columnconfigure((1, 3), weight=1)
        self.cell_values = {}
        for index, (key, label) in enumerate(zip(CELL_FIELDS, CELL_LABELS)):
            row, col = index // 2, 2 * (index % 2)
            ttk.Label(lattice, text=T(label), style='Muted.TLabel').grid(row=row, column=col, sticky='w',
                                                                      padx=(0, self.theme.d(5)))
            self.cell_values[key] = tk.StringVar(self)
            ttk.Label(lattice, textvariable=self.cell_values[key], style='MonoSmall.TLabel').grid(
                row=row, column=col + 1, sticky='w', pady=self.theme.d(2))
        self.profile_summary = tk.StringVar(self, value='—')
        profile_row = ttk.Frame(cell)
        profile_row.pack(fill='x', pady=self.theme.pad(4, 2))
        ttk.Label(profile_row, text=T('物相峰形'), style='Muted.TLabel').pack(side='left', padx=(0, self.theme.d(6)))
        ttk.Label(profile_row, textvariable=self.profile_summary).pack(side='left', fill='x', expand=True)
        form = Form(cell, self.theme)
        self.phase_flags = {}
        for key, label in (('refine_cell', T('精修晶胞参数')), ('refine_profile', T('精修物相峰形')),
                           ('orientation', T('March–Dollase 择优取向'))):
            var = self.phase_flags[key] = tk.BooleanVar(self)
            command = self._edit_orientation if key == 'orientation' else lambda k=key, v=var: self._edit_phase(**{k: v.get()})
            self._phase_controls.append(form.check(label, var, command))
        self.orientation_hkl = tk.StringVar(self)
        self.orientation_ratio = tk.StringVar(self)
        self.hkl_entry = form.entry(T('择优取向 (hkl)'), self.orientation_hkl)
        self.hkl_entry.bind('<Return>', self._edit_orientation)
        self.hkl_entry.bind('<FocusOut>', self._edit_orientation)
        form.widget(T('March–Dollase 比值'), ttk.Label(form, textvariable=self.orientation_ratio))
        self._phase_controls.append(self.hkl_entry)

        atoms = section(page, T('原子位点'),
                        tip=T('点击精修列切换勾选状态。对称性固定的坐标以 — 标记。'))
        self.atom_tree = self._tree(atoms, (
            ('label', T('位点'), 58), ('xyz', T('精修 xyz'), 65), ('u_flag', T('精修 Uiso'), 69),
            ('x', T('x'), 58), ('y', T('y'), 58), ('z', T('z'), 58),
            ('occ', T('占位率'), 65), ('uiso', T('Uiso (Å²)'), 77),
        ), 5, horizontal=True)
        self.atom_tree.bind('<Button-1>', self._atom_click)
        self.atom_tree.bind('<space>', lambda e: self._toggle_atom_key('refine_xyz'))
        self.atom_tree.bind('<Shift-space>', lambda e: self._toggle_atom_key('refine_uiso'))
        row = button_row(atoms, [(T('全选精修'), lambda: self._set_atom_flags(True)),
                                 (T('全取消'), lambda: self._set_atom_flags(False))], pady=(8, 0))
        self._phase_controls.extend(row.winfo_children())

    def build_diagnostics(self, page):
        d = self.theme.d
        body = section(page, T('拟合指标'), first=True)
        grid = ttk.Frame(body)
        grid.pack(fill='x')
        self.metric_values = {}
        for i, (key, label) in enumerate(METRICS.items()):
            row, col = divmod(i, 2)
            tile = ttk.Frame(grid, style='Tile.TFrame', padding=self.theme.pad(12, 9))
            tile.grid(row=row, column=col, padx=(0 if col == 0 else d(4), d(4) if col == 0 else 0),
                      pady=d(3), sticky='nsew')
            grid.columnconfigure(col, weight=1, uniform='metric')
            ttk.Label(tile, text=T(label), style='Subtle.TLabel').pack(anchor='w')
            self.metric_values[key] = tk.StringVar(self, value='—')
            ttk.Label(tile, textvariable=self.metric_values[key], style='RietveldMetric.TLabel').pack(anchor='w', pady=(d(2), 0))
        self.quality_badge = ttk.Frame(body, style='BadgeInfo.TFrame', padding=self.theme.pad(11, 7))
        self.quality_title_var = tk.StringVar(self, value='')
        self.quality_advice_var = tk.StringVar(self, value='')
        self.quality_title = ttk.Label(self.quality_badge, textvariable=self.quality_title_var, style='BadgeInfo.TLabel')
        self.quality_title.pack(anchor='w')
        self.quality_advice = ttk.Label(self.quality_badge, textvariable=self.quality_advice_var,
                                        style='BadgeInfoSub.TLabel', wraplength=self.theme.px(340), justify='left')
        self.quality_advice.pack(anchor='w', pady=(d(2), 0))
        self.quality_badge.bind('<Configure>', lambda e: self.quality_advice.configure(wraplength=max(140, e.width - d(24))))

        fit = section(page, T('阶段精修'))
        self.fit_status = tk.StringVar(self)
        ttk.Label(fit, textvariable=self.fit_status, style='Muted.TLabel').pack(anchor='w')
        self.progress = ttk.Progressbar(fit, maximum=100, mode='determinate')
        self.progress.pack(fill='x', pady=self.theme.pad(6, 8))
        row = button_row(fit, [(T('开始精修 (Fit)'), self.toggle_fit), (T('单步阶段'), self.step_fit)])
        fit_button, step_button = row.winfo_children()
        fit_button.configure(style='SoftAccent.TButton')
        self.fit_buttons.append(fit_button)
        self.step_buttons.append(step_button)
        self.history_tree = self._tree(fit, (
            ('stage', T('阶段'), 47), ('before', T('初始 Rwp (%)'), 78), ('after', T('最终 Rwp (%)'), 78),
            ('accepted', T('门禁'), 59), ('reason', T('原因'), 150),
        ), 6, horizontal=True)
        self.stage_detail = tk.StringVar(self)
        hint(fit, '').configure(textvariable=self.stage_detail)
        self.history_tree.bind('<<TreeviewSelect>>', self._stage_selected)
        micro = section(page, T('尺寸与微应变'),
                        tip=T('基于物相洛伦兹展宽估算相干衍射畴尺寸 (K=0.9) 与微应变；固定标定仪器峰宽时物理意义更可靠。'))
        self.micro_tree = self._tree(micro, (('phase', T('物相'), 95), ('nm', T('晶粒尺寸 (nm)'), 112),
                                            ('strain', T('微应变 (%)'), 111)), 4, selectmode='none')

    def build_export(self, page):
        body = section(page, T('Rietveld 图版式'), first=True)
        form = Form(body, self.theme, label_width=13)
        for key, label in (('title', T('标题')), ('width_cm', T('宽度 (cm)')),
                           ('height_cm', T('高度 (cm)')), ('font_size', T('字号 (pt)'))):
            self._plot_fields[key] = form.entry(label, self._var(key, PLOT_DEFAULTS[key]))
        for key, label in (('subtract_bkg', T('扣除背景显示')), ('show_phase_curves', T('显示分相拟合曲线'))):
            form.switch(label, self._var(key, PLOT_DEFAULTS[key]))
        pair = form.pair(T('局部放大 2θ (°)'), self._var('zoom_min', ''), self._var('zoom_max', ''))
        self._plot_fields['zoom_min'], self._plot_fields['zoom_max'] = pair.entries
        for variable in self.vars.values():
            variable.trace_add('write', self.schedule_plot)

        export = section(page, T('导出'))
        button_row(export, [(T('导出精修图…'), self.export_figure), (T('复制图片'), self.copy_figure)])
        button_row(export, [(T('导出精修 CIF…'), self.export_cif),
                            (T('导出全部结果表 (CSV)…'), self.export_results)])

    def build_preview(self, parent):
        d = self.theme.d
        top = ttk.Frame(parent, style='Preview.TFrame')
        top.pack(fill='x', padx=d(12), pady=(d(8), 0))
        self.switch = PreviewSwitch(top, [('rietveld', T('Rietveld 精修图')), ('crystal3d', T('3D 晶体结构'))],
                                    self.switch_preview, self.theme)
        self.switch.pack(anchor='w')
        self.plot_panel = ttk.Frame(parent, style='Preview.TFrame')
        self.plot_stage = ttk.Frame(self.plot_panel, style='Preview.TFrame')
        self.plot_stage.pack(fill='both', expand=True)
        self.figure = Figure(figsize=(18 / 2.54, 11.5 / 2.54), dpi=100)
        self.canvas = figure_canvas(self.figure, self.plot_stage)
        self.toolbar = PlotToolbar(self.plot_panel, self.theme, self.canvas, on_copy=self.copy_figure)
        self.empty = EmptyState(self.plot_stage, self.theme, T('导入衍射谱与 CIF 结构以开始精修'),
                                actions=[(T('PbSO₄ 示例'), self.load_demo, True),
                                         (T('导入衍射谱与 CIF'), self.import_data, False)],
                                icon='rietveld')
        self.plot_stage.bind('<Configure>', self._resize_plot)
        self.build_crystal(parent)
        self.switch_preview(self.preview_mode)

    def _make_flow_bar(self, parent, *, pady=0, gap_x=4, gap_y=3):
        bar = ttk.Frame(parent, style='Preview.TFrame', height=self.theme.px(28))
        bar.pack(fill='x', pady=pady)
        bar.pack_propagate(False)
        items = []
        bar.bind('<Configure>', lambda e, b=bar, w=items, gx=gap_x, gy=gap_y: self._reflow_bar(b, w, gx, gy))
        self._flow_bars.append((bar, items, gap_x, gap_y))
        return bar, items

    def _reflow_bar(self, frame, widgets, gap_x=4, gap_y=3):
        if not widgets or not frame.winfo_exists():
            return
        avail = frame.winfo_width()
        if avail < 20:
            avail = self.crystal_panel.winfo_width() - 2 * self.theme.d(12)
        if avail < 20:
            avail = sum(max(1, widget.winfo_reqwidth()) for widget in widgets) + self.theme.d(gap_x) * len(widgets)
        gx, gy = self.theme.d(gap_x), self.theme.d(gap_y)
        x, y, row_h = 0, 0, 0
        placements = []
        for widget in widgets:
            w = max(1, widget.winfo_reqwidth())
            h = max(1, widget.winfo_reqheight())
            if x > 0 and x + w > avail:
                x = 0
                y += row_h + gy
                row_h = 0
            placements.append((widget, x, y, w, h))
            x += w + gx
            row_h = max(row_h, h)
        total_h = max(1, y + row_h)
        key = (total_h, tuple((px, py) for _, px, py, _, _ in placements))
        if getattr(frame, '_flow_key', None) == key:
            return
        frame._flow_key = key
        for widget, px, py, _, _ in placements:
            widget.place(x=px, y=py)
        frame.configure(height=total_h)

    def build_crystal(self, parent):
        d = self.theme.d
        self.crystal_panel = ttk.Frame(parent, style='Preview.TFrame', padding=self.theme.pad(12, 8, 12, 8))
        top = ttk.Frame(self.crystal_panel, style='Preview.TFrame')
        top.pack(fill='x')
        ttk.Label(top, text=T('物相'), style='Preview.TLabel').pack(side='left', padx=(0, d(5)))
        self.crystal_choice = ttk.Combobox(top, state='readonly', width=12)
        self.crystal_choice.pack(side='left', fill='x', expand=True, padx=(0, d(8)))
        self.crystal_choice.bind('<<ComboboxSelected>>', self._crystal_selected)
        ttk.Label(top, text=T('超晶胞'), style='Preview.TLabel').pack(side='left', padx=(0, d(5)))
        self.supercell = self._var('supercell', '1×1×1')
        cells = ttk.Combobox(top, values=(T('1×1×1'), T('2×2×2')), state='readonly', width=8,
                             textvariable=self.supercell)
        cells.pack(side='right')
        self.supercell.trace_add('write', self.schedule_crystal)

        directions, direction_items = self._make_flow_bar(self.crystal_panel, pady=self.theme.pad(5, 2), gap_x=3, gap_y=2)
        self.direction_buttons = {}
        for view in structure3d.PRESET_VIEWS:
            button = ttk.Button(directions, text=T(VIEWS[view]), width=0, style='PreviewTool.TButton',
                                command=lambda key=view: self.set_crystal_view(key))
            direction_items.append(button)
            self.direction_buttons[view] = button
        self._reflow_bar(directions, direction_items, gap_x=3, gap_y=2)

        toggles, toggle_items = self._make_flow_bar(self.crystal_panel, pady=self.theme.pad(2, 2), gap_x=8, gap_y=2)
        self.crystal_toggles = toggle_items
        for key, label, default in (('show_bonds', T('显示化学键'), True), ('show_cell', T('显示晶胞框'), True),
                                    ('show_labels', T('显示原子标签'), False)):
            variable = self._var(key, default)
            variable.trace_add('write', self.schedule_crystal)
            toggle_items.append(ttk.Checkbutton(toggles, text='  ' + label, variable=variable,
                                                style='RietveldPreview.TCheckbutton'))
        self._reflow_bar(toggles, toggle_items, gap_x=8, gap_y=2)

        actions, action_items = self._make_flow_bar(self.crystal_panel, pady=self.theme.pad(2, 2), gap_x=4, gap_y=2)
        for label, command in ((T('保存结构图…'), self.save_crystal), (T('复制图片'), self.copy_crystal)):
            action_items.append(ttk.Button(actions, text=label, width=0, style='PreviewTool.TButton', command=command))
        self._reflow_bar(actions, action_items, gap_x=4, gap_y=2)

        self.crystal_canvas = tk.Canvas(self.crystal_panel, highlightthickness=0, height=160,
                                        background=self.theme.c['surface'], cursor='fleur')
        self.crystal_canvas.pack(fill='both', expand=True, pady=self.theme.pad(6, 4))
        self.crystal_canvas.bind('<Configure>', self.schedule_crystal)
        self.crystal_canvas.bind('<ButtonPress-1>', self._crystal_press)
        self.crystal_canvas.bind('<B1-Motion>', self._crystal_drag)
        self.crystal_canvas.bind('<ButtonRelease-1>', self._crystal_release)
        for sequence in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
            self.crystal_canvas.bind(sequence, self._crystal_wheel)
        bottom = ttk.Frame(self.crystal_panel, style='Preview.TFrame')
        bottom.pack(fill='x')
        self.geometry_button = ttk.Button(bottom, style='PreviewTool.TButton', width=0, command=self.toggle_geometry)
        self.geometry_button.pack(side='left')
        self.geometry_panel = ttk.Frame(self.crystal_panel)
        self.geometry_tree = self._tree(self.geometry_panel, (
            ('site1', T('位点 1'), 76), ('site2', T('位点 2'), 76),
            ('count', T('计数'), 60), ('distance', T('键长 (Å)'), 94),
        ), 3, selectmode='none')
        hint(self.geometry_panel, T('按单个基础晶胞统计；括号内为部分占位率。'), pady=(4, 0))
        self._show_geometry()

    # ---------- project and model inputs ----------

    def _input_values(self):
        return {key: variable.get() for key, (_, variable, _, _) in self._inputs.items()}

    def _sync_preset(self):
        instrument = self.project['instrument']
        preset = next((key for key, values in core.INSTRUMENT_PRESETS.items() if _instrument_matches(instrument, values)),
                      None)
        self.preset.set(preset or (instrument['name'] if instrument.get('calibrated') else T('自定义仪器')))

    @staticmethod
    def _instrument_warning(text):
        match = re.fullmatch(r'Unsupported instrument parameter (.+?): (.+)', text)
        if match:
            return T('未支持的仪器参数 {key}：{value}').format(key=match[1], value=match[2])
        return T(text)

    def _sync_instrument_warnings(self):
        warnings = self.project['instrument'].get('warnings') or ()
        self.instrument_warning.set('\n'.join(self._instrument_warning(text) for text in warnings))
        if self.instrument_warning.get():
            self.instrument_warning_label.pack(fill='x', pady=self.theme.pad(6, 0))
        else:
            self.instrument_warning_label.pack_forget()

    def _sync_inputs(self):
        instrument, background = self.project['instrument'], self.project['background']
        excluded = self.project['excluded_regions']
        regions = ((region.get('xmin', region.get('start')), region.get('xmax', region.get('end')))
                   if isinstance(region, dict) else region for region in excluded)
        values = dict(weight_mode='auto', sampling_mode='auto', refine_instrument_uvw=False)
        values.update(self.project)
        values.update(instrument)
        values.update(background=background['method'], order=background['order'], log_lambda=background['log_lambda'],
                      exclude=', '.join(f'{a:g}–{b:g}' for a, b in regions))
        self._syncing = True
        try:
            for key, (_, variable, widget, _) in self._inputs.items():
                value = values[key]
                variable.set('' if value is None else value)
                mark_valid(widget, True)
        finally:
            self._syncing = False
        self._input_baseline = self._input_values()
        self._sync_preset()
        self._sync_instrument_warnings()

    def _schedule_inputs(self, *_):
        if self._syncing or self._fit_stop is not None:
            return
        self._cancel_job('_input_job')
        self._input_job = self.after(350, self._apply_inputs)

    def _apply_inputs(self, report=False):
        self._cancel_job('_input_job')
        raw = self._input_values()
        if raw == self._input_baseline:
            return True
        if self._fit_stop is not None:
            return False
        changes = {}
        error = None
        for key, value in raw.items():
            label, _, widget, parse = self._inputs[key]
            try:
                if value != self._input_baseline[key]:
                    changes[key] = parse(value)
                mark_valid(widget, True)
            except (ValueError, OverflowError):
                mark_valid(widget, False)
                error = error or T('请检查 {field} 的输入。').format(field=label)
        if error is None and changes.get('xmin', self.project['xmin']) >= changes.get('xmax', self.project['xmax']):
            for key in ('xmin', 'xmax'):
                mark_valid(self._inputs[key][2], False)
            error = T('2θ 范围的最小值必须小于最大值。')
        if error is not None:
            if report:
                self.app.status(error, 'error')
            return False

        project = deepcopy(self.project)
        for key, value in changes.items():
            if key in project['instrument']:
                project['instrument'][key] = value
            elif key == 'exclude':
                project['excluded_regions'] = value
            elif key in ('background', 'order', 'log_lambda'):
                project['background']['method' if key == 'background' else key] = value
            else:
                project[key] = value
        if project != self.project:
            reset = any(key not in ('refine_zero', 'refine_displacement', 'refine_instrument_uvw') for key in changes)
            try:
                self._commit(project, self.pattern, result=None if reset else self.result,
                             reset_fit=reset, sync_inputs=False)
            except Exception as exc:
                self.app.status(T('预览未更新：{error}').format(error=exc), 'error')
                return False
        self._input_baseline = raw
        self._sync_preset()
        return True

    def _select_preset(self, _=None):
        preset = self.preset.get()
        if not self._can_edit() or not self._apply_inputs(report=True):
            self._sync_preset()
            return
        project = deepcopy(self.project)
        project['instrument'] = core.default_instrument(preset)
        try:
            if project != self.project:
                self._commit(project, self.pattern, reset_fit=True)
        except Exception as error:
            self._sync_preset()
            self._error(T('仪器参数'), error)

    def _can_edit(self):
        if self._fit_stop is None:
            return True
        self.app.status(T('请先停止当前精修。'), 'busy')
        return False

    def _project_entry(self):
        return (self.project, self.pattern, self.selected_phase_id, self._revision, self.project_path, self._plot_state())

    @staticmethod
    def _push(stack, entry):
        stack.append(entry)
        del stack[:-HISTORY_LIMIT]

    def _commit(self, project, pattern, *, result=None, reset_fit=False, sync_inputs=True):
        if reset_fit:
            project.update(stage_cursor=0, history=[], last_result=None)
            for phase in project['phases']:
                phase.update(scale_sigma=None, weight_fraction=None, weight_sigma=None, cell_sigma={})
                for atom in phase['atoms']:
                    atom['sigma'] = {}
        if result is None and pattern is not None:
            result = self._evaluate(project, pattern)
        previous = self._project_entry()
        previous_result = self.result
        self.project, self.pattern, self.result = project, pattern, result
        try:
            if sync_inputs:
                self._sync_inputs()
            self._refresh(redraw=result is not previous_result)
        except Exception:
            self.project, self.pattern, self.selected_phase_id = previous[:3]
            self.result = previous_result
            self._sync_inputs()
            self._refresh()
            raise
        self._push(self.history, previous)
        self.future.clear()
        self._serial += 1
        self._revision = self._serial

    @staticmethod
    def _clear_stale_result(project):
        project['last_result'] = None
        for ph in project.get('phases', ()):
            ph.update(scale_sigma=None, weight_fraction=None, weight_sigma=None, cell_sigma={})
            for atom in ph.get('atoms', ()):
                atom['sigma'] = {}

    @classmethod
    def _evaluate(cls, project, pattern):
        result = core.evaluate_model(project, pattern)
        last = project.get('last_result')
        if last:
            is_fresh = getattr(core, 'is_last_result_fresh', None)
            if callable(is_fresh):
                fresh = bool(is_fresh(project, pattern))
            else:
                saved = last.get('metrics') or {}
                current = result.get('metrics') or {}
                fresh = (saved.get('n_points') in (None, current.get('n_points'))
                         and (saved.get('rwp') is None
                              or abs(float(saved['rwp']) - float(current['rwp'])) <= 1e-3))
            if fresh:
                result.update(last)
            else:
                cls._clear_stale_result(project)
        return result

    def _move_history(self, source, destination):
        if not self._can_edit() or not source:
            return
        project, pattern, selected, revision, path, plot = source[-1]
        try:
            result = self._evaluate(project, pattern) if pattern is not None else None
        except Exception as error:
            self._error(T('Rietveld'), error)
            return
        self._cancel_job('_input_job')
        self._push(destination, self._project_entry())
        source.pop()
        self.project, self.pattern, self.result = project, pattern, result
        self.selected_phase_id, self._revision, self.project_path = selected, revision, path
        self._set_vars(plot)
        self._sync_inputs()
        self._refresh()

    def undo(self):
        self._move_history(self.history, self.future)

    def redo(self):
        self._move_history(self.future, self.history)

    def _error(self, title, error):
        messagebox.showerror(title, T(str(error)), parent=self)

    @staticmethod
    def _cif_block_indices(path):
        list_blocks = getattr(core, 'list_cif_blocks', None)
        if callable(list_blocks):
            blocks = list_blocks(path)
            if blocks:
                return [int(block['index']) for block in blocks]
        return [0]

    def _import_files(self, paths, *, fresh=False, wavelength=None):
        if not self._can_edit():
            return False
        paths = [Path(path) for path in paths]
        project_paths = [path for path in paths if _is_project_path(path)]
        patterns = [path for path in paths if path.suffix.lower() in PATTERNS]
        instruments = [path for path in paths if path.suffix.lower() in INSTRUMENT_FILES]
        cifs = [path for path in paths if path.suffix.lower() == '.cif']
        if max(len(project_paths), len(patterns), len(instruments)) > 1:
            self._error(T('导入'), T('每次只能导入一个项目、衍射谱或仪器参数文件。'))
            return False
        if not (fresh or project_paths) and not self._apply_inputs(report=True):
            return False
        try:
            if project_paths:
                project = core.load_project_file(project_paths[0])
                plot = project.pop('plot', {})
                if not isinstance(plot, dict):
                    raise ValueError(T('版式设置无效。'))
                plot = {key: plot[key] if isinstance(plot.get(key), type(default)) else default
                        for key, default in PLOT_DEFAULTS.items()}
                pattern = core.read_pattern(project['pattern_path']) if project['pattern_path'] and not patterns else None
            elif fresh:
                project, pattern = core.default_project(), None
            else:
                project, pattern = deepcopy(self.project), self.pattern
            if patterns:
                pattern = core.read_pattern(patterns[0])
                project.update(pattern_path=pattern['path'], xmin=float(pattern['x'][0]), xmax=float(pattern['x'][-1]),
                               excluded_regions=[])
            if instruments:
                project['instrument'] = core.read_instrument(instruments[0])
            if wavelength is not None:
                project['instrument'] = _instrument_for_wavelength(wavelength)
            known = {key for key in (_phase_source_key(phase) for phase in project['phases']) if key is not None}
            added, multi_block_count = [], 0
            for cif_path in dict.fromkeys(path.resolve() for path in cifs):
                indices = self._cif_block_indices(cif_path)
                file_added = 0
                for idx in indices:
                    key = (str(cif_path), idx)
                    if key in known:
                        continue
                    phase = core.load_cif_phase(cif_path, block_index=idx)
                    phase.setdefault('block_index', idx)
                    added.append(phase)
                    known.add(key)
                    file_added += 1
                if len(indices) > 1 and file_added > 1:
                    multi_block_count += file_added
            project['phases'].extend(added)
            modified = bool(patterns or instruments or added)
            had_saved_result = bool(project_paths and not modified and project.get('last_result'))
            if project_paths or fresh or modified:
                self._commit(project, pattern, reset_fit=modified)
            stale_reopened = bool(had_saved_result and not self.project.get('last_result'))
            if project_paths:
                self.project_path = project_paths[0].resolve()
                self._remember_project(self.project_path)
                self._set_vars(plot)
                if not modified:
                    self._mark_saved()
                self._draw_plot()
            elif fresh:
                self.project_path = None
            if added:
                self._select_phase(added[0]['id'])
            if project_paths or fresh:
                self.switch_preview('rietveld')
            self._sync_actions()
            if stale_reopened:
                self.app.status(T('检测到衍射谱已变更，已按当前数据重新计算指标。'))
            elif multi_block_count:
                self.app.status(T('已从多块 CIF 导入 {count} 个物相结构。').format(count=multi_block_count), 'ok')
        except Exception as error:
            self._error(T('导入'), error)
            return False
        return True

    def import_pattern(self):
        if not self._can_edit():
            return
        path = filedialog.askopenfilename(title=T('导入衍射谱…'), parent=self,
                                          filetypes=[(T('衍射谱'), PATTERN_GLOB)])
        if path:
            self._import_files([path])

    def import_data(self):
        if self._can_edit():
            paths = filedialog.askopenfilenames(title=T('导入衍射谱与 CIF…'), parent=self,
                                                filetypes=[(T('衍射谱与 CIF'), f'{PATTERN_GLOB} *.cif *.CIF')])
            if paths:
                self._import_files(paths)

    def import_instrument(self):
        if not self._can_edit():
            return
        path = filedialog.askopenfilename(title=T('导入 .instprm/.prm…'), parent=self,
                                          filetypes=[(T('仪器参数'), '*.instprm *.prm *.PRM')])
        if path:
            self._import_files([path])

    def add_cif(self):
        if not self._can_edit():
            return
        paths = filedialog.askopenfilenames(title=T('添加 CIF…'), parent=self, filetypes=[(T('结构 CIF'), '*.cif *.CIF')])
        if paths:
            self._import_files(paths)

    def open_project(self, path=None):
        if not self._can_edit():
            return False
        path = path or filedialog.askopenfilename(
            title=T('打开项目…'), parent=self,
            filetypes=[(T('Rietveld 项目'), '*.rietveld.json *.xrefine.json')])
        if path and not _is_project_path(path):
            self._error(T('打开项目'), T('请选择扩展名为 .rietveld.json 或 .xrefine.json 的文件。'))
            return False
        return bool(path and self._import_files([path]))

    def _mark_saved(self):
        self._saved_revision = self._revision
        self._saved_plot = self._plot_state()

    def save_project(self, path=None):
        if not self._can_edit() or not self._apply_inputs(report=True) or not (self._has_data() or self.project_path):
            return None
        if not self._edit_orientation():
            return None
        suggested = None
        if self.project_path:
            name = self.project_path.name
            suggested = (name[:-len('.xrefine.json')] + PROJECT_SUFFIX
                         if name.lower().endswith('.xrefine.json') else name)
        path = path or self._choose_output(T('保存项目…'), PROJECT_SUFFIX,
                                           [(T('Rietveld 项目'), '*.rietveld.json')], suggested)
        if not path:
            return None
        try:
            if not _is_project_path(path):
                raise ValueError(T('请选择扩展名为 .rietveld.json 的文件。'))
            self._plot_options()
            self.project_path = core.save_project_file(dict(self.project, plot=self._plot_state()), path)
        except Exception as error:
            self._error(T('保存失败'), error)
            return None
        self._remember_project(self.project_path)
        self._mark_saved()
        self.app.status(T('项目已保存'), 'ok')
        return self.project_path

    def load_demo(self):
        if not self._can_edit():
            return
        try:
            project = core.demo_project()
            self._commit(project, core.read_pattern(project['pattern_path']))
            self.project_path = None
            self.switch_preview('rietveld')
            self.app.status(T('已加载 PbSO₄ 精修示例'), 'ok')
        except Exception as error:
            self._error(T('PbSO₄ 示例'), error)

    def load_from_xrd(self, sample_path, cif_paths=(), wavelength=None):
        return self._import_files([sample_path, *cif_paths], fresh=True, wavelength=wavelength)

    @staticmethod
    def _is_supported_drop(path: Path) -> bool:
        return path.is_file() and (
            path.suffix.lower() in PATTERNS | INSTRUMENT_FILES | {'.cif'}
            or _is_project_path(path)
        )

    def handle_drop(self, paths, x_root=None, y_root=None):
        all_paths = [Path(path) for path in paths if path]
        recognized = [path for path in all_paths if self._is_supported_drop(path)]
        ignored = [path for path in all_paths if not self._is_supported_drop(path)]
        if not recognized:
            return False
        ok = bool(self._import_files(recognized))
        if ok and ignored:
            names = ', '.join(p.name for p in ignored[:3]) + ('…' if len(ignored) > 3 else '')
            self.app.status(T('已导入支持的文件，但忽略了不支持的文件：{names}').format(names=names), 'error')
        return ok

    def on_file_drag(self, active, x_root=None, y_root=None):
        prompt = T('松开导入衍射谱、CIF、仪器参数或 Rietveld 项目') if active else None
        self.drop.set_drag_active(active, prompt=T('松开导入文件') if active else None)
        return prompt

    # ---------- phases, atoms and diagnostics ----------

    def _phase(self, project=None):
        phases = (self.project if project is None else project)['phases']
        return next((phase for phase in phases if phase['id'] == self.selected_phase_id), None)

    def _has_data(self):
        return self.pattern is not None or bool(self.project['phases'])

    def _refresh(self, redraw=True):
        if self.pattern is None:
            self.pattern_info.set(T('尚未加载衍射谱'))
        else:
            self.pattern_info.set(T('{name} · {points} 个数据点').format(
                name=self.pattern['name'], points=len(self.pattern['x'])))

        self.phase_tree.delete(*self.phase_tree.get_children())
        choices = []
        qpa = (self.result or {}).get('qpa', {})
        for index, phase in enumerate(self.project['phases'], 1):
            phase_id, name = phase['id'], phase['name']
            fraction = qpa.get(phase_id, {}) if phase['enabled'] else {}
            self.phase_tree.insert('', 'end', iid=phase_id, values=(
                _check(phase['enabled']), name, phase['spacegroup'], T(MODES[phase['mode']]),
                _display(fraction.get('wt_pct'), fraction.get('wt_sigma'), digits=2)))
            choices.append(f'{index}. {name}')
        phase_ids = self.phase_tree.get_children()
        if self.selected_phase_id not in phase_ids:
            self.selected_phase_id = next(iter(phase_ids), None)
        self.crystal_choice.configure(values=choices)
        self._sync_instrument_warnings()
        self._refresh_phase()
        self._refresh_diagnostics()
        if redraw:
            self._draw_plot()

    def _select_phase(self, phase_id):
        if phase_id != self.selected_phase_id and self.phase_tree.exists(phase_id):
            self.selected_phase_id = phase_id
            self._refresh_phase(keep_atom=False)

    def _phase_selected(self, _=None):
        selected = self.phase_tree.selection()
        if selected:
            self._select_phase(selected[0])

    def _crystal_selected(self, _=None):
        index = self.crystal_choice.current()
        if index >= 0:
            self._select_phase(self.project['phases'][index]['id'])

    def _phase_click(self, event):
        if self.phase_tree.identify_column(event.x) != '#1' or self.phase_tree.identify_region(event.x, event.y) != 'cell':
            return
        phase_id = self.phase_tree.identify_row(event.y)
        if phase_id:
            self.phase_tree.focus_set()
            self.phase_tree.focus(phase_id)
            self._select_phase(phase_id)
            return self._toggle_phase_key()

    def _toggle_phase_key(self, _=None):
        phase = self._phase()
        if phase is not None:
            self._edit_phase(enabled=not phase['enabled'])
        return 'break'

    def _edit_phase(self, **changes):
        if not self._can_edit() or not self._apply_inputs(report=True):
            self._refresh_phase()
            return False
        project = deepcopy(self.project)
        phase = self._phase(project)
        if phase is None or all(phase[key] == value for key, value in changes.items()):
            return True
        phase.update(changes)
        affects_model = not changes.keys().isdisjoint({'enabled', 'mode', 'march_dollase'})
        try:
            self._commit(project, self.pattern, result=None if affects_model else self.result, reset_fit=affects_model)
        except Exception as error:
            self._refresh_phase()
            self._error(T('物相'), error)
            return False
        return True

    def _edit_orientation(self, _=None):
        phase = self._phase()
        if phase is None or self._fit_stop is not None:
            return True
        try:
            hkl = _hkl(self.orientation_hkl.get())
        except ValueError:
            mark_valid(self.hkl_entry, False)
            self.phase_flags['orientation'].set(phase['march_dollase']['enabled'])
            self.app.status(T('请输入三个整数作为 (hkl)，且至少一个非零。'), 'error')
            return False
        mark_valid(self.hkl_entry, True)
        return self._edit_phase(march_dollase=dict(phase['march_dollase'], hkl=hkl,
                                                  enabled=self.phase_flags['orientation'].get()))

    def remove_phase(self):
        if not self._can_edit() or not self._apply_inputs(report=True) or self._phase() is None:
            return
        project = deepcopy(self.project)
        project['phases'].remove(self._phase(project))
        try:
            self._commit(project, self.pattern, reset_fit=True)
        except Exception as error:
            self._error(T('移除'), error)

    def _refresh_phase(self, keep_atom=True):
        phase = self._phase()
        if phase is not None:
            if self.phase_tree.selection() != (phase['id'],):
                self.phase_tree.selection_set(phase['id'])
                self.phase_tree.see(phase['id'])
            self.crystal_choice.current(self.phase_tree.index(phase['id']))
        else:
            self.crystal_choice.set('')
        self.phase_mode.set(phase['mode'] if phase else '')
        self.warning.set('\n'.join(self._cif_warning(text) for text in phase['warnings']) if phase else '')
        if self.warning.get():
            self.warning_label.pack(fill='x', pady=self.theme.pad(6, 0))
        else:
            self.warning_label.pack_forget()
        for key in CELL_FIELDS:
            self.cell_values[key].set(_display(phase['cell'][key], phase['cell_sigma'].get(key)) if phase else '—')
        if phase:
            profile = phase.get('profile') or {}
            self.profile_summary.set(
                f"x = {_display(profile.get('x'), digits=4)}° · "
                f"y = {_display(profile.get('y'), digits=4)}° · "
                f"ΔU = {_display(profile.get('u_extra'), digits=2)} cdeg²"
            )
        else:
            self.profile_summary.set('—')
        orientation = phase['march_dollase'] if phase else {}
        self.phase_flags['orientation'].set(orientation.get('enabled', False))
        for key in ('refine_cell', 'refine_profile'):
            self.phase_flags[key].set(phase[key] if phase else False)
        self.orientation_hkl.set(' '.join(map(str, orientation.get('hkl', (0, 0, 1)))))
        self.orientation_ratio.set(_display(orientation.get('ratio')))
        mark_valid(self.hkl_entry, True)
        self._refresh_atoms(phase, keep_atom)
        self._sync_actions()
        self._show_geometry()
        self.schedule_crystal()

    @staticmethod
    def _cif_warning(text):
        match = re.fullmatch(r'(.+?): missing Uiso/Biso; initialized Uiso to (.+) square angstroms', text)
        if match:
            return T('{site}：缺少 Uiso/Biso，已将 Uiso 初始化为 {value} Å²。').format(
                site=match[1], value=match[2])
        match = re.fullmatch(r'(.+?): converted anisotropic ADP to equivalent Uiso (.+) square angstroms', text)
        if match:
            return T('{site}：已将各向异性热参数换算为等效 Uiso = {value} Å²。').format(
                site=match[1], value=match[2])
        match = re.fullmatch(r'(.+?): no ionic scattering table for (.+?); using neutral (.+)', text)
        if match:
            return T('{site}：缺少 {ion} 的离子散射因子，使用中性 {element} 的散射因子。').format(
                site=match[1], ion=match[2], element=match[3])
        return T(text)

    def _refresh_atoms(self, phase, keep_atom):
        tree = self.atom_tree
        selected = tree.selection() if keep_atom else ()
        position = tree.yview()[0] if keep_atom else 0
        tree.delete(*tree.get_children())
        can_rietveld = phase and phase['mode'] == 'rietveld'
        for i, atom in enumerate(phase['atoms'] if phase else []):
            sigmas = atom['sigma']
            tree.insert('', 'end', iid=str(i), values=(
                atom['label'], _check(atom['refine_xyz']) if can_rietveld and any(atom['free_axes']) else '—',
                _check(atom['refine_uiso']) if can_rietveld else '—',
                *(_display(atom[key], sigmas.get(key)) for key in ('x', 'y', 'z', 'occ', 'uiso'))))
        if selected and tree.exists(selected[0]):
            tree.selection_set(selected)
            tree.focus(selected[0])
        tree.yview_moveto(position)

    def _atom_click(self, event):
        flag = {'#2': 'refine_xyz', '#3': 'refine_uiso'}.get(self.atom_tree.identify_column(event.x))
        if flag and self.atom_tree.identify_region(event.x, event.y) == 'cell':
            row = self.atom_tree.identify_row(event.y)
            if row:
                self.atom_tree.focus_set()
                self.atom_tree.selection_set(row)
                self._toggle_atom(int(row), flag)
                return 'break'

    def _toggle_atom_key(self, flag):
        selected = self.atom_tree.selection()
        if selected:
            self._toggle_atom(int(selected[0]), flag)
        return 'break'

    def _toggle_atom(self, index, flag):
        phase = self._phase()
        if phase is None or phase['mode'] != 'rietveld' or not self._can_edit():
            return
        atoms = deepcopy(phase['atoms'])
        atom = atoms[index]
        if flag == 'refine_xyz' and not any(atom['free_axes']):
            self.app.status(T('该位点的坐标由空间群对称性固定。'))
            return
        atom[flag] = not atom[flag]
        self._edit_phase(atoms=atoms)

    def _set_atom_flags(self, enabled):
        phase = self._phase()
        if phase is not None and phase['mode'] == 'rietveld':
            atoms = [dict(atom, refine_xyz=enabled and any(atom['free_axes']), refine_uiso=enabled)
                     for atom in phase['atoms']]
            self._edit_phase(atoms=atoms)

    def _refresh_diagnostics(self):
        result = self.result or {}
        metrics = result.get('metrics', {})
        for key, variable in self.metric_values.items():
            value = _display(metrics.get(key), digits=2)
            if key == 'gof' and metrics.get('chi2') is not None:
                value += f" ({_display(metrics['chi2'], digits=2)})"
            variable.set(value)

        summarize = getattr(core, 'summarize_fit_quality', None)
        badge = getattr(self, 'quality_badge', None)
        if badge is not None and badge.winfo_exists():
            if callable(summarize) and self.result is not None:
                q = summarize(self.project, self.result)
                tone = {'excellent': 'BadgeOk', 'good': 'BadgeOk', 'fair': 'BadgeWarn',
                        'poor': 'BadgeErr'}.get(q.get('level'), 'BadgeInfo')
                badge.configure(style=f'{tone}.TFrame')
                self.quality_title.configure(style=f'{tone}.TLabel')
                self.quality_advice.configure(style=f'{tone}Sub.TLabel')
                self.quality_title_var.set(T(q['summary_key']))
                advice = T(q['advice_key']) if q.get('advice_key') else ''
                self.quality_advice_var.set(advice)
                if not badge.winfo_ismapped():
                    badge.pack(fill='x', pady=(self.theme.d(6), 0))
            elif badge.winfo_ismapped():
                badge.pack_forget()

        self.history_tree.delete(*self.history_tree.get_children())
        gate = {'accepted': T('采纳'), 'rejected': T('未采纳'), 'skipped': T('已跳过')}
        history = self.project['history']
        for i, item in enumerate(history):
            reason = item['reason']
            reason_text = T(GATE_REASONS.get(reason, reason))
            if item.get('hit_limit'):
                reason_text += ' · ' + T('已达循环上限，可再次点击「单步阶段」继续联合精修')
            self.history_tree.insert('', 'end', iid=str(i), values=(
                item['stage'] if item['stage'] != 'Joint' else T('联合'),
                _display(item.get('before_rwp'), digits=3), _display(item.get('after_rwp'), digits=3),
                gate.get(item['status'], T(item['status'])), reason_text))
        last_row = self.history_tree.get_children()[-1:]
        if last_row:
            self.history_tree.selection_set(last_row)
            self.history_tree.see(last_row[0])
        self._stage_selected()
        stages = len(core.STAGES)
        cursor = min(self.project['stage_cursor'], stages)
        self.progress.configure(value=100 * cursor / stages)
        last_joint_converged = bool(history and history[-1].get('stage') == 'Joint' and not history[-1].get('hit_limit'))
        has_hit_limit = any(item.get('hit_limit') for item in history) and not last_joint_converged
        if cursor < stages:
            stage, title = core.STAGES[cursor]
            self.fit_status.set(T('下一阶段 {stage} · {name}').format(stage=stage, name=T(STAGE_TITLES.get(stage, title))))
        elif has_hit_limit:
            self.fit_status.set(T('已完成全部阶段（部分阶段触及循环上限，可点击「单步阶段」继续联合精修）'))
        else:
            self.fit_status.set(T('全部阶段已完成'))

        self.micro_tree.delete(*self.micro_tree.get_children())
        if self.result is not None:
            for phase in self.project['phases']:
                phase_id = phase['id']
                self.micro_tree.insert('', 'end', values=(
                    phase['name'], _display(result['crystallite_nm'].get(phase_id), digits=2),
                    _display(result['microstrain_pct'].get(phase_id), digits=4)))

    def _stage_selected(self, _=None):
        selected = self.history_tree.selection()
        self.stage_detail.set(self.history_tree.item(selected[0], 'values')[4] if selected else '')

    def _sync_actions(self):
        fitting = self._fit_stop is not None
        phase = self._phase()
        can_fit = self.pattern is not None and any(item['enabled'] for item in self.project['phases'])
        stopping = fitting and self._fit_stop.is_set()
        for button in self.fit_buttons:
            button.configure(text=T('停止 (Stop)') if fitting else T('开始精修 (Fit)'))
            button.state(['!disabled' if (fitting and not stopping) or (can_fit and not fitting) else 'disabled'])
        for button in self.step_buttons:
            button.state(['!disabled' if can_fit and not fitting else 'disabled'])
        for widget in self._lock_during_fit:
            widget.state(['disabled' if fitting else '!disabled'])
        for widget in self._phase_controls:
            widget.state(['!disabled' if phase and not fitting else 'disabled'])
        self.crystal_choice.state(['!disabled' if self.project['phases'] else 'disabled'])

    def toggle_fit(self):
        if self._fit_stop is None:
            self._start_fit('auto')
        else:
            self._fit_stop.set()
            self.fit_status.set(T('正在停止精修…'))
            self._sync_actions()

    def step_fit(self):
        self._start_fit('step')

    def _start_fit(self, mode):
        if self._fit_stop is not None or not self._apply_inputs(report=True) or not self._edit_orientation():
            return
        if self.pattern is None or not any(phase['enabled'] for phase in self.project['phases']):
            self.app.status(T('请先导入衍射谱并启用至少一个物相。'), 'error')
            return
        stop = self._fit_stop = Event()
        self._sync_actions()
        self.fit_status.set(T('正在精修…'))
        self.progress.configure(value=0)
        if self.app.current == 'rietveld':
            self.app.status(T('正在精修…'), 'busy', timeout=None)

        def work(token, project, pattern):
            return core.run_refinement(project, pattern, mode=mode, max_cycles=25, token=_FitToken(token, stop))

        def progress(value, message):
            if not stop.is_set():
                self.progress.configure(value=value)
                head, sep, tail = message.partition(' · ')
                stage, _, title = head.partition(' ')
                if title:
                    label = T('联合') if stage == 'Joint' else stage
                    suffix = f' · {tail}' if sep and tail else ''
                    self.fit_status.set(f'{label} · {T(STAGE_TITLES.get(stage, title))}{suffix}')
                else:
                    self.fit_status.set(T('正在精修…'))

        def finish(outcome):
            self._fit_stop = None
            project, result = outcome
            self._commit(project, self.pattern, result=result)
            if stop.is_set():
                self.fit_status.set(T('精修已停止，已保留通过门禁的结果。'))
            if self.app.current == 'rietveld':
                text = self.fit_status.get() if stop.is_set() else T('精修已结束。')
                self.app.status(text, 'ok')

        def failed(error):
            self._fit_stop = None
            self._sync_actions()
            self._refresh_diagnostics()
            if self.app.current == 'rietveld':
                self.app.status(T('精修失败'), 'error')
            self._error(T('精修失败'), error)

        try:
            self.app.tasks.run(work, deepcopy(self.project), self.pattern, key=FIT_TASK,
                               on_result=finish, on_error=failed, on_progress=progress)
        except Exception as error:
            failed(error)

    # ---------- Rietveld preview and exports ----------

    def _plot_state(self):
        return {key: self.vars[key].get() for key in PLOT_DEFAULTS}

    def _plot_options(self):
        options = self._plot_state()
        for key, label in (('width_cm', T('宽度 (cm)')), ('height_cm', T('高度 (cm)')), ('font_size', T('字号 (pt)'))):
            widget = self._plot_fields[key]
            try:
                options[key] = _positive(options[key])
                mark_valid(widget, True)
            except ValueError as error:
                mark_valid(widget, False)
                raise ValueError(T('参数 {name} 必须大于零。').format(name=label)) from error
        zoom_error = None
        try:
            lo, hi = (_optional_number(options.pop(key)) for key in ('zoom_min', 'zoom_max'))
            if (lo is None) != (hi is None) or (lo is not None and lo >= hi):
                raise ValueError
        except ValueError:
            zoom_error = T('请输入一对有效的 2θ 放大区间端点。')
        for key in ('zoom_min', 'zoom_max'):
            mark_valid(self._plot_fields[key], zoom_error is None)
        if zoom_error:
            raise ValueError(zoom_error)
        options['zoom_range'] = None if lo is None else (lo, hi)
        return options

    def _make_figure(self, figure=None, export=False):
        options = self._plot_options()
        if export:
            width, height = (options[key] * (EXPORT_DPI / 2.54) for key in ('width_cm', 'height_cm'))
            if max(width, height) > PIXEL_LIMIT or math.ceil(width) * math.ceil(height) > PIXEL_LIMIT:
                raise ValueError(T('导出图片超过 1 亿像素，请减小尺寸或 DPI。'))
        figure = core.make_rietveld_figure(self.project, self.result, fig=figure, **options)
        main, ticks, diff = figure.axes
        main.yaxis.label.set_text(T('强度 (计数)'))
        diff.yaxis.label.set_text(T('差值'))
        diff.xaxis.label.set_text(T('2θ (°)'))
        legend = main.get_legend().get_texts()
        for line, text, label in zip(main.lines, legend, (T('观测'), T('计算'), T('背景'))):
            line.set_label(label)
            text.set_text(label)
        if get_language() == 'zh':
            families = [self.theme.family, 'DejaVu Sans']
            for text in (main.yaxis.label, main.title, diff.xaxis.label, diff.yaxis.label, *legend, *ticks.texts,
                         *main.texts):
                text.set_fontfamily(families)
        return figure

    def schedule_plot(self, *_):
        if not self._syncing:
            self._cancel_job('_plot_job')
            self._plot_job = self.after(180, self._draw_plot)

    def _draw_plot(self):
        self._cancel_job('_plot_job')
        widget = self.canvas.get_tk_widget()
        if self.result is None:
            widget.place_forget()
            shadow = getattr(self.plot_stage, '_shadow', None)
            if shadow is not None:
                shadow.place_forget()
            self.toolbar.pack_forget()
            self.empty.place(relx=.5, rely=.5, anchor='center')
            self._fit_empty()
            return
        try:
            self._make_figure(self.figure)
        except Exception as error:
            if self.app.current == 'rietveld':
                self.app.status(T('预览未更新：{error}').format(error=error), 'error')
            return
        self.empty.place_forget()
        self.toolbar.pack(fill='x', padx=self.theme.d(12), pady=self.theme.pad(0, 6))
        self.toolbar.reset_history()
        self._fit_plot()

    def _resize_plot(self, _=None):
        if self.empty.winfo_manager():
            self._fit_empty()
        elif self.result is not None and self.preview_mode == 'rietveld':
            self._cancel_job('_resize_job')
            self._resize_job = self.after(65, self._fit_plot)

    def _fit_empty(self):
        available = self.plot_stage.winfo_width()
        if available < 20:
            return
        edge = self.theme.d(8 if available < self.theme.px(430) else 32)
        self.empty.configure(padding=(edge, self.theme.d(26)))
        wrap = max(80, min(self.theme.px(360), available - 2 * edge - self.theme.d(12)))
        for label in self.empty.winfo_children():
            if isinstance(label, ttk.Label):
                label.configure(wraplength=wrap)

    def _fit_plot(self):
        self._cancel_job('_resize_job')
        if self.result is not None and self.figure.axes and self.preview_mode == 'rietveld':
            fit_figure(self.canvas, self.plot_stage, *self.figure.get_size_inches(), theme=self.theme)

    def _choose_output(self, title, extension, filetypes, name=None):
        return filedialog.asksaveasfilename(title=title, parent=self, defaultextension=extension, filetypes=filetypes,
                                            initialfile=name)

    def _has_result(self):
        if not self._apply_inputs(report=True):
            return False
        if self.result is None:
            self.app.status(T('请先导入衍射谱。'), 'error')
            return False
        return True

    def export_figure(self, path=None):
        if not self._has_result():
            return None
        try:
            figure = self._make_figure(export=True)
            path = path or self._choose_output(T('导出精修图…'), '.png', [
                (T('PNG 图片'), '*.png'), (T('PDF 矢量图'), '*.pdf'), (T('SVG 矢量图'), '*.svg'),
                (T('TIFF 图片'), '*.tiff *.tif'),
            ])
            if not path:
                return None
            path = Path(path)
            fmt = path.suffix.lower().lstrip('.')
            if fmt not in {'png', 'pdf', 'svg', 'tiff', 'tif'}:
                raise ValueError(T('请选择 PNG、PDF、SVG 或 TIFF 文件扩展名。'))
            figure.savefig(path, dpi=EXPORT_DPI, format='tiff' if fmt == 'tif' else fmt, facecolor='white')
            self.app.status(T('已保存图片：{path}').format(path=path), 'ok')
            return path
        except Exception as error:
            self._error(T('导出失败'), error)
            return None

    def copy_figure(self):
        if self._has_result():
            try:
                copy_plot_image(self, self._make_figure(export=True))
            except Exception as error:
                self._error(T('复制图片失败'), error)

    def export_cif(self, path=None):
        phase = self._phase()
        if phase is None:
            self.app.status(T('请先选择一个物相。'), 'error')
            return None
        path = path or self._choose_output(T('导出精修 CIF…'), '.cif', [(T('结构 CIF'), '*.cif')])
        if not path:
            return None
        try:
            result = core.export_refined_cif(phase, path)
            self.app.status(T('已导出 {fmt}：{path}').format(fmt='CIF', path=result), 'ok')
            return result
        except Exception as error:
            self._error(T('导出失败'), error)
            return None

    def export_results(self, folder=None):
        if not self._has_result():
            return None
        folder = folder or filedialog.askdirectory(title=T('导出全部结果表 (CSV)…'), parent=self)
        if not folder:
            return None
        try:
            files = core.export_results_bundle(self.project, self.result, folder)
            self.app.status(T('已导出 {count} 份结果表到 {folder}').format(count=len(files), folder=folder), 'ok')
            return files
        except Exception as error:
            self._error(T('导出失败'), error)
            return None

    # ---------- crystal interaction ----------

    def switch_preview(self, mode):
        self.preview_mode = mode
        self.switch.set(mode)
        if mode == 'crystal3d':
            self.plot_panel.pack_forget()
            self._cancel_job('_resize_job')
            self.crystal_panel.pack(fill='both', expand=True)
            self._reflow_crystal_bars()
            self.schedule_crystal()
        else:
            self.crystal_panel.pack_forget()
            self._cancel_job('_crystal_job')
            self.plot_panel.pack(fill='both', expand=True)
            self._resize_plot()

    def _preset_angles_for_current(self, preset='iso'):
        phase = self._phase()
        scene = self._crystal_scene() if phase is not None else None
        try:
            return structure3d.preset_angles(preset, phase=phase, scene=scene)
        except TypeError:
            return structure3d.preset_angles(preset)

    def set_crystal_view(self, preset):
        self.angles = self._preset_angles_for_current(preset)
        self.schedule_crystal()

    def _crystal_press(self, event):
        self._drag = event.x, event.y

    def _crystal_drag(self, event):
        if self._drag is None or self._phase() is None:
            return
        x, y = self._drag
        self._drag = event.x, event.y
        yaw, pitch, roll = self.angles
        self.angles = ((yaw + .55 * (event.x - x)) % 360, (pitch + .55 * (event.y - y)) % 360, roll)
        self.schedule_crystal()

    def _crystal_release(self, _=None):
        was_dragging = self._drag is not None
        self._drag = None
        if was_dragging:
            self.schedule_crystal()

    def _crystal_wheel(self, event):
        if self._phase() is not None:
            direction = {4: 1, 5: -1}.get(event.num)
            if direction is None:
                # macOS emits small trackpad deltas while Windows uses multiples of 120.
                delta = event.delta
                direction = delta / (120 if abs(delta) >= 120 else 8)
            self.zoom = min(8, max(.2, self.zoom * math.exp(.15 * max(-12, min(12, direction)))))
            self.schedule_crystal()
        return 'break'

    def toggle_geometry(self):
        self._geometry_open = not self._geometry_open
        self._show_geometry()

    def _show_geometry(self):
        self.geometry_button.configure(text=T('▾ 配位键长') if self._geometry_open else T('▸ 配位键长'))
        if self._geometry_open and self._phase() is not None:
            self.geometry_panel.pack(fill='x', pady=self.theme.pad(2, 0))
        else:
            self.geometry_panel.pack_forget()

    def _crystal_scene(self):
        phase = self._phase()
        repeats = 2 if self.supercell.get() == '2×2×2' else 1
        key = self._scene_key
        if key is None or key[0] is not phase or key[1] != repeats:
            self._scene = structure3d.build_crystal_scene(phase, supercell=(repeats,) * 3) if phase is not None else None
            self._scene_key = phase, repeats
            self.geometry_tree.delete(*self.geometry_tree.get_children())
            if self._scene is not None:
                occ_by_label = {atom['label']: atom.get('occ', 1.0) for atom in phase['atoms']}
                for contact in self._scene['geometry_table']:
                    occ1 = contact.get('occ1', occ_by_label.get(contact['site1']))
                    occ2 = contact.get('occ2', occ_by_label.get(contact['site2']))
                    self.geometry_tree.insert('', 'end', values=(
                        _site_with_occ(contact['site1'], occ1), _site_with_occ(contact['site2'], occ2),
                        contact['count'], _display(contact['distance_A'], digits=3)))
        return self._scene

    def _crystal_image(self, size, *, interactive=False):
        scene = self._crystal_scene()
        if scene is None:
            return None
        colors = self.theme.c
        visible = {key: self.vars[key].get() for key in ('show_bonds', 'show_cell', 'show_labels')}
        kwargs = dict(size=size, angles=self.angles, zoom=self.zoom,
                      bg_color=colors['surface'], text_color=colors['text'], **visible)
        if interactive:
            try:
                return structure3d.render_crystal_pil(scene, interactive=True, **kwargs)
            except TypeError:
                pass
        return structure3d.render_crystal_pil(scene, **kwargs)

    def schedule_crystal(self, *_):
        if not self._syncing and self.preview_mode == 'crystal3d' and self._crystal_job is None:
            self._crystal_job = self.after(16, self.render_crystal)

    def render_crystal(self):
        self._cancel_job('_crystal_job')
        canvas = self.crystal_canvas
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if self.preview_mode != 'crystal3d' or width < 4 or height < 4:
            return
        for key, button in self.direction_buttons.items():
            matched = _angles_match(self.angles, self._preset_angles_for_current(key))
            button.configure(style='PreviewSegActive.TButton' if matched else 'PreviewTool.TButton')
        canvas.delete('all')
        try:
            image = self._crystal_image((width, height), interactive=self._drag is not None)
        except Exception as error:
            self._crystal_photo = None
            canvas.create_text(width / 2, height / 2, text=T('无法显示晶体结构：{error}').format(error=error),
                               fill=self.theme.c['danger'], font=self.theme.fonts['body'], width=width - 16)
            return
        if image is None:
            self._crystal_photo = None
            canvas.create_text(width / 2, height / 2, text=T('添加 CIF 后可旋转查看晶体结构'),
                               fill=self.theme.c['muted'], font=self.theme.fonts['h2'], width=width - 16)
        else:
            self._crystal_photo = ImageTk.PhotoImage(image, master=canvas)
            canvas.create_image(0, 0, anchor='nw', image=self._crystal_photo)

    def _export_crystal_image(self):
        if self._phase() is None:
            self.app.status(T('请先选择一个物相。'), 'error')
            return None
        width = max(400, self.crystal_canvas.winfo_width())
        height = max(300, self.crystal_canvas.winfo_height())
        return self._crystal_image((width * 2, height * 2))

    def save_crystal(self, path=None):
        try:
            image = self._export_crystal_image()
            if image is None:
                return None
            path = path or self._choose_output(T('保存结构图…'), '.png', [(T('PNG 图片'), '*.png')])
            if path:
                image.save(path, format='PNG', dpi=(EXPORT_DPI, EXPORT_DPI))
                self.app.status(T('已保存图片：{path}').format(path=path), 'ok')
                return Path(path)
        except Exception as error:
            self._error(T('导出失败'), error)
        return None

    def copy_crystal(self):
        try:
            image = self._export_crystal_image()
            if image is not None:
                copy_plot_image(self, image)
        except Exception as error:
            self._error(T('复制图片失败'), error)

    def copy_image(self):
        if self.preview_mode == 'crystal3d':
            self.copy_crystal()
        else:
            self.copy_figure()

    # ---------- shell state ----------

    def _reflow_crystal_bars(self):
        for frame, items, gap_x, gap_y in self._flow_bars:
            if frame.winfo_exists():
                frame._flow_key = None
                self._reflow_bar(frame, items, gap_x, gap_y)
                self.after_idle(lambda f=frame, w=items, gx=gap_x, gy=gap_y: self._reflow_bar(f, w, gx, gy))

    def paint(self):
        colors, fonts = self.theme.c, self.theme.fonts
        self.theme.style.configure('RietveldMetric.TLabel', background=colors['subtle'], font=fonts['mono_metric'])
        self.theme.style.configure('RietveldWarning.TLabel', foreground=colors['warning'], font=fonts['small'])
        self.theme.style.configure('RietveldPreview.TCheckbutton', background=colors['canvas'])
        self.crystal_canvas.configure(background=colors['surface'])
        for tree, columns, horizontal in self._trees:
            if tree.winfo_exists():
                self._layout_tree(tree, columns, horizontal)
        self._reflow_crystal_bars()
        self._resize_plot()
        self.schedule_crystal()

    def on_show(self):
        self._resize_plot()
        self.schedule_crystal()

    def shortcut_open(self):
        self.open_project()

    def shortcut_save(self):
        self.save_project()

    def shortcut_refresh(self):
        if self._apply_inputs(report=True):
            self._draw_plot()
            self.schedule_crystal()

    def _set_vars(self, values):
        self._syncing = True
        try:
            for key, value in values.items():
                self.vars[key].set(value)
        finally:
            self._syncing = False

    def has_edits(self):
        if self._fit_stop is not None:
            return True
        return bool((self._has_data() or self.project_path) and (
            self._saved_revision != self._revision or self._plot_state() != self._saved_plot
            or self._input_baseline != self._input_values()))

    @staticmethod
    def _shallow_pattern(pattern):
        return dict(pattern) if pattern is not None else None

    @classmethod
    def _clone_history(cls, entries):
        return [
            (deepcopy(project), cls._shallow_pattern(pattern), selected, revision, path, deepcopy(plot))
            for project, pattern, selected, revision, path, plot in entries
        ]

    def prepare_for_rebuild(self, timeout=6.0):
        """Stop an active fit cooperatively and drain accepted stage results before language rebuild."""
        if self._fit_stop is None:
            return
        self._fit_stop.set()
        self.fit_status.set(T('正在停止精修…'))
        self._sync_actions()
        tasks = getattr(self.app, 'tasks', None)
        deadline = time.monotonic() + timeout
        while self._fit_stop is not None and time.monotonic() < deadline:
            if tasks is not None and not getattr(tasks, '_polling', False):
                after_id = getattr(tasks, '_after_id', None)
                if after_id is not None:
                    try:
                        self.app.after_cancel(after_id)
                    except tk.TclError:
                        pass
                    tasks._after_id = None
                drain = getattr(tasks, '_drain', None) or getattr(tasks, '_poll', None)
                if callable(drain):
                    drain()
            if self._fit_stop is None or (tasks is not None and FIT_TASK not in getattr(tasks, '_tasks', ())):
                break
            time.sleep(0.015)

    def capture_state(self):
        fields = ('project', 'result', 'project_path', '_revision', '_serial',
                  '_saved_revision', '_saved_plot', 'selected_phase_id', 'preview_mode', 'angles', 'zoom',
                  '_geometry_open', '_input_baseline')
        state = {key: deepcopy(getattr(self, key)) for key in fields}
        state['pattern'] = self._shallow_pattern(self.pattern)
        state['history'] = self._clone_history(self.history)
        state['future'] = self._clone_history(self.future)
        state.update(vars={key: variable.get() for key, variable in self.vars.items()}, inputs=self._input_values(),
                     page=self.pages.current, edited=self.has_edits())
        return state

    def restore_state(self, snapshot):
        pattern = self._shallow_pattern(snapshot.get('pattern'))
        history = self._clone_history(snapshot.get('history', ()))
        future = self._clone_history(snapshot.get('future', ()))
        state = {key: deepcopy(value) for key, value in snapshot.items()
                 if key not in ('pattern', 'history', 'future')}
        values, inputs, page = (state.pop(key) for key in ('vars', 'inputs', 'page'))
        baseline = state.pop('_input_baseline')
        state.pop('edited', None)
        for key, value in state.items():
            setattr(self, key, value)
        self.pattern = pattern
        self.history = history
        self.future = future
        self._set_vars(values)
        self._sync_inputs()
        self._syncing = True
        try:
            for key, value in inputs.items():
                if key in self._inputs:
                    self._inputs[key][1].set(value)
        finally:
            self._syncing = False
        self._input_baseline = {**self._input_values(), **baseline}
        if self._input_values() != self._input_baseline:
            self._schedule_inputs()
        self._refresh()
        self.switch_preview(self.preview_mode)
        self._show_geometry()
        self.pages.select(page, animate=False)

    def _cancel_job(self, key):
        job = getattr(self, key)
        if job is not None:
            self.after_cancel(job)
            setattr(self, key, None)

    def close(self):
        if self._fit_stop is not None:
            self._fit_stop.set()
            self.app.tasks.cancel(FIT_TASK)
            self._fit_stop = None
        for key in ('_input_job', '_plot_job', '_resize_job', '_crystal_job'):
            self._cancel_job(key)

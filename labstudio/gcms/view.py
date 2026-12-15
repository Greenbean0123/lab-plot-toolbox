"""GC-MS chromatograms and mass spectra: Agilent .D / CSV import, RT peak labels, EIC, MS view and export."""
import copy
import math
import tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox, colorchooser

from matplotlib.figure import Figure

from . import core
from .core import (LAYOUTS, NORM_MODES, BASELINE_MODES, DEFAULT_PALETTE,
                   default_settings, scan_gcms_paths, render_gcms, export_gcms_csv, export_peaks_csv)
from ..widgets import (ToolLayout, Segmented, PreviewSwitch, Form, PlotToolbar, EmptyState, section, hint, button_row,
                       ask_string, figure_canvas, fit_figure, mark_valid, enable_tree_reorder, copy_plot_image)
from ..i18n import T

LAYOUT_TEXT = [
    ('stack', '堆叠对比'),
    ('overlay', '叠加对比'),
    ('grid', '多子图网格'),
]
GRID_ORDER_TEXT = [
    ('column', '按列配对（a/b 同列）'),
    ('row', '按行顺序（a/b 同行）'),
]
NORM_TEXT = [
    ('raw', '原始强度（不归一化）'),
    ('max1', '最大值 = 1'),
    ('pct100', '最大值 = 100%'),
    ('range', '指定 RT 区间最大值 = 1'),
]
BASELINE_TEXT = [
    ('none', '不扣除'),
    ('min', '减去最小值'),
    ('linear', '首尾线性基线'),
    ('snip', 'SNIP 自动基线'),
]
CHANNEL_TEXT = [
    ('tic', 'TIC 总离子流'),
    ('eic', 'EIC 提取离子'),
    ('spectrum', 'MS 质谱图'),
]
RT_FMT_TEXT = [
    ('{rt:.2f}', '两位小数 (8.33)'),
    ('{rt:.2f} min', '带单位 (8.33 min)'),
    ('{rt:.3f}', '三位小数 (8.331)'),
]


class GCMSView(ttk.Frame):
    TITLE = 'GC-MS 色谱 / 质谱'

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app, self.theme = app, app.theme
        self.traces = []
        self._color_seq = 0
        self._suppress_schedule = False
        self._syncing_trace = False
        self.vars = {}
        self.field_widgets = {}
        self._pending = None
        self._last_meta = {}

        layout = ToolLayout(self, self.theme, T('GC-MS 色谱与质谱'),
                            T('Agilent .D / CSV 色谱堆叠、多子图网格对比、峰 RT 标注与质谱查看'))
        self.export_image_btn = layout.action(T('导出图片'), self.export_figure, accent=True)
        self.export_data_btn = layout.action(T('导出数据'), self.export_data)
        self.export_peaks_btn = layout.action(T('导出峰表'), self.export_peaks)
        for btn in (self.export_image_btn, self.export_data_btn, self.export_peaks_btn):
            btn.state(['disabled'])
        self.layout = layout

        pages = self.pages = Segmented(layout.controls, self.theme)
        pages.pack(fill='both', expand=True)
        self.build_data(pages.add(T('数据')))
        self.build_peaks_ms(pages.add(T('峰与质谱')))
        self.build_figure(pages.add(T('图形')))
        self.build_preview(layout.preview)
        self.theme.subscribe(self.paint)
        self.paint()
        self.update_plot()

    # ---------- variables ----------
    def var(self, key, default='', redraw=True):
        v = tk.StringVar(self, value=default)
        self.vars[key] = v
        if redraw:
            v.trace_add('write', lambda *_: self.schedule())
        return v

    # ---------- pages ----------
    def build_data(self, page):
        d = self.theme.d
        body = section(page, T('色谱文件'), first=True,
                       tip=T('支持直接拖入或导入 Agilent .D 文件夹、批量目录或导出的 TIC / EIC / MS CSV；点击「显示」「导出」开关切换，双击名称可重命名。'))
        add_row = ttk.Frame(body)
        add_row.pack(fill='x', pady=(0, d(6)))
        ttk.Button(add_row, text=T('添加 .D / 文件夹'), width=0, style='SoftAccent.TButton',
                   command=self.add_folder).grid(row=0, column=0, sticky='ew', padx=(0, d(6)))
        ttk.Button(add_row, text=T('添加文件'), width=0,
                   command=self.add_files).grid(row=0, column=1, sticky='ew')
        add_row.columnconfigure((0, 1), weight=1, uniform='gcms_add')

        frame = ttk.Frame(body)
        frame.pack(fill='x')
        self.tree = ttk.Treeview(frame, columns=('show', 'export', 'name', 'badge'),
                                 show=('tree', 'headings'), height=7, selectmode='browse')
        self.tree.column('#0', width=self.theme.px(36), minwidth=self.theme.px(36), stretch=False, anchor='center')
        for col, text, width, anchor in (('show', T('显示'), 46, 'center'),
                                         ('export', T('导出'), 46, 'center'),
                                         ('name', T('名称'), 150, 'w'),
                                         ('badge', T('角标'), 58, 'center')):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=self.theme.px(width),
                             minwidth=self.theme.px(width if col != 'name' else 70),
                             stretch=col == 'name', anchor=anchor)
        scroll = ttk.Scrollbar(frame, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side='left', fill='x', expand=True)
        scroll.pack(side='right', fill='y')
        self.tree.bind('<ButtonRelease-1>', self.tree_click)
        self.tree.bind('<<TreeviewSelect>>', lambda *_: self._load_selected_trace_fields())
        self.tree.bind('<Double-1>', self._tree_double_click)
        enable_tree_reorder(self.tree, self._on_reorder, skip_columns=('#1', '#2'),
                            on_delete=self.remove, on_move_key=self.move)
        button_row(body, [(T('上移'), lambda: self.move(-1)), (T('下移'), lambda: self.move(1)),
                          (T('重命名'), self.rename), (T('颜色'), self.pick_color),
                          (T('移除'), self.remove)], pady=(8, 0))

        body = section(page, T('选中曲线与 EIC'),
                       tip=T('来自 .D / DATA.MS 的曲线可切换为 EIC 提取离子流，或一键复制一条 EIC 曲线叠加对比。'))
        form = Form(body, self.theme, label_width=9)
        self.sel_channel = tk.StringVar(self, value='tic')
        self.sel_eic_mz = tk.StringVar(self, value='')
        self.sel_eic_tol = tk.StringVar(self, value='0.5')
        self.sel_panel_title = tk.StringVar(self, value='')
        self.sel_badge = tk.StringVar(self, value='')
        self.sel_channel_widget = form.choice(T('通道'), self.sel_channel, CHANNEL_TEXT)
        self.eic_row = form.pair(T('EIC m/z ±'), self.sel_eic_mz, self.sel_eic_tol, '±')
        self.sel_panel_widget = form.entry(T('子图标题'), self.sel_panel_title)
        self.sel_badge_widget = form.entry(T('右上角标'), self.sel_badge)
        for v in (self.sel_channel, self.sel_eic_mz, self.sel_eic_tol, self.sel_panel_title, self.sel_badge):
            v.trace_add('write', lambda *_: self._apply_selected_trace_fields())
        eic_btns = ttk.Frame(body)
        eic_btns.pack(fill='x', pady=(d(6), 0))
        self.dup_eic_btn = ttk.Button(eic_btns, text=T('复制为 EIC 曲线'), width=0, command=self.duplicate_as_eic)
        self.dup_eic_btn.pack(fill='x')

        body = section(page, T('峰 RT 与信号处理'),
                       tip=T('一键开关峰保留时间 (RT) 标注；分析阶段可打开读峰位，导出发表图时关闭保持图面简洁。'))
        form = Form(body, self.theme, label_width=10)
        self.show_peak_labels = tk.BooleanVar(self, value=True)
        form.switch(T('显示峰 RT'), self.show_peak_labels, self.schedule)
        self.peak_fmt = self.var('peak_label_fmt', '{rt:.2f}')
        form.choice(T('RT 格式'), self.peak_fmt, RT_FMT_TEXT)
        self.field_widgets['peak_min_rel'] = form.entry(T('峰阈值 (%)'), self.var('peak_min_rel', '8'))
        self.layout_mode = self.var('layout', 'stack')
        form.choice(T('排布方式'), self.layout_mode, LAYOUT_TEXT)
        self.norm_mode = self.var('norm_mode', 'raw')
        form.choice(T('归一化'), self.norm_mode, NORM_TEXT)
        self.norm_range_row = form.pair(T('RT 区间 (min)'), self.var('norm_low', '5'), self.var('norm_high', '15'))
        self.field_widgets['norm_low'], self.field_widgets['norm_high'] = self.norm_range_row.entries
        self.baseline_mode = self.var('baseline_mode', 'none')
        form.choice(T('基线扣除'), self.baseline_mode, BASELINE_TEXT)
        self.field_widgets['smooth_window'] = form.spin(T('平滑窗口'), self.var('smooth_window', '0'), 0, 51, 2)
        self.norm_mode.trace_add('write', lambda *_: self.sync_controls())
        self.layout_mode.trace_add('write', lambda *_: self.sync_controls())

    def build_peaks_ms(self, page):
        d = self.theme.d
        body = section(page, T('质谱子图 (DATA.MS)'), first=True,
                       tip=T('开启后在底部绘制目标保留时间处的质谱棒状图；也可以直接单击预览中的色谱峰定位 RT。'))
        form = Form(body, self.theme, label_width=11)
        self.show_ms_panel = tk.BooleanVar(self, value=False)
        form.switch(T('显示质谱子图'), self.show_ms_panel, self.schedule)
        self.field_widgets['ms_target_rt'] = form.entry(T('目标 RT (min)'), self.var('ms_target_rt', ''))
        self.field_widgets['ms_top_n'] = form.spin(T('标注最强峰数'), self.var('ms_top_n', '8'), 0, 20, 1)
        hint(body, T('目标 RT 留空 = 自动取当前可视范围内最高峰；选中含 DATA.MS 的曲线时生效。'))

        body = section(page, T('手动峰标注'),
                       tip=T('为当前选中的曲线在指定 RT 处添加文字或化学式标注（支持 Matplotlib 下标如 C$_6$H$_{12}$S$_3$）。'))
        form = Form(body, self.theme, label_width=9)
        self.ann_rt = tk.StringVar(self, value='')
        self.ann_text = tk.StringVar(self, value='')
        form.entry(T('RT (min)'), self.ann_rt)
        form.entry(T('标注文字'), self.ann_text)
        button_row(body, [(T('添加标注'), self.add_annotation), (T('清空标注'), self.clear_annotations)], pady=(6, 0))

        body = section(page, T('已检出峰列表'),
                       tip=T('显示当前选中曲线在可视 RT 范围内检出的主峰及相对面积；单击行可将质谱定位到该峰。'))
        frame = ttk.Frame(body)
        frame.pack(fill='x')
        self.peak_tree = ttk.Treeview(frame, columns=('rt', 'rel', 'area'), show='headings', height=8, selectmode='browse')
        for col, text, width in (('rt', T('RT (min)'), 76), ('rel', T('相对高 (%)'), 78), ('area', T('面积 (%)'), 76)):
            self.peak_tree.heading(col, text=text, anchor='e')
            self.peak_tree.column(col, width=self.theme.px(width), minwidth=self.theme.px(56), stretch=True, anchor='e')
        scroll = ttk.Scrollbar(frame, orient='vertical', command=self.peak_tree.yview)
        self.peak_tree.configure(yscrollcommand=scroll.set)
        self.peak_tree.pack(side='left', fill='x', expand=True)
        scroll.pack(side='right', fill='y')
        self.peak_tree.bind('<<TreeviewSelect>>', self._on_peak_select)

    def build_figure(self, page):
        body = section(page, T('布局与出版样式'), first=True)
        form = Form(body, self.theme, label_width=11)
        self.grid_pair = form.pair(T('网格行 × 列'), self.var('grid_rows', '0'), self.var('grid_cols', '0'), '×')
        self.field_widgets['grid_rows'], self.field_widgets['grid_cols'] = self.grid_pair.entries
        self.grid_order_widget = form.choice(T('网格排列'), self.var('grid_order', 'column'), GRID_ORDER_TEXT)
        self.field_widgets['stack_offset'] = form.entry(T('堆叠间距'), self.var('stack_offset', '1.15'))
        self.panel_labels = tk.BooleanVar(self, value=True)
        self.open_axes = tk.BooleanVar(self, value=True)
        self.outward_ticks = tk.BooleanVar(self, value=True)
        self.minor_ticks = tk.BooleanVar(self, value=True)
        self.show_y_ticklabels = tk.BooleanVar(self, value=False)
        self.grid_lines = tk.BooleanVar(self, value=False)
        self.legend = tk.BooleanVar(self, value=True)
        form.switch(T('子图编号 a) b)'), self.panel_labels, self.schedule)
        form.switch(T('开放坐标轴'), self.open_axes, self.schedule)
        form.switch(T('刻度朝外'), self.outward_ticks, self.schedule)
        form.switch(T('次刻度线'), self.minor_ticks, self.schedule)
        form.switch(T('显示 Y 轴数值'), self.show_y_ticklabels, self.schedule)
        form.switch(T('网格线'), self.grid_lines, self.schedule)
        form.switch(T('图例'), self.legend, self.schedule)
        hint(body, T('网格行或列填 0 = 自动计算；参考发表图样式推荐：多子图网格 + 按列配对 + 开放坐标轴 + 隐藏 Y 轴数值。'))

        body = section(page, T('标题与坐标轴'))
        form = Form(body, self.theme, label_width=10)
        form.entry(T('图标题'), self.var('title', ''))
        form.entry(T('X 轴标题'), self.var('xlabel', 'Retention time (min)'))
        form.entry(T('Y 轴标题'), self.var('ylabel', 'Counts'))
        xp = form.pair(T('X 轴 (min)'), self.var('xmin', ''), self.var('xmax', ''))
        yp = form.pair(T('Y 轴'), self.var('ymin', ''), self.var('ymax', ''))
        self.field_widgets['xmin'], self.field_widgets['xmax'] = xp.entries
        self.field_widgets['ymin'], self.field_widgets['ymax'] = yp.entries
        self.field_widgets['linewidth'] = form.entry(T('线宽'), self.var('linewidth', '1.2'))
        self.field_widgets['font_size'] = form.entry(T('字号'), self.var('font_size', '11'))
        hint(body, T('坐标范围留空 = 自动。'))

        body = section(page, T('导出尺寸'),
                       tip=T('预览按导出比例缩放显示；尺寸 1–40 英寸，DPI 72–1200。'))
        form = Form(body, self.theme, label_width=10)
        sp = form.pair(T('宽 × 高 (英寸)'), self.var('width', '9'), self.var('height', '5.5'), '×')
        self.field_widgets['width'], self.field_widgets['height'] = sp.entries
        self.field_widgets['dpi'] = form.entry(T('分辨率 (DPI)'), self.var('dpi', '300'))
        self.sync_controls()

    def build_preview(self, parent):
        top = ttk.Frame(parent, style='Preview.TFrame', padding=self.theme.pad(16, 10, 16, 0))
        top.pack(fill='x')
        self.info = tk.StringVar(self, value='')
        info = ttk.Label(top, textvariable=self.info, style='Preview.TLabel', wraplength=400)
        info.pack(side='left', fill='x', expand=True)
        info.bind('<Configure>', lambda e: info.configure(wraplength=max(200, e.width)))
        self.rt_switch = PreviewSwitch(
            top, [(True, T('显示峰 RT')), (False, T('隐藏峰 RT'))],
            self._set_show_rt, theme=self.theme)
        self.rt_switch.pack(side='right', padx=(self.theme.d(8), 0))
        self.rt_switch.set(self.show_peak_labels.get())
        self.show_peak_labels.trace_add('write', lambda *_: self.rt_switch.set(self.show_peak_labels.get()))
        self.figure = Figure(figsize=(9, 5.5), dpi=100, facecolor='white', layout='constrained')
        self.stage = ttk.Frame(parent, style='Preview.TFrame')
        self.stage.pack(fill='both', expand=True, padx=self.theme.px(16), pady=self.theme.px(12))
        self.canvas = figure_canvas(self.figure, self.stage)
        self.canvas.mpl_connect('button_press_event', self._on_plot_click)
        self.toolbar = PlotToolbar(parent, self.theme, self.canvas, on_copy=self.copy_image)
        self.empty = EmptyState(
            self.stage, self.theme, T('导入 Agilent .D 文件夹或 GC-MS CSV 开始预览'),
            actions=[(T('添加 .D / 文件夹'), self.add_folder, True), (T('添加文件'), self.add_files, False)],
            icon='gcms')
        self._fit_job = None
        self.stage.bind('<Configure>', self.schedule_fit)

    def paint(self):
        self.refresh_list()
        if self.traces:
            self.fit_preview()

    def _set_show_rt(self, show):
        show = bool(show)
        if self.show_peak_labels.get() != show:
            self.show_peak_labels.set(show)
            self.update_plot(quiet=True)

    def sync_controls(self):
        norm_state = '!disabled' if self.norm_mode.get() == 'range' else 'disabled'
        for child in self.norm_range_row.winfo_children():
            if isinstance(child, ttk.Entry):
                child.state([norm_state])
                if norm_state == 'disabled':
                    mark_valid(child, True)
        is_grid = self.layout_mode.get() == 'grid'
        is_stack = self.layout_mode.get() == 'stack'
        if hasattr(self, 'grid_pair'):
            g_state = '!disabled' if is_grid else 'disabled'
            for child in self.grid_pair.winfo_children():
                if isinstance(child, ttk.Entry):
                    child.state([g_state])
            self.grid_order_widget.state([g_state])
        if 'stack_offset' in self.field_widgets:
            self.field_widgets['stack_offset'].state(['!disabled' if is_stack else 'disabled'])

    # ---------- trace list & per-trace controls ----------
    def refresh_list(self, select=None):
        if select is None:
            select = self.selected()
        self.tree.delete(*self.tree.get_children())
        self._active_row_images = []
        for i, trace in enumerate(self.traces):
            tag = f'g{i}'
            chip = self.theme.color_chip(trace['color'], faded=not trace['show'])
            self._active_row_images.append(chip)
            display_name = trace['label']
            if trace.get('channel') == 'eic' and trace.get('eic_mz') is not None:
                display_name = f"{display_name} [m/z {trace['eic_mz']:g}]"
            self.tree.insert('', 'end', iid=str(i), tags=(tag,), image=chip, values=(
                '●' if trace['show'] else '○',
                '●' if trace['export'] else '○',
                display_name,
                trace.get('badge', ''),
            ))
            self.tree.tag_configure(tag, foreground=self.theme.c['text'] if trace['show'] else self.theme.c['faint'])
        if select is not None and 0 <= select < len(self.traces):
            self.tree.selection_set(str(select))
            self.tree.see(str(select))
        self._load_selected_trace_fields()

    def selected(self):
        chosen = self.tree.selection()
        return int(chosen[0]) if chosen else None

    def _load_selected_trace_fields(self):
        idx = self.selected()
        self._syncing_trace = True
        try:
            if idx is None or idx >= len(self.traces):
                self.sel_channel.set('tic')
                self.sel_eic_mz.set('')
                self.sel_eic_tol.set('0.5')
                self.sel_panel_title.set('')
                self.sel_badge.set('')
                for widget in (self.sel_channel_widget, *self.eic_row.entries,
                               self.sel_panel_widget, self.sel_badge_widget, self.dup_eic_btn):
                    widget.state(['disabled'])
                return
            trace = self.traces[idx]
            has_ms = bool(trace.get('has_ms'))
            self.sel_channel.set(trace.get('channel', 'tic'))
            self.sel_eic_mz.set('' if trace.get('eic_mz') is None else f"{trace['eic_mz']:g}")
            self.sel_eic_tol.set(f"{trace.get('eic_tol', 0.5):g}")
            self.sel_panel_title.set(trace.get('panel_title', ''))
            self.sel_badge.set(trace.get('badge', ''))
            self.sel_panel_widget.state(['!disabled'])
            self.sel_badge_widget.state(['!disabled'])
            self.sel_channel_widget.state(['!disabled'] if has_ms else ['disabled'])
            eic_enabled = has_ms and trace.get('channel') == 'eic'
            for entry in self.eic_row.entries:
                entry.state(['!disabled'] if eic_enabled else ['disabled'])
            self.dup_eic_btn.state(['!disabled'] if has_ms else ['disabled'])
        finally:
            self._syncing_trace = False
        self._refresh_peak_table()
        if self.show_ms_panel.get():
            self.schedule()

    def _apply_selected_trace_fields(self):
        if self._syncing_trace:
            return
        idx = self.selected()
        if idx is None or idx >= len(self.traces):
            return
        trace = self.traces[idx]
        ch = self.sel_channel.get()
        if trace.get('has_ms') and ch in ('tic', 'eic'):
            trace['channel'] = ch
        eic_enabled = bool(trace.get('has_ms')) and trace.get('channel') == 'eic'
        for entry in self.eic_row.entries:
            entry.state(['!disabled'] if eic_enabled else ['disabled'])
        if eic_enabled:
            raw_mz = self.sel_eic_mz.get().strip()
            raw_tol = self.sel_eic_tol.get().strip()
            if raw_mz:
                try:
                    mz_val = float(raw_mz)
                    tol_val = float(raw_tol) if raw_tol else 0.5
                    if math.isfinite(mz_val) and mz_val > 0 and math.isfinite(tol_val) and tol_val >= 0:
                        trace['eic_mz'] = mz_val
                        trace['eic_tol'] = tol_val
                        mark_valid(self.eic_row.entries[0], True)
                        mark_valid(self.eic_row.entries[1], True)
                    else:
                        mark_valid(self.eic_row.entries[0], False)
                        return
                except ValueError:
                    mark_valid(self.eic_row.entries[0], False)
                    return
        trace['panel_title'] = self.sel_panel_title.get().strip()
        trace['badge'] = self.sel_badge.get().strip()
        if self.tree.exists(str(idx)):
            name = trace['label']
            if trace.get('channel') == 'eic' and trace.get('eic_mz') is not None:
                name = f"{name} [m/z {trace['eic_mz']:g}]"
            self.tree.item(str(idx), values=(
                '●' if trace['show'] else '○',
                '●' if trace['export'] else '○',
                name,
                trace.get('badge', ''),
            ))
        self.schedule()

    def duplicate_as_eic(self):
        idx = self.selected()
        if idx is None or not self.traces[idx].get('has_ms'):
            self.app.status(T('请选择含 DATA.MS 的曲线以提取 EIC'), 'error')
            return
        raw = ask_string(self, self.theme, T('提取离子流 (EIC)'), T('输入目标 m/z（如 148 或 60.0）：'),
                         self.sel_eic_mz.get().strip() or '60')
        if not raw:
            return
        try:
            mz = float(raw)
            if not math.isfinite(mz) or mz <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror(T('提取离子流 (EIC)'), T('m/z 必须是大于 0 的数字。'))
            return
        base = self.traces[idx]
        clone = copy.deepcopy(base)
        self._color_seq += 1
        clone['id'] = f"{base['id']}::eic:{mz:g}:{self._color_seq}"
        clone['channel'] = 'eic'
        clone['eic_mz'] = mz
        clone['eic_tol'] = 0.5
        clone['color'] = DEFAULT_PALETTE[self._color_seq % len(DEFAULT_PALETTE)]
        clone['badge_color'] = clone['color']
        clone['annotations'] = []
        self.traces.insert(idx + 1, clone)
        self.refresh_list(idx + 1)
        self.update_plot()
        self.app.status(T('已添加 EIC 曲线 (m/z {mz})').format(mz=f'{mz:g}'), 'ok')

    def _on_reorder(self, new_iids):
        order = [int(i) for i in new_iids]
        if order != list(range(len(self.traces))):
            sel = self.selected()
            self.traces = [self.traces[i] for i in order]
            new_sel = order.index(sel) if sel in order else None
            self.refresh_list(new_sel)
            self.update_plot(quiet=True)

    def move(self, step):
        i = self.selected()
        if i is None or not 0 <= i + step < len(self.traces):
            return 'break'
        self.traces[i], self.traces[i + step] = self.traces[i + step], self.traces[i]
        self.refresh_list(i + step)
        self.update_plot(quiet=True)
        return 'break'

    def tree_click(self, event):
        if getattr(self.tree, '_reorder_dragged', False):
            return
        row = self.tree.identify_row(event.y)
        column = self.tree.identify_column(event.x)
        if not row or column not in ('#1', '#2') or not self.tree.exists(row):
            return
        idx = int(row)
        if idx >= len(self.traces):
            return
        key = 'show' if column == '#1' else 'export'
        self.traces[idx][key] = not self.traces[idx][key]
        self.refresh_list(idx)
        self.schedule()

    def _tree_double_click(self, event):
        col = self.tree.identify_column(event.x)
        if col == '#3':
            self.rename()
        elif col == '#4':
            i = self.selected()
            if i is not None:
                badge = ask_string(self, self.theme, T('编辑角标'), T('右上角标（例如 25°C、130°C，留空隐藏）：'),
                                   self.traces[i].get('badge', ''))
                if badge is not None:
                    self.traces[i]['badge'] = badge.strip()
                    self.refresh_list(i)
                    self.update_plot()

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title=T('添加 GC-MS 文件'),
            filetypes=[(T('GC-MS 数据文件'), '*.csv *.tsv *.txt *.xy *.ms'), (T('所有文件'), '*.*')])
        if paths:
            self.load_paths(paths)

    def add_folder(self):
        folder = filedialog.askdirectory(title=T('选择 Agilent .D 文件夹或批量数据目录'))
        if folder:
            self.load_paths([folder])

    def _is_supported_drop(self, path: Path):
        if path.is_dir():
            if path.suffix.lower() == '.d':
                return True
            try:
                return any(child.suffix.lower() in ('.d', '.csv', '.tsv', '.txt', '.xy', '.ms')
                           for child in path.iterdir())
            except OSError:
                return False
        return path.suffix.lower() in ('.csv', '.tsv', '.txt', '.xy', '.ms')

    def handle_drop(self, paths):
        valid = [str(p) for p in paths if self._is_supported_drop(Path(p))]
        if not valid:
            return False
        added = self.load_paths(valid)
        return added > 0

    def load_paths(self, paths):
        loaded = scan_gcms_paths(paths)
        if not loaded:
            messagebox.showerror(T('导入失败'), T('未找到可识别的 GC-MS 数据（支持 Agilent .D 文件夹、DATA.MS 或 CSV / TXT）。'))
            return 0
        existing_ids = {t['id'] for t in self.traces}
        added = 0
        for trace in loaded:
            if trace['id'] in existing_ids:
                continue
            if not trace.get('badge_color'):
                trace['color'] = DEFAULT_PALETTE[self._color_seq % len(DEFAULT_PALETTE)]
                self._color_seq += 1
            if trace.get('source_kind') == 'agilent_d' and not trace.get('panel_title'):
                trace['panel_title'] = trace.get('group') or trace['label']
            self.traces.append(trace)
            existing_ids.add(trace['id'])
            added += 1
        self.refresh_list(len(self.traces) - 1 if self.traces else None)
        self.update_plot()
        if added:
            self.app.status(T('已导入 {n} 条 GC-MS 曲线').format(n=added), 'ok')
        else:
            self.app.status(T('所选 GC-MS 数据已在列表中'), 'info')
        return added

    def remove(self):
        i = self.selected()
        if i is not None:
            del self.traces[i]
            self.refresh_list(min(i, len(self.traces) - 1) if self.traces else None)
            self.update_plot()

    def rename(self):
        i = self.selected()
        if i is None:
            return
        name = ask_string(self, self.theme, T('重命名'), T('曲线名称：'), self.traces[i]['label'])
        if name:
            self.traces[i]['label'] = name
            self.refresh_list(i)
            self.update_plot()

    def pick_color(self):
        i = self.selected()
        if i is None:
            self.app.status(T('请先在列表中选择一条曲线'), 'error')
            return
        color = colorchooser.askcolor(self.traces[i]['color'], title=T('曲线颜色'), parent=self.winfo_toplevel())[1]
        if color:
            self.traces[i]['color'] = color
            self.traces[i]['badge_color'] = color
            self.refresh_list(i)
            self.update_plot()
            if self.theme.contrast(color) < 1.6:
                self.app.status(T('这个颜色在白色背景的图上很难看清，建议选深一点的颜色。'), 'error', timeout=12000)

    def add_annotation(self):
        i = self.selected()
        if i is None:
            self.app.status(T('请先在列表中选择一条曲线'), 'error')
            return
        raw_rt = self.ann_rt.get().strip()
        text = self.ann_text.get().strip()
        if not raw_rt or not text:
            messagebox.showerror(T('手动峰标注'), T('请输入有效的保留时间 RT 和标注文字。'))
            return
        try:
            rt = float(raw_rt)
            if not math.isfinite(rt):
                raise ValueError
        except ValueError:
            messagebox.showerror(T('手动峰标注'), T('请输入数字。'))
            return
        self.traces[i].setdefault('annotations', []).append(dict(rt=rt, text=text, color=self.traces[i]['color']))
        self.ann_text.set('')
        self.update_plot()

    def clear_annotations(self):
        i = self.selected()
        if i is not None and self.traces[i].get('annotations'):
            self.traces[i]['annotations'] = []
            self.update_plot()

    def _refresh_peak_table(self):
        if not hasattr(self, 'peak_tree') or not self.peak_tree.winfo_exists():
            return
        self.peak_tree.delete(*self.peak_tree.get_children())
        idx = self.selected()
        if idx is None or idx >= len(self.traces):
            return
        tid = self.traces[idx].get('id')
        peaks = (self._last_meta.get('peaks_by_trace') or {}).get(tid, [])
        for k, pk in enumerate(peaks):
            self.peak_tree.insert('', 'end', iid=str(k), values=(
                f"{pk['rt']:.3f}",
                f"{pk['rel_height'] * 100:.1f}",
                f"{pk['area_pct']:.1f}",
            ))

    def _on_peak_select(self, _event=None):
        sel = self.peak_tree.selection()
        if not sel:
            return
        rt_text = self.peak_tree.item(sel[0], 'values')[0]
        self.ann_rt.set(rt_text)
        if self.show_ms_panel.get():
            self.vars['ms_target_rt'].set(rt_text)

    def _on_plot_click(self, event):
        if event.inaxes is None or event.xdata is None or event.button != 1:
            return
        if getattr(self.toolbar, 'mode', ''):
            return
        if not self.show_ms_panel.get():
            return
        if self._last_meta.get('ms_spectrum') is not None and event.inaxes is self.figure.axes[-1]:
            return
        self.vars['ms_target_rt'].set(f'{event.xdata:.3f}')

    # ---------- validation & settings ----------
    def number(self, key, allow_empty=True):
        w = self.field_widgets.get(key)
        value = self.vars[key].get().strip()
        if not value:
            mark_valid(w, allow_empty)
            return None
        try:
            num = float(value)
            if not math.isfinite(num):
                raise ValueError
        except ValueError as exc:
            mark_valid(w, False)
            raise ValueError(T('坐标范围必须是有限的数字。')) from exc
        mark_valid(w, True)
        return num

    def dimensions(self):
        width = self.number('width', allow_empty=False)
        height = self.number('height', allow_empty=False)
        dpi = self.number('dpi', allow_empty=False)
        ok_w = width is not None and 1 <= width <= 40
        ok_h = height is not None and 1 <= height <= 40
        ok_d = dpi is not None and 72 <= dpi <= 1200
        mark_valid(self.field_widgets.get('width'), ok_w)
        mark_valid(self.field_widgets.get('height'), ok_h)
        mark_valid(self.field_widgets.get('dpi'), ok_d)
        if not (ok_w and ok_h and ok_d):
            raise ValueError(T('图片尺寸需在 1–40 英寸之间，DPI 在 72–1200 之间。'))
        if width * height * dpi * dpi > 100_000_000:
            mark_valid(self.field_widgets.get('dpi'), False)
            raise ValueError(T('导出图片超过 1 亿像素，请减小尺寸或 DPI。'))
        return width, height, dpi

    def collect_settings(self):
        width, height, dpi = self.dimensions()
        xmin, xmax = self.number('xmin'), self.number('xmax')
        ymin, ymax = self.number('ymin'), self.number('ymax')
        for (k0, k1), (lo, hi) in ((('xmin', 'xmax'), (xmin, xmax)), (('ymin', 'ymax'), (ymin, ymax))):
            if lo is not None and hi is not None and lo >= hi:
                mark_valid(self.field_widgets.get(k0), False)
                mark_valid(self.field_widgets.get(k1), False)
                raise ValueError(T('坐标轴最小值必须小于最大值。'))
        norm_mode = self.norm_mode.get()
        norm_low = norm_high = None
        if norm_mode == 'range':
            norm_low = self.number('norm_low', allow_empty=False)
            norm_high = self.number('norm_high', allow_empty=False)
            if norm_low >= norm_high:
                mark_valid(self.field_widgets.get('norm_low'), False)
                mark_valid(self.field_widgets.get('norm_high'), False)
                raise ValueError(T('归一化区间的最小值和最大值必须有限，且最小值小于最大值。'))
        peak_pct = self.number('peak_min_rel', allow_empty=False)
        if peak_pct < 0 or peak_pct > 100:
            mark_valid(self.field_widgets.get('peak_min_rel'), False)
            raise ValueError(T('峰阈值 (%) 需在 0–100 之间。'))
        stack_offset = self.number('stack_offset', allow_empty=False)
        if stack_offset < 1.0:
            mark_valid(self.field_widgets.get('stack_offset'), False)
            raise ValueError(T('堆叠间距必须至少为 1.0。'))
        linewidth = self.number('linewidth', allow_empty=False)
        font_size = self.number('font_size', allow_empty=False)
        if linewidth <= 0 or font_size <= 0:
            raise ValueError(T('线宽与字号必须大于零。'))
        grid_rows = int(self.number('grid_rows', allow_empty=False))
        grid_cols = int(self.number('grid_cols', allow_empty=False))
        if grid_rows < 0 or grid_cols < 0:
            raise ValueError(T('网格行与列不能为负数。'))
        smooth_window = int(self.number('smooth_window', allow_empty=False))
        ms_top_n = int(self.number('ms_top_n', allow_empty=False))
        ms_target_rt = self.number('ms_target_rt', allow_empty=True)

        sel_idx = self.selected()
        ms_trace_id = (self.traces[sel_idx]['id']
                       if sel_idx is not None and sel_idx < len(self.traces) and self.traces[sel_idx].get('has_ms')
                       else None)

        settings = default_settings()
        settings.update(
            layout=self.layout_mode.get(),
            grid_rows=grid_rows,
            grid_cols=grid_cols,
            grid_order=self.vars['grid_order'].get(),
            panel_labels=self.panel_labels.get(),
            norm_mode=norm_mode,
            norm_low=norm_low,
            norm_high=norm_high,
            baseline_mode=self.baseline_mode.get(),
            smooth_window=max(0, smooth_window),
            stack_offset=stack_offset,
            xmin=xmin,
            xmax=xmax,
            ymin=ymin,
            ymax=ymax,
            xlabel=self.vars['xlabel'].get().strip(),
            ylabel=self.vars['ylabel'].get().strip(),
            title=self.vars['title'].get().strip(),
            linewidth=linewidth,
            font_size=font_size,
            open_axes=self.open_axes.get(),
            outward_ticks=self.outward_ticks.get(),
            minor_ticks=self.minor_ticks.get(),
            show_y_ticklabels=self.show_y_ticklabels.get(),
            grid_lines=self.grid_lines.get(),
            legend=self.legend.get(),
            show_peak_labels=self.show_peak_labels.get(),
            peak_min_rel=peak_pct / 100.0,
            peak_label_fmt=self.peak_fmt.get(),
            show_ms_panel=self.show_ms_panel.get(),
            ms_target_rt=ms_target_rt,
            ms_trace_id=ms_trace_id,
            ms_top_n=max(0, ms_top_n),
            width_in=width,
            height_in=height,
            dpi=dpi,
        )
        return settings

    def draw_on(self, figure, purpose):
        settings = self.collect_settings()
        if purpose == 'export':
            active_traces = [dict(t, show=t.get('export', True)) for t in self.traces]
        else:
            active_traces = self.traces
        max_pts = max(800, self.stage.winfo_width() * 4) if purpose == 'show' else 4000
        return render_gcms(active_traces, settings, figure, purpose=purpose, max_points=max_pts), settings

    def schedule(self, *_):
        if self._suppress_schedule:
            return
        if self._pending is not None:
            self.after_cancel(self._pending)
        self._pending = self.after(320, lambda: self.update_plot(quiet=True))

    def update_plot(self, quiet=False):
        self._pending = None
        try:
            meta, settings = self.draw_on(self.figure, 'show')
        except Exception as exc:
            if quiet:
                self.app.status(str(exc), 'error')
            else:
                messagebox.showerror(T('无法绘图'), str(exc))
            return None
        self._last_meta = meta
        self._refresh_peak_table()
        if self.show_ms_panel.get():
            self.schedule()
        self.toolbar.reset_history()
        has_data = bool(self.traces)
        for btn in (self.export_image_btn, self.export_data_btn, self.export_peaks_btn):
            if btn is not None and btn.winfo_exists():
                btn.state(['!disabled'] if has_data else ['disabled'])
        if has_data:
            if not self.toolbar.winfo_ismapped():
                self.toolbar.pack(side='bottom', fill='x', padx=self.theme.px(14),
                                  pady=self.theme.pad(0, 6), before=self.stage)
            self.empty.place_forget()
            self.fit_preview()
            self.canvas.draw_idle()
            rt_tag = T('显示峰 RT') if settings['show_peak_labels'] else T('隐藏峰 RT')
            ms_note = ''
            if meta.get('ms_spectrum'):
                spec = meta['ms_spectrum']
                ms_note = '  ·  ' + T('质谱 RT {rt} min (基峰 m/z {mz})').format(
                    rt=f"{spec['rt']:.3f}", mz=f"{spec['base_peak_mz']:g}")
            self.info.set(T('{n} 条显示  ·  {rt_tag}  ·  导出 {w} × {h} in @ {dpi} DPI').format(
                n=meta['rendered_traces'], rt_tag=rt_tag,
                w=f"{settings['width_in']:g}", h=f"{settings['height_in']:g}", dpi=f"{settings['dpi']:g}") + ms_note)
        else:
            self.toolbar.pack_forget()
            self.canvas.get_tk_widget().place_forget()
            shadow = getattr(self.stage, '_shadow', None)
            if shadow is not None and shadow.winfo_exists():
                shadow.place_forget()
            self.empty.place(relx=.5, rely=.5, anchor='center')
            self.info.set('')
        return meta

    def schedule_fit(self, event=None):
        if self.app.defer_if_hidden(self, self.schedule_fit):
            return
        if self._fit_job is not None:
            self.after_cancel(self._fit_job)
        self._fit_job = self.after(120, self.fit_preview)

    def fit_preview(self, event=None):
        self._fit_job = None
        if not self.traces:
            return
        try:
            width, height, _ = self.dimensions()
        except ValueError:
            return
        fit_figure(self.canvas, self.stage, width, height, theme=self.theme)

    # ---------- export ----------
    def export_figure(self, *, copy=False):
        try:
            width, height, dpi = self.dimensions()
            figure = Figure(figsize=(width, height), dpi=100, facecolor='white', layout='constrained')
            meta, _ = self.draw_on(figure, 'export')
        except Exception as exc:
            messagebox.showerror(T('复制图片失败') if copy else T('导出失败'), str(exc))
            return
        if not meta['rendered_traces']:
            messagebox.showinfo(T('导出'), T('没有勾选「导出」的曲线。'))
            return
        if copy:
            try:
                copy_plot_image(self, figure)
            except Exception as exc:
                messagebox.showerror(T('复制图片失败'), str(exc))
            return
        path = filedialog.asksaveasfilename(title=T('导出图片'), defaultextension='.png',
                                            filetypes=[('PNG', '*.png'), ('PDF', '*.pdf'), ('SVG', '*.svg')])
        if path:
            try:
                figure.savefig(path, dpi=dpi, facecolor='white')
                self.app.status(T('已保存图片：{path}').format(path=path), 'ok')
            except Exception as exc:
                messagebox.showerror(T('导出失败'), str(exc))

    def copy_image(self):
        self.export_figure(copy=True)

    def export_data(self):
        try:
            settings = self.collect_settings()
        except ValueError as exc:
            messagebox.showerror(T('导出失败'), str(exc))
            return
        if not any(t.get('export', True) for t in self.traces):
            messagebox.showinfo(T('导出'), T('没有勾选「导出」的曲线。'))
            return
        path = filedialog.asksaveasfilename(title=T('导出数据'), defaultextension='.csv', filetypes=[('CSV', '*.csv')])
        if path:
            try:
                export_gcms_csv(path, self.traces, settings, purpose='export')
                self.app.status(T('已保存数据：{path}').format(path=path), 'ok')
            except Exception as exc:
                messagebox.showerror(T('导出失败'), str(exc))

    def export_peaks(self):
        peaks_map = self._last_meta.get('peaks_by_trace') or {}
        if not any(peaks_map.values()):
            messagebox.showinfo(T('导出峰表'), T('当前没有可导出的检出峰。'))
            return
        path = filedialog.asksaveasfilename(title=T('导出峰表'), defaultextension='.csv', filetypes=[('CSV', '*.csv')])
        if path:
            try:
                export_peaks_csv(path, peaks_map)
                self.app.status(T('已保存峰表：{path}').format(path=path), 'ok')
            except Exception as exc:
                messagebox.showerror(T('导出失败'), str(exc))

    # ---------- shell hooks ----------
    def shortcut_open(self):
        self.add_files()

    def shortcut_save(self):
        self.export_figure()

    def shortcut_refresh(self):
        self.update_plot()

    def close(self):
        for job in (self._pending, self._fit_job):
            if job is not None:
                self.after_cancel(job)
        self._pending = self._fit_job = None

"""Generic delimited-table (CSV / TSV / TXT) plotter: multi-column mapping, styles, processing and export."""
import math
import tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox, colorchooser

from matplotlib.figure import Figure

from . import core
from .core import (PLOT_STYLES, LAYOUTS, NORM_MODES, MARKERS, LINE_STYLES, DEFAULT_PALETTE,
                   default_settings, read_csv_table, extract_xy, make_series_from_table, render_csv, export_csv_data)
from ..widgets import (ToolLayout, Segmented, Form, PlotToolbar, EmptyState, section, hint, button_row,
                       ask_string, figure_canvas, fit_figure, mark_valid, enable_tree_reorder, copy_plot_image)
from ..i18n import T

LAYOUT_TEXT = [
    ('overlay', '叠加对比'),
    ('stack', '堆叠对比'),
    ('grid', '多子图网格'),
]
STYLE_TEXT = [
    ('line', '折线图'),
    ('scatter', '散点图'),
    ('line_marker', '折线 + 数据点'),
    ('stem', '棒状图'),
    ('area', '面积填充图'),
]
SERIES_STYLE_TEXT = [('', '跟随全局'), *STYLE_TEXT]
NORM_TEXT = [
    ('raw', '原始数值（不归一化）'),
    ('max1', '最大值 = 1'),
    ('pct100', '最大值 = 100%'),
    ('minmax', '极差归一化 (0–1)'),
    ('zscore', 'Z-Score 标准化'),
    ('range', '指定 X 区间最大值 = 1'),
]
BASELINE_TEXT = [
    ('none', '不扣除'),
    ('min', '减去最小值'),
    ('linear', '首尾线性基线'),
    ('snip', 'SNIP 自动基线'),
]
SCALE_TEXT = [
    ('linear', '线性坐标'),
    ('log', '对数坐标 (Log10)'),
]
LEGEND_LOC_TEXT = [
    ('best', '自动位置'),
    ('upper right', '右上'),
    ('upper left', '左上'),
    ('lower right', '右下'),
    ('lower left', '左下'),
]
LINESTYLE_TEXT = [('', '跟随默认'), ('-', '实线 (-)'), ('--', '虚线 (--)'), ('-.', '点划线 (-.)'), (':', '点线 (:)')]
MARKER_TEXT = [('', '跟随默认'), ('o', '圆点 (o)'), ('s', '方块 (s)'), ('^', '三角 (^)'),
               ('D', '菱形 (D)'), ('v', '倒三角 (v)'), ('x', '叉号 (x)'), ('+', '加号 (+)')]
_CSV_SUFFIXES = ('.csv', '.tsv', '.txt', '.dat', '.xy')


class CSVPlotView(ttk.Frame):
    TITLE = 'CSV 数据绘图'

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app, self.theme = app, app.theme
        self.tables = {}
        self.series = []
        self._color_seq = 0
        self._suppress_schedule = False
        self._syncing_series = False
        self.vars = {}
        self.field_widgets = {}
        self._pending = None

        layout = ToolLayout(self, self.theme, T('CSV 通用数据绘图'),
                            T('多列 CSV / TSV / TXT 灵活选列、多图型对比与出版级导出'))
        self.export_image_btn = layout.action(T('导出图片'), self.export_figure, accent=True)
        self.export_data_btn = layout.action(T('导出数据'), self.export_data)
        self.export_image_btn.state(['disabled'])
        self.export_data_btn.state(['disabled'])
        self.layout = layout

        pages = self.pages = Segmented(layout.controls, self.theme)
        pages.pack(fill='both', expand=True)
        self.build_data(pages.add(T('数据')))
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
        body = section(page, T('数据文件与曲线'), first=True,
                       tip=T('导入任意 CSV / TSV / TXT 表格（自动识别分隔符、表头与注释行）；点击「显示」「导出」开关，双击名称重命名。'))
        add_row = ttk.Frame(body)
        add_row.pack(fill='x', pady=(0, d(6)))
        ttk.Button(add_row, text=T('添加 CSV / TXT'), width=0, style='SoftAccent.TButton',
                   command=self.add_files).grid(row=0, column=0, sticky='ew', padx=(0, d(6)))
        ttk.Button(add_row, text=T('移除'), width=0,
                   command=self.remove).grid(row=0, column=1, sticky='ew')
        add_row.columnconfigure((0, 1), weight=1, uniform='csv_add')

        frame = ttk.Frame(body)
        frame.pack(fill='x')
        self.tree = ttk.Treeview(frame, columns=('show', 'export', 'name', 'cols'),
                                 show=('tree', 'headings'), height=7, selectmode='browse')
        self.tree.column('#0', width=self.theme.px(36), minwidth=self.theme.px(36), stretch=False, anchor='center')
        for col, text, width, anchor in (('show', T('显示'), 46, 'center'),
                                         ('export', T('导出'), 46, 'center'),
                                         ('name', T('名称'), 135, 'w'),
                                         ('cols', T('列映射'), 78, 'w')):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=self.theme.px(width),
                             minwidth=self.theme.px(width if col != 'name' else 66),
                             stretch=col == 'name', anchor=anchor)
        scroll = ttk.Scrollbar(frame, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side='left', fill='x', expand=True)
        scroll.pack(side='right', fill='y')
        self.tree.bind('<ButtonRelease-1>', self.tree_click)
        self.tree.bind('<<TreeviewSelect>>', lambda *_: self._load_selected_series_fields())
        self.tree.bind('<Double-1>', lambda e: self.rename() if self.tree.identify_column(e.x) == '#3' else None)
        enable_tree_reorder(self.tree, self._on_reorder, skip_columns=('#1', '#2'),
                            on_delete=self.remove, on_move_key=self.move)
        button_row(body, [(T('上移'), lambda: self.move(-1)), (T('下移'), lambda: self.move(1)),
                          (T('重命名'), self.rename), (T('颜色'), self.pick_color)], pady=(8, 0))

        body = section(page, T('列选择与单条样式'),
                       tip=T('修改当前曲线的 X / Y 列映射或为单条曲线设置独立图型、线型与数据点标记。'))
        form = Form(body, self.theme, label_width=8)
        self.sel_x_var = tk.StringVar(self, value='')
        self.sel_y_var = tk.StringVar(self, value='')
        self.sel_style_var = tk.StringVar(self, value='')
        self.sel_ls_var = tk.StringVar(self, value='')
        self.sel_mk_var = tk.StringVar(self, value='')
        self.sel_x_combo = form.combo(T('X 列'), self.sel_x_var, [])
        self.sel_y_combo = form.combo(T('Y 列'), self.sel_y_var, [])
        self.sel_style_widget = form.choice(T('图型'), self.sel_style_var, SERIES_STYLE_TEXT)
        self.sel_ls_widget = form.choice(T('线型'), self.sel_ls_var, LINESTYLE_TEXT)
        self.sel_mk_widget = form.choice(T('标记'), self.sel_mk_var, MARKER_TEXT)
        self.sel_x_combo.bind('<<ComboboxSelected>>', lambda *_: self._apply_column_mapping())
        self.sel_y_combo.bind('<<ComboboxSelected>>', lambda *_: self._apply_column_mapping())
        for v in (self.sel_style_var, self.sel_ls_var, self.sel_mk_var):
            v.trace_add('write', lambda *_: self._apply_series_style())
        self.add_col_btn = ttk.Button(body, text=T('从该文件再添一条 Y 列'), width=0, command=self.add_column_series)
        self.add_col_btn.pack(fill='x', pady=(d(6), 0))

        body = section(page, T('数据处理'))
        form = Form(body, self.theme, label_width=9)
        self.layout_mode = self.var('layout', 'overlay')
        form.choice(T('排布方式'), self.layout_mode, LAYOUT_TEXT)
        self.plot_style = self.var('plot_style', 'line')
        form.choice(T('默认图型'), self.plot_style, STYLE_TEXT)
        self.norm_mode = self.var('norm_mode', 'raw')
        form.choice(T('归一化'), self.norm_mode, NORM_TEXT)
        self.norm_range_row = form.pair(T('X 区间'), self.var('norm_low', ''), self.var('norm_high', ''))
        self.field_widgets['norm_low'], self.field_widgets['norm_high'] = self.norm_range_row.entries
        self.baseline_mode = self.var('baseline_mode', 'none')
        form.choice(T('基线扣除'), self.baseline_mode, BASELINE_TEXT)
        self.field_widgets['smooth_window'] = form.spin(T('平滑窗口'), self.var('smooth_window', '0'), 0, 51, 2)
        self.norm_mode.trace_add('write', lambda *_: self.sync_controls())
        self.layout_mode.trace_add('write', lambda *_: self.sync_controls())

    def build_figure(self, page):
        body = section(page, T('标题与坐标轴'), first=True)
        form = Form(body, self.theme, label_width=10)
        form.entry(T('图标题'), self.var('title', ''))
        form.entry(T('X 轴标题'), self.var('xlabel', ''))
        form.entry(T('Y 轴标题'), self.var('ylabel', ''))
        xp = form.pair(T('X 轴'), self.var('xmin', ''), self.var('xmax', ''))
        yp = form.pair(T('Y 轴'), self.var('ymin', ''), self.var('ymax', ''))
        self.field_widgets['xmin'], self.field_widgets['xmax'] = xp.entries
        self.field_widgets['ymin'], self.field_widgets['ymax'] = yp.entries
        form.choice(T('X 轴刻度'), self.var('x_scale', 'linear'), SCALE_TEXT)
        form.choice(T('Y 轴刻度'), self.var('y_scale', 'linear'), SCALE_TEXT)
        self.invert_x = tk.BooleanVar(self, value=False)
        self.invert_y = tk.BooleanVar(self, value=False)
        form.switch(T('翻转 X 轴'), self.invert_x, self.schedule)
        form.switch(T('翻转 Y 轴'), self.invert_y, self.schedule)
        hint(body, T('标题与坐标范围留空 = 自动使用 CSV 列名与数据范围。'))

        body = section(page, T('样式与显示'))
        form = Form(body, self.theme, label_width=10)
        self.field_widgets['stack_offset'] = form.entry(T('堆叠间距'), self.var('stack_offset', '1.15'))
        self.field_widgets['grid_cols'] = form.entry(T('网格列数'), self.var('grid_cols', '0'))
        self.field_widgets['linewidth'] = form.entry(T('线宽'), self.var('linewidth', '1.6'))
        self.field_widgets['marker_size'] = form.entry(T('标记大小'), self.var('marker_size', '4.5'))
        self.open_axes = tk.BooleanVar(self, value=False)
        self.outward_ticks = tk.BooleanVar(self, value=False)
        self.minor_ticks = tk.BooleanVar(self, value=True)
        self.grid_lines = tk.BooleanVar(self, value=True)
        self.legend = tk.BooleanVar(self, value=True)
        form.switch(T('开放坐标轴'), self.open_axes, self.schedule)
        form.switch(T('刻度朝外'), self.outward_ticks, self.schedule)
        form.switch(T('次刻度线'), self.minor_ticks, self.schedule)
        form.switch(T('网格线'), self.grid_lines, self.schedule)
        form.switch(T('图例'), self.legend, self.schedule)
        form.choice(T('图例位置'), self.var('legend_loc', 'best'), LEGEND_LOC_TEXT)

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
        self.figure = Figure(figsize=(9, 5.5), dpi=100, facecolor='white', layout='constrained')
        self.stage = ttk.Frame(parent, style='Preview.TFrame')
        self.stage.pack(fill='both', expand=True, padx=self.theme.px(16), pady=self.theme.px(12))
        self.canvas = figure_canvas(self.figure, self.stage)
        self.toolbar = PlotToolbar(parent, self.theme, self.canvas, on_copy=self.copy_image)
        self.empty = EmptyState(
            self.stage, self.theme, T('导入 CSV / TSV / TXT 数据表开始绘图'),
            actions=[(T('添加 CSV / TXT'), self.add_files, True)],
            icon='csvplot')
        self._fit_job = None
        self.stage.bind('<Configure>', self.schedule_fit)

    def paint(self):
        self.refresh_list()
        if self.series:
            self.fit_preview()

    def sync_controls(self):
        norm_state = '!disabled' if self.norm_mode.get() == 'range' else 'disabled'
        for child in self.norm_range_row.winfo_children():
            if isinstance(child, ttk.Entry):
                child.state([norm_state])
                if norm_state == 'disabled':
                    mark_valid(child, True)
        if 'stack_offset' in self.field_widgets:
            self.field_widgets['stack_offset'].state(['!disabled' if self.layout_mode.get() == 'stack' else 'disabled'])
        if 'grid_cols' in self.field_widgets:
            self.field_widgets['grid_cols'].state(['!disabled' if self.layout_mode.get() == 'grid' else 'disabled'])

    # ---------- list & column mapping ----------
    def _col_choice_label(self, table, col_idx):
        if col_idx == -1:
            return f'Index ({T("行号")})'
        return f'{col_idx + 1}: {table["headers"][col_idx]}'

    def _x_choices_for(self, table):
        return [(-1, self._col_choice_label(table, -1)),
                *[(i, self._col_choice_label(table, i)) for i in table['numeric_columns']]]

    def _y_choices_for(self, table):
        return [(i, self._col_choice_label(table, i)) for i in table['numeric_columns']]

    def refresh_list(self, select=None):
        if select is None:
            select = self.selected()
        self.tree.delete(*self.tree.get_children())
        self._active_row_images = []
        for i, item in enumerate(self.series):
            tag = f's{i}'
            chip = self.theme.color_chip(item['color'], faded=not item['show'])
            self._active_row_images.append(chip)
            cols_text = f"{item.get('x_name', 'X')} → {item.get('y_name', 'Y')}"
            self.tree.insert('', 'end', iid=str(i), tags=(tag,), image=chip, values=(
                '●' if item['show'] else '○',
                '●' if item['export'] else '○',
                item['label'],
                cols_text,
            ))
            self.tree.tag_configure(tag, foreground=self.theme.c['text'] if item['show'] else self.theme.c['faint'])
        if select is not None and 0 <= select < len(self.series):
            self.tree.selection_set(str(select))
            self.tree.see(str(select))
        self._load_selected_series_fields()

    def selected(self):
        chosen = self.tree.selection()
        return int(chosen[0]) if chosen else None

    def _load_selected_series_fields(self):
        idx = self.selected()
        self._syncing_series = True
        try:
            if idx is None or idx >= len(self.series):
                self.sel_x_var.set('')
                self.sel_y_var.set('')
                self.sel_x_combo.configure(values=[])
                self.sel_y_combo.configure(values=[])
                self.sel_style_var.set('')
                self.sel_ls_var.set('')
                self.sel_mk_var.set('')
                for w in (self.sel_x_combo, self.sel_y_combo, self.sel_style_widget,
                          self.sel_ls_widget, self.sel_mk_widget, self.add_col_btn):
                    w.state(['disabled'])
                return
            item = self.series[idx]
            table = self.tables.get(item['path'])
            if table is not None:
                x_choices = self._x_choices_for(table)
                y_choices = self._y_choices_for(table)
                self._x_map = {lbl: col for col, lbl in x_choices}
                self._y_map = {lbl: col for col, lbl in y_choices}
                self.sel_x_combo.configure(values=[lbl for _, lbl in x_choices])
                self.sel_y_combo.configure(values=[lbl for _, lbl in y_choices])
                self.sel_x_var.set(self._col_choice_label(table, item['x_col']))
                self.sel_y_var.set(self._col_choice_label(table, item['y_col']))
                self.sel_x_combo.state(['!disabled'])
                self.sel_y_combo.state(['!disabled'])
                self.add_col_btn.state(['!disabled'] if len(table['numeric_columns']) > 1 else ['disabled'])
            else:
                self._x_map, self._y_map = {}, {}
                self.sel_x_combo.state(['disabled'])
                self.sel_y_combo.state(['disabled'])
                self.add_col_btn.state(['disabled'])
            self.sel_style_var.set(item.get('style') or '')
            self.sel_ls_var.set(item.get('linestyle') or '')
            self.sel_mk_var.set(item.get('marker') or '')
            for w in (self.sel_style_widget, self.sel_ls_widget, self.sel_mk_widget):
                w.state(['!disabled'])
        finally:
            self._syncing_series = False

    def _apply_column_mapping(self):
        if self._syncing_series:
            return
        idx = self.selected()
        if idx is None or idx >= len(self.series):
            return
        item = self.series[idx]
        table = self.tables.get(item['path'])
        if table is None:
            return
        x_col = self._x_map.get(self.sel_x_var.get(), item['x_col'])
        y_col = self._y_map.get(self.sel_y_var.get(), item['y_col'])
        try:
            x, y, x_name, y_name = extract_xy(table, x_col, y_col)
        except ValueError as exc:
            messagebox.showerror(T('无法切换列'), str(exc))
            self._load_selected_series_fields()
            return
        old_default = f"{table['name']} / {item['y_name']}"
        item['x_col'], item['y_col'] = x_col, y_col
        item['x'], item['y'] = x, y
        item['x_name'], item['y_name'] = x_name, y_name
        if item['label'] == old_default:
            item['label'] = f"{table['name']} / {y_name}"
        self.refresh_list(idx)
        self.update_plot()

    def _apply_series_style(self):
        if self._syncing_series:
            return
        idx = self.selected()
        if idx is None or idx >= len(self.series):
            return
        item = self.series[idx]
        item['style'] = self.sel_style_var.get() or None
        item['linestyle'] = self.sel_ls_var.get() or None
        item['marker'] = self.sel_mk_var.get() or None
        self.schedule()

    def add_column_series(self):
        idx = self.selected()
        if idx is None:
            return
        base = self.series[idx]
        table = self.tables.get(base['path'])
        if table is None:
            return
        used = {(s['path'], s['y_col']) for s in self.series}
        y_col = next((c for c in table['numeric_columns'] if c != base['x_col'] and (base['path'], c) not in used), None)
        if y_col is None:
            y_col = next((c for c in table['numeric_columns'] if c != base['x_col']), table['numeric_columns'][0])
        try:
            added = make_series_from_table(table, x_col=base['x_col'], y_cols=[y_col],
                                           palette=DEFAULT_PALETTE, color_offset=self._color_seq)
        except ValueError as exc:
            messagebox.showerror(T('添加失败'), str(exc))
            return
        self._color_seq += len(added)
        for item in added:
            item['id'] = f"{item['id']}::{self._color_seq}"
        self.series.insert(idx + 1, added[0])
        self.refresh_list(idx + 1)
        self.update_plot()

    def _on_reorder(self, new_iids):
        order = [int(i) for i in new_iids]
        if order != list(range(len(self.series))):
            sel = self.selected()
            self.series = [self.series[i] for i in order]
            new_sel = order.index(sel) if sel in order else None
            self.refresh_list(new_sel)
            self.update_plot(quiet=True)

    def move(self, step):
        i = self.selected()
        if i is None or not 0 <= i + step < len(self.series):
            return 'break'
        self.series[i], self.series[i + step] = self.series[i + step], self.series[i]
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
        if idx >= len(self.series):
            return
        key = 'show' if column == '#1' else 'export'
        self.series[idx][key] = not self.series[idx][key]
        self.refresh_list(idx)
        self.schedule()

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title=T('添加 CSV / TXT'),
            filetypes=[(T('表格数据文件'), '*.csv *.tsv *.txt *.dat *.xy'), (T('所有文件'), '*.*')])
        if paths:
            self.load_paths(paths)

    def _is_supported_drop(self, path: Path):
        if path.is_dir():
            try:
                return any(f.is_file() and f.suffix.lower() in _CSV_SUFFIXES for f in path.iterdir())
            except OSError:
                return False
        return path.suffix.lower() in _CSV_SUFFIXES

    def handle_drop(self, paths):
        valid = []
        for p in paths:
            p = Path(p)
            if p.is_dir():
                valid.extend(sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in _CSV_SUFFIXES))
            elif p.is_file() and p.suffix.lower() in _CSV_SUFFIXES:
                valid.append(p)
        if not valid:
            return False
        self.load_paths([str(p) for p in valid])
        return True

    def load_paths(self, paths):
        errors = []
        added_count = 0
        for path in paths:
            try:
                table = read_csv_table(path)
                self.tables[table['path']] = table
                items = make_series_from_table(table, palette=DEFAULT_PALETTE, color_offset=self._color_seq)
                self._color_seq += len(items)
                if len(items) == 1:
                    items[0]['label'] = table['name']
                self.series.extend(items)
                added_count += len(items)
            except Exception as exc:
                errors.append(f'{Path(path).name}: {exc}')
        self.refresh_list(len(self.series) - 1 if self.series else None)
        self.update_plot()
        if errors:
            messagebox.showerror(T('导入失败'), '\n'.join(errors))
        elif added_count:
            self.app.status(T('已导入 {n} 条数据曲线').format(n=added_count), 'ok')
        return added_count

    def remove(self):
        i = self.selected()
        if i is not None:
            del self.series[i]
            self.refresh_list(min(i, len(self.series) - 1) if self.series else None)
            self.update_plot()

    def rename(self):
        i = self.selected()
        if i is None:
            return
        name = ask_string(self, self.theme, T('重命名'), T('曲线名称（图例中显示）：'), self.series[i]['label'])
        if name:
            self.series[i]['label'] = name
            self.refresh_list(i)
            self.update_plot()

    def pick_color(self):
        i = self.selected()
        if i is None:
            self.app.status(T('请先在列表中选择一条曲线'), 'error')
            return
        color = colorchooser.askcolor(self.series[i]['color'], title=T('曲线颜色'), parent=self.winfo_toplevel())[1]
        if color:
            self.series[i]['color'] = color
            self.refresh_list(i)
            self.update_plot()
            if self.theme.contrast(color) < 1.6:
                self.app.status(T('这个颜色在白色背景的图上很难看清，建议选深一点的颜色。'), 'error', timeout=12000)

    # ---------- plotting ----------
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
        stack_offset = self.number('stack_offset', allow_empty=False)
        if stack_offset < 1.0:
            mark_valid(self.field_widgets.get('stack_offset'), False)
            raise ValueError(T('堆叠间距必须至少为 1.0。'))
        grid_cols = int(self.number('grid_cols', allow_empty=False))
        if grid_cols < 0:
            mark_valid(self.field_widgets.get('grid_cols'), False)
            raise ValueError(T('网格列数不能为负数。'))
        linewidth = self.number('linewidth', allow_empty=False)
        marker_size = self.number('marker_size', allow_empty=False)
        if linewidth <= 0 or marker_size <= 0:
            raise ValueError(T('线宽与标记大小必须大于零。'))
        smooth_window = int(self.number('smooth_window', allow_empty=False))

        settings = default_settings()
        settings.update(
            layout=self.layout_mode.get(),
            plot_style=self.plot_style.get(),
            norm_mode=norm_mode,
            norm_low=norm_low,
            norm_high=norm_high,
            baseline_mode=self.baseline_mode.get(),
            smooth_window=max(0, smooth_window),
            stack_offset=stack_offset,
            grid_cols=grid_cols,
            x_scale=self.vars['x_scale'].get(),
            y_scale=self.vars['y_scale'].get(),
            invert_x=self.invert_x.get(),
            invert_y=self.invert_y.get(),
            xmin=xmin,
            xmax=xmax,
            ymin=ymin,
            ymax=ymax,
            xlabel=self.vars['xlabel'].get().strip(),
            ylabel=self.vars['ylabel'].get().strip(),
            title=self.vars['title'].get().strip(),
            linewidth=linewidth,
            marker_size=marker_size,
            open_axes=self.open_axes.get(),
            outward_ticks=self.outward_ticks.get(),
            minor_ticks=self.minor_ticks.get(),
            grid_lines=self.grid_lines.get(),
            legend=self.legend.get(),
            legend_loc=self.vars['legend_loc'].get(),
            width_in=width,
            height_in=height,
            dpi=dpi,
        )
        return settings

    def draw_on(self, figure, purpose):
        settings = self.collect_settings()
        if purpose == 'export':
            active = [dict(s, show=s.get('export', True)) for s in self.series]
        else:
            active = self.series
        max_pts = max(800, self.stage.winfo_width() * 4) if purpose == 'show' else 4000
        return render_csv(active, settings, figure, purpose=purpose, max_points=max_pts), settings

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
        self.toolbar.reset_history()
        has_data = bool(self.series)
        for btn in (self.export_image_btn, self.export_data_btn):
            if btn is not None and btn.winfo_exists():
                btn.state(['!disabled'] if has_data else ['disabled'])
        if has_data:
            if not self.toolbar.winfo_ismapped():
                self.toolbar.pack(side='bottom', fill='x', padx=self.theme.px(14),
                                  pady=self.theme.pad(0, 6), before=self.stage)
            self.empty.place_forget()
            self.fit_preview()
            self.canvas.draw_idle()
            self.info.set(T('{n} 条显示  ·  导出 {w} × {h} in @ {dpi} DPI').format(
                n=meta['rendered_series'], w=f"{settings['width_in']:g}",
                h=f"{settings['height_in']:g}", dpi=f"{settings['dpi']:g}"))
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
        if not self.series:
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
        if not meta['rendered_series']:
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
        if not any(s.get('export', True) for s in self.series):
            messagebox.showinfo(T('导出'), T('没有勾选「导出」的曲线。'))
            return
        path = filedialog.asksaveasfilename(title=T('导出数据'), defaultextension='.csv', filetypes=[('CSV', '*.csv')])
        if path:
            try:
                export_csv_data(path, self.series, settings, purpose='export')
                self.app.status(T('已保存数据：{path}').format(path=path), 'ok')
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

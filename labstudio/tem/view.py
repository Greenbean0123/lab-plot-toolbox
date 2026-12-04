"""TEM images: recalibrate and redraw scale bars, add an inset, plot particle-size distributions."""
import csv
import json
import math
import os
import sys
import tempfile
import threading
import tkinter as tk
from collections import Counter
from inspect import signature
from io import StringIO
from pathlib import Path
from tkinter import ttk, filedialog, messagebox

import numpy as np
import tifffile
from matplotlib.backends.backend_agg import FigureCanvasAgg
from PIL import Image, ImageTk

from . import tem_scalebar_distribution as core
from .export_dialog import ExportDialog
from ..async_tasks import CancelToken
from ..paths import decode_text, write_json_atomic
from ..widgets import (ToolLayout, Segmented, PreviewSwitch, Form, EmptyState, section, hint, button_row,
                       mark_valid, enable_tree_reorder, copy_plot_image)
from ..i18n import T

YES_NO = [('Yes', '是'), ('No', '否')]
CORNERS = [('bottom-right', '右下'), ('bottom-left', '左下'), ('top-right', '右上'), ('top-left', '左上')]
WHITE_BLACK = [('white', '白色'), ('black', '黑色')]
DIST_KEYS = ('column', 'bins', 'bin_width', 'y_mode', 'dpi')
STYLE_KEYS = ('color', 'thickness', 'font_size', 'gap', 'margin', 'corner', 'label_position',
              'overlay_enabled', 'overlay_width', 'overlay_background', 'overlay_bar_color', 'overlay_curve_color',
              'overlay_bar_alpha', 'overlay_curve_alpha', 'overlay_background_alpha', 'overlay_label_size',
              'overlay_tick_size', 'overlay_stats_size')
TEM_ERRORS = {
    'At least two diameters required': '至少需要两个粒径值。',
    'Gaussian fit requires nonzero variation': '高斯拟合要求粒径值有变化。',
    'Bin width must be finite and positive': '分箱宽度必须是有限的正数。',
    'Output must differ from input': '输出文件不能与输入文件相同。',
}


def _to_display_rgb(image: Image.Image) -> Image.Image:
    """Show the same grayscale polarity and palette as the TEM renderer."""
    if image.mode == 'RGB':
        image.load()
        return image
    high_depth = image.mode.startswith('I;16') or image.mode in ('I', 'F')
    miniswhite = high_depth and getattr(image, 'tag_v2', {}).get(262) == 0
    normalize = getattr(core, 'normalize_tem_pil', None)
    if normalize is not None and 'miniswhite' in signature(normalize).parameters:
        return normalize(image, miniswhite=miniswhite).convert('RGB')
    if not high_depth:
        # Pillow has already inverted 1/8-bit MINISWHITE TIFFs and expands P using the palette.
        if image.mode in ('RGBA', 'LA', 'RGBa', 'La', 'PA'):
            rgba = image.convert('RGBA')
            return Image.alpha_composite(Image.new('RGBA', rgba.size, 'white'), rgba).convert('RGB')
        return image.convert('RGB')
    values = np.array(image, dtype=np.float64)
    finite = np.isfinite(values)
    lo = values.min(where=finite, initial=np.inf)
    hi = values.max(where=finite, initial=-np.inf)
    if hi <= lo:
        data = np.where(finite, 128 if hi > 0 else 0, 0).astype(np.uint8)
    else:
        if not math.isfinite(hi - lo):
            values /= 2
            lo, hi = lo / 2, hi / 2
        values[~finite] = lo
        values -= lo
        values /= hi - lo
        data = np.rint(values * 255).astype(np.uint8)
    if miniswhite:
        data = 255 - data
    return Image.fromarray(data).convert('RGB')


def _load_original(path):
    load = getattr(core, 'load_tem_image', None)
    if load is not None and 'strict_calibration' in signature(load).parameters:
        pixels, _, _ = load(path, strict_calibration=False)
        return Image.fromarray(pixels).convert('RGB')
    with Image.open(path) as image:
        return _to_display_rgb(image)


def _csv_columns(path):
    with StringIO(decode_text(path.read_bytes()), newline='') as stream:
        fields = csv.DictReader(stream, strict=True).fieldnames or []
    columns = [field for field in fields if field.strip()]
    if not columns:
        raise ValueError(T('CSV 中没有带名称的列'))
    return columns


class _TreeListboxAdapter:
    """Listbox-compatible facade over TEMView's Treeview so external state sync and tests work unchanged."""

    def __init__(self, view):
        self._view = view

    @property
    def _tree(self):
        return self._view.file_tree

    def delete(self, first, last=None):
        children = self._tree.get_children()
        if not children:
            return
        if first == 0 and last in ('end', tk.END):
            self._tree.delete(*children)
            self._view._iid_to_path.clear()
            return
        idx = len(children) - 1 if first in ('end', tk.END) else int(first)
        if last is None:
            if 0 <= idx < len(children):
                iid = children[idx]
                self._tree.delete(iid)
                self._view._iid_to_path.pop(iid, None)
        else:
            end_idx = len(children) - 1 if last in ('end', tk.END) else int(last)
            for item in children[idx:end_idx + 1]:
                self._tree.delete(item)
                self._view._iid_to_path.pop(item, None)

    def insert(self, index, text, path=None):
        children = self._tree.get_children()
        pos = 'end' if index in ('end', tk.END) else int(index)
        file_idx = len(children) if pos == 'end' else pos
        if path is None and 0 <= file_idx < len(self._view.files):
            path = self._view.files[file_idx]
        self._view._next_iid += 1
        iid = f'item_{self._view._next_iid}'
        if path is not None:
            self._view._iid_to_path[iid] = Path(path)
            status = self._view._status_for_path(Path(path))
        else:
            status = self._view._status_for_index(file_idx)
        self._tree.insert('', pos, iid=iid, values=(text, status))
        return iid

    def get(self, first, last=None):
        names = tuple(self._tree.item(iid, 'values')[0] for iid in self._tree.get_children())
        if last in ('end', tk.END):
            start = 0 if first == 0 else int(first)
            return names[start:]
        idx = len(names) - 1 if first in ('end', tk.END) else int(first)
        return names[idx] if last is None else names[idx:int(last) + 1]

    def curselection(self):
        children = self._tree.get_children()
        sel = self._tree.selection()
        return tuple(children.index(s) for s in sel if s in children)

    def selection_clear(self, first=0, last=None):
        self._tree.selection_remove(self._tree.selection())

    def selection_set(self, first, last=None):
        children = self._tree.get_children()
        if not children:
            return
        start = len(children) - 1 if first in ('end', tk.END) else int(first)
        if last is None:
            if 0 <= start < len(children):
                self._tree.selection_set(children[start])
                self._tree.see(children[start])
        else:
            end_idx = len(children) - 1 if last in ('end', tk.END) else int(last)
            self._tree.selection_set(children[start:end_idx + 1])


class TEMView(ttk.Frame):
    TITLE = 'TEM 标尺与粒径'

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app, self.theme = app, app.theme
        if not hasattr(app, '_tem_output_condition'):
            app._active_tem_outputs = set()
            app._tem_output_condition = threading.Condition(threading.Lock())
        self.temp = tempfile.TemporaryDirectory(prefix='labstudio_tem_')
        self.files, self.settings, self.vars = [], {}, {}
        self._next_iid = 0
        self._iid_to_path: dict[str, Path] = {}
        self.field_widgets = {}
        self.current = None
        self.loading = False
        self.pending = None
        self.preview_image = None
        self.report = None
        self.view = 'tem'
        self.photo = None
        self.transform = (1, 0, 0)
        self.drag = None
        self.csv_path = None
        self.preview_zoom = None  # None = fit to window; otherwise screen pixels per image pixel.
        self.preview_pan = (0, 0)
        self.render_pending = None
        self.render_key = None
        self.image_item = None
        self.viewport_context = None
        self.display_source = None
        self._distribution_preview_dpi = None
        self._batch_token = None
        self._batch_active = False
        self._batch_wait_job = None
        self._cancel_batch_action = None
        self._progress_hide_job = None
        self.vars['match_original'] = tk.StringVar(self, value='true')
        layout = ToolLayout(self, self.theme, T('TEM 标尺与粒径分布'), T('标尺重绘、局部放大与粒径高斯拟合'))
        self.export_tem_btn = layout.action(T('导出 TEM 图'), self.export_tem, accent=True)
        self.batch_export_btn = layout.menu_action(T('更多 ▾'), lambda: [
            (T('导出粒径分布…'), self.export_distribution, self.csv_path is not None),
            (T('批量导出…'), self.export_all, bool(self.files) and not self._batch_active),
            None,
            (T('复制图片'), self.copy_image, self.preview_image is not None),
            None,
            (T('打开项目…'), self.open_project),
            (T('保存项目…'), self.save_project, bool(self.files) or self.csv_path is not None),
        ])
        self.export_tem_btn.state(['disabled'])
        self.pages = Segmented(layout.controls, self.theme)
        self.pages.pack(fill='both', expand=True)
        self.build_data(self.pages.add(T('数据校准')))
        self.build_bar(self.pages.add(T('新标尺')))
        self.build_size(self.pages.add(T('粒径分布')))
        self._dist_defaults = {key: self.vars[key].get() for key in DIST_KEYS}
        self.build_inset(self.pages.add(T('局部放大')))
        self.build_preview(layout.preview)
        self.theme.subscribe(self.paint)
        self.paint()

    # ---------- settings widgets ----------
    def v(self, key, default=''):
        var = tk.StringVar(self, value=str(default))
        self.vars[key] = var
        var.trace_add('write', lambda *_: self.changed(key))
        return var

    def _status_for_path(self, path):
        st = self.settings.get(str(path), {})
        if str(st.get('nm_per_pixel', '')).strip():
            return T('已校准')
        return T('待校准')

    def _status_for_index(self, idx):
        if 0 <= idx < len(self.files):
            return self._status_for_path(self.files[idx])
        return T('待校准')

    def _sync_tree_statuses(self):
        children = self.file_tree.get_children()
        for idx, iid in enumerate(children):
            path = self._iid_to_path.get(iid)
            if path is None and idx < len(self.files):
                path = self.files[idx]
                self._iid_to_path[iid] = path
            if path is not None:
                self.file_tree.item(iid, values=(path.name, self._status_for_path(path)))

    def build_data(self, page):
        body = section(page, T('图片'), first=True,
                       tip=T('每张图片单独保存校准与标尺设置；原始文件不会被修改。'))
        row = button_row(body, [(T('添加 TIFF'), self.add_files), (T('移除'), self.remove_file), (T('示例'), self.sample)])
        row.winfo_children()[0].configure(style='SoftAccent.TButton')
        frame = ttk.Frame(body)
        frame.pack(fill='x', pady=(self.theme.d(2), 0))
        px = self.theme.px
        self.file_tree = ttk.Treeview(frame, columns=('name', 'status'), show='headings', height=6, selectmode='browse')
        self.file_tree.heading('name', text=T('名称'), anchor='w')
        self.file_tree.column('name', width=px(210), minwidth=px(100), stretch=True, anchor='w')
        self.file_tree.heading('status', text=T('状态'), anchor='center')
        self.file_tree.column('status', width=px(74), minwidth=px(56), stretch=False, anchor='center')
        scroll = ttk.Scrollbar(frame, orient='vertical', command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=scroll.set)
        self.file_tree.pack(side='left', fill='x', expand=True)
        scroll.pack(side='right', fill='y')
        self.file_tree.bind('<ButtonRelease-1>', self.select_file)
        self.file_tree.bind('<KeyRelease-Up>', self.select_file)
        self.file_tree.bind('<KeyRelease-Down>', self.select_file)
        enable_tree_reorder(self.file_tree, self._on_files_reordered, skip_columns=(), on_delete=self.remove_file)
        self.listbox = _TreeListboxAdapter(self)
        body = section(page, T('原标尺校准'),
                       tip=T('自动模式读取原图中的 nm/µm 文字并测量标尺长度；TIFF 内的物理元数据优先。请核对识别出的数值。'))
        form = Form(body, self.theme)
        form.choice(T('校准方式'), self.v('cal_mode', 'Auto measure bar'),
                    [('Auto measure bar', T('自动识别原标尺')), ('Manual bar width', T('手动输入标尺像素')), ('nm per pixel', T('直接输入 nm/像素'))])
        self.field_widgets['original_bar_nm'] = form.entry(T('原标尺数值'), self.v('original_bar_nm'))
        form.combo(T('原标尺单位'), self.v('original_unit', 'nm'), ['nm', 'µm'])
        self.field_widgets['original_bar_px'] = form.entry(T('原标尺宽度 (px)'), self.v('original_bar_px'))
        self.field_widgets['nm_per_pixel'] = form.entry(T('nm / 像素'), self.v('nm_per_pixel'))
        button_row(body, [(T('重新识别原标尺'), self.redetect_scale), (T('两点测量原标尺'), lambda: self.tool('measure'))], pady=(8, 0))
        body = section(page, T('擦除原标注'),
                       tip=T('擦除框格式 x0,y0,x1,y1（原图像素）。留空时：先尝试识别独立的底部信息栏，否则擦除角落 420 × 130 px 区域。其他排版请手动框选。'))
        form = Form(body, self.theme)
        self.field_widgets['erase_box'] = form.entry(T('擦除框'), self.v('erase_box'))
        form.choice(T('填充背景'), self.v('background', 'Auto'), [('Auto', T('自动')), ('Black', T('黑色')), ('White', T('白色'))])
        form.switch(T('去除底部黑条'), self.v('remove_footer', 'Yes'))
        form.choice(T('原标注位置'), self.v('original_corner', 'bottom-right'), CORNERS)
        ttk.Button(body, text=T('在图上框选擦除区域'), width=0, command=lambda: self.tool('erase')).pack(fill='x', pady=(8, 0))
        body = section(page, T('项目'),
                       tip=T('项目文件 (.json) 记录所有图片路径与设置，兼容原 TEM Graph tool 的项目文件。'))
        button_row(body, [(T('保存项目…'), self.save_project), (T('打开项目…'), self.open_project)])

    def build_bar(self, page):
        body = section(page, T('新标尺'), first=True,
                       tip=T('长度留空 = 与原标尺相同。修改长度时文字会同步更新，保证标定正确。尺寸均以原图像素为单位。'))
        form = Form(body, self.theme)
        self.field_widgets['bar_nm'] = form.entry(T('长度 (nm)'), self.v('bar_nm', ''))
        self.field_widgets['target_width'] = form.entry(T('自动目标宽度 (px)'), self.v('target_width', '500'))
        form.choice(T('颜色'), self.v('color', 'white'), WHITE_BLACK)
        self.field_widgets['thickness'] = form.entry(T('线粗 (px)'), self.v('thickness', '36'))
        self.field_widgets['font_size'] = form.entry(T('字号 (px)'), self.v('font_size', '128'))
        form.choice(T('文字位置'), self.v('label_position', 'above'), [('above', T('线上方')), ('below', T('线下方'))])
        self.field_widgets['gap'] = form.entry(T('文字与线间距 (px)'), self.v('gap', '12'))
        body = section(page, T('位置'), tip=T('也可以直接在右侧预览中拖动标尺。'))
        form = Form(body, self.theme)
        form.choice(T('角落预设'), self.v('corner', 'bottom-right'), CORNERS)
        self.field_widgets['margin'] = form.entry(T('边距 (px)'), self.v('margin', '110'))
        self.field_widgets['bar_x'] = form.entry(T('自定义 X (px)'), self.v('bar_x'))
        self.field_widgets['bar_y'] = form.entry(T('自定义 Y (px)'), self.v('bar_y'))
        ttk.Button(body, text=T('恢复角落预设位置'), width=0, command=self.reset_position).pack(fill='x', pady=(8, 0))
        ttk.Button(body, text=T('应用样式到全部'), width=0, command=self.apply_style_to_all).pack(fill='x', pady=(6, 0))

    def build_size(self, page):
        body = section(page, T('直径数据'), first=True,
                       tip=T('高斯最大似然拟合；标准差 ddof=0。本工具不做颗粒分割，需要提供已测量的直径数据。'))
        ttk.Button(body, text=T('打开直径 CSV…'), width=0, style='SoftAccent.TButton', command=self.open_csv).pack(fill='x')
        self.csv_label = ttk.Label(body, text=T('尚未选择 CSV'), style='Muted.TLabel')
        self.csv_label.pack(anchor='w', pady=(6, 4))
        form = Form(body, self.theme)
        self.column_widget = form.combo(T('直径列 (nm)'), self.v('column', 'diameter_nm'), ['diameter_nm'])
        self.field_widgets['bins'] = form.entry(T('分箱数'), self.v('bins', '12'))
        self.field_widgets['bin_width'] = form.entry(T('分箱宽度 (nm)'), self.v('bin_width'))
        form.choice(T('Y 轴'), self.v('y_mode', 'count'), [('count', T('计数')), ('frequency', T('频率')), ('density', T('概率密度'))])
        self.field_widgets['dpi'] = form.entry(T('导出 DPI (≥300)'), self.v('dpi', '300'))
        self.pdf = tk.BooleanVar(self, value=True)
        form.switch(T('导出时同时生成 PDF'), self.pdf)
        ttk.Button(body, text=T('预览粒径分布'), width=0, command=self.refresh_distribution).pack(fill='x', pady=(8, 0))
        body = section(page, T('叠加到 TEM 图上'),
                       tip=T('使用上方选择的 CSV。在预览中拖动图表移动、拖动右下角蓝色手柄缩放。'
                             '导出 SVG / PDF 时图表保持矢量，TEM 图像仍为位图。位置留空 = 自动。'))
        form = Form(body, self.theme)
        form.switch(T('叠加直方图'), self.v('overlay_enabled', 'No'))
        self.overlay_collapsed_hint = hint(body, T('开启后展开详细样式与位置设置。'))
        self.overlay_details = ttk.Frame(body)
        dform = Form(self.overlay_details, self.theme)
        self.field_widgets['overlay_width'] = dform.entry(T('图宽 (图像 px)'), self.v('overlay_width', '800'))
        op = dform.pair(T('位置 X, Y'), self.v('overlay_x', ''), self.v('overlay_y', ''), ',')
        self.field_widgets['overlay_x'], self.field_widgets['overlay_y'] = op.entries
        dform.choice(T('背景'), self.v('overlay_background', 'plot only'),
                     [('plot only', T('仅绘图区白底')), ('white', T('整体白底')), ('transparent', T('透明'))])
        dform.color(T('柱颜色'), self.v('overlay_bar_color', '#ff5555'), T('直方图颜色'))
        self.field_widgets['overlay_bar_alpha'] = dform.entry(T('柱不透明度 (0–1)'), self.v('overlay_bar_alpha', '.65'))
        dform.color(T('曲线颜色'), self.v('overlay_curve_color', '#203bff'), T('高斯曲线颜色'))
        self.field_widgets['overlay_curve_alpha'] = dform.entry(T('曲线不透明度'), self.v('overlay_curve_alpha', '1'))
        self.field_widgets['overlay_background_alpha'] = dform.entry(T('背景不透明度'), self.v('overlay_background_alpha', '1'))
        self.field_widgets['overlay_label_size'] = dform.entry(T('轴标题字号 (pt)'), self.v('overlay_label_size', '10'))
        self.field_widgets['overlay_tick_size'] = dform.entry(T('刻度字号 (pt)'), self.v('overlay_tick_size', '10'))
        self.field_widgets['overlay_stats_size'] = dform.entry(T('统计文字字号 (pt)'), self.v('overlay_stats_size', '10'))
        self.vars['overlay_enabled'].trace_add('write', lambda *_: self._sync_overlay_section())
        self._sync_overlay_section()

    def _sync_overlay_section(self):
        if self.vars['overlay_enabled'].get() == 'Yes':
            self.overlay_collapsed_hint.pack_forget()
            if not self.overlay_details.winfo_ismapped():
                self.overlay_details.pack(fill='x', pady=(self.theme.d(4), 0))
        else:
            self.overlay_details.pack_forget()
            if not self.overlay_collapsed_hint.winfo_ismapped():
                self.overlay_collapsed_hint.pack(fill='x', pady=(self.theme.d(8), 0))

    def build_inset(self, page):
        body = section(page, T('局部放大图'), first=True,
                       tip=T('源区域格式 x0,y0,x1,y1。框选区域后，在预览中拖动放大图移动，拖动右下角黄色手柄缩放（保持比例）。尺寸均为原图像素。'))
        ttk.Button(body, text=T('在图上框选放大区域'), width=0, style='SoftAccent.TButton',
                   command=lambda: self.tool('inset')).pack(fill='x', pady=(0, 8))
        form = Form(body, self.theme)
        form.switch(T('显示放大图'), self.v('inset_enabled', 'No'))
        self.inset_collapsed_hint = hint(body, T('开启后展开源区域、边框、连接线与标尺设置。'))
        self.inset_primary_details = ttk.Frame(body)
        dform = Form(self.inset_primary_details, self.theme)
        self.field_widgets['inset_roi'] = dform.entry(T('源区域'), self.v('inset_roi'))
        self.field_widgets['inset_width'] = dform.entry(T('放大图宽度 (px)'), self.v('inset_width', '500'))
        ip = dform.pair(T('位置 X, Y'), self.v('inset_x'), self.v('inset_y'), ',')
        self.field_widgets['inset_x'], self.field_widgets['inset_y'] = ip.entries
        self.inset_extra_cards = ttk.Frame(page, style='Canvas.TFrame')
        body_border = section(self.inset_extra_cards, T('边框与连接线'))
        form = Form(body_border, self.theme)
        form.choice(T('边框 / 标尺颜色'), self.v('inset_color', 'white'), WHITE_BLACK)
        self.field_widgets['inset_border'] = form.entry(T('边框粗细 (px)'), self.v('inset_border', '4'))
        form.switch(T('连接线'), self.v('inset_connector', 'Yes'))
        self.field_widgets['inset_connector_width'] = form.entry(T('连接线粗细 (px)'), self.v('inset_connector_width', '4'))
        form.choice(T('连接线颜色'), self.v('inset_connector_color', 'white'), WHITE_BLACK)
        body_bar = section(self.inset_extra_cards, T('放大图标尺'),
                           tip=T('长度留空 = 自动选择；放大倍数变化时标尺会自动换算。'))
        form = Form(body_bar, self.theme)
        form.switch(T('显示标尺'), self.v('inset_show_scalebar', 'Yes'))
        self.field_widgets['inset_bar_nm'] = form.entry(T('标尺长度 (nm)'), self.v('inset_bar_nm'))
        self.vars['inset_enabled'].trace_add('write', lambda *_: self._sync_inset_section())
        self._sync_inset_section()

    def _sync_inset_section(self):
        if self.vars['inset_enabled'].get() == 'Yes':
            self.inset_collapsed_hint.pack_forget()
            if not self.inset_primary_details.winfo_ismapped():
                self.inset_primary_details.pack(fill='x', pady=(self.theme.d(4), 0))
            if not self.inset_extra_cards.winfo_ismapped():
                self.inset_extra_cards.pack(fill='x')
        else:
            self.inset_primary_details.pack_forget()
            self.inset_extra_cards.pack_forget()
            if not self.inset_collapsed_hint.winfo_ismapped():
                self.inset_collapsed_hint.pack(fill='x', pady=(self.theme.d(8), 0))

    def build_preview(self, parent):
        px = self.theme.px
        bar = ttk.Frame(parent, style='Preview.TFrame', padding=self.theme.pad(14, 10, 14, 6))
        bar.pack(fill='x')
        zoom = ttk.Frame(bar, style='Preview.TFrame')
        zoom.pack(side='right')
        self.zoom_frame = zoom
        self.switch = PreviewSwitch(bar, [('tem', T('TEM 预览')), ('original', T('原图')), ('distribution', T('粒径分布'))], self.switch_view,
                                    self.theme)
        self.switch.pack(side='left')
        ttk.Button(zoom, width=0, image=self.theme.icon('minus'), style='PreviewTool.TButton', command=lambda: self.zoom_preview(0.8)).pack(side='left')
        self.zoom_hint = tk.StringVar(self, value=T('适应'))
        ttk.Label(zoom, textvariable=self.zoom_hint, width=9, anchor='center', style='Preview.TLabel').pack(side='left')
        ttk.Button(zoom, width=0, image=self.theme.icon('plus'), style='PreviewTool.TButton', command=lambda: self.zoom_preview(1.25)).pack(side='left')
        ttk.Button(zoom, width=0, text=' ' + T('适应窗口'), image=self.theme.icon('fit'), compound='left', style='PreviewTool.TButton',
                   command=self.fit_preview).pack(side='left', padx=(self.theme.d(6), 0))
        self.file_hint = tk.StringVar(self, value='')
        ttk.Label(parent, textvariable=self.file_hint, style='Preview.TLabel', padding=self.theme.pad(16, 0, 16, 6)).pack(fill='x')
        bottom = ttk.Frame(parent, style='Preview.TFrame', padding=self.theme.pad(16, 6, 16, 10))
        bottom.pack(side='bottom', fill='x')
        self.bottom_bar = bottom
        self.info = tk.StringVar(self, value='')
        info = ttk.Label(bottom, textvariable=self.info, style='Preview.TLabel', wraplength=600, justify='left')
        info.pack(fill='x')
        info.bind('<Configure>', lambda e: info.configure(wraplength=max(200, e.width)))
        # Floating progress indicator inside bottom bar so showing/hiding it never resizes or jumps the canvas.
        self.progress_row = ttk.Frame(bottom, style='Preview.TFrame')
        self.overlay_progress = tk.DoubleVar(self, value=0)
        self.overlay_progress_text = tk.StringVar(self, value='')
        ttk.Label(self.progress_row, textvariable=self.overlay_progress_text, style='Preview.TLabel').pack(side='left', padx=(0, 8))
        ttk.Progressbar(self.progress_row, variable=self.overlay_progress, maximum=100, length=self.theme.px(130)).pack(side='left')
        self.cancel_batch_btn = ttk.Button(self.progress_row, text=T('取消'), width=0, style='Compact.TButton',
                                           command=self.cancel_batch)
        self.canvas = tk.Canvas(parent, highlightthickness=0, borderwidth=0, cursor='arrow')
        self.canvas.pack(fill='both', expand=True, padx=px(14), pady=(0, px(4)))
        self.canvas.wheel_handler = self.wheel_zoom
        self.canvas.bind('<Configure>', self.schedule_preview)
        for button in ('2', '3'):
            self.canvas.bind(f'<ButtonPress-{button}>', self.pan_start)
            self.canvas.bind(f'<B{button}-Motion>', self.pan_motion)
            self.canvas.bind(f'<ButtonRelease-{button}>', lambda e: self.hover_motion(e))
        self.canvas.bind('<ButtonPress-1>', self.press)
        self.canvas.bind('<B1-Motion>', self.motion)
        self.canvas.bind('<ButtonRelease-1>', self.release)
        self.canvas.bind('<Motion>', self.hover_motion)
        self.canvas.bind('<Leave>', lambda e: self.canvas.delete('hover_guide'))
        self.empty = EmptyState(
            self.canvas, self.theme, T('添加 TIFF 图片开始\n或点击「示例」体验全部功能'),
            actions=[(T('添加 TIFF'), self.add_files, True), (T('示例'), self.sample, False)],
            icon='tem')
        self.mode = tk.StringVar(self, value='move')
        self.switch.set('tem')

    def _set_cursor(self, name):
        try:
            self.canvas.configure(cursor=name)
        except tk.TclError:
            self.canvas.configure(cursor='crosshair' if 'size' in name else 'hand2')

    def hover_motion(self, event):
        if self.drag is not None or self.preview_image is None:
            return
        self.canvas.delete('hover_guide')
        mode = self.mode.get()
        if mode in ('measure', 'erase', 'inset'):
            self._set_cursor('crosshair')
            return
        if self.view != 'tem' or not self.report:
            self._set_cursor('arrow')
            return
        pt = self.point(event)
        scale, ox, oy = self.transform
        tol = self.theme.px(16) / max(scale, 1e-6)
        for key, color in (('distribution_overlay', '#62c9ee'), ('inset', '#ffca3a')):
            info = self.report.get(key)
            if info:
                x0, y0, x1, y1 = info['box']
                if x0 <= pt[0] <= x1 and y0 <= pt[1] <= y1:
                    self.canvas.create_rectangle(ox + x0 * scale, oy + y0 * scale, ox + x1 * scale, oy + y1 * scale,
                                                 outline=color, width=1.5, dash=(4, 3), tags='hover_guide')
                    self._set_cursor('size_nw_se' if (x1 - pt[0] < tol and y1 - pt[1] < tol) else 'fleur')
                    return
        x0, y0, x1, y1 = self.report['annotation_box']
        if x0 - 15 <= pt[0] <= x1 + 15 and y0 - 15 <= pt[1] <= y1 + 15:
            self.canvas.create_rectangle(ox + (x0 - 6) * scale, oy + (y0 - 6) * scale,
                                         ox + (x1 + 6) * scale, oy + (y1 + 6) * scale,
                                         outline='#62c9ee', width=1.5, dash=(4, 3), tags='hover_guide')
            self._set_cursor('fleur')
            return
        self._set_cursor('arrow')

    def paint(self):
        self.canvas.configure(background=self.theme.c['canvas' if self.preview_image is None else 'image_bg'])
        self._sync_tree_statuses()
        self.render_key = None
        self.draw_preview()

    def say(self, text, kind='info'):
        self.app.status(text, kind)

    # ---------- state ----------
    def image_state(self):
        return {k: v.get() for k, v in self.vars.items() if k not in DIST_KEYS}

    @staticmethod
    def default_image_settings():
        return dict(cal_mode='Auto measure bar', original_bar_nm='', original_unit='nm', match_original='true', original_bar_px='', nm_per_pixel='',
                    erase_box='', background='Auto', remove_footer='Yes', original_corner='bottom-right', bar_nm='', target_width='500',
                    color='white', thickness='36', font_size='128', corner='bottom-right', margin='110',
                    label_position='above', gap='12', bar_x='', bar_y='',
                    inset_enabled='No', inset_roi='', inset_width='500', inset_x='', inset_y='',
                    inset_color='white', inset_border='4', inset_connector='Yes', inset_bar_nm='',
                    inset_connector_width='4', inset_connector_color='white', inset_show_scalebar='Yes',
                    overlay_enabled='No', overlay_width='800', overlay_x='', overlay_y='', overlay_background='plot only',
                    overlay_bar_color='#ff5555', overlay_curve_color='#203bff', overlay_bar_alpha='.65', overlay_curve_alpha='1', overlay_background_alpha='1',
                    overlay_label_size='10', overlay_tick_size='10', overlay_stats_size='10')

    def store(self):
        if self.current:
            self.settings[str(self.current)] = self.image_state()
            self._sync_tree_statuses()

    def apply_style_to_all(self):
        if self.current is None:
            self.say(T('请先添加 TIFF 图片'), 'error')
            return
        self.store()
        source = self.settings[str(self.current)]
        style = {key: source[key] for key in STYLE_KEYS}
        for path in self.files:
            if path != self.current:
                self.settings[str(path)].update(style)
        self.say(T('已将当前样式应用到 {n} 张图片。').format(n=len(self.files)), 'ok')

    def changed(self, key=None, *_):
        if self.loading:
            return
        if key == 'bar_nm':
            self.vars['match_original'].set('true' if not self.vars['bar_nm'].get().strip() else 'false')
        elif key in ('original_unit', 'original_bar_nm') and self.vars['match_original'].get() == 'true':
            self.loading = True
            self.vars['bar_nm'].set('')
            self.loading = False
        self.store()
        if self.pending:
            self.after_cancel(self.pending)
        self.pending = self.after(380, self.auto_refresh)

    def auto_refresh(self):
        self.pending = None
        if self.view == 'distribution':
            self.refresh_distribution(quiet=True)
        elif self.current and self.mode.get() == 'move':
            self.refresh_tem(quiet=True)

    # ---------- files ----------
    def add_files(self):
        names = filedialog.askopenfilenames(title=T('添加 TEM 图片'), filetypes=[(T('TIFF 图片'), '*.tif *.tiff')])
        self.load_files(names)

    def handle_drop(self, paths):
        tiffs, csvs, jsons = [], [], []
        for p in paths:
            p = Path(p)
            if p.is_dir():
                tiffs.extend(sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in ('.tif', '.tiff')))
            elif p.is_file():
                ext = p.suffix.lower()
                if ext in ('.tif', '.tiff'):
                    tiffs.append(p)
                elif ext == '.csv':
                    csvs.append(p)
                elif ext == '.json':
                    jsons.append(p)
        if not (tiffs or csvs or jsons):
            return False
        if jsons:
            self._open_project_path(jsons[0])
        if tiffs:
            self.load_files([str(p) for p in tiffs])
        if csvs:
            try:
                self.set_csv(csvs[0])
                if not tiffs and not self.current:
                    self.refresh_distribution(quiet=True)
                elif self.vars['overlay_enabled'].get() == 'Yes':
                    self.refresh_tem(quiet=True)
            except Exception as e:
                self.fail(e)
        return True

    def _on_files_reordered(self, new_iids):
        reordered = [self._iid_to_path[iid] for iid in new_iids if iid in self._iid_to_path]
        if len(reordered) == len(self.files):
            prev_current = self.current
            self.files = reordered
            if prev_current is not None:
                target_iid = next((iid for iid in new_iids if self._iid_to_path.get(iid) == prev_current), None)
                if target_iid is not None and self.file_tree.exists(target_iid):
                    self.file_tree.selection_set(target_iid)
                    self.file_tree.see(target_iid)
            self._sync_tree_statuses()

    def load_files(self, names):
        for name in names:
            path = Path(name).resolve()
            if path not in self.files:
                self.files.append(path)
                self.settings.setdefault(str(path), self.default_image_settings())
                self.listbox.insert('end', path.name, path=path)
        if names:
            self.listbox.selection_clear(0, 'end')
            self.listbox.selection_set(len(self.files) - 1)
            self.select_file()

    def select_file(self, event=None):
        if event is not None and getattr(self.file_tree, '_reorder_dragged', False):
            return
        sel_iids = self.file_tree.selection()
        if not sel_iids:
            return
        chosen = self._iid_to_path.get(sel_iids[0])
        if chosen is None:
            indices = self.listbox.curselection()
            if not indices or indices[0] >= len(self.files):
                return
            chosen = self.files[indices[0]]
        if event is not None and self.current == chosen and self.report is not None:
            return
        self.store()
        self.current = chosen
        self.loading = True
        for key, value in dict(self.default_image_settings(), **self.settings.get(str(self.current), {})).items():
            if key in self.vars:
                self.vars[key].set(value)
        self.loading = False
        self.mode.set('move')
        self.refresh_tem(quiet=True)

    def remove_file(self):
        sel = self.listbox.curselection()
        if not sel:
            return
        removed = self.files.pop(sel[0])
        self.settings.pop(str(removed), None)
        self.listbox.delete(sel[0])
        self.current = None
        if self.files:
            self.listbox.selection_set(min(sel[0], len(self.files) - 1))
            self.select_file()
        else:
            self.preview_image = None
            self.report = None
            self.canvas.delete('all')
            self.image_item = None
            self.render_key = None
            self.draw_preview()

    def sample(self):
        folder = Path(self.temp.name)
        image = folder / 'synthetic_demo.tif'
        csv_file = folder / 'synthetic_diameters.csv'
        rng = np.random.default_rng(21)
        array = np.clip(rng.normal(175, 15, (1091, 1024)), 0, 255).astype(np.uint8)
        yy, xx = np.mgrid[0:1024, 0:1024]
        for cx, cy, r in rng.uniform([60, 60, 22], [964, 964, 46], (38, 3)):
            array[:1024][(xx - cx) ** 2 + (yy - cy) ** 2 < r * r] = np.uint8(rng.uniform(55, 95))
        array[1024:] = 0
        array[1050:1058, 500:751] = 255
        tifffile.imwrite(image, array)
        values = np.clip(rng.normal(65, 12, 103), 1, None)
        csv_file.write_text('diameter_nm\n' + '\n'.join(f'{v:.4f}' for v in values) + '\n', encoding='utf-8')
        self.load_files([str(image)])
        self.vars['original_bar_nm'].set('200')
        self.vars['erase_box'].set('0,1024,1024,1091')
        self.set_csv(csv_file)
        self.vars['column'].set('diameter_nm')
        self.refresh_tem(quiet=True)
        self.say(T('已载入合成示例图片与直径数据（非实验数据，仅存于临时文件夹）'), 'ok')

    # ---------- core arguments ----------
    def _clear_validation(self):
        for w in self.field_widgets.values():
            mark_valid(w, True)

    def get_args(self, state=None, out=None, with_ui_progress=True):
        if state is None:
            self._clear_validation()
        a = core.create_parser().parse_args([])
        s = state or self.image_state()
        for key in ('original_bar_nm', 'original_bar_px', 'nm_per_pixel', 'bar_nm', 'target_width'):
            value = s.get(key, '').strip()
            try:
                setattr(a, key, core.positive(value) if value else None)
            except Exception:
                if state is None:
                    mark_valid(self.field_widgets.get(key), False)
                raise
        a.target_width = a.target_width or 500
        a.match_original_bar = s.get('match_original', 'true') == 'true' or a.bar_nm is None
        if a.match_original_bar:
            a.bar_nm = None
        a.ocr_default_unit = 'um' if s.get('original_unit') == 'µm' else 'nm'
        if a.original_bar_nm is not None and a.ocr_default_unit == 'um':
            a.original_bar_nm *= 1000
        mode = s['cal_mode']
        a.measure_original_bar = mode == 'Auto measure bar'
        if mode == 'nm per pixel':
            a.original_bar_nm = a.original_bar_px = None
        else:
            a.nm_per_pixel = None
        if mode == 'Auto measure bar':
            a.original_bar_px = None
        for key in ('thickness', 'font_size', 'margin', 'gap'):
            try:
                value = int(s[key])
                if value < (1 if key in ('thickness', 'font_size') else 0):
                    raise ValueError(f'{key} is too small')
                setattr(a, key, value)
            except Exception:
                if state is None:
                    mark_valid(self.field_widgets.get(key), False)
                raise
        for key in ('bar_x', 'bar_y'):
            try:
                setattr(a, key, int(s[key]) if s.get(key, '').strip() else None)
            except Exception:
                if state is None:
                    mark_valid(self.field_widgets.get(key), False)
                raise
        for key in ('color', 'corner', 'original_corner', 'label_position'):
            setattr(a, key, s[key])
        a.background = {'Auto': None, 'Black': 0, 'White': 255}[s['background']]
        a.keep_original_footer = s.get('remove_footer', 'Yes') == 'No'
        try:
            a.erase_box = core.rectangle(s['erase_box']) if s['erase_box'].strip() else None
        except Exception:
            if state is None:
                mark_valid(self.field_widgets.get('erase_box'), False)
            raise
        inset_on = s.get('inset_enabled') == 'Yes'
        if inset_on:
            try:
                a.inset_roi = core.rectangle(s['inset_roi']) if s.get('inset_roi', '').strip() else None
            except Exception:
                if state is None:
                    mark_valid(self.field_widgets.get('inset_roi'), False)
                raise
            for key, min_val in (('inset_width', 1), ('inset_border', 0), ('inset_connector_width', 0)):
                try:
                    val = int(s.get(key, ''))
                    if val < min_val:
                        raise ValueError(f'{key} is too small')
                    setattr(a, key, val)
                except Exception:
                    if state is None:
                        mark_valid(self.field_widgets.get(key), False)
                    raise
            for key in ('inset_x', 'inset_y'):
                try:
                    setattr(a, key, int(s[key]) if s.get(key, '').strip() else None)
                except Exception:
                    if state is None:
                        mark_valid(self.field_widgets.get(key), False)
                    raise
            a.inset_color = s.get('inset_color', 'white')
            a.inset_no_connector = s.get('inset_connector', 'Yes') == 'No'
            a.inset_connector_color = s.get('inset_connector_color', 'white')
            try:
                a.inset_bar_nm = core.positive(s['inset_bar_nm']) if s.get('inset_bar_nm', '').strip() else None
            except Exception:
                if state is None:
                    mark_valid(self.field_widgets.get('inset_bar_nm'), False)
                raise
            a.inset_no_scalebar = s.get('inset_show_scalebar', 'Yes') == 'No'
        else:
            a.inset_roi = None
            a.inset_width = 500
            a.inset_x = a.inset_y = None
            a.inset_color = 'white'
            a.inset_border = 4
            a.inset_no_connector = False
            a.inset_connector_width = 4
            a.inset_connector_color = 'white'
            a.inset_bar_nm = None
            a.inset_no_scalebar = False

        a.overlay_distribution = s.get('overlay_enabled', 'No') == 'Yes'
        if a.overlay_distribution:
            try:
                a.overlay_width = int(s.get('overlay_width', '800'))
                if a.overlay_width < 1:
                    raise ValueError('overlay_width must be positive')
            except Exception:
                if state is None:
                    mark_valid(self.field_widgets.get('overlay_width'), False)
                raise
            for key in ('overlay_x', 'overlay_y'):
                try:
                    setattr(a, key, int(s[key]) if s.get(key, '').strip() else None)
                except Exception:
                    if state is None:
                        mark_valid(self.field_widgets.get(key), False)
                    raise
            a.overlay_background = s.get('overlay_background', 'plot only')
            self.chart_style(a, s, widgets=self.field_widgets if state is None else None)
            if with_ui_progress:
                a.progress = self.update_overlay_progress
            dist = self.dist_args(out or self.temp.name, preview=True)
            for key in ('csv', 'column', 'bins', 'bin_width', 'y_mode'):
                setattr(a, key, getattr(dist, key))
        else:
            a.overlay_width = 800
            a.overlay_x = a.overlay_y = None
            a.overlay_background = 'plot only'
        a.output_dir = Path(out or self.temp.name)
        a.protected_inputs = list(self.files)
        a.output_dir.mkdir(parents=True, exist_ok=True)
        return a

    def dist_args(self, out, *, preview=False):
        if not self.csv_path:
            raise ValueError(T('请先打开直径 CSV'))
        a = core.create_parser().parse_args([])
        a.csv = self.csv_path
        a.column = self.vars['column'].get()
        try:
            a.bins = int(self.vars['bins'].get())
        except ValueError as exc:
            mark_valid(self.field_widgets.get('bins'), False)
            raise ValueError(T('分箱数需为正数，DPI 至少 300')) from exc
        try:
            a.bin_width = core.positive(self.vars['bin_width'].get()) if self.vars['bin_width'].get().strip() else None
            mark_valid(self.field_widgets.get('bin_width'), True)
        except ValueError as exc:
            mark_valid(self.field_widgets.get('bin_width'), False)
            raise ValueError(T('分箱宽度必须是有限的正数。')) from exc
        a.y_mode = self.vars['y_mode'].get()
        if not preview:
            try:
                a.dpi = int(self.vars['dpi'].get())
            except ValueError as exc:
                mark_valid(self.field_widgets.get('dpi'), False)
                raise ValueError(T('DPI 必须是正整数。')) from exc
        a.pdf = self.pdf.get()
        a.output_dir = Path(out)
        if self.vars['overlay_enabled'].get() == 'Yes':
            self.chart_style(a, self.image_state(), widgets=self.field_widgets)
        else:
            self.chart_style(a, self.default_image_settings())
        if a.bins < 1 or a.dpi < 300:
            mark_valid(self.field_widgets.get('bins'), a.bins >= 1)
            mark_valid(self.field_widgets.get('dpi'), a.dpi >= 300)
            raise ValueError(T('分箱数需为正数，DPI 至少 300'))
        mark_valid(self.field_widgets.get('bins'), True)
        if not preview:
            mark_valid(self.field_widgets.get('dpi'), True)
        return a

    @staticmethod
    def chart_style(args, state, widgets=None):
        from matplotlib.colors import is_color_like
        for key, default in (('overlay_bar_color', '#ff5555'), ('overlay_curve_color', '#203bff')):
            value = state.get(key, default)
            if not is_color_like(value):
                raise ValueError(T('直方图 / 曲线颜色无效'))
            setattr(args, key, value)
        for key in ('overlay_label_size', 'overlay_tick_size', 'overlay_stats_size'):
            try:
                value = float(state.get(key, '10'))
                if not (math.isfinite(value) and 0 < value <= 100):
                    raise ValueError(T('叠加图字号需在 0–100 pt 之间'))
            except ValueError:
                if widgets is not None:
                    mark_valid(widgets.get(key), False)
                raise ValueError(T('叠加图字号需在 0–100 pt 之间'))
            setattr(args, key, value)
        for key, default in (('overlay_bar_alpha', '.65'), ('overlay_curve_alpha', '1'), ('overlay_background_alpha', '1')):
            try:
                value = float(state.get(key, default))
                if not (math.isfinite(value) and 0 <= value <= 1):
                    raise ValueError(T('不透明度需在 0–1 之间'))
            except ValueError:
                if widgets is not None:
                    mark_valid(widgets.get(key), False)
                raise ValueError(T('不透明度需在 0–1 之间'))
            setattr(args, key, value)

    def fail(self, e, quiet=False):
        if 0 < self.overlay_progress.get() < 100:
            self.overlay_progress_text.set(T('叠加图已停止'))
        message = T(TEM_ERRORS.get(str(e), str(e)))
        self.say(message, 'error')
        if not quiet:
            messagebox.showerror(T('请检查设置'), message)

    # ---------- previews ----------
    def switch_view(self, view):
        {'tem': self.refresh_tem, 'original': self.show_original, 'distribution': self.refresh_distribution}[view]()

    def refresh_tem(self, quiet=False):
        if not self.current:
            if not quiet:
                self.say(T('请先添加 TIFF 图片'), 'error')
            return
        self.view = 'tem'
        self.mode.set('move')
        try:
            if self.vars['cal_mode'].get() == 'Auto measure bar' and not self.vars['original_bar_nm'].get().strip():
                self.app.status(T('正在识别原标尺文字并测量长度…'), 'busy', timeout=None)
            self.preview_image, self.report = core.redraw(self.current, self.get_args(), render_only=True)
            r = self.report
            self.loading = True
            try:
                if r.get('original_bar_nm') is not None:
                    factor = 1000 if self.vars['original_unit'].get() == 'µm' else 1
                    self.vars['original_bar_nm'].set(f"{r['original_bar_nm'] / factor:g}")
                if r.get('measured_original_bar_pixels') is not None:
                    self.vars['original_bar_px'].set(str(r['measured_original_bar_pixels']))
                self.vars['nm_per_pixel'].set(f"{r['nm_per_pixel']:.12g}")
                if self.vars['match_original'].get() == 'true' or not self.vars['bar_nm'].get().strip():
                    self.vars['bar_nm'].set(f"{r['bar_nm']:g}")
            finally:
                self.loading = False
            self.store()
            original = f"{r.get('original_bar_nm') or T('元数据')} nm / {r['measured_original_bar_pixels'] or T('手动或元数据')} px"
            self.info.set(T('新标尺 {bar} nm = {px} px   ·   {scale} nm/px   ·   原标尺 {original}').format(bar=f"{r['bar_nm']:g}", px=r['bar_pixels'], scale=f"{r['nm_per_pixel']:.8g}", original=original))
            if 'selected unit' in (r.get('recognized_scale_text') or ''):
                self.say(T('识别到数字但单位不清晰，暂按所选单位 ') + self.vars['original_unit'].get() + T(' 处理，请核对。'), 'error')
            else:
                self.say(T('预览已更新 · 原文件未改动'), 'ok')
            self.draw_preview()
            if self.report.get('distribution_overlay'):
                self.update_overlay_progress(100, T('叠加图预览完成'))
        except Exception as e:
            self.report = None
            try:
                self.show_original()
            except Exception:
                pass
            self.fail(e, quiet)

    def redetect_scale(self):
        if not self.current:
            return
        self.loading = True
        try:
            self.vars['cal_mode'].set('Auto measure bar')
            if self.vars['match_original'].get() == 'true':
                self.vars['bar_nm'].set('')
            for key in ('original_bar_nm', 'original_bar_px', 'nm_per_pixel'):
                self.vars[key].set('')
        finally:
            self.loading = False
        self.refresh_tem(quiet=False)

    def show_original(self):
        if not self.current:
            return
        self.preview_image = _load_original(self.current)
        self.view = 'original'
        self.info.set(T('原图 · 可在「数据校准」页用两点测量原标尺，或框选擦除区域。'))
        self.draw_preview()

    def _viewport_dpi(self, size=(6.4, 4.8)):
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if width <= 24 or height <= 24:
            return 96
        return max(72, min(144, int(min((width - 24) / size[0], (height - 24) / size[1]))))

    def refresh_distribution(self, quiet=False):
        try:
            args = self.dist_args(self.temp.name, preview=True)
            fig, r = core.distribution_figure(args)
            size = tuple(fig.get_size_inches())
            dpi = self._viewport_dpi(size)
            fig.set_dpi(dpi)
            to_image = getattr(core, 'figure_to_pil', None)
            if to_image is not None:
                self.preview_image = to_image(fig)
            else:
                canvas = FigureCanvasAgg(fig)
                canvas.draw()
                self.preview_image = Image.fromarray(np.asarray(canvas.buffer_rgba())).copy()
            self._distribution_preview_dpi = (size, dpi)
            self.view = 'distribution'
            self.info.set(T('平均值 ± 标准差 = {mean} ± {std} nm   ·   N = {n}   ·   高斯 MLE (ddof=0)').format(mean=f"{r['mean_nm']:.4f}", std=f"{r['std_nm']:.4f}", n=r['N']))
            self.say(T('粒径分布预览已更新'), 'ok')
            self.draw_preview()
        except Exception as e:
            self.fail(e, quiet)

    def draw_preview(self, quick=False):
        self.switch.set(self.view)
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        export_btn = getattr(self, 'export_tem_btn', None)
        if export_btn is not None and export_btn.winfo_exists():
            export_btn.state(['!disabled'] if self.current is not None else ['disabled'])
        if self.preview_image is None:
            self.canvas.delete('all')
            self.image_item = None
            self.canvas.configure(background=self.theme.c['canvas'])
            self.zoom_frame.pack_forget()
            self.file_hint.set('')
            self.info.set('')
            self.empty.place(relx=.5, rely=.5, anchor='center')
            return
        self.empty.place_forget()
        self.canvas.configure(background=self.theme.c['image_bg'])
        if not self.zoom_frame.winfo_ismapped():
            self.zoom_frame.pack(side='right')
        if self.view == 'distribution':
            self.file_hint.set(T('直径数据：') + (self.csv_path.name if self.csv_path else T('无')))
        else:
            text = T('当前图片：') + (self.current.name if self.current else T('无'))
            if self.view == 'tem' and self.report and self.report.get('distribution_overlay'):
                text += T('   ·   叠加图数据：') + Path(self.report['distribution_overlay']['csv']).name
            self.file_hint.set(text)
        w, h = self.preview_image.size
        if cw < 2 or ch < 2:
            return
        context = (str(self.current) if self.view != 'distribution' else str(self.csv_path), self.view, w, h)
        if context != self.viewport_context:
            self.preview_zoom, self.preview_pan = None, (0, 0)
            self.viewport_context = context
        scale = self.preview_zoom or min(max(cw - 24, 1) / w, max(ch - 24, 1) / h)
        ox, oy = (cw - w * scale) / 2 + self.preview_pan[0], (ch - h * scale) / 2 + self.preview_pan[1]
        self.transform = (scale, ox, oy)
        self.zoom_hint.set((T('适应 ') if self.preview_zoom is None else '') + f'{scale * 100:.0f}%')
        key = (id(self.preview_image), cw, ch, scale, ox, oy, self.view, self.theme.mode)
        if key == self.render_key and not quick:
            return
        if self.display_source is not self.preview_image:
            self.display_source = self.preview_image
            self.display_rgb = _to_display_rgb(self.preview_image)
            self.display_thumbnail = self.display_rgb.copy()
            self.display_thumbnail.thumbnail((768, 768), Image.Resampling.BILINEAR)
        source, sampling = self.display_rgb, 1
        if quick:
            source = self.display_thumbnail
            sampling = source.width / self.preview_image.width
        viewport = source.transform((cw, ch), Image.Transform.AFFINE,
                                    (sampling / scale, 0, -ox * sampling / scale, 0, sampling / scale, -oy * sampling / scale),
                                    resample=Image.Resampling.BILINEAR if quick else Image.Resampling.BICUBIC,
                                    fillcolor=self.theme.c['image_bg'])
        photo = ImageTk.PhotoImage(viewport, master=self.canvas)
        if self.image_item is None:
            self.canvas.delete('all')
            self.image_item = self.canvas.create_image(0, 0, anchor='nw', image=photo)
        else:
            self.canvas.itemconfigure(self.image_item, image=photo)
        self.photo = photo
        self.render_key = None if quick else key
        self.canvas.delete('inset_handle')
        if self.view == 'tem' and self.report and self.report.get('distribution_overlay'):
            x0, y0, x1, y1 = self.report['distribution_overlay']['box']
            self.handle(ox + x1 * scale, oy + y1 * scale, '#62c9ee')
        if self.view == 'tem' and self.report and self.report.get('inset'):
            x0, y0, x1, y1 = self.report['inset']['box']
            self.handle(ox + x1 * scale, oy + y1 * scale, '#ffca3a')

    def handle(self, x, y, color):
        s = self.theme.px(10)
        self.canvas.create_rectangle(x - s, y - s, x, y, fill=color, outline='#202833', width=1.5, tags='inset_handle')

    def schedule_preview(self, _=None):
        if self.app.defer_if_hidden(self, self.schedule_preview):
            return
        if self.render_pending is not None:
            self.after_cancel(self.render_pending)
        self.draw_preview(quick=True)
        self.render_pending = self.after(180, self.flush_preview)

    def flush_preview(self):
        self.render_pending = None
        if self.view == 'distribution' and self._distribution_preview_dpi:
            size, dpi = self._distribution_preview_dpi
            if self._viewport_dpi(size) != dpi:
                self.refresh_distribution(quiet=True)
                return
        self.draw_preview()

    def fit_preview(self):
        self.preview_zoom, self.preview_pan = None, (0, 0)
        self.draw_preview()

    def zoom_preview(self, factor, anchor=None):
        export_btn = getattr(self, 'export_tem_btn', None)
        if export_btn is not None and export_btn.winfo_exists():
            export_btn.state(['!disabled'] if self.current is not None else ['disabled'])
        if self.preview_image is None:
            return
        scale, ox, oy = self.transform
        new = max(0.02, min(8.0, scale * factor))
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        ax, ay = anchor if anchor else (cw / 2, ch / 2)
        nx, ny = ax - (ax - ox) * new / scale, ay - (ay - oy) * new / scale
        w, h = self.preview_image.size
        self.preview_zoom = new
        self.preview_pan = (nx - (cw - w * new) / 2, ny - (ch - h * new) / 2)
        self.draw_preview()

    def wheel_zoom(self, event):
        if getattr(event, 'num', None) in (4, 5):
            factor = 1.15 if event.num == 4 else 1 / 1.15
        elif sys.platform == 'darwin':
            step = max(-6.0, min(6.0, float(event.delta)))
            if step == 0:
                return 'break'
            factor = 1.03 ** step
        else:
            if event.delta == 0:
                return 'break'
            factor = 1.15 if event.delta > 0 else 1 / 1.15
        self.zoom_preview(factor, (event.x_root - self.canvas.winfo_rootx(), event.y_root - self.canvas.winfo_rooty()))
        return 'break'

    def pan_start(self, event):
        self.pan_anchor = (event.x, event.y, self.preview_pan)
        self._set_cursor('fleur')

    def pan_motion(self, event):
        if self.preview_image is None or not hasattr(self, 'pan_anchor'):
            return
        x, y, offset = self.pan_anchor
        if self.preview_zoom is None:
            self.preview_zoom = self.transform[0]
        self.preview_pan = (offset[0] + event.x - x, offset[1] + event.y - y)
        self.draw_preview(quick=True)
        self.schedule_render()

    def schedule_render(self):
        if self.render_pending is not None:
            self.after_cancel(self.render_pending)
        self.render_pending = self.after(120, self.flush_preview)

    # ---------- canvas interaction ----------
    def point(self, event):
        scale, ox, oy = self.transform
        w, h = self.preview_image.size
        return (max(0, min(w - 1, round((event.x - ox) / scale))), max(0, min(h - 1, round((event.y - oy) / scale))))

    def tool(self, mode):
        if not self.current:
            messagebox.showinfo(T('添加图片'), T('请先添加 TIFF 图片。'))
            return
        if mode == 'inset':
            self.refresh_tem()
        else:
            self.show_original()
        self.mode.set(mode)
        self._set_cursor('crosshair')
        self.app.status({'inset': T('在预览中拖出一个矩形，作为局部放大的源区域。'),
                         'measure': T('在原图上从原标尺一端拖到另一端（端点中心到中心）。'),
                         'erase': T('拖出一个矩形，完整覆盖原标尺及其文字。')}[mode], 'busy', timeout=None)

    def press(self, event):
        if self.preview_image is None or self.view == 'distribution':
            return
        self.canvas.delete('hover_guide')
        point = self.point(event)
        if self.mode.get() in ('measure', 'erase', 'inset'):
            self.drag = (point, (event.x, event.y))
        elif self.view == 'tem' and self.report:
            for key, move, resize in (('distribution_overlay', 'move_chart', 'resize_chart'), ('inset', 'move_inset', 'resize_inset')):
                box = self.report.get(key)
                if box:
                    x0, y0, x1, y1 = box['box']
                    if x0 <= point[0] < x1 and y0 <= point[1] < y1:
                        tolerance = self.theme.px(16) / self.transform[0]
                        is_resize = x1 - point[0] < tolerance and y1 - point[1] < tolerance
                        self.mode.set(resize if is_resize else move)
                        self._set_cursor('size_nw_se' if is_resize else 'fleur')
                        self.drag = (point, (x0, y0))
                        return
            x0, y0, x1, y1 = self.report['annotation_box']
            if x0 - 15 <= point[0] <= x1 + 15 and y0 - 15 <= point[1] <= y1 + 15:
                self._set_cursor('fleur')
                self.drag = (point, (x0, y0))

    def motion(self, event):
        if self.drag is None:
            return
        self.canvas.delete('selection')
        if self.mode.get() in ('measure', 'erase', 'inset'):
            x, y = self.drag[1]
            if self.mode.get() == 'measure':
                self.canvas.create_line(x, y, event.x, event.y, fill='#ffca3a', width=3, tags='selection')
            else:
                self.canvas.create_rectangle(x, y, event.x, event.y, outline='#ffca3a', width=2, tags='selection')
        else:
            point = self.point(event)
            x = self.drag[1][0] + point[0] - self.drag[0][0]
            y = self.drag[1][1] + point[1] - self.drag[0][1]
            scale, ox, oy = self.transform
            box = (self.report['distribution_overlay']['box'] if self.mode.get() in ('move_chart', 'resize_chart') else
                   self.report['inset']['box'] if self.mode.get() in ('move_inset', 'resize_inset') else self.report['annotation_box'])
            if self.mode.get() in ('resize_inset', 'resize_chart'):
                x, y = box[:2]
                width = max(80, point[0] - x)
                box = [x, y, x + width, y + round(width * (box[3] - box[1]) / (box[2] - box[0]))]
            self.canvas.create_rectangle(ox + x * scale, oy + y * scale, ox + (x + box[2] - box[0]) * scale,
                                         oy + (y + box[3] - box[1]) * scale, outline='#ffca3a', width=2, tags='selection')

    def release(self, event):
        if self.drag is None:
            return
        point = self.point(event)
        start, other = self.drag
        self.drag = None
        self.canvas.delete('selection')
        self.loading = True
        try:
            mode = self.mode.get()
            if mode == 'measure':
                distance = ((point[0] - start[0]) ** 2 + (point[1] - start[1]) ** 2) ** .5
                if distance < 2:
                    raise ValueError(T('测量距离太短，请沿原标尺拖动'))
                self.vars['original_bar_px'].set(f'{distance:.4f}')
                self.vars['cal_mode'].set('Manual bar width')
            elif mode in ('erase', 'inset'):
                x0, x1 = sorted([start[0], point[0]])
                y0, y1 = sorted([start[1], point[1]])
                if x1 == x0 or y1 == y0:
                    raise ValueError(T('请拖出一个有面积的矩形'))
                key = 'inset_roi' if mode == 'inset' else 'erase_box'
                self.vars[key].set(f'{x0},{y0},{x1 + 1},{y1 + 1}')
                if key == 'inset_roi':
                    self.vars['inset_enabled'].set('Yes')
                    w, h = self.preview_image.size
                    ratio = (y1 - y0 + 1) / (x1 - x0 + 1)
                    width = max(80, min(500, w - 40, int((h - 40) / ratio)))
                    self.vars['inset_width'].set(str(width))
                    self.vars['inset_x'].set(str(max(0, w - width - 20)))
                    self.vars['inset_y'].set('20')
            elif mode in ('move_chart', 'resize_chart'):
                box = self.report['distribution_overlay']['box']
                w, h = self.preview_image.size
                width, height = box[2] - box[0], box[3] - box[1]
                x, y = other
                if mode == 'resize_chart':
                    width = max(160, min(point[0] - x, w - x, int((h - y) / .75)))
                    self.vars['overlay_width'].set(str(width))
                else:
                    x = max(0, min(w - width, x + point[0] - start[0]))
                    y = max(0, min(h - height, y + point[1] - start[1]))
                self.vars['overlay_x'].set(str(x))
                self.vars['overlay_y'].set(str(y))
            elif mode in ('move_inset', 'resize_inset'):
                box = self.report['inset']['box']
                w, h = self.preview_image.size
                width, height = box[2] - box[0], box[3] - box[1]
                x, y = other
                if mode == 'resize_inset':
                    ratio = height / width
                    width = max(80, min(point[0] - x, w - x, int((h - y) / ratio)))
                    self.vars['inset_width'].set(str(width))
                else:
                    x = max(0, min(w - width, x + point[0] - start[0]))
                    y = max(0, min(h - height, y + point[1] - start[1]))
                self.vars['inset_x'].set(str(x))
                self.vars['inset_y'].set(str(y))
            else:
                x = other[0] + point[0] - start[0]
                y = other[1] + point[1] - start[1]
                box = self.report['annotation_box']
                w, h = self.preview_image.size
                self.vars['bar_x'].set(str(max(0, min(w - (box[2] - box[0]), x))))
                self.vars['bar_y'].set(str(max(0, min(h - (box[3] - box[1]), y))))
        except Exception as e:
            self.fail(e)
        finally:
            self.loading = False
        self.mode.set('move')
        self.store()
        self.refresh_tem(quiet=True)
        self.hover_motion(event)

    def reset_position(self):
        self.vars['bar_x'].set('')
        self.vars['bar_y'].set('')
        self.refresh_tem(quiet=True)

    # ---------- distribution data ----------
    def open_csv(self):
        name = filedialog.askopenfilename(title=T('打开直径 CSV'), filetypes=[('CSV', '*.csv')])
        if name:
            try:
                self.set_csv(Path(name))
                self.refresh_distribution(quiet=True)
            except Exception as e:
                self.fail(e)

    def set_csv(self, path):
        path = Path(path)
        self._set_csv(path, _csv_columns(path))

    def _set_csv(self, path, columns):
        self.csv_path = path
        self.csv_label.config(text=path.name if path else T('尚未选择 CSV'))
        self.column_widget.configure(values=columns)
        if not columns:
            self.vars['column'].set('')
        elif self.vars['column'].get() not in columns:
            self.vars['column'].set('diameter_nm' if 'diameter_nm' in columns else columns[0])

    def _show_progress_overlay(self, cancellable=False):
        if self._progress_hide_job is not None:
            self.after_cancel(self._progress_hide_job)
            self._progress_hide_job = None
        if cancellable and not self.cancel_batch_btn.winfo_ismapped():
            self.cancel_batch_btn.pack(side='left', padx=(6, 0))
        elif not cancellable and self.cancel_batch_btn.winfo_ismapped():
            self.cancel_batch_btn.pack_forget()
        if not self.progress_row.winfo_ismapped():
            self.progress_row.place(in_=self.bottom_bar, relx=1.0, rely=0.5, anchor='e')
            self.progress_row.lift()

    def _hide_progress_overlay(self):
        self._progress_hide_job = None
        if self.progress_row.winfo_exists():
            self.progress_row.place_forget()

    def update_overlay_progress(self, value, message):
        self.overlay_progress.set(value)
        self.overlay_progress_text.set(T('叠加图 {value}%').format(value=f'{value:.0f}'))
        if value < 100:
            self._show_progress_overlay(cancellable=False)
        else:
            self._show_progress_overlay(cancellable=False)
            self._progress_hide_job = self.after(650, self._hide_progress_overlay)
        self.update_idletasks()

    # ---------- export ----------
    def choose_export(self, kind, batch=False):
        source = self.current if kind == 'tem' else self.csv_path
        directory = getattr(self, 'last_export_directory', None) or (source.parent if source else Path.home())
        formats = getattr(self, 'tem_export_formats', ['png', 'tif']) if kind == 'tem' else ['png'] + (['pdf'] if self.pdf.get() else [])
        default = self.current.stem + '_scalebar' if kind == 'tem' and self.current else 'size_distribution'
        options = ExportDialog(self, self.theme, kind, directory, formats, default, files=list(self.files) if batch else None).show()
        if options is not None:
            self.last_export_directory = options['directory']
            if kind == 'tem':
                self.tem_export_formats = options['formats']
            else:
                self.pdf.set('pdf' in options['formats'])
        return options

    def done(self, files):
        self.say(T('已导出 ') + ', '.join(Path(f).name for f in files), 'ok')
        messagebox.showinfo(T('导出完成'), T('已保存：\n') + '\n'.join(files))

    def export_tem(self):
        if not self.current:
            messagebox.showinfo(T('添加图片'), T('请先添加 TIFF 图片。'))
            return
        options = self.choose_export('tem')
        if options is None:
            return
        try:
            args = self.get_args(out=options['directory'])
            args.tem_name, args.tem_formats = options['name'], options['formats']
            r = core.redraw(self.current, args)
            if options['report']:
                Path(r['output_stem'] + '_report.json').write_text(json.dumps(r, indent=2), encoding='utf-8')
            self.done(r['output_files'])
        except Exception as e:
            self.fail(e)

    def export_distribution(self):
        if not self.csv_path:
            messagebox.showinfo(T('打开 CSV'), T('请先在「粒径分布」页打开直径 CSV。'))
            return
        options = self.choose_export('distribution')
        if options is None:
            return
        try:
            args = self.dist_args(options['directory'])
            width, height = getattr(core, 'DISTRIBUTION_FIGSIZE', (6.4, 4.8))
            if args.dpi ** 2 * width * height > 100_000_000:
                mark_valid(self.field_widgets.get('dpi'), False)
                raise ValueError(T('导出图片超过 1 亿像素，请减小尺寸或 DPI。'))
            options['directory'].mkdir(parents=True, exist_ok=True)
            args.distribution_name, args.distribution_formats = options['name'], options['formats']
            r = core.distribution(args)
            if options['report']:
                Path(r['output_stem'] + '_report.json').write_text(json.dumps(r, indent=2), encoding='utf-8')
            self.done(r['output_files'])
        except Exception as e:
            self.fail(e)

    def copy_image(self):
        try:
            if self.view == 'distribution' and self.csv_path:
                args = self.dist_args(self.temp.name, preview=True)
                figure, _ = core.distribution_figure(args)
                copy_plot_image(self, figure)
            elif self.current:
                image, _ = core.redraw(self.current, self.get_args(), render_only=True)
                copy_plot_image(self, image)
        except Exception as exc:
            messagebox.showerror(T('复制图片失败'), T(TEM_ERRORS.get(str(exc), str(exc))))

    def cancel_batch(self):
        if self._cancel_batch_action is not None:
            self._cancel_batch_action()
        elif self._batch_token is not None:
            self._batch_token.cancel()

    def export_all(self):
        self.store()
        if self._batch_active:
            self.say(T('上一轮批量导出正在结束，请稍候…'), 'error')
            return
        if not self.files:
            messagebox.showinfo(T('添加图片'), T('请先添加 TIFF 图片。'))
            return
        options = self.choose_export('tem', batch=True)
        if options is None:
            return
        try:
            files = [Path(path).resolve() for path in options['files']]
            counts = Counter(p.stem.casefold() for p in files)
            prefix = core.export_stem('.', options['name'], 'batch', {'.png', '.tif', '.tiff', '.pdf', '.svg'}).name if options['name'] else None
            jobs = []
            targets = set()
            # Validate output filenames purely via path planning without rendering each image twice.
            for index, path in enumerate(files, 1):
                args = self.get_args(self.settings[str(path)], options['directory'], with_ui_progress=False)
                args.tem_formats = options['formats']
                args.tem_name = f'{prefix}_{index:03}' if prefix else f'{path.stem}_scalebar_{index:03}' if counts[path.stem.casefold()] > 1 else None
                stem, _, planned = core.planned_tem_outputs(path, args)
                keys = {str(Path(p).resolve()).casefold() for p in planned}
                if targets & keys or len(keys) != len(planned):
                    raise ValueError(T('输出文件名重复，请换一个批量前缀。'))
                targets.update(keys)
                jobs.append((path, args, stem, planned))
            report_path = None
            if options['report']:
                report_path = options['directory'] / ((prefix + '_report.json') if prefix else 'tem_export_report.json')
                targets.add(str(report_path.resolve()).casefold())
        except Exception as e:
            self.fail(e)
            return

        total = len(jobs)
        done_ref = [0]
        worker_done = threading.Event()
        active = self.app._active_tem_outputs
        condition = self.app._tem_output_condition

        def worker(token):
            reports = []
            owns_outputs = False
            try:
                with condition:
                    while not token.cancelled and active & targets:
                        condition.wait(timeout=.1)
                    if token.cancelled:
                        return reports
                    active.update(targets)
                    owns_outputs = True
                # A renderer already in progress can finish after cancellation. Only publish while active.
                Path(options['directory']).mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix='.tem-export-', dir=options['directory']) as staging:
                    for idx, (path, args, stem, planned) in enumerate(jobs, 1):
                        if token.cancelled:
                            return reports
                        message = T('正在批量导出 ({done}/{total})：{name}…').format(done=idx, total=total, name=path.name)
                        token.progress((idx - 1) * 100 / total, message)
                        args.progress = lambda p, _m, base=idx - 1, msg=message: token.progress((base + p / 100) * 100 / total, msg)
                        args.output_dir = Path(staging)
                        report = core.redraw(path, args)
                        for output in map(Path, planned):
                            if token.cancelled:
                                return reports
                            os.replace(Path(staging) / output.name, output)
                        reports.append(dict(report, output_stem=str(stem), output_files=planned))
                        done_ref[0] = idx
                    if report_path is not None and not token.cancelled:
                        write_json_atomic(report_path, reports)
                return reports
            finally:
                if owns_outputs:
                    with condition:
                        active.difference_update(targets)
                        condition.notify_all()
                worker_done.set()

        runner = getattr(self.app, 'tasks', None)
        if runner is None:
            try:
                self._finish_batch(worker(CancelToken()), options)
            except Exception as e:
                self.fail(e)
            return

        self._batch_active = True
        self.cancel_batch_btn.state(['!disabled'])
        self._show_progress_overlay(cancellable=True)
        self.overlay_progress.set(0)

        def on_progress(pct, msg):
            self.overlay_progress.set(pct)
            self.overlay_progress_text.set(msg)
            self.app.status(msg, 'busy', timeout=None)

        def on_result(reports):
            self._batch_token = None
            self._batch_active = False
            self._cancel_batch_action = None
            self._hide_progress_overlay()
            self._finish_batch(reports, options)

        def on_error(err):
            self._batch_token = None
            self._batch_active = False
            self._cancel_batch_action = None
            self._hide_progress_overlay()
            self.fail(err)

        try:
            self._batch_token = runner.run(worker, key='tem_batch', on_progress=on_progress, on_result=on_result, on_error=on_error)
        except Exception as exc:
            on_error(exc)
            return
        orig_cancel = self._batch_token.cancel

        def _finish_cancel():
            self._batch_wait_job = None
            if not worker_done.is_set():
                if self.winfo_exists():
                    self._batch_wait_job = self.after(50, _finish_cancel)
                return
            self._batch_token = None
            self._batch_active = False
            self._cancel_batch_action = None
            if self.winfo_exists():
                self.cancel_batch_btn.state(['!disabled'])
                self._hide_progress_overlay()
                self.say(T('批量导出已取消（已完成 {done}/{total}）').format(done=done_ref[0], total=total), 'info')

        def cancel_and_notify():
            orig_cancel()
            self.cancel_batch_btn.state(['disabled'])
            self.overlay_progress_text.set(T('正在取消批量导出…'))
            if worker_done.is_set():
                _finish_cancel()
            else:
                if self._batch_wait_job is not None:
                    self.after_cancel(self._batch_wait_job)
                self._batch_wait_job = self.after(50, _finish_cancel)

        self._cancel_batch_action = cancel_and_notify
        self.cancel_batch_btn.configure(command=cancel_and_notify)

    def _finish_batch(self, reports, options):
        self.say(T('已导出 {n} 张 TEM 图到 {folder}').format(n=len(reports), folder=options['directory']), 'ok')
        messagebox.showinfo(T('导出完成'), T('{n} 张 TEM 图已导出到：\n{folder}').format(n=len(reports), folder=options['directory']))

    # ---------- projects ----------
    def save_project(self):
        self.store()
        name = filedialog.asksaveasfilename(title=T('保存项目'), defaultextension='.json', filetypes=[(T('TEM 项目'), '*.json')])
        if name:
            try:
                order = [str(path) for path in self.files]
                obj = {'version': 1, 'images': {key: self.settings[key] for key in order}, 'file_order': order,
                       'csv': str(self.csv_path) if self.csv_path else None,
                       'distribution': {k: self.vars[k].get() for k in DIST_KEYS}}
                write_json_atomic(Path(name), obj)
                self.say(T('项目已保存'), 'ok')
            except Exception as e:
                self.fail(e)

    def open_project(self):
        name = filedialog.askopenfilename(title=T('打开项目'), filetypes=[(T('TEM 项目'), '*.json')])
        if name:
            self._open_project_path(Path(name))

    def _open_project_path(self, path):
        try:
            project = Path(path).resolve()
            obj = json.loads(project.read_text(encoding='utf-8-sig'))
            invalid = T('配置文件格式无效')
            if not isinstance(obj, dict):
                raise ValueError(invalid)
            raw_images = obj.get('images', {})
            dist = obj.get('distribution', {})
            if not isinstance(raw_images, dict) or not isinstance(dist, dict):
                raise ValueError(invalid)
            order = obj.get('file_order', list(raw_images))
            if (not isinstance(order, list) or not all(isinstance(key, str) for key in order)
                    or len(order) != len(raw_images) or set(order) != raw_images.keys()):
                raise ValueError(invalid)
            normalized = {}
            files = []
            for raw_key in order:
                resolved = (project.parent / raw_key).resolve()
                if not resolved.is_file():
                    raise ValueError(T('找不到项目中的图片：') + str(raw_key))
                value = raw_images[raw_key]
                if (str(resolved) in normalized or not isinstance(value, dict)
                        or not all(isinstance(v, (str, int, float, bool)) for v in value.values())):
                    raise ValueError(invalid)
                _load_original(resolved)
                files.append(resolved)
                normalized[str(resolved)] = self.default_image_settings() | {k: str(v) for k, v in value.items()}
            csv_name = obj.get('csv')
            csv_path = (project.parent / csv_name).resolve() if csv_name else None
            columns = _csv_columns(csv_path) if csv_path else []
            settings = self._dist_defaults.copy()
            for key in settings.keys() & dist.keys():
                if not isinstance(dist[key], (str, int, float, bool)):
                    raise ValueError(invalid)
                settings[key] = str(dist[key])
            if csv_path and dist.get('column') and settings['column'] not in columns:
                raise ValueError(T('CSV 中找不到所选列 {column}。').format(column=settings['column']))
        except Exception as e:
            self.fail(e)
            return

        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending = None
        self.loading = True
        try:
            self.current = None
            self.files, self.settings = files, normalized
            self.preview_image = self.report = self.display_source = self.photo = None
            self.display_rgb = self.display_thumbnail = None
            self._distribution_preview_dpi = None
            self.render_key = self.viewport_context = None
            self.view = 'tem'
            self.mode.set('move')
            self.listbox.delete(0, 'end')
            for file in files:
                self.listbox.insert('end', file.name, path=file)
            for key, value in settings.items():
                self.vars[key].set(value)
            self._set_csv(csv_path, columns)
            if not files:
                for key, value in self.default_image_settings().items():
                    self.vars[key].set(value)
        finally:
            self.loading = False
        if files:
            self.listbox.selection_set(len(files) - 1)
            self.select_file()
        elif csv_path:
            self.refresh_distribution(quiet=True)
        export_btn = getattr(self, 'export_tem_btn', None)
        if export_btn is not None and export_btn.winfo_exists():
            export_btn.state(['!disabled'] if self.current is not None else ['disabled'])
        if self.preview_image is None:
            self.draw_preview()
        self.say(T('项目已打开'), 'ok')

    # ---------- shell hooks ----------
    def shortcut_open(self):
        self.add_files()

    def shortcut_save(self):
        self.export_distribution() if self.view == 'distribution' else self.export_tem()

    def shortcut_refresh(self):
        self.switch_view(self.view)

    def close(self):
        if self._batch_token is not None:
            self._batch_token.cancel()
            self._batch_token = None
        self._batch_active = False
        self._cancel_batch_action = None
        for job in (self.pending, self.render_pending, self._progress_hide_job, self._batch_wait_job):
            if job:
                self.after_cancel(job)
        self.pending = self.render_pending = self._progress_hide_job = self._batch_wait_job = None
        self.temp.cleanup()

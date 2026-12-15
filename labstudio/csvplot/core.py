"""Table parsing, signal processing, and generic XY figures."""

from __future__ import annotations

import csv
import math
import re
from pathlib import Path

import numpy as np

from ..gcms.core import (
    BASELINE_MODES, _grid_shape, _preview_xy, _process_xy, _setup_figure, _stack_shifts,
    _style_axis, _write_csv, normalize_signal,
)
from ..paths import decode_text

PLOT_STYLES = ('line', 'scatter', 'line_marker', 'stem', 'area')
LAYOUTS = ('overlay', 'stack', 'grid')
NORM_MODES = ('raw', 'max1', 'pct100', 'minmax', 'zscore', 'range')
MARKERS = ('o', 's', '^', 'D', 'v', 'x', '+')
LINE_STYLES = ('-', '--', '-.', ':')
DEFAULT_PALETTE = ('#176b87', '#dc6546', '#4b9664', '#8a65b5', '#bd9532', '#3c5a99', '#c2457a', '#181816')

_DATA_MARKER = re.compile(r'^(?:Start of data points\b|XYDATA\b|\[(?:Chromatogram|(?:MS\s+)?Spectrum)\b)', re.I)
_METADATA = re.compile(r'^[A-Za-z][^,:;\t]*:[^,;\t]*$')
_INSTRUMENT_SETTING = re.compile(r'^(?:Number of (?:Data )?Points|Interval|Start Time|End Time|'
                                 r'Time Units|Intensity Units|Detector ID)\b', re.I)
_WHITESPACE_CELL = re.compile(r'"(?:[^"]|"")*"|\S+')
_COMMENTS = ('#', '//', '!', '%')
_MISSING_CELLS = {'', 'na', 'n/a', 'nan', 'null'}


def _row_records(lines, start, delimiter):
    if delimiter == ' ':
        for index in range(start, len(lines)):
            yield index, [cell.strip('"').replace('""', '"') for cell in _WHITESPACE_CELL.findall(lines[index])]
        return
    reader = csv.reader((lines[index] for index in range(start, len(lines))), delimiter=delimiter, skipinitialspace=True)
    previous = 0
    for row in reader:
        yield start + previous, row
        previous = reader.line_num


def _number(cell):
    try:
        value = float(cell)
    except ValueError:
        return math.nan
    return value if math.isfinite(value) else math.nan


def _table_candidate(lines, start, delimiter):
    previous = None
    first_data, pending = None, []
    data = []
    for index, cells in _row_records(lines, start, delimiter):
        line = lines[index].strip()
        if not line or line.startswith(_COMMENTS):
            continue
        section = line.startswith('[') and line.endswith(']')
        if (section and (start or not data)) or line.casefold().startswith('end of data points'):
            if data:
                break
            previous, pending = None, []
            continue
        if not data and (_METADATA.fullmatch(line) or (start and cells and _INSTRUMENT_SETTING.match(cells[0]))):
            previous, pending = None, []
            continue
        row = [_number(cell) for cell in cells]
        if not data:
            if not any(map(math.isfinite, row)):
                stripped = [cell.strip() for cell in cells]
                if previous and len(previous[1]) == len(row) and all(cell.casefold() in _MISSING_CELLS for cell in stripped):
                    pending.append(row)
                else:
                    previous, pending = (index, stripped), []
                continue
            first_data = index
            data.extend(pending)
        data.append(row)
    if len(data) < 2:
        return None
    width = max(map(len, data))
    values = np.full((len(data), width), np.nan)
    for i, row in enumerate(data):
        values[i, :len(row)] = row
    finite = np.isfinite(values)
    numeric = np.flatnonzero(finite.sum(axis=0) >= 2).tolist()
    if not numeric:
        return None
    evidence = finite[:, numeric]
    if previous is not None and len(previous[1]) == width:
        first_data, headers = previous
    else:
        headers = [''] * width
    headers = [name or f'Column {i + 1}' for i, name in enumerate(headers)]
    score = (int(evidence.sum()), int(evidence.any(axis=1).sum()), delimiter != ' ' if width > 1 else delimiter == ' ')
    return score, dict(delimiter=delimiter, headers=headers, numeric_columns=numeric,
                       columns={i: values[:, i].copy() for i in numeric}, row_count=len(data),
                       preamble=[line.strip() for line in lines[:first_data] if line.strip()])


def read_csv_table(path) -> dict:
    """Read a delimited table and preserve the row positions of missing cells."""
    path = Path(path)
    raw = path.read_bytes()
    if not raw.startswith((b'\xff\xfe', b'\xfe\xff')) and b'\0' in raw:
        even, odd = raw[::2].count(b'\0'), raw[1::2].count(b'\0')
        if even != odd:
            raw = (b'\xfe\xff' if even > odd else b'\xff\xfe') + raw
    lines = decode_text(raw).splitlines()
    start = next((i + 1 for i, line in enumerate(lines) if _DATA_MARKER.match(line.lstrip())), 0)
    best = None
    for delimiter in (',', '\t', ';', ' '):
        try:
            candidate = _table_candidate(lines, start, delimiter)
        except csv.Error:
            continue
        if candidate is not None and (best is None or candidate[0] > best[0]):
            best = candidate
    if best is None:
        raise ValueError('The table requires a numeric column with at least two finite values.')
    return dict(path=str(path), name=path.stem, **best[1])


def extract_xy(table, x_col, y_col, *, sort_x=False, drop_nan=True) -> tuple[np.ndarray, np.ndarray, str, str]:
    columns, headers = table['columns'], table['headers']
    if y_col not in columns or (x_col != -1 and x_col not in columns):
        raise ValueError('Choose numeric X and Y columns.')
    x = np.arange(table['row_count'], dtype=float) if x_col == -1 else columns[x_col]
    y = columns[y_col]
    valid = np.isfinite(x) & np.isfinite(y)
    if np.count_nonzero(valid) < 2:
        raise ValueError('The selected columns require at least two paired finite points.')
    if drop_nan:
        x, y = x[valid], y[valid]
    else:
        x, y = x.copy(), y.copy()
    if sort_x:
        order = np.argsort(x, kind='stable')
        x, y = x[order], y[order]
    return x, y, 'Index' if x_col == -1 else headers[x_col], headers[y_col]


def make_series_from_table(table, x_col=None, y_cols=None, *, palette=DEFAULT_PALETTE, color_offset=0) -> list[dict]:
    numeric = table['numeric_columns']
    if x_col is None:
        x_col = numeric[0] if len(numeric) > 1 else -1
    if y_cols is None:
        y_cols = [column for column in numeric if column != x_col]
    if not palette:
        raise ValueError('Choose at least one series color.')
    series = []
    for i, y_col in enumerate(y_cols):
        x, y, x_name, y_name = extract_xy(table, x_col, y_col)
        path = table['path']
        series.append(dict(id=f'{Path(path).resolve()}::{x_col}:{y_col}', label=f"{table['name']} / {y_name}",
                           path=path, x_col=x_col, y_col=y_col, x_name=x_name, y_name=y_name, x=x, y=y,
                           color=palette[(color_offset + i) % len(palette)],
                           style=None, linestyle=None, marker=None, linewidth=None, show=True, export=True))
    return series


def _normalize(x, y, mode, low, high):
    if mode not in ('minmax', 'zscore'):
        return normalize_signal(x, y, mode, low, high)
    if not y.size:
        return y.copy(), None
    if mode == 'minmax':
        center, scale = y.min(), float(np.ptp(y))
    else:
        center, scale = y.mean(), float(y.std())
    return (y - center) / scale if scale else np.zeros_like(y), scale


def process_series(series, settings) -> dict:
    return _process_xy(series['x'], series['y'], settings, normalize=_normalize)


def default_settings() -> dict:
    return dict(layout='overlay', plot_style='line', norm_mode='raw', norm_low=None, norm_high=None,
                baseline_mode='none', baseline_iterations=24, smooth_window=0, stack_offset=1.15,
                grid_cols=0, x_scale='linear', y_scale='linear', invert_x=False, invert_y=False,
                xmin=None, xmax=None, ymin=None, ymax=None, xlabel='', ylabel='', title='', linewidth=1.6,
                marker_size=4.5, open_axes=False, outward_ticks=False, minor_ticks=True,
                grid_lines=True, legend=True, legend_loc='best', width_in=9.0, height_in=5.5, dpi=300)


def _configure_scale(settings, name, signals):
    scale = settings[f'{name}_scale']
    if scale not in ('linear', 'log'):
        raise ValueError(f'Unknown {name.upper()} axis scale: {scale}.')
    bounds = [settings[f'{name}{side}'] for side in ('min', 'max') if settings[f'{name}{side}'] is not None]
    if not np.isfinite(bounds).all():
        raise ValueError(f'{name.upper()} axis limits must be finite.')
    if scale == 'log' and (any(np.any(v <= 0) for v in signals) or any(v <= 0 for v in bounds)):
        raise ValueError(f'Logarithmic {name.upper()} axis requires positive plotted values and limits.')


def _plot_series(ax, series, x, y, style, floor, settings, color):
    width = series.get('linewidth')
    if width is None:
        width = settings['linewidth']
    linestyle = series.get('linestyle') or settings.get('linestyle') or '-'
    marker = series.get('marker') or settings.get('marker') or 'o'
    size = settings['marker_size']
    label = series.get('label', '')
    if style == 'scatter':
        ax.scatter(x, y, s=size ** 2, marker=marker, color=color, linewidths=width * 0.6, label=label)
    elif style == 'stem':
        ax.vlines(x, floor, y, colors=color, linewidth=width, linestyles=linestyle)
        ax.plot(x, y, linestyle='none', marker=marker, color=color, markersize=size, label=label)
    else:
        if style == 'area':
            ax.fill_between(x, floor, y, color=color, alpha=0.25, linewidth=0)
        ax.plot(x, y, color=color, linestyle=linestyle, linewidth=width,
                marker=marker if style == 'line_marker' else None, markersize=size, label=label)


def _axis_range(axes, dimension, inverted):
    ends = [value for ax in axes for value in getattr(ax, f'get_{dimension}lim')()]
    low, high = min(ends), max(ends)
    return (high, low) if inverted else (low, high)


def render_csv(series_list, settings, fig, *, purpose='show', max_points=4000) -> dict:
    settings = dict(default_settings(), **settings)
    layout = settings['layout']
    if layout not in LAYOUTS:
        raise ValueError(f'Unknown CSV plot layout: {layout}.')
    active = [(series, process_series(series, settings)) for series in series_list if series.get('show', True)]
    active = [(series, data) for series, data in active if data['x'].size]
    styles = [series.get('style') or settings['plot_style'] for series, _ in active]
    for style in styles:
        if style not in PLOT_STYLES:
            raise ValueError(f'Unknown CSV plot style: {style}.')
    count = len(active)
    ys = [data['y'] for _, data in active]
    shifts = np.zeros(count)
    if count and layout == 'stack':
        envelopes = [np.r_[y, 0] if style in ('stem', 'area') and settings['y_scale'] == 'linear' else y
                     for y, style in zip(ys, styles)]
        shifts = _stack_shifts(envelopes, settings['stack_offset'])
        ys = [y + shift for y, shift in zip(ys, shifts)]
    _configure_scale(settings, 'x', [data['x'] for _, data in active])
    _configure_scale(settings, 'y', ys)
    _setup_figure(fig, settings, purpose)
    if not count:
        return dict(rendered_series=0, axes_count=0, x_range=None, y_range=None)

    rows, cols = _grid_shape(count, 0, settings['grid_cols']) if layout == 'grid' else (1, 1)
    grid = fig.add_gridspec(rows, cols)
    axes = []
    min_y = min(float(y.min()) for y in ys)
    floor = max(float(np.nextafter(0.0, 1.0)), min_y / 2) if settings['y_scale'] == 'log' else 0
    for i, ((series, data), y, style, shift) in enumerate(zip(active, ys, styles, shifts)):
        if layout == 'grid' or not axes:
            ax = fig.add_subplot(grid[i // cols, i % cols])
            axes.append(ax)
        x = data['x']
        if style in ('line', 'area'):
            x, y = _preview_xy(x, y, purpose, max_points)
        color = series.get('color') or DEFAULT_PALETTE[i % len(DEFAULT_PALETTE)]
        bottom = (float(ys[i].min()) if settings['y_scale'] == 'log' else shift) if layout == 'stack' else floor
        _plot_series(ax, series, x, y, style, bottom, settings, color)

    norm_suffix = dict(max1='normalized', pct100='% of maximum', minmax='min-max normalized',
                       zscore='z-score', range='range normalized')
    for i, ax in enumerate(axes):
        series = active[i if layout == 'grid' else 0][0]
        ylabel = settings['ylabel']
        if not ylabel:
            ylabel = series.get('y_name', '')
            suffix = norm_suffix.get(settings['norm_mode'])
            if suffix:
                ylabel = f'{ylabel} ({suffix})' if ylabel else suffix.capitalize()
        ax.set(xlabel=settings['xlabel'] or series.get('x_name', ''), ylabel=ylabel,
               xscale=settings['x_scale'], yscale=settings['y_scale'])
        ax.set_xlim(settings['xmin'], settings['xmax'])
        ax.set_ylim(settings['ymin'], settings['ymax'])
        ax.xaxis.set_inverted(settings['invert_x'])
        ax.yaxis.set_inverted(settings['invert_y'])
        _style_axis(ax, open_axes=settings['open_axes'], outward_ticks=settings['outward_ticks'],
                    minor_ticks=settings['minor_ticks'], grid_lines=settings['grid_lines'])
        if settings['legend'] and ax.get_legend_handles_labels()[0]:
            ax.legend(loc=settings['legend_loc'], frameon=False)
    if settings['title']:
        fig.suptitle(settings['title'])
    return dict(rendered_series=count, axes_count=len(axes),
                x_range=_axis_range(axes, 'x', settings['invert_x']),
                y_range=_axis_range(axes, 'y', settings['invert_y']))


def export_csv_data(path, series_list, settings, *, purpose='export') -> int:
    """Write full-resolution processed values for series selected for export."""
    header = ('series_id', 'label', 'path', 'x_name', 'y_name', 'x', 'y', 'raw_y', 'baseline')

    def records():
        for series in series_list:
            if not series.get('export', True):
                continue
            data = process_series(series, settings)
            prefix = tuple(series.get(key, '') for key in ('id', 'label', 'path', 'x_name', 'y_name'))
            for record in zip(data['x'], data['y'], data['raw_y'], data['baseline']):
                yield (*prefix, *record)

    return _write_csv(path, header, records())

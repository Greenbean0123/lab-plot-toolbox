"""Agilent scan data, chromatogram processing, and GC-MS figures."""

from __future__ import annotations

import csv
import math
import os
import re
import struct
from contextlib import contextmanager
from functools import lru_cache
from io import TextIOWrapper
from pathlib import Path, PureWindowsPath

import numpy as np

from ..numerics import find_peaks, savgol
from ..paths import atomic_output, decode_text, file_digest
from ..uvvis.core import decimate_spectrum

LAYOUTS = ('stack', 'overlay', 'grid')
NORM_MODES = ('raw', 'max1', 'pct100', 'range')
BASELINE_MODES = ('none', 'min', 'linear', 'snip')
PLOT_KINDS = ('chromatogram', 'spectrum')
DEFAULT_PALETTE = ('#181816', '#d62728', '#176b87', '#2f7f4f', '#8a65b5', '#bd9532', '#c2457a', '#3c5a99')

_MS_FIELDS = dict(file_type=(4, 24), sample_name=(24, 86), operator=(148, 178),
                  date_time=(178, 208), instrument=(208, 218), method=(228, 248))
_MS_HEADER_SIZE = 298
_MS_SCAN_HEADER = struct.Struct('>HiH4xH4x')
_MS_SCAN_FOOTER_SIZE = 10
_GCMS_SUFFIXES = {'.csv', '.tsv', '.txt', '.xy', '.ms'}
_CONDITION = re.compile(r'-(RT|130|\d+C)$', re.I)


def _file_stamp(info):
    # Windows stat and fstat can report different ctime semantics for the same file.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns if os.name != 'nt' else None


def read_agilent_ms(path) -> dict:
    """Read the v2 TIC and index the scans without retaining the binary scan data."""
    path = Path(path).resolve()
    with path.open('rb') as stream:
        stamp = _file_stamp(os.fstat(stream.fileno()))
        header = stream.read(_MS_HEADER_SIZE)
        if len(header) != _MS_HEADER_SIZE or header[:2] != b'\x012':
            raise ValueError(f'{path.name}: expected an Agilent ChemStation v2 DATA.MS file.')
        directory_word, first_word = struct.unpack_from('>ii', header, 260)
        scan_count = struct.unpack_from('>i', header, 278)[0]
        directory, first = directory_word * 2 - 2, first_word * 2 - 2
        if not (_MS_HEADER_SIZE <= first < directory and scan_count > 0
                and directory + scan_count * 12 <= stamp[2]):
            raise ValueError(f'{path.name}: invalid scan directory.')
        stream.seek(directory)
        index = stream.read(scan_count * 12)
        if len(index) != scan_count * 12 or _file_stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError(f'{path.name}: file changed while reading the scan directory.')

    entries = np.frombuffer(index, dtype='>i4').reshape(scan_count, 3)
    offsets = np.r_[entries[:, 0].astype(np.int64) * 2 - 2, directory]
    times = entries[:, 1]
    if (offsets[0] != first or np.any(np.diff(offsets) < _MS_SCAN_HEADER.size + _MS_SCAN_FOOTER_SIZE)
            or times[0] < 0 or np.any(times[1:] < times[:-1]) or np.any(entries[:, 2] < 0)):
        raise ValueError(f'{path.name}: invalid scan directory entries.')
    fields = {}
    for key, (start, end) in _MS_FIELDS.items():
        limit = start + 1 + header[start]
        if limit > end:
            raise ValueError(f'{path.name}: invalid {key} in the file header.')
        fields[key] = decode_text(header[start + 1:limit]).strip(' \t\r\n\0')
    rt, tic = times.astype(float) / 60000, entries[:, 2].astype(float)
    for array in (rt, tic, offsets):
        array.setflags(write=False)
    return dict(path=str(path), **fields, rt=rt, tic=tic, scan_count=scan_count,
                _offsets=offsets, _stamp=stamp)


@contextmanager
def _scan_stream(ms_data):
    with open(ms_data['path'], 'rb') as stream:
        if _file_stamp(os.fstat(stream.fileno())) != ms_data['_stamp']:
            raise OSError('DATA.MS changed after its scan directory was read. Reload the file.')
        yield stream
        if _file_stamp(os.fstat(stream.fileno())) != ms_data['_stamp']:
            raise OSError('DATA.MS changed while reading its scans. Reload the file.')


def _scan_pairs(stream, offsets, index):
    offset, end = offsets[index:index + 2]
    stream.seek(offset)
    header = stream.read(_MS_SCAN_HEADER.size)
    if len(header) == _MS_SCAN_HEADER.size:
        words, _, _, count = _MS_SCAN_HEADER.unpack(header)
        size = _MS_SCAN_HEADER.size + 4 * count + _MS_SCAN_FOOTER_SIZE
        if words * 2 == size and offset + size <= end:
            raw = stream.read(4 * count)
            if len(raw) == 4 * count:
                # The last four header bytes summarize the base peak, which also occurs in the ion list.
                pairs = np.frombuffer(raw, dtype='>u2').reshape(count, 2)
                bins = pairs[:, 0]
                packed = pairs[:, 1].astype(np.int64)
                return bins, (packed & 0x3FFF) << (3 * (packed >> 14))
    raise ValueError(f'Invalid Agilent ion record at scan {index + 1}.')


def _ion_limits(mz, tol):
    mz, tol = float(mz), float(tol)
    if not np.isfinite([mz, tol]).all() or mz <= 0 or tol < 0:
        raise ValueError('EIC requires a positive m/z and a non-negative tolerance.')
    return mz, tol


def extract_eic(ms_data, mz, tol=0.5) -> tuple[np.ndarray, np.ndarray]:
    """Sum every centroid in the inclusive mass window for each scan."""
    mz, tol = _ion_limits(mz, tol)
    low, high = mz - tol, mz + tol
    intensity = np.empty(ms_data['scan_count'], dtype=float)
    with _scan_stream(ms_data) as stream:
        for i in range(len(intensity)):
            bins, counts = _scan_pairs(stream, ms_data['_offsets'], i)
            masses = bins / 20.0
            intensity[i] = counts[(masses >= low) & (masses <= high)].sum()
    return ms_data['rt'].copy(), intensity


def _nearest_scan(rt, target):
    right = int(np.clip(np.searchsorted(rt, target), 1, len(rt) - 1)) if len(rt) > 1 else 0
    left = max(0, right - 1)
    return left if target - rt[left] <= rt[right] - target else right


def extract_spectrum(ms_data, rt_target, window=0.0, bg_rt=None) -> dict:
    """Average exact centroid masses across scans, treating absent ions as zero.

    The spectrum TIC sums the decoded ions. The binary directory retains the instrument TIC,
    which can differ slightly from the sum of the stored integer centroids.
    """
    rt_target, window = float(rt_target), float(window)
    if not np.isfinite([rt_target, window]).all() or window < 0:
        raise ValueError('Spectrum requires a finite retention time and a non-negative window.')
    if bg_rt is not None:
        bg_rt = float(bg_rt)
        if not np.isfinite(bg_rt):
            raise ValueError('Background retention time must be finite.')
    rt = ms_data['rt']
    start = rt.searchsorted(rt_target - window / 2)
    end = rt.searchsorted(rt_target + window / 2, side='right')
    if not window or start == end:
        start = _nearest_scan(rt, rt_target)
        end = start + 1
    total = np.zeros(1 << 16, dtype=float)
    with _scan_stream(ms_data) as stream:
        for i in range(start, end):
            bins, counts = _scan_pairs(stream, ms_data['_offsets'], i)
            np.add.at(total, bins, counts)
        bins = np.flatnonzero(total)
        total /= end - start
        if bg_rt is not None:
            bg_bins, counts = _scan_pairs(stream, ms_data['_offsets'], _nearest_scan(rt, bg_rt))
            np.add.at(total, bg_bins, -counts)
    mz, intensity = bins / 20.0, np.maximum(total[bins], 0)
    peak = int(np.argmax(intensity)) if intensity.size else 0
    base = float(intensity[peak]) if intensity.size else 0.0
    return dict(rt=float(rt[start:end].mean()), mz=mz, intensity=intensity,
                rel_intensity=intensity * (100 / base) if base else intensity.copy(),
                base_peak_mz=float(mz[peak]) if base else 0.0, base_peak_intensity=base,
                tic=float(intensity.sum()))


def read_chromatogram_csv(path) -> dict:
    """Read a TIC or mass list, preferring instrument column names where present."""
    from ..csvplot.core import extract_xy, read_csv_table

    table = read_csv_table(path)
    headers, numeric = table['headers'], table['numeric_columns']
    if len(numeric) < 2:
        raise ValueError('GC-MS data requires two numeric columns.')
    names = [re.sub(r'[^a-z0-9]+', '', re.split(r'[([]', h, maxsplit=1)[0].lower()) for h in headers]

    def find_column(aliases, exclude=None):
        return next((i for name in aliases for i in numeric if i != exclude and names[i] == name), None)

    mass_col = find_column(('mz', 'masstocharge', 'masscharge', 'mass'))
    spectrum = mass_col is not None or any(re.match(r'\[(?:ms\s+)?spectrum\b', line, re.I)
                                          for line in table['preamble'])
    time_col = find_column(('retentiontime', 'rettime', 'rtime', 'rt', 'time'))
    x_col = mass_col if spectrum else time_col
    x_col = numeric[0] if x_col is None else x_col
    y_col = find_column(('tic', 'totalioncurrent', 'totalioncount', 'intensity', 'abundance',
                         'relativeintensity', 'counts', 'signal', 'response'), exclude=x_col)
    if y_col is None:
        y_col = next(i for i in numeric if i != x_col)
    x, y, xlabel, ylabel = extract_xy(table, x_col, y_col, sort_x=True)
    if spectrum:
        xlabel = 'm/z'
        ylabel = ('Relative intensity (%)' if '%' in ylabel else 'Relative intensity'
                  if names[y_col] == 'relativeintensity' else 'Intensity')
    else:
        if names[x_col].startswith('column') or (time_col is not None and not re.search(r'[(\[]', xlabel)):
            xlabel = 'Retention time (min)'
        if names[y_col].startswith('column'):
            ylabel = 'Counts'
    return dict(kind='spectrum' if spectrum else 'chromatogram', x=x, y=y, xlabel=xlabel,
                ylabel=ylabel, label=table['name'], path=table['path'], columns=headers,
                meta=dict(preamble=table['preamble']))


def _acquisition_metadata(path):
    content = decode_text(path.read_bytes())
    meta = {}
    method = re.search(r'^[ \t]*([^\r\n]*\.M)[ \t]*\r?$', content, re.I | re.M)
    if method:
        meta['method_name'] = PureWindowsPath(method[1].strip()).name
    oven = re.search(r'^Oven[ \t]*\r?\n(.*?)(?=^(?:ALS|(?:Back|Front) \w+ Inlet|Column|Thermal Aux)\b|\Z)',
                     content, re.I | re.M | re.S)
    if oven:
        number = r'([-+]?\d+(?:\.\d+)?)'
        initial = re.search(r'^\(Initial\)[ \t]+' + number, oven[1], re.M)
        if initial:
            meta['oven_initial_temp'] = float(initial[1])
        stages = {}
        fields = {'rate': 'rate', 'value': 'temperature', 'hold time': 'hold_min'}
        for stage, key, value in re.findall(r'^#(\d+)[ \t]+(Rate|Value|Hold Time)[ \t]+' + number,
                                           oven[1], re.I | re.M):
            stages.setdefault(int(stage), {})[fields[key.lower()]] = float(value)
        if stages:
            meta['oven_ramp'] = [stages[i] for i in sorted(stages)]
    return meta


def _tic_trace(ms_data, source_kind):
    meta = {key: ms_data[key] for key in _MS_FIELDS}
    return dict(kind='chromatogram', x=ms_data['rt'], y=ms_data['tic'], label=Path(ms_data['path']).stem,
                path=ms_data['path'], xlabel='Retention time (min)', ylabel='Counts',
                columns=['Retention time (min)', 'Counts'], meta=meta, source_kind=source_kind,
                has_ms=True, ms_path=ms_data['path'])


def read_agilent_d(folder) -> dict:
    """Use the indexed binary TIC when possible, with one CSV fallback per run."""
    folder = Path(folder).resolve()
    if folder.suffix.lower() != '.d' or not folder.is_dir():
        raise ValueError('Expected an Agilent .D directory.')
    files = {p.name.lower(): p for p in folder.iterdir() if p.is_file()}
    trace, errors = None, []
    for filename in ('data.ms', 'tic_front.csv', 'tic_back.csv'):
        if filename not in files:
            continue
        try:
            trace = (_tic_trace(read_agilent_ms(files[filename]), 'agilent_d') if filename == 'data.ms'
                     else read_chromatogram_csv(files[filename]))
        except (OSError, ValueError) as error:
            errors.append(str(error))
        else:
            break
    if trace is None:
        detail = errors[-1] if errors else 'no DATA.MS or TIC CSV found'
        raise ValueError(f'{folder.name}: {detail}')
    if 'acqmeth.txt' in files:
        try:
            trace['meta'].update(_acquisition_metadata(files['acqmeth.txt']))
        except OSError:
            pass
    if errors:
        trace['meta']['read_warnings'] = errors
    label = folder.stem
    match = _CONDITION.search(label)
    badge, badge_color, group = '', '', label
    if match and match.start():
        condition = match[1].upper()
        temperature = '25' if condition == 'RT' else condition.removesuffix('C')
        badge = f'{temperature}°C'
        badge_color = DEFAULT_PALETTE[0 if condition == 'RT' else 1]
        group = label[:match.start()]
    return dict(trace, path=str(folder), label=label, source_kind='agilent_d', group=group,
                badge=badge, badge_color=badge_color, has_ms=trace.get('has_ms', False),
                ms_path=trace.get('ms_path'))


def scan_gcms_paths(paths) -> list[dict]:
    """Read supported files and runs found within three levels of each input directory."""
    traces, seen, visited_dirs = [], set(), {}

    def visit(path, depth):
        try:
            path = path.resolve()
        except (OSError, RuntimeError):
            return
        suffix = path.suffix.lower()
        try:
            if path.is_dir() and suffix != '.d':
                if depth < visited_dirs.get(path, 3):
                    visited_dirs[path] = depth
                    for child in sorted(path.iterdir(), key=lambda p: p.name.casefold()):
                        visit(child, depth + 1)
                return
            if path in seen:
                return
            seen.add(path)
            if path.is_dir():
                trace = read_agilent_d(path)
            elif path.is_file() and suffix in _GCMS_SUFFIXES:
                trace = (_tic_trace(read_agilent_ms(path), 'agilent_ms') if suffix == '.ms'
                         else read_chromatogram_csv(path))
            else:
                return
        except (OSError, ValueError, csv.Error):
            return
        color = trace.get('badge_color') or DEFAULT_PALETTE[len(traces) % len(DEFAULT_PALETTE)]
        traces.append(dict(trace, id=str(path), source_kind=trace.get('source_kind', 'csv'),
                           channel='spectrum' if trace['kind'] == 'spectrum' else 'tic',
                           eic_mz=None, eic_tol=0.5, color=color, linewidth=None, show=True, export=True,
                           badge=trace.get('badge', ''), badge_color=trace.get('badge_color', ''),
                           panel_title='', annotations=[], has_ms=trace.get('has_ms', False),
                           ms_path=trace.get('ms_path')))

    for value in paths:
        path = Path(value).expanduser()
        run = next((p for p in path.parents if p.suffix.lower() == '.d' and p.is_dir()), None)
        visit(run if run is not None else path, 0)
    return traces


def snip_baseline(y, iterations=24) -> np.ndarray:
    """Estimate a baseline in log-log-square-root space with decreasing windows."""
    y = np.asarray(y, dtype=float)
    steps = min(max(int(iterations), 0), (len(y) - 1) // 2)
    if steps < 1:
        return y.copy()
    shift = min(0.0, float(y.min()))
    work = np.log1p(np.log1p(np.sqrt(y - shift + 1)))
    for step in range(steps, 0, -1):
        work[step:-step] = np.minimum(work[step:-step], (work[:-2 * step] + work[2 * step:]) / 2)
    return np.minimum(y, np.expm1(np.expm1(work)) ** 2 - 1 + shift)


def subtract_baseline(x, y, mode='none', iterations=24) -> tuple[np.ndarray, np.ndarray]:
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    if mode not in BASELINE_MODES:
        raise ValueError(f'Unknown baseline mode: {mode}.')
    if mode == 'none' or not len(y):
        baseline = np.zeros_like(y)
    elif mode == 'min':
        baseline = np.full_like(y, y.min())
    elif mode == 'linear':
        fraction = (x - x[0]) / (x[-1] - x[0]) if x[-1] != x[0] else np.linspace(0, 1, len(y))
        baseline = y[0] + fraction * (y[-1] - y[0])
    else:
        baseline = snip_baseline(y, iterations)
    return y - baseline, baseline


def smooth_signal(y, window=0, order=2) -> np.ndarray:
    y = np.asarray(y, dtype=float)
    window, order = int(window), int(order)
    if order < 0:
        raise ValueError('Smoothing order must be non-negative.')
    if window < 3 or len(y) < 5:
        return y.copy()
    minimum = (order + 2) | 1
    maximum = (len(y) - 1) | 1
    if minimum > maximum:
        return y.copy()
    return savgol(y, min(max(window | 1, minimum), maximum), order)


def _x_mask(x, low=None, high=None):
    if any(value is not None and not np.isfinite(value) for value in (low, high)):
        raise ValueError('X bounds must be finite.')
    if low is not None and high is not None and low > high:
        raise ValueError('X minimum must be at or below its maximum.')
    return (x >= (-np.inf if low is None else low)) & (x <= (np.inf if high is None else high))


def normalize_signal(x, y, mode='raw', x_low=None, x_high=None) -> tuple[np.ndarray, float | None]:
    """Return the normalized signal and its divisor. A blank trace has no divisor."""
    y = np.asarray(y, dtype=float)
    if mode not in NORM_MODES:
        raise ValueError(f'Unknown normalization mode: {mode}.')
    if mode == 'raw':
        return y.copy(), None
    selected = y[_x_mask(np.asarray(x), x_low, x_high)] if mode == 'range' else y
    if mode == 'range' and not selected.size:
        raise ValueError('No data points inside the normalization range.')
    peak = float(selected.max()) if selected.size else 0.0
    if peak <= 0:
        return y.copy(), None
    return y / peak * (100 if mode == 'pct100' else 1), peak


def _process_xy(x, y, settings, normalize=normalize_signal):
    x, raw = np.array(x, dtype=float, copy=True), np.array(y, dtype=float, copy=True)
    if x.ndim != 1 or x.shape != raw.shape or not np.isfinite(x).all() or not np.isfinite(raw).all():
        raise ValueError('Expected paired finite X and Y values in one dimension.')
    y, baseline = subtract_baseline(x, raw, settings.get('baseline_mode', 'none'),
                                    settings.get('baseline_iterations', 24))
    y = smooth_signal(y, settings.get('smooth_window', 0))
    y, scale = normalize(x, y, settings.get('norm_mode', 'raw'), settings.get('norm_low'), settings.get('norm_high'))
    return dict(x=x, y=y, raw_y=raw, baseline=baseline, scale=scale,
                peak_max=float(y.max()) if len(y) else 0.0)


@lru_cache(maxsize=32)
def _ms_digest(path, stamp):
    digest = file_digest(path)
    if _file_stamp(os.stat(path)) != stamp:
        raise OSError('DATA.MS changed while calculating its digest. Reload the file.')
    return digest


@lru_cache(maxsize=64)
def _cached_eic(path, digest, mz, tol):
    ms_data = read_agilent_ms(path)
    if _ms_digest(path, ms_data['_stamp']) != digest:
        raise OSError('DATA.MS changed while extracting an ion trace. Reload the file.')
    return extract_eic(ms_data, mz, tol)


def process_trace(trace, settings) -> dict:
    x, y = trace['x'], trace['y']
    if trace.get('channel') == 'eic' and trace.get('eic_mz') is not None and trace.get('has_ms'):
        mz, tol = _ion_limits(trace['eic_mz'], trace.get('eic_tol', 0.5))
        path = str(Path(trace['ms_path']).resolve())
        stamp = _file_stamp(os.stat(path))
        x, y = _cached_eic(path, _ms_digest(path, stamp), mz, tol)
        if _file_stamp(os.stat(path)) != stamp:
            raise OSError('DATA.MS changed while extracting an ion trace. Reload the file.')
    return _process_xy(x, y, settings)


def _sorted_xy(x, y):
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    if x.ndim != 1 or x.shape != y.shape or not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError('Peak analysis requires paired finite X and Y values.')
    if np.any(x[1:] < x[:-1]):
        order = np.argsort(x, kind='stable')
        x, y = x[order], y[order]
    return x, y


def detect_peaks(x, y, min_rel_height=0.05, min_prominence_rel=0.02, min_distance_x=0.05,
                 x_range=None) -> list[dict]:
    """Measure peaks above relative thresholds and integrate between their valleys."""
    x, y = _sorted_xy(x, y)
    if x_range is not None:
        keep = _x_mask(x, *x_range)
        x, y = x[keep], y[keep]
    if len(y) < 3 or y.max() <= 0:
        return []
    top = float(y.max())
    indices, prominence, *_ = find_peaks(y, prominence=top * min_prominence_rel)
    candidates = [(int(i), float(p)) for i, p in zip(indices, prominence) if y[i] >= top * min_rel_height]
    accepted = []
    for index, p in sorted(candidates, key=lambda peak: -y[peak[0]]):
        if all(abs(x[index] - x[other]) >= min_distance_x for other, _ in accepted):
            accepted.append((index, p))
    accepted.sort()
    peaks = []
    if accepted:
        valley = [a + int(np.argmin(y[a:b + 1])) for (a, _), (b, _) in zip(accepted, accepted[1:])]
        bounds = [int(np.argmin(y[:accepted[0][0] + 1])), *valley,
                  accepted[-1][0] + int(np.argmin(y[accepted[-1][0]:]))]
        for i, (index, p) in enumerate(accepted):
            a, b = bounds[i:i + 2]
            segment_x, segment_y = x[a:b + 1], y[a:b + 1]
            corrected, _ = subtract_baseline(segment_x, segment_y, 'linear')
            peaks.append(dict(rt=float(x[index]), height=float(y[index]), rel_height=float(y[index] / top),
                              prominence=p, left_rt=float(x[a]), right_rt=float(x[b]),
                              area=float(np.trapezoid(np.maximum(corrected, 0), segment_x))))
    total = sum(peak['area'] for peak in peaks)
    for peak in peaks:
        peak['area_pct'] = 100 * peak['area'] / total if total else 0.0
    return peaks


def integrate_peak(x, y, rt_start, rt_end, baseline_mode='linear') -> dict:
    """Integrate above the chosen baseline, interpolating the requested endpoints."""
    x, y = _sorted_xy(x, y)
    if len(x) < 2 or not np.isfinite([rt_start, rt_end]).all() or rt_start >= rt_end:
        raise ValueError('Peak integration requires two points and increasing finite bounds.')
    start, end = max(float(rt_start), x[0]), min(float(rt_end), x[-1])
    if start >= end:
        raise ValueError('The peak integration bounds do not overlap the trace.')
    inside = (start < x) & (x < end)
    xx = np.r_[start, x[inside], end]
    yy = np.r_[np.interp(start, x, y), y[inside], np.interp(end, x, y)]
    corrected, baseline = subtract_baseline(xx, yy, baseline_mode)
    apex = np.argmax(corrected)
    return dict(rt_apex=float(xx[apex]), rt_start=float(start), rt_end=float(end),
                area=float(np.trapezoid(np.maximum(corrected, 0), xx)), height=float(corrected[apex]),
                baseline_y0=float(baseline[0]), baseline_y1=float(baseline[-1]))


def default_settings() -> dict:
    return dict(layout='stack', grid_rows=0, grid_cols=0, grid_order='column', panel_labels=True,
                norm_mode='raw', norm_low=None, norm_high=None, baseline_mode='none',
                baseline_iterations=24, smooth_window=0, stack_offset=1.15,
                xmin=None, xmax=None, ymin=None, ymax=None, xlabel='Retention time (min)', ylabel='Counts',
                title='', linewidth=1.2, font_size=11.0, open_axes=True, outward_ticks=True,
                minor_ticks=True, show_y_ticklabels=False, grid_lines=False, legend=True,
                show_peak_labels=False, peak_min_rel=0.08, peak_label_fmt='{rt:.2f}',
                show_ms_panel=False, ms_target_rt=None, ms_trace_id=None, ms_top_n=8, width_in=9.0, height_in=5.5, dpi=300)


def _setup_figure(fig, settings, purpose):
    fig.clear()
    fig.set_size_inches(settings['width_in'], settings['height_in'], forward=False)
    if purpose == 'export':
        fig.set_dpi(settings['dpi'])
    fig.set_layout_engine('constrained')


def _grid_shape(count, rows, cols):
    rows, cols = int(rows), int(cols)
    if cols <= 0:
        cols = math.ceil(count / rows) if rows > 0 else math.ceil(math.sqrt(count))
    return max(rows, math.ceil(count / cols)), cols


def _stack_shifts(signals, offset):
    """Separate the Y envelopes by the largest span while preserving all amplitudes."""
    minima = np.array([y.min() for y in signals])
    spans = [y.max() - low for y, low in zip(signals, minima)]
    step = max(spans) or max(1.0, float(np.max(np.abs(minima))) * 0.1)
    return minima[0] - minima + np.arange(len(signals)) * step * max(1.0, float(offset))


def _preview_xy(x, y, purpose, max_points):
    if (purpose == 'show' and len(x) > max_points * 2
            and (np.all(x[1:] >= x[:-1]) or np.all(x[1:] <= x[:-1]))):
        return decimate_spectrum(x, y, max(1, max_points // 4))
    return x, y


def _style_axis(ax, *, open_axes, outward_ticks, minor_ticks, grid_lines=False,
                show_y_ticklabels=True, font_size=None):
    ax.spines['top'].set_visible(not open_axes)
    ax.spines['right'].set_visible(not open_axes)
    if minor_ticks:
        ax.minorticks_on()
    else:
        ax.minorticks_off()
    direction = 'out' if outward_ticks else 'in'
    ax.tick_params(which='major', direction=direction, length=4, width=0.85)
    ax.tick_params(which='minor', direction=direction, length=2, width=0.65)
    if open_axes:
        ax.tick_params(which='both', top=False, right=False)
    ax.tick_params(axis='y', labelleft=show_y_ticklabels)
    if font_size is not None:
        ax.tick_params(labelsize=font_size * 0.88)
    if grid_lines:
        ax.set_axisbelow(True)
        ax.grid(True, linewidth=0.55, color='#d9d9d9')


def _label_points(ax, labels, font_size):
    """Place labels in display points so nearby labels can share the same X region."""
    boxes = []
    points_per_pixel = 72 / ax.figure.dpi
    for label in labels:
        x, y = label['x'], label['y']
        px, py = ax.transData.transform((x, y)) * points_per_pixel
        dx, dy = float(label.get('dx', 0)), float(label.get('dy', 5))
        angle = float(label.get('rotation', 0))
        sine, cosine = abs(math.sin(math.radians(angle))), abs(math.cos(math.radians(angle)))
        width = max(1, len(label['text'])) * font_size * 0.58
        half = (width * cosine + font_size * sine) / 2 + 2
        height = width * sine + font_size * cosine + 2
        left, right = px + dx - half, px + dx + half
        above = dy >= 0
        bottom = py + dy - (0 if above else height)
        if above and (envelope := label.get('envelope')) is not None:
            xx, yy = envelope
            limits = ax.transData.inverted().transform([(left / points_per_pixel, 0), (right / points_per_pixel, 0)])[:, 0]
            nearby = (xx >= limits.min()) & (xx <= limits.max())
            if nearby.any():
                curve_y = ax.transData.transform((x, yy[nearby].max()))[1] * points_per_pixel
                bottom = max(bottom, curve_y + dy)
        for old_left, old_right, old_bottom, old_top in sorted(boxes, key=lambda b: b[2], reverse=not above):
            if left < old_right and right > old_left and bottom < old_top and bottom + height > old_bottom:
                bottom = old_top if above else old_bottom - height
        boxes.append((left, right, bottom, bottom + height))
        shift = bottom - py + (0 if above else height)
        color = label['color']
        ax.annotate(label['text'], (x, y), xytext=(dx, shift), textcoords='offset points',
                    ha='center', va='bottom' if above else 'top', color=color, fontsize=font_size,
                    rotation=angle, arrowprops=dict(arrowstyle='-', color=color, linewidth=0.45)
                    if abs(dx) + abs(shift) > 11 else None)


def render_mass_spectrum(ms_spec, ax, *, color='#181816', top_n=8, open_axes=True,
                         outward_ticks=True, title='', font_size=10.0):
    mz, relative = np.asarray(ms_spec['mz']), np.asarray(ms_spec['rel_intensity'])
    ax.vlines(mz, 0, relative, color=color, linewidth=1.0)
    ax.set(xlabel='m/z', ylabel='Relative intensity (%)', ylim=(0, 126 if top_n > 0 else 105))
    ax.xaxis.label.set_size(font_size)
    ax.yaxis.label.set_size(font_size)
    if title:
        ax.set_title(title, fontsize=font_size)
    _style_axis(ax, open_axes=open_axes, outward_ticks=outward_ticks, minor_ticks=True, font_size=font_size)
    strongest = np.argsort(-relative, kind='stable')[:max(0, int(top_n))]
    _label_points(ax, [dict(x=mz[i], y=relative[i], text=f'{mz[i]:g}', color=color)
                       for i in strongest if relative[i] > 0], font_size * 0.82)


def _trace_is_spectrum(trace):
    return trace.get('channel', trace.get('kind')) == 'spectrum'


def _panel_letter(index):
    letters = ''
    while index >= 0:
        index, letter = divmod(index, 26)
        letters = chr(ord('a') + letter) + letters
        index -= 1
    return f'{letters})'


def _ms_panel(active, settings):
    if not settings['show_ms_panel']:
        return None
    preferred = settings.get('ms_trace_id')
    ordered = sorted(active, key=lambda pair: 0 if preferred and pair[0].get('id') == preferred else 1)
    for trace, data in ordered:
        if not trace.get('has_ms') or not trace.get('ms_path'):
            continue
        rt = settings['ms_target_rt']
        if rt is None:
            visible = _x_mask(data['x'], settings['xmin'], settings['xmax'])
            if not visible.any():
                return None
            rt = data['x'][visible][np.argmax(data['y'][visible])]
        return extract_spectrum(read_agilent_ms(trace['ms_path']), rt), trace.get('color') or DEFAULT_PALETTE[0], trace.get('label', '')
    return None


def render_gcms(traces, settings, fig, *, purpose='show', max_points=4000) -> dict:
    settings = dict(default_settings(), **settings)
    layout = settings['layout']
    if layout not in LAYOUTS:
        raise ValueError(f'Unknown GC-MS layout: {layout}.')
    active = [(trace, process_trace(trace, settings)) for trace in traces if trace.get('show', True)]
    active = [(trace, data) for trace, data in active if data['x'].size]
    count = len(active)
    ms_panel = _ms_panel(active, settings)
    _setup_figure(fig, settings, purpose)
    metadata = dict(rendered_traces=count, peaks_by_trace={}, ms_spectrum=None, axes_count=0, x_range=None)
    if not count:
        return metadata

    rows, cols = _grid_shape(count, settings['grid_rows'], settings['grid_cols']) if layout == 'grid' else (1, 1)
    if ms_panel:
        outer = fig.add_gridspec(2, 1, height_ratios=(rows, 0.85))
        grid = outer[0].subgridspec(rows, cols)
    else:
        grid = fig.add_gridspec(rows, cols)
    axes, manual_labels, auto_labels = [], {}, {}
    shifts = np.zeros(count)
    if layout == 'stack':
        signals = [np.r_[data['y'], 0] if _trace_is_spectrum(trace) else data['y'] for trace, data in active]
        shifts = _stack_shifts(signals, settings['stack_offset'])
    font = settings['font_size']
    bounds = settings['xmin'], settings['xmax']
    for i, ((trace, data), shift) in enumerate(zip(active, shifts)):
        if layout == 'grid' or not axes:
            column_order = layout == 'grid' and settings['grid_order'] == 'column'
            row, col = (i % rows, i // rows) if column_order else divmod(i, cols)
            ax = fig.add_subplot(grid[row, col])
            axes.append(ax)
            manual_labels[ax], auto_labels[ax] = [], []
        spectrum = _trace_is_spectrum(trace)
        label = trace.get('label', f'Trace {i + 1}')
        identifier = trace.get('id', trace.get('path', label))
        color = trace.get('color') or DEFAULT_PALETTE[i % len(DEFAULT_PALETTE)]
        width = trace.get('linewidth')
        if width is None:
            width = settings['linewidth']
        badge, badge_color = trace.get('badge', ''), trace.get('badge_color') or color
        x, y = data['x'], data['y']
        xx, yy = _preview_xy(x, y, purpose, max_points)
        yy = yy + shift
        if spectrum:
            ax.vlines(xx, shift, yy, color=color, linewidth=width, label=label)
        else:
            ax.plot(xx, yy, color=color, linewidth=width, label=label)
        if layout == 'grid':
            if settings['panel_labels']:
                ax.text(0, 1.025, _panel_letter(i), transform=ax.transAxes, ha='left', va='bottom',
                        fontsize=font, fontweight='bold')
            if trace.get('panel_title'):
                ax.set_title(trace['panel_title'], fontsize=font, pad=5)
            if badge:
                ax.text(1, 1.025, badge, transform=ax.transAxes, ha='right', va='bottom',
                        color=badge_color, fontsize=font)
        elif layout == 'stack':
            name = f'{label}  {badge}' if badge else label
            ax.annotate(name, (1, float(y.min()) + shift), xycoords=('axes fraction', 'data'),
                        xytext=(5, 0), textcoords='offset points', color=color, va='bottom', fontsize=font * 0.9)

        peaks = [] if spectrum else detect_peaks(x, y, min_rel_height=settings['peak_min_rel'], x_range=bounds)
        metadata['peaks_by_trace'][identifier] = peaks
        if settings['show_peak_labels']:
            envelope = xx, yy
            auto_labels[ax].extend(dict(x=p['rt'], y=p['height'] + shift, color=color, envelope=envelope,
                                        text=settings['peak_label_fmt'].format(**p)) for p in peaks)
        if trace.get('annotations'):
            interp_x, interp_y = _sorted_xy(x, y)
            for annotation in trace['annotations']:
                rt = float(annotation['rt'])
                if interp_x[0] <= rt <= interp_x[-1] and annotation.get('text'):
                    manual_labels[ax].append(dict(annotation, x=rt, y=np.interp(rt, interp_x, interp_y) + shift,
                                                  color=annotation.get('color') or color))

    all_spectra = all(_trace_is_spectrum(trace) for trace, _ in active)
    for i, ax in enumerate(axes):
        trace = active[i if layout == 'grid' else 0][0]
        spectrum = _trace_is_spectrum(trace) if layout == 'grid' else all_spectra
        xlabel, ylabel = settings['xlabel'], settings['ylabel']
        if spectrum:
            if xlabel in ('', 'Retention time (min)'):
                xlabel = trace.get('xlabel', 'm/z')
            if ylabel in ('', 'Counts'):
                ylabel = trace.get('ylabel', 'Intensity')
        else:
            xlabel, ylabel = xlabel or trace.get('xlabel', ''), ylabel or trace.get('ylabel', '')
        ax.set_xlabel(xlabel, fontsize=font)
        ax.set_ylabel(ylabel, fontsize=font)
        labels = manual_labels[ax] + auto_labels[ax]
        ax.margins(x=0.025 if spectrum else 0, y=0.075)
        if labels and settings['ymax'] is None:
            low, high = ax.get_ylim()
            ax.set_ylim(top=high + 0.16 * (high - low))
        ax.set_xlim(*bounds)
        ax.set_ylim(settings['ymin'], settings['ymax'])
        _style_axis(ax, open_axes=settings['open_axes'], outward_ticks=settings['outward_ticks'],
                    minor_ticks=settings['minor_ticks'], grid_lines=settings['grid_lines'],
                    show_y_ticklabels=settings['show_y_ticklabels'], font_size=font)
        low, high = sorted(ax.get_xlim())
        _label_points(ax, [p for p in labels if low <= p['x'] <= high], font * 0.82)

    if layout == 'overlay' and settings['legend']:
        axes[0].legend(frameon=False, fontsize=font * 0.9)
    if settings['title']:
        fig.suptitle(settings['title'], fontsize=font * 1.1)
    if ms_panel:
        ms_spec, color, ms_label = ms_panel
        ms_title = f"{ms_label} · Mass spectrum at {ms_spec['rt']:.3f} min" if ms_label else f"Mass spectrum at {ms_spec['rt']:.3f} min"
        render_mass_spectrum(ms_spec, fig.add_subplot(outer[1]), color=color, top_n=settings['ms_top_n'],
                             open_axes=settings['open_axes'], outward_ticks=settings['outward_ticks'],
                             title=ms_title, font_size=font * 0.9)
        metadata['ms_spectrum'] = ms_spec
    metadata['axes_count'] = len(fig.axes)
    metadata['x_range'] = (min(ax.get_xlim()[0] for ax in axes), max(ax.get_xlim()[1] for ax in axes))
    return metadata


def _write_csv(path, header, records):
    count = 0
    with atomic_output(path) as stream:
        text = TextIOWrapper(stream, encoding='utf-8-sig', newline='')
        try:
            writer = csv.writer(text)
            writer.writerow(header)
            for record in records:
                writer.writerow(record)
                count += 1
        finally:
            text.detach()
    return count


def export_gcms_csv(path, traces, settings, *, purpose='export') -> int:
    """Write one record per processed sample, including the raw value and baseline."""
    header = ('trace_id', 'label', 'path', 'channel', 'eic_mz', 'eic_tol', 'x', 'y', 'raw_y', 'baseline')

    def records():
        for trace in traces:
            if not trace.get('export', True):
                continue
            data = process_trace(trace, settings)
            prefix = tuple(trace.get(key, '') for key in ('id', 'label', 'path', 'channel', 'eic_mz', 'eic_tol'))
            for record in zip(data['x'], data['y'], data['raw_y'], data['baseline']):
                yield (*prefix, *record)

    return _write_csv(path, header, records())


def export_peaks_csv(path, peaks_by_trace) -> int:
    fields = ('rt', 'height', 'rel_height', 'prominence', 'left_rt', 'right_rt', 'area', 'area_pct')
    records = ((identifier, *(p[key] for key in fields)) for identifier, peaks in peaks_by_trace.items() for p in peaks)
    return _write_csv(path, ('trace_id', *fields), records)

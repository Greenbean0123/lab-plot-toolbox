"""UV-Vis spectrum reading and normalization."""
import csv
import math
from pathlib import Path

import numpy as np
from ..paths import decode_text

MODES = ('Global maximum', 'Maximum in wavelength range', 'Raw absorbance')


def read_spectrum(path):
    raw = Path(path).read_bytes()
    bom = raw.startswith((b'\xff\xfe', b'\xfe\xff'))
    if b'\0' not in raw or bom:
        return _read_rows(decode_text(raw))
    try:
        return _read_rows(decode_text(raw))
    except (ValueError, UnicodeError):
        even_nuls, odd_nuls = raw[::2].count(b'\0'), raw[1::2].count(b'\0')
        encodings = ('utf-16-le', 'utf-16-be') if odd_nuls >= even_nuls else ('utf-16-be', 'utf-16-le')
        for encoding in encodings:
            try:
                return _read_rows(raw.decode(encoding))
            except (UnicodeError, ValueError):
                continue
        raise


def _read_rows(content):
    lines = content.splitlines()
    marker = next((i for i, s in enumerate(lines) if s.strip().upper().startswith('XYDATA')), None)
    rows = []
    started = False
    for number, line in enumerate(lines, 1):
        if marker is not None and number <= marker + 1:
            continue
        if not line.strip():
            continue
        delimiter = '\t' if '\t' in line else ';' if ';' in line else ','
        cells = next(csv.reader([line], delimiter=delimiter))
        if len(cells) < 2:
            cells = line.split()
        try:
            pair = [float(cells[0]), float(cells[1])]
        except (ValueError, IndexError):
            if started:
                if marker is not None:
                    break
                raise ValueError(f'Invalid numeric data on line {number}.')
            continue
        if not all(math.isfinite(v) for v in pair):
            raise ValueError(f'Non-finite data on line {number}.')
        rows.append(pair)
        started = True
    if len(rows) < 2:
        raise ValueError('At least two wavelength / absorbance rows are required.')
    data = np.asarray(rows)
    data = data[np.argsort(data[:, 0], kind='stable')]
    return data[:, 0], data[:, 1]


def decimate_spectrum(x, y, max_buckets=2400):
    """Reduce a monotonic trace to its first, last, minimum and maximum points in each x bin."""
    x, y = np.asarray(x), np.asarray(y)
    if max_buckets < 1:
        raise ValueError('Preview requires at least one pixel bucket')
    if len(x) <= max_buckets or not (np.isfinite(x).all() and np.isfinite(y).all()):
        return x, y
    limits = np.linspace(x[0], x[-1], max_buckets + 1)[1:-1]
    boundaries = (np.searchsorted(x, limits) if x[0] <= x[-1] else
                  len(x) - np.searchsorted(x[::-1], limits, side='right'))
    edges = np.unique(np.r_[0, boundaries, len(x)])
    starts, ends = edges[:-1], edges[1:]
    lengths = ends - starts
    indices = np.arange(len(x))
    low = np.repeat(np.minimum.reduceat(y, starts), lengths)
    high = np.repeat(np.maximum.reduceat(y, starts), lengths)
    minima = np.minimum.reduceat(np.where(y == low, indices, len(x)), starts)
    maxima = np.minimum.reduceat(np.where(y == high, indices, len(x)), starts)
    keep = np.unique(np.r_[starts, ends - 1, minima, maxima])
    return x[keep], y[keep]


def normalize(x, y, mode, low=None, high=None):
    if mode == 'Raw absorbance':
        return y.copy(), None
    selected = y
    if mode == 'Maximum in wavelength range':
        if low is None or high is None or not np.isfinite([low, high]).all() or low >= high:
            raise ValueError('Normalization range must have a finite minimum below its maximum.')
        selected = y[(x >= low) & (x <= high)]
        if not len(selected):
            raise ValueError('No data points inside the normalization range.')
    peak = float(selected.max())
    if peak <= 0:
        raise ValueError('Normalization requires a positive maximum absorbance.')
    return y / peak, peak

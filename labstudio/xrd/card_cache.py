"""Cache parsed reference data without changing the original input files."""
from copy import deepcopy
from pathlib import Path
from functools import lru_cache
import hashlib
import json
import os
import sys
import tempfile
import numpy as np

from ..paths import file_digest, write_json_atomic


def cache_directory():
    if override := os.environ.get('LABSTUDIO_DATA_DIR'):
        return Path(override) / 'cache' / 'references-v1'
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Caches' / 'XRD Plotter' / 'references-v1'
    return Path(os.environ.get('LOCALAPPDATA', tempfile.gettempdir())) / 'XRD Plotter' / 'references-v1'


def load_card(path, wavelength, upper_angle, parser):
    path = Path(os.path.realpath(path))
    if path.suffix.lower() == '.cif':
        wavelength = round(float(wavelength), 6)
        upper_angle = min(179.0, max(100.0, float(upper_angle)))
    else:
        wavelength = upper_angle = None
    data = _load(str(path), file_digest(path), wavelength, upper_angle, parser)
    return dict(deepcopy({key: value for key, value in data.items() if key != 'peaks'}), peaks=data['peaks'].view())


@lru_cache(maxsize=64)
def _load(path, digest, wavelength, upper_angle, parser):
    source = Path(path)
    if source.suffix.lower() == '.pdf':
        row = _load_pdf(source, digest, parser)
    else:
        row = _parse_version(source, digest, parser, wavelength, upper_angle)
    row['peaks'].setflags(write=False)
    return row


def _parse_version(source, digest, parser, wavelength, upper_angle):
    row = parser(source, wavelength, upper_angle)
    if file_digest(source) != digest:
        raise OSError(f'{source.name}: reference changed while reading')
    return row


def _load_pdf(source, digest, parser):
    key = hashlib.sha256(b'xrd-pdf-v2\0' + source.name.encode() + digest).hexdigest()
    cached = cache_directory() / f'{key}.json'
    try:
        row = json.loads(cached.read_text(encoding='utf-8'))
        peaks = np.asarray(row['peaks'], dtype=float)
        if peaks.ndim != 2 or peaks.shape[1] != 2 or not np.isfinite(peaks).all() or not row['records']:
            raise ValueError('Invalid cached peaks')
        row.update(peaks=peaks, path=str(source))
        return row
    except (OSError, ValueError, KeyError, TypeError):
        pass
    row = _parse_version(source, digest, parser, None, None)
    try:
        write_json_atomic(cached, dict(row, peaks=row['peaks'].tolist()))
    except OSError:
        pass  # Read-only/full cache storage must not prevent plotting.
    return row

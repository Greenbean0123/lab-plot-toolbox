"""Native Rietveld refinement of constant-wavelength powder diffraction data."""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import shutil
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

import gemmi
import numpy as np
from matplotlib.figure import Figure

from ..paths import DEMO_DATA, atomic_write_text, decode_text
from . import LEGACY_PROJECT_SUFFIXES, PROJECT_SUFFIX, PROJECT_SUFFIXES, is_project_file


MODEL_VERSION = 2
STAGES = [
    ('S0', 'Scale + Background'),
    ('S1', 'Zero / Displacement + Unit Cell'),
    ('S2', 'Peak Profile & Size / Strain'),
    ('S3', 'Preferred Orientation'),
    ('S4', 'Atomic Coordinates'),
    ('S5', 'Thermal Parameters (Uiso)'),
]
_LAB = dict(polarization=0.7, azimuth=0.0, u=15.0, v=-5.0, w=8.0, x=0.0, y=0.0, z=0.0,
            sh_l=0.015, zero=0.0, displacement=0.0, calibrated=False, warnings=[])
INSTRUMENT_PRESETS: dict[str, dict] = {
    'cu_kalpha': dict(_LAB, name='Cu Kalpha', wavelength1=1.54056, wavelength2=1.54439, kalpha_ratio=0.5),
    'cu_ka1': dict(_LAB, name='Cu Kalpha1', wavelength1=1.54056, wavelength2=None, kalpha_ratio=0.0),
    'mo_kalpha': dict(_LAB, name='Mo Kalpha', wavelength1=0.70930, wavelength2=0.71359, kalpha_ratio=0.5),
    'co_kalpha': dict(_LAB, name='Co Kalpha', wavelength1=1.78897, wavelength2=1.79285, kalpha_ratio=0.5),
    'synchrotron': dict(_LAB, name='Synchrotron', wavelength1=0.82656, wavelength2=None, kalpha_ratio=0.0,
                        polarization=0.99, u=0.2, v=-0.1, w=0.5, sh_l=0.0),
}
_CELL_KEYS = ('a', 'b', 'c', 'alpha', 'beta', 'gamma')
_XYZ = ('x', 'y', 'z')
_SITE_TOL = 2e-5
_DEBYE = 8 * np.pi**2
_CHARGE_LOCK = Lock()
_EXPORT_LOCK = Lock()


def default_instrument(preset: str = 'cu_kalpha') -> dict:
    return dict(INSTRUMENT_PRESETS[preset], warnings=[])


def _number(value):
    return float(value.strip().replace('D', 'E').replace('d', 'e'))


def _validate_instrument(instrument):
    first = instrument['wavelength1']
    second = instrument['wavelength2']
    if not np.isfinite(first) or first <= 0 or (second is not None and (not np.isfinite(second) or second <= 0)):
        raise ValueError('Instrument wavelengths must be finite and positive')
    for key in ('zero', 'displacement', 'u', 'v', 'w', 'x', 'y', 'sh_l', 'kalpha_ratio', 'polarization'):
        if not np.isfinite(instrument[key]):
            raise ValueError(f'Invalid instrument parameter: {key}')
    for key in ('z', 'azimuth'):
        if not np.isfinite(instrument.get(key, 0.0)):
            raise ValueError(f'Invalid instrument parameter: {key}')
    if instrument['kalpha_ratio'] < 0 or not 0 <= instrument['polarization'] <= 1 or instrument['sh_l'] < 0:
        raise ValueError('Invalid intensity ratio, polarization or axial divergence')


def read_instrument(path) -> dict:
    path = Path(path)
    content = decode_text(path.read_bytes())
    instrument = default_instrument('cu_ka1')
    if path.suffix.lower() == '.prm':
        records = {}
        for line in content.splitlines():
            match = re.match(r'^\s*INS\s+(\d+)\s*(ICONS|PRCF1[12])\s+(.+)', line)
            if match:
                records.setdefault(int(match[1]), {})[match[2]] = [_number(s) for s in match[3].split()]
        bank = next((records[k] for k in sorted(records) if 'ICONS' in records[k]), {})
        constants = bank.get('ICONS', [])
        if len(constants) < 2:
            raise ValueError(f'{path.name}: missing a GSAS ICONS record')
        instrument.update(wavelength1=constants[0], wavelength2=constants[1] or None)
        if len(constants) > 2:
            instrument['zero'] = constants[2] * 0.01
        if len(constants) > 4:
            instrument['polarization'] = constants[4]
        if len(constants) > 6 and instrument['wavelength2']:
            instrument['kalpha_ratio'] = constants[6]
        for key, value in zip('uvwx', bank.get('PRCF11', [])):
            instrument[key] = value
        profile2 = bank.get('PRCF12', [])
        if profile2:
            instrument['y'] = profile2[0]
        if len(profile2) >= 4:
            instrument['sh_l'] = sum(profile2[2:4])
    else:
        aliases = {'lam': 'wavelength1', 'lam1': 'wavelength1', 'lam2': 'wavelength2',
                   'i(l2)/i(l1)': 'kalpha_ratio', 'polariz.': 'polarization',
                   'polariz': 'polarization', 'polarization': 'polarization', 'sh/l': 'sh_l',
                   'zero': 'zero', 'displacement': 'displacement', 'azimuth': 'azimuth', **{k: k for k in 'uvwxyz'}}
        values = {}
        for line in content.splitlines():
            if line.lstrip().startswith('#'):
                continue
            for field in line.split(';'):
                key, separator, value = field.partition(':')
                if not separator:
                    continue
                key, value = key.strip(), value.split('#', 1)[0].strip()
                name = aliases.get(key.lower())
                if key.lower() == 'type':
                    if value and value.upper() != 'PXC':
                        raise ValueError(f'{path.name}: instrument type {value} is unsupported; expected PXC '
                                         '(constant-wavelength X-ray powder diffraction)')
                elif name:
                    if name not in values:
                        values[name] = _number(value)
                else:
                    try:
                        number = _number(value)
                    except ValueError:
                        continue
                    if number:
                        instrument['warnings'].append(f'Unsupported instrument parameter {key}: {value}')
        if 'wavelength1' not in values:
            raise ValueError(f'{path.name}: missing a GSAS-II Lam or Lam1 parameter')
        instrument.update(values)
        if instrument['wavelength2'] == 0:
            instrument['wavelength2'] = None
        if instrument['wavelength2'] is not None:
            instrument['kalpha_ratio'] = values.get('kalpha_ratio', 0.5)
    instrument.update(name=path.stem, calibrated=True)
    if instrument['wavelength2'] is None:
        instrument['kalpha_ratio'] = 0.0
    _validate_instrument(instrument)
    return instrument


def _pattern_fields(line):
    if ',' in line:
        return next(csv.reader([line], skipinitialspace=True))
    if ';' in line:
        return next(csv.reader([line], delimiter=';', skipinitialspace=True))
    return line.split()


def pattern_fingerprint(pattern: dict) -> str:
    digest = sha256()
    for key in ('x', 'y', 'sigma'):
        values = np.asarray(pattern[key], dtype='<f8')
        digest.update(np.asarray((values.ndim, *values.shape), dtype='<u8').tobytes())
        digest.update(values.tobytes())
    return digest.hexdigest()


def _gsas_std(lines, header, path):
    fields = lines[header].upper().split()
    if len(fields) < 8 or fields[4] != 'CONST' or fields[-1] != 'STD':
        raise ValueError(f'{path.name}: expected a GSAS constant-step BANK with STD intensity records')
    channels, records = map(int, fields[2:4])
    start, step = map(_number, fields[5:7])
    if channels < 2 or records < 1 or not math.isfinite(start) or not math.isfinite(step) or step <= 0:
        raise ValueError(f'{path.name}: invalid GSAS STD bank dimensions or angles')
    data = []
    for line in lines[header + 1:]:
        if line.lstrip().upper().startswith(('BANK ', 'TIME_MAP')):
            break
        if line.strip() and not line.lstrip().startswith(('#', '!', '\x1a')):
            data.append(line.rstrip())
    if len(data) != records:
        raise ValueError(f'{path.name}: GSAS STD bank declares {records} records but contains {len(data)}')

    def valid(pairs):
        return (len(pairs) == channels or (len(pairs) == 10 * records and 0 < len(pairs) - channels < 10
                                           and all(y == 0 for _, y in pairs[channels:])))

    pairs = []
    if all(len(line) % 8 == 0 and len(line) <= 80 for line in data):
        try:
            pairs = [(max(1, int(line[i:i + 2].strip() or '1')), _number(line[i + 2:i + 8]))
                     for line in data for i in range(0, len(line), 8)]
        except ValueError:
            pairs = []
    if not valid(pairs):
        try:
            tokens = [_number(field) for line in data for field in line.split()]
            paired = list(zip(tokens[::2], tokens[1::2])) if len(tokens) % 2 == 0 else []
            if valid(paired) and all(math.isfinite(m) and 0 <= m <= 99 and m.is_integer() for m, _ in paired):
                pairs = [(max(1, m), y) for m, y in paired]
            else:
                pairs = [(1, y) for y in tokens]
        except ValueError as error:
            raise ValueError(f'{path.name}: invalid GSAS STD intensity records') from error
    if not valid(pairs) or not all(math.isfinite(y) for _, y in pairs):
        raise ValueError(f'{path.name}: invalid GSAS STD intensity records for {channels} channels')
    multiplicity, y = np.asarray(pairs[:channels]).T
    x = (start + step * np.arange(channels)) / 100
    sigma = np.sqrt(np.maximum(y, 1.0) / multiplicity)
    return np.column_stack((x, y, sigma)), bool(np.any(multiplicity != 1))


def read_pattern(path) -> dict:
    path = Path(path).expanduser().resolve()
    lines = decode_text(path.read_bytes()).splitlines()
    header = next((i for i, line in enumerate(lines) if re.match(r'^\s*BANK\s', line, re.IGNORECASE)), None)
    if header is not None:
        data, explicit = _gsas_std(lines, header, path)
        return _pattern_data(path, data, explicit)
    use_sigma = path.suffix.lower() == '.xye'
    explicit = False
    rows = []
    for i, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        comment = line.startswith(('#', '!', '%', ';'))
        fields = _pattern_fields(line.lstrip('#!%; '))
        try:
            if comment:
                raise ValueError
            x, y = map(_number, fields[:2])
        except ValueError as error:
            if not rows or comment:
                if not rows and len(fields) >= 3:
                    column = re.sub(r'[^a-z]', '', fields[2].lower())
                    if column in ('sigma', 'esd', 'err', 'error', 'stderr', 'standarddeviation'):
                        use_sigma = True
                continue
            raise ValueError(f'{path.name}: invalid angle or intensity on line {i}') from error
        try:
            supplied = use_sigma and len(fields) >= 3
            sigma = _number(fields[2]) if supplied else math.sqrt(max(y, 1.0))
            explicit |= supplied
        except ValueError as error:
            raise ValueError(f'{path.name}: invalid standard deviation on line {i}') from error
        if not all(map(math.isfinite, (x, y, sigma))) or sigma <= 0:
            raise ValueError(f'{path.name}: non-finite data or non-positive standard deviation on line {i}')
        rows.append((x, y, sigma))
    if len(rows) < 2:
        raise ValueError(f'{path.name}: expected at least two diffraction points')
    return _pattern_data(path, np.asarray(rows), explicit)


def _pattern_data(path, data, explicit):
    x, y, sigma = data[np.argsort(data[:, 0], kind='stable')].T
    angles, starts, counts = np.unique(x, return_index=True, return_counts=True)
    if len(angles) < 2:
        raise ValueError(f'{path.name}: expected at least two distinct diffraction angles')
    if len(angles) != len(x):
        duplicates = counts > 1
        weights = sigma**-2
        total = np.add.reduceat(weights, starts)[duplicates]
        means = np.add.reduceat(y * weights, starts)[duplicates] / total
        y, sigma = y[starts], sigma[starts]
        y[duplicates], sigma[duplicates] = means, total**-0.5
    for values in (angles, y, sigma):
        values.flags.writeable = False
    pattern = dict(path=str(path), name=path.name, x=angles, y=y, sigma=sigma, has_explicit_sigma=explicit)
    pattern['sha256'] = pattern_fingerprint(pattern)
    return pattern


def _spacegroup(name):
    group = gemmi.find_spacegroup_by_name(name)
    if group is None:
        raise ValueError(f'Unrecognized space group: {name}')
    return group


@lru_cache(maxsize=64)
def _symmetry(name, triplets):
    group = _spacegroup(name)
    ops = gemmi.GroupOps([gemmi.Op(op) for op in triplets]) if triplets else group.operations()
    rotations = np.asarray([op.rot for op in ops], dtype=float) / gemmi.Op.DEN
    translations = np.asarray([op.tran for op in ops], dtype=float) / gemmi.Op.DEN
    return group, ops, rotations, translations


def _phase_symmetry(phase):
    return _symmetry(phase['spacegroup'], tuple(phase.get('symops', ())))


def _cell(phase):
    cell = gemmi.UnitCell(*(phase['cell'][k] for k in _CELL_KEYS))
    if not np.isfinite(cell.volume) or cell.volume <= 0 or min(cell.a, cell.b, cell.c) <= 0:
        raise ValueError(f"Invalid unit cell: {phase['name']}")
    return cell


def _site_orbit(position, rotations, translations):
    positions = rotations @ position + translations
    unique = []
    for j, moved in enumerate(positions):
        delta = positions[unique] - moved
        if not np.any(np.max(np.abs(delta - np.rint(delta)), axis=1) < _SITE_TOL):
            unique.append(j)
    return positions[unique], unique


def _site_constraint(position, rotations, translations):
    delta = rotations @ position + translations - position
    stabilizes = np.max(np.abs(delta - np.rint(delta)), axis=1) < _SITE_TOL
    matrix = (rotations[stabilizes] - np.eye(3)).reshape(-1, 3)
    rhs = (np.rint(delta[stabilizes]) - translations[stabilizes]).ravel()
    if not len(matrix):
        return np.asarray(position), np.eye(3)
    _, values, vectors = np.linalg.svd(matrix, full_matrices=False)
    basis = vectors[np.count_nonzero(values > 1e-8):].T
    correction = np.linalg.lstsq(matrix, rhs - matrix @ position, rcond=1e-8)[0]
    return position + correction, basis


def _symbol(raw):
    match = re.fullmatch(r'([A-Za-z]{1,2})(?:(\d*)([+-])|([+-])(\d*))?', raw.strip())
    if not match:
        return None, 0
    name, before, end, start, after = match.groups()
    sign = end or start
    charge = int(before or after or '1') * (1 if sign == '+' else -1) if sign else 0
    return gemmi.Element(name.capitalize()), charge


@lru_cache(maxsize=256)
def _scattering_coefficients(element, charge):
    element = gemmi.Element(element)
    exact = None
    if charge:
        # Gemmi gates ionic tables behind a process-wide switch. Restore it before returning.
        with _CHARGE_LOCK:
            previous = gemmi.IT92_get_ignore_charge()
            try:
                gemmi.IT92_set_ignore_charge(False)
                exact = gemmi.IT92_get_exact(element, charge)
            finally:
                gemmi.IT92_set_ignore_charge(previous)
    table = exact if exact is not None else element.it92
    return np.asarray(table.get_coefs(), dtype=float), exact is not None


def load_cif_phase(path, default_uiso: float = 0.01, block_index: int = 0) -> dict:
    path = Path(path).expanduser().resolve()
    document = gemmi.cif.read(str(path))
    if not 0 <= block_index < len(document):
        raise ValueError(f'{path.name}: CIF block index {block_index} is out of range')
    if not np.isfinite(default_uiso) or default_uiso < 0:
        raise ValueError('Default Uiso must be finite and non-negative')
    phase = _cif_phase(document[block_index], path, default_uiso)
    return dict(phase, id=uuid4().hex, path=str(path), cif_text=document.as_string(), block_index=int(block_index))


def list_cif_blocks(path) -> list[dict]:
    path = Path(path).expanduser().resolve()
    blocks = []
    for index, block in enumerate(gemmi.cif.read(str(path))):
        try:
            phase = _cif_phase(block, path, 0.01)
        except (ValueError, RuntimeError):
            continue
        blocks.append(dict(index=index, name=block.name, formula=phase['formula'], spacegroup=phase['spacegroup']))
    return blocks


def _equivalent_uisos(block, cell):
    # CIF Uij multiplies h_i h_j a_i* a_j* in the Debye-Waller exponent.
    transform = np.asarray(cell.orth.mat.tolist()) * cell.reciprocal().parameters[:3]
    metric = transform.T @ transform
    factors = np.r_[np.diag(metric), 2 * metric[np.triu_indices(3, 1)]] / 3
    names = ('11', '22', '33', '12', '13', '23')
    result = {}
    for kind, divisor in (('U', 1), ('B', _DEBYE)):
        for row in block.find('_atom_site_aniso_', ['label', *(f'?{kind}_{key}' for key in names)]):
            label = gemmi.cif.as_string(row[0])
            if label in result:
                continue
            values = np.array([gemmi.cif.as_number(row[i]) if row.has(i) else 0.0 for i in range(1, 7)])
            values[~np.isfinite(values)] = 0.0
            if np.any(values):
                result[label] = float(factors @ values / divisor)
    return result


def _cif_phase(block, path, default_uiso):
    structure = gemmi.make_small_structure_from_block(block)
    group = structure.spacegroup
    if group is None and structure.symops:
        group = gemmi.find_spacegroup_by_ops(gemmi.GroupOps([gemmi.Op(op) for op in structure.symops]))
    cell = structure.cell
    if (group is None or not structure.sites or not cell.is_crystal() or not np.isfinite(cell.volume)
            or cell.volume <= 0 or min(cell.a, cell.b, cell.c) <= 0):
        raise ValueError(f'{path.name}: CIF needs a recognized space group, a valid unit cell and fractional sites')
    symops = tuple(structure.symops)
    _, _, rotations, translations = _symmetry(group.xhm(), symops)
    uiso = list(block.find_values('_atom_site_U_iso_or_equiv'))
    biso = list(block.find_values('_atom_site_B_iso_or_equiv'))
    equivalent_uisos = _equivalent_uisos(block, cell)
    occupancies = list(block.find_values('_atom_site_occupancy'))
    atom_types = list(block.find_values('_atom_site_type_symbol'))
    atoms, warnings, composition = [], [], {}
    mass = 0.0
    for i, site in enumerate(structure.sites):
        raw = gemmi.cif.as_string(atom_types[i]) if i < len(atom_types) else site.element.name
        element, charge = _symbol(raw)
        if element is None or not element.atomic_number:
            raise ValueError(f'{path.name}: unknown element for site {site.label}: {raw}')
        if element.it92 is None:
            raise ValueError(f'{path.name}: no X-ray scattering coefficients for {element.name}')
        _, ionic = _scattering_coefficients(element.name, charge)
        if charge and not ionic:
            warnings.append(f'{site.label}: no ionic scattering table for {raw}; using neutral {element.name}')
        kind = element.name
        if charge:
            magnitude = str(abs(charge)) if abs(charge) > 1 else ''
            kind += magnitude + ('+' if charge > 0 else '-')
        symbol = kind if ionic else element.name
        u = gemmi.cif.as_number(uiso[i]) if i < len(uiso) else math.nan
        if not np.isfinite(u) and i < len(biso):
            u = gemmi.cif.as_number(biso[i]) / _DEBYE
        if not np.isfinite(u):
            if site.label in equivalent_uisos:
                u = equivalent_uisos[site.label]
                warnings.append(f'{site.label}: converted anisotropic ADP to equivalent Uiso {u:g} square angstroms')
            else:
                u = default_uiso
                warnings.append(f'{site.label}: missing Uiso/Biso; initialized Uiso to {u:g} square angstroms')
        occ = site.occ
        if not occupancies or occupancies[i] in ('?', '.'):
            occ = 1.0
        xyz = np.asarray([site.fract.x, site.fract.y, site.fract.z])
        if not np.isfinite(xyz).all() or not np.isfinite(occ) or not 0 <= occ <= 1:
            raise ValueError(f'{path.name}: invalid coordinates or occupancy for {site.label}')
        xyz, basis = _site_constraint(xyz, rotations, translations)
        multiplicity = len(_site_orbit(xyz, rotations, translations)[1])
        amount = multiplicity * occ
        mass += amount * element.weight
        composition[element.name] = composition.get(element.name, 0.0) + amount
        atoms.append(dict(label=site.label, element=element.name, symbol=symbol, **dict(zip(_XYZ, map(float, xyz))),
                          occ=float(occ), uiso=float(u), multiplicity=multiplicity,
                          free_axes=(np.linalg.norm(basis, axis=1) > 1e-8).tolist(), refine_xyz=False,
                          refine_uiso=False, sigma={}))
        if kind != symbol:
            atoms[-1]['type_symbol'] = kind

    def cif_string(tag):
        return gemmi.cif.as_string(block.find_value(tag) or '?')

    z = gemmi.cif.as_number(block.find_value('_cell_formula_units_Z') or '?')
    if not np.isfinite(z) or z < 1:
        counts = list(composition.values())
        z = math.gcd(*(round(v) for v in counts)) if all(abs(v - round(v)) < 1e-6 for v in counts) else 1
        z = max(1, z)
    formula = cif_string('_chemical_formula_sum') or cif_string('_chemical_formula_structural')
    if not formula:
        formula = ' '.join(f'{name}{amount / z:g}' if amount != z else name for name, amount in composition.items())
    name = cif_string('_pd_phase_name') or cif_string('_chemical_name_common') or path.stem
    name = re.sub(r'\s*\[[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\]\s*$', '', name).strip() or path.stem
    phase = dict(name=name, enabled=True, mode='rietveld',
                 spacegroup=group.xhm(), crystal_system=group.crystal_system_str(), Z=int(z), formula=formula,
                 cell_mass=float(mass), scale=1.0, scale_sigma=None, weight_fraction=None, weight_sigma=None,
                 cell=dict(zip(_CELL_KEYS, map(float, structure.cell.parameters))), cell_sigma={}, refine_cell=True,
                 profile=dict(x=0.02, y=0.0, u_extra=0.0), refine_profile=True,
                 march_dollase=dict(enabled=False, hkl=[0, 0, 1], ratio=1.0), atoms=atoms, warnings=warnings)
    if symops:
        phase['symops'] = list(symops)
    return phase


def default_project() -> dict:
    return dict(version=1, model_version=MODEL_VERSION, pattern_path=None, xmin=10.0, xmax=90.0, excluded_regions=[],
                weight_mode='auto', sampling_mode='auto',
                instrument=default_instrument(), refine_zero=True, refine_displacement=True,
                refine_instrument_uvw=False, background=dict(method='chebyshev', order=6, log_lambda=5.5, anchors=[]),
                phases=[], stage_cursor=0, history=[], last_result=None)


def demo_project() -> dict:
    demo = DEMO_DATA / 'rietveld'
    phase = load_cif_phase(demo / 'PbSO4-Wyckoff.cif')
    for atom in phase['atoms']:
        atom.update(refine_xyz=True, refine_uiso=True)
    phase['march_dollase']['enabled'] = True
    project = default_project()
    project.update(pattern_path=str(demo / 'PbSO4.csv'), xmax=150.0, instrument=read_instrument(demo / 'INST_XRY.PRM'),
                   refine_instrument_uvw=True, phases=[phase])
    # The measured scan spans 140 degrees and includes a slowly varying high-angle background.
    project['background']['order'] = 16
    return project


def _project_paths(project, convert):
    if project.get('pattern_path'):
        project['pattern_path'] = convert(project['pattern_path'])
    for phase in project['phases']:
        if phase.get('path'):
            phase['path'] = convert(phase['path'])


def save_project_file(project: dict, path) -> Path:
    path = Path(path).expanduser().resolve()
    document = deepcopy(project)

    def relative(value):
        source = Path(value).expanduser()
        try:
            return os.path.relpath(source, path.parent) if source.is_absolute() else str(source)
        except ValueError:  # Different Windows drives.
            return str(source)

    _project_paths(document, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + '\n')
    return path


def load_project_file(path) -> dict:
    path = Path(path).expanduser().resolve()
    loaded = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(loaded, dict) or loaded.get('version') != 1 or not isinstance(loaded.get('phases'), list):
        raise ValueError(f'{path.name}: unsupported Rietveld project format')
    project = default_project()
    project.update(loaded)
    for settings in ('instrument', 'background'):
        project[settings] = dict(default_project()[settings], **project[settings])

    def resolve(value):
        source = (path.parent / Path(value).expanduser()).resolve()
        if not source.exists():
            for candidate in (source, PureWindowsPath(value)):
                if tuple(part.lower() for part in candidate.parts[-3:-1]) == ('demo-data', 'xrefine'):
                    demo = DEMO_DATA / 'rietveld' / candidate.name
                    if demo.is_file():
                        return str(demo.resolve())
        return str(source)

    _project_paths(project, resolve)
    return project


def _regions(project):
    for region in project['excluded_regions']:
        if isinstance(region, dict):
            region = (region.get('xmin', region.get('start')), region.get('xmax', region.get('end')))
        yield sorted(map(float, region))


def _config_digest(project, has_explicit_sigma=False):
    instrument = {key: project['instrument'].get(key, default) for key, default in _LAB.items()
                  if key not in ('calibrated', 'warnings')}
    instrument.update({key: project['instrument'][key] for key in ('wavelength1', 'wavelength2', 'kalpha_ratio')})
    phases = []
    for _, phase in _enabled_phases(project):
        fields = ('id', 'mode', 'spacegroup', 'cell_mass', 'cell', 'profile', 'march_dollase', 'refine_cell', 'refine_profile')
        atoms = (*_XYZ, 'occ', 'uiso', 'symbol', 'refine_xyz', 'refine_uiso')
        phases.append(dict({key: phase[key] for key in fields}, symops=phase.get('symops', []),
                           atoms=[{key: atom.get(key) for key in atoms} for atom in phase['atoms']]))
    settings = default_project()
    fields = ('weight_mode', 'sampling_mode', 'refine_zero', 'refine_displacement', 'refine_instrument_uvw')
    data = dict({key: project.get(key, settings[key]) for key in fields}, xmin=float(project['xmin']),
                xmax=float(project['xmax']), excluded_regions=sorted(_regions(project)), instrument=instrument,
                background=dict(settings['background'], **project['background']), phases=phases)
    if data['weight_mode'] == 'auto':
        data['has_explicit_sigma'] = bool(has_explicit_sigma)
    return sha256(json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def is_last_result_fresh(project: dict, pattern: dict | None = None) -> bool:
    result = project.get('last_result')
    if not isinstance(result, dict) or result.get('model_version') != MODEL_VERSION:
        return False
    try:
        if pattern is None:
            pattern = read_pattern(project['pattern_path'])
        return (result.get('pattern_sha256') == pattern_fingerprint(pattern)
                and result.get('config_digest') == _config_digest(project, pattern.get('has_explicit_sigma', False)))
    except (OSError, KeyError, TypeError, ValueError):
        return False


class _Whittaker:
    """Cholesky of W + lambda D2.T D2, stored as three diagonals."""

    def __init__(self, weights, strength):
        n = len(weights)
        diag = weights.copy()
        diag[:-2] += strength
        diag[1:-1] += 4 * strength
        diag[2:] += strength
        lower = np.zeros(n)
        lower[1:-1] -= 2 * strength
        lower[2:] -= 2 * strength
        far = np.zeros(n)
        for i in range(n):
            if i >= 2:
                far[i] = strength / diag[i - 2]
            if i >= 1:
                lower[i] = (lower[i] - far[i] * lower[i - 1]) / diag[i - 1]
            diag[i] = math.sqrt(diag[i] - lower[i] ** 2 - far[i] ** 2)
        self.diag, self.lower, self.far = diag.tolist(), lower.tolist(), far.tolist()
        self.weights = weights

        # Selected inverse of the band matrix supplies the smoother's effective degrees of freedom.
        inverse_diag, first, second = ([0.0] * (n + 2) for _ in range(3))
        lower = np.r_[lower, 0.0, 0.0]
        far = np.r_[far, 0.0, 0.0]
        for i in range(n - 1, -1, -1):
            a, b = lower[i + 1] / diag[i], far[i + 2] / diag[i]
            first[i] = -a * inverse_diag[i + 1] - b * first[i + 1]
            second[i] = -a * first[i + 1] - b * inverse_diag[i + 2]
            inverse_diag[i] = diag[i] ** -2 - a * first[i] - b * second[i]
        self.degrees = float(weights @ inverse_diag[:n])

    def _solve(self, values):
        rhs = (self.weights * values).tolist()
        d, l, f = self.diag, self.lower, self.far
        for i in range(len(rhs)):
            rhs[i] = (rhs[i] - l[i] * rhs[i - 1] - f[i] * rhs[i - 2]) / d[i]
        rhs.extend((0.0, 0.0))
        for i in range(len(d) - 1, -1, -1):
            rhs[i] = (rhs[i] - (l[i + 1] * rhs[i + 1] if i + 1 < len(d) else 0.0)
                      - (f[i + 2] * rhs[i + 2] if i + 2 < len(d) else 0.0)) / d[i]
        return np.asarray(rhs[:-2])

    def solve(self, values):
        if values.ndim == 1:
            return self._solve(values)
        if values.shape[1] == 0:
            return values.copy()
        return np.column_stack([self._solve(column) for column in values.T])


class _Background:
    def __init__(self, x, active, sigma, settings):
        self.active = active
        self.weight = 1 / sigma[active]
        self.fixed = np.zeros(len(x))
        self._whittaker = None
        self._basis = None
        self._penalty = 0.0
        self.degrees = 0
        method = settings['method'].lower().replace(' ', '_')
        if method == 'chebyshev':
            order = max(0, min(int(settings['order']), 30, np.count_nonzero(active) - 1))
            xnorm = 2 * (x - x[0]) / (x[-1] - x[0]) - 1
            basis = np.polynomial.chebyshev.chebvander(xnorm, order)
            weighted = basis[active] * self.weight[:, None]
            # QR on the active angles is the shared projector for every linear solve.
            q, r = np.linalg.qr(weighted)
            if np.min(np.abs(np.diag(r))) > 1e-10 * np.max(abs(r)):
                self._basis = np.linalg.solve(r.T, basis.T).T
            else:
                u, singular, vt = np.linalg.svd(weighted, full_matrices=False)
                keep = singular > 1e-10 * singular[0]
                q = u[:, keep]
                self._basis = (basis @ vt[keep].T) / singular[keep]
            self._q = q
            self.degrees = q.shape[1]
        elif method in ('whittaker', 'whittaker_smoothing'):
            weights = np.zeros(len(x))
            weights[active] = self.weight**2
            scale = float(np.median(weights[active]))
            strength = 10**float(np.clip(settings['log_lambda'], -2, 12))
            self._whittaker = _Whittaker(weights / scale, strength)
            self._penalty = math.sqrt(scale * strength)
            self.degrees = self._whittaker.degrees
        elif method in ('anchors', 'manual', 'anchor_points'):
            anchors = settings['anchors']
            if isinstance(anchors, str):
                anchors = [tuple(map(float, re.split(r'[:,\s]+', row.strip())))
                           for row in re.split(r'[;\n]+', anchors) if row.strip()]
            points = sorted((float(item['x']), float(item['y'])) if isinstance(item, dict)
                            else tuple(map(float, item)) for item in anchors)
            if points:
                positions, counts = zip(*points)
                self.fixed = np.interp(x, positions, counts)
        elif method != 'none':
            raise ValueError(f'Unknown background method: {settings["method"]}')

    def fit(self, values):
        if self._whittaker is not None:
            return self._whittaker.solve(values)
        if self._basis is None:
            return np.zeros_like(values)
        weighted = values[self.active] * (self.weight[:, None] if values.ndim == 2 else self.weight)
        with np.errstate(divide='ignore', over='ignore', invalid='ignore'):
            return self._basis @ (self._q.T @ weighted)

    def project(self, values, fitted=None):
        if fitted is None:
            fitted = self.fit(values)
        weights = self.weight[:, None] if values.ndim == 2 else self.weight
        residual = (values - fitted)[self.active] * weights
        if self._penalty:
            residual = np.concatenate((residual, self._penalty * np.diff(fitted, n=2, axis=0)))
        return residual


def _nnls(design, target):
    """Lawson-Hanson active set on unit-norm columns, including rank-deficient designs."""
    norm = np.linalg.norm(design, axis=0)
    norm[norm == 0] = 1.0
    a = design / norm
    coefficients = np.zeros(a.shape[1])
    positive = np.zeros(a.shape[1], dtype=bool)
    gradient = a.T @ target
    tolerance = 1e-11 * max(np.linalg.norm(target), 1.0)
    for _ in range(3 * a.shape[1]):
        inactive = np.where(positive, -np.inf, gradient)
        selected = int(np.argmax(inactive))
        if inactive[selected] <= tolerance:
            break
        positive[selected] = True
        for _ in range(a.shape[1] + 1):
            trial = np.zeros_like(coefficients)
            trial[positive] = np.linalg.lstsq(a[:, positive], target, rcond=1e-10)[0]
            if np.all(trial[positive] > 0):
                coefficients = trial
                break
            negative = positive & (trial <= 0)
            movement = coefficients[negative] - trial[negative]
            fraction = np.min(np.divide(coefficients[negative], movement,
                                        out=np.zeros_like(movement), where=movement > 0))
            coefficients += fraction * (trial - coefficients)
            removed = positive & (coefficients <= tolerance)
            coefficients[removed] = 0
            positive[removed] = False
        gradient = a.T @ (target - a @ coefficients)
    return coefficients / norm


def _profile_widths(theta, instrument, profile):
    tangent = np.tan(theta)
    gaussian_squared = (8 * math.log(2)) * 1e-4 * ((instrument['u'] + profile['u_extra']) * tangent**2
                                                  + instrument['v'] * tangent + instrument['w'])
    # Phase X and Y represent sample broadening in degrees, whereas the instrument uses centidegrees.
    lorentzian = (0.01 * instrument.get('z', 0.0) + (0.01 * instrument['x'] + profile['x']) / np.cos(theta)
                  + (0.01 * instrument['y'] + profile['y']) * tangent)
    return gaussian_squared, lorentzian


def _tch_width(theta, instrument, profile):
    gaussian_squared, lorentzian = _profile_widths(theta, instrument, profile)
    g, l = np.sqrt(np.maximum(0.0, gaussian_squared)), np.maximum(0.0, lorentzian)
    h = np.maximum(0.001, (g**5 + 2.69269*g**4*l + 2.42843*g**3*l**2
                           + 4.47163*g**2*l**3 + 0.07842*g*l**4 + l**5)**0.2)
    ratio = l / h
    eta = np.clip(ratio * (1.36603 + ratio * (-0.47719 + 0.11116 * ratio)), 0, 1)
    return h, eta


_AXIAL_NODES, _AXIAL_WEIGHTS = np.polynomial.legendre.leggauss(8)
_AXIAL_NODES = (_AXIAL_NODES + 1) / 2
_BIN_NODES, _BIN_WEIGHTS = (values / 2 for values in np.polynomial.legendre.leggauss(5))


def _polarization(theta, instrument):
    p = instrument['polarization']
    cos_azimuth_sq = math.cos(math.radians(instrument.get('azimuth', 0.0)))**2
    perpendicular = p * cos_azimuth_sq + (1 - p) * (1 - cos_azimuth_sq)
    return perpendicular + (1 - perpendicular) * np.cos(2 * theta)**2


def _peak_window(theta, instrument, profile):
    widths, eta = _tch_width(theta, instrument, profile)
    angles = 2 * theta
    center = np.rad2deg(angles) + instrument['zero'] - instrument['displacement'] * np.cos(theta)
    sh_l = instrument['sh_l']
    if sh_l and len(theta):
        # Transform the equal-slit FCJ integral to axial slope, then remove the endpoint singularity.
        cosine = np.cos(angles)
        sine = np.sin(angles)
        maximum = sh_l * np.abs(cosine)
        limit = np.arcsin(np.minimum(1.0, maximum / np.maximum(sine, 1e-15)))
        clipped = np.divide(sine, maximum, out=np.ones_like(sine), where=maximum > sine)
        slopes = (sh_l * clipped[:, None] * _AXIAL_NODES * np.sinc(limit[:, None] * _AXIAL_NODES / np.pi)
                  / np.sinc(limit[:, None] / np.pi))
        observed = np.arccos(np.clip(cosine[:, None] * np.sqrt(1 + slopes**2), -1.0, 1.0))
        shifts = np.rad2deg(observed - angles[:, None])
        weights = _AXIAL_WEIGHTS * (1 - slopes / sh_l) / (1 + slopes**2)
        weights /= weights.sum(axis=1, keepdims=True)
    else:
        shifts = np.zeros((len(theta), 1))
        weights = np.ones_like(shifts)
    support = np.maximum(0.3, 24 * widths)
    left = center - support + shifts.min(axis=1)
    right = center + support + shifts.max(axis=1)
    return widths, eta, center, shifts, weights, support, left, right


def _bin_edges(x):
    steps = np.diff(x) / 2
    return np.r_[x[0] - steps[0], x[:-1] + steps, x[-1] + steps[-1]]


def _profile_density(delta, radius, lorentz, gaussian):
    square = delta**2
    density = np.zeros_like(square)
    # Skip the Gaussian tail below 1e-24 of its peak height.
    np.exp((-4 * math.log(2)) * square, out=density, where=square < 20)
    density *= gaussian
    density += lorentz / (1 + 4 * square)
    taper = abs(delta)
    np.subtract(radius, taper, out=taper)
    np.clip(taper, 0, 1, out=taper)
    density *= taper
    return density


def _bin_profile(low, high, radius, lorentz, gaussian):
    # Use a composite five-point rule if one detector bin spans multiple peak widths.
    left, right = np.maximum(low, -radius), np.minimum(high, radius)
    span = np.maximum(0.0, right - left)
    count = np.ceil(span).astype(int)
    bins = np.repeat(np.arange(len(span)), count)
    sub_width = (span / np.maximum(1, count))[bins]
    mid = left[bins] + (np.arange(len(bins)) - (np.cumsum(count) - count)[bins] + 0.5) * sub_width
    area = np.zeros(len(bins))
    for node, weight in zip(_BIN_NODES, _BIN_WEIGHTS):
        area += weight * _profile_density(mid + node * sub_width, radius[bins], lorentz[bins], gaussian[bins])
    integral = np.bincount(bins, weights=area * sub_width, minlength=len(span))
    return integral / (high - low)


@dataclass
class _PeakKernel:
    rows: np.ndarray
    reflections: np.ndarray
    values: np.ndarray
    n_points: int
    n_reflections: int

    def expand(self, intensity):
        return np.bincount(self.rows, weights=self.values * intensity[self.reflections], minlength=self.n_points)

    def integrate(self, signal):
        return np.bincount(self.reflections, weights=self.values * signal[self.rows], minlength=self.n_reflections)


def _kernel(x, theta, reflection, ratio, instrument, profile, n_reflections, sampling_mode='auto', edges=None):
    widths, eta, center, shifts, weights, support, left, right = _peak_window(theta, instrument, profile)
    if sampling_mode == 'point':
        start = np.searchsorted(x, left)
        stop = np.searchsorted(x, right, side='right')
    else:
        if edges is None:
            edges = _bin_edges(x)
        start = np.searchsorted(edges[1:], left)
        stop = np.searchsorted(edges[:-1], right, side='right')
    size = stop - start
    peaks = np.repeat(np.arange(len(theta)), size)
    if not len(peaks):
        return _PeakKernel(peaks, peaks, np.empty(0), len(x), n_reflections)
    rows = np.arange(len(peaks)) + (start - (np.cumsum(size) - size))[peaks]
    h = widths[peaks]
    scaled = (x[rows] - center[peaks]) / h
    radius = support / widths
    inner = radius - 1
    # The Gaussian tail at 23 FWHM is negligible. Integrate the tapered Lorentzian analytically.
    lorentz_area = (2 / np.pi) * (np.arctan(2 * inner) + radius * (np.arctan(2 * radius) - np.arctan(2 * inner))
                                  - 0.25 * np.log((1 + 4 * radius**2) / (1 + 4 * inner**2)))
    area = (1 - eta + eta * lorentz_area)[peaks]
    radius = radius[peaks]
    lorentz = eta[peaks] * (2 / np.pi)
    gaussian = (1 - eta[peaks]) * math.sqrt(4 * math.log(2) / np.pi)
    values = np.zeros_like(scaled)
    use_bins = np.empty(0, dtype=int)
    if sampling_mode != 'point':
        use_bins = np.flatnonzero((edges[rows + 1] - edges[rows] > 0.45 * h) | (sampling_mode == 'bin'))
    if len(use_bins):
        low = (edges[rows[use_bins]] - center[peaks[use_bins]]) / h[use_bins]
        high = (edges[rows[use_bins] + 1] - center[peaks[use_bins]]) / h[use_bins]
        bin_radius, bin_lorentz, bin_gaussian = (array[use_bins] for array in (radius, lorentz, gaussian))
        point_mask = np.ones(len(rows), dtype=bool)
        point_mask[use_bins] = False
        use_points = np.flatnonzero(point_mask)
        point_peaks = peaks[use_points]
        scaled, radius, lorentz, gaussian = (array[use_points] for array in (scaled, radius, lorentz, gaussian))
        bin_peaks = peaks[use_bins]
    else:
        point_peaks = peaks
    axial = (shifts / widths[:, None]).T.copy()
    axial_weights = weights.T.copy()
    for shift, weight in zip(axial, axial_weights):
        offset = shift[point_peaks] if len(axial) > 1 else 0.0
        density = _profile_density(scaled - offset, radius, lorentz, gaussian)
        if len(use_bins):
            bin_offset = shift[bin_peaks] if len(axial) > 1 else 0.0
            integrated = _bin_profile(low - bin_offset, high - bin_offset, bin_radius, bin_lorentz, bin_gaussian)
            values[use_points] += weight[point_peaks] * density
            values[use_bins] += weight[bin_peaks] * integrated
        else:
            values += weight[point_peaks] * density
    values *= ratio / (h * area)
    return _PeakKernel(rows, reflection[peaks], values, len(x), n_reflections)


@lru_cache(maxsize=256)
def _anomalous(element, wavelength):
    return gemmi.cromer_liberman(gemmi.Element(element).atomic_number, 12398.419843320026 / wavelength)


class _PhaseModel:
    def __init__(self, phase, x, instrument, allow_shift, sampling_mode='auto', edges=None):
        self.x = x
        self.sampling_mode = sampling_mode
        self.edges = _bin_edges(x) if edges is None and sampling_mode != 'point' else edges
        self.instrument_key = None
        self.lattice_key = None
        self.scattering_key = None
        self.primary = instrument['wavelength1']
        self.secondary = instrument['wavelength2']
        self.ratio = instrument['kalpha_ratio'] if self.secondary else 0.0
        self.group, operations, self.rotations, self.translations = _phase_symmetry(phase)
        cell = _cell(phase)
        min_wave = min(self.primary, self.secondary) if self.ratio else self.primary
        # A broad peak outside the fitted interval can still contribute through its retained tail.
        # The kernel prunes reflections against their actual angle-dependent support at each trial.
        dmin = min_wave / 2 * (0.91 if allow_shift else 1)
        limits = cell.get_hkl_limits(dmin)
        if math.prod(2 * n + 1 for n in limits) > 6_000_000:
            raise ValueError(f"Too many reflections for interactive refinement: {phase['name']}")
        self.hkls = gemmi.make_miller_array(cell, self.group, dmin)
        absent = operations.systematic_absences(self.hkls)
        self.hkls = self.hkls[~absent]
        reciprocal_ops = np.unique(self.rotations, axis=0)
        equivalent = np.einsum('ni,kij->nkj', self.hkls, reciprocal_ops)
        hkl = self.hkls[:, None, :]
        stabilizer = np.count_nonzero(np.all(equivalent == hkl, axis=2) | np.all(equivalent == -hkl, axis=2), axis=1)
        self.multiplicity = (2 * len(reciprocal_ops)) // stabilizer
        self.equivalent = equivalent
        self.orbits = [_site_orbit(np.asarray([a[k] for k in _XYZ]), self.rotations, self.translations)[1]
                       for a in phase['atoms']]

    def lattice(self, phase):
        key = tuple(phase['cell'][k] for k in _CELL_KEYS)
        if self.lattice_key != key:
            cell = _cell(phase)
            inverse_d2 = cell.calculate_1_d2_array(self.hkls)
            waves = ((self.primary, 1.0), (self.secondary, self.ratio)) if self.ratio else ((self.primary, 1.0),)
            lines = []
            for wavelength, weight in waves:
                sine = wavelength * np.sqrt(inverse_d2) / 2
                ids = np.flatnonzero(sine < 1)
                lines.append((ids, np.arcsin(sine[ids]), wavelength, weight))
            self.lattice_key = key
            self.lattice_result = cell, inverse_d2, lines
        return self.lattice_result

    def kernel(self, phase, instrument):
        _, _, lines = self.lattice(phase)
        profile = phase['profile']
        key = (self.lattice_key, instrument.get('z', 0.0),
               *(instrument[k] for k in ('zero', 'displacement', 'u', 'v', 'w', 'x', 'y', 'sh_l')),
               *(profile[k] for k in ('x', 'y', 'u_extra')))
        if self.instrument_key != key:
            self.kernel_result = tuple(_kernel(self.x, theta, ids, weight, instrument, profile, len(self.hkls),
                                               self.sampling_mode, self.edges)
                                       for ids, theta, _, weight in lines)
            self.instrument_key = key
        return self.kernel_result

    def scattering(self, phase):
        _, inverse_d2, lines = self.lattice(phase)
        atoms = phase['atoms']
        key = (self.lattice_key, tuple(tuple(a[k] for k in (*_XYZ, 'occ', 'uiso', 'symbol')) for a in atoms))
        if key != self.scattering_key:
            stol_sq = inverse_d2 * 0.25
            real = np.zeros((len(lines), len(self.hkls)), dtype=complex)
            anomalous = np.zeros_like(real)
            for atom, indices in zip(atoms, self.orbits):
                element, charge = _symbol(atom['symbol'])
                coefs, _ = _scattering_coefficients(element.name, charge)
                f0 = np.exp(-stol_sq[:, None] * coefs[4:8]) @ coefs[:4] + coefs[8]
                fractional = self.rotations[indices] @ [atom[k] for k in _XYZ] + self.translations[indices]
                angle = 2 * np.pi * np.einsum('ij,kj->ik', self.hkls, fractional)
                geometric = np.exp(1j * angle).sum(axis=1) * atom['occ'] * np.exp(-_DEBYE * atom['uiso'] * stol_sq)
                for i, (_, _, wavelength, _) in enumerate(lines):
                    fp, fpp = _anomalous(element.name, wavelength)
                    real[i] += (f0 + fp) * geometric
                    anomalous[i] += fpp * geometric
            # Averaging the Friedel pair cancels the cross term between f' and f''.
            self.scattering_result = abs(real)**2 + abs(anomalous)**2
            self.scattering_key = key
        return self.scattering_result

    def intensities(self, phase, instrument):
        cell, _, lines = self.lattice(phase)
        factors = self.scattering(phase)
        march = phase['march_dollase']
        preferred = 1.0
        if march['enabled']:
            axis = np.asarray(march['hkl'], dtype=float)
            reciprocal = np.asarray(cell.frac.mat.tolist())
            normal = axis @ reciprocal
            if not np.any(axis) or not np.isfinite(normal).all() or not 0 < march['ratio']:
                raise ValueError(f"Invalid March-Dollase parameters: {phase['name']}")
            reciprocal_vectors = self.equivalent @ reciprocal
            cosine_sq = np.einsum('ijk,k->ij', reciprocal_vectors, normal)**2
            cosine_sq /= np.sum(reciprocal_vectors**2, axis=2) * (normal @ normal)
            cosine_sq = np.clip(cosine_sq, 0.0, 1.0)
            r = march['ratio']
            preferred = np.mean((r*r * cosine_sq + (1 - cosine_sq) / r)**-1.5, axis=1)
        intensities = np.zeros_like(factors)
        weight = self.multiplicity * preferred
        for i, (ids, theta, _, _) in enumerate(lines):
            lp = _polarization(theta, instrument) / (np.sin(theta)**2 * np.cos(theta))
            intensities[i, ids] = factors[i, ids] * weight[ids] * lp
        return intensities

    def profile(self, phase, instrument, *, kernels=None, intensities=None):
        if kernels is None:
            kernels = self.kernel(phase, instrument)
        if intensities is None:
            intensities = self.intensities(phase, instrument)
        return sum(kernel.expand(intensity) for kernel, intensity in zip(kernels, intensities))


class _Cancelled(Exception):
    pass


def _check_cancel(token):
    if token is not None and token.cancelled:
        raise _Cancelled


@dataclass
class _Evaluation:
    calculated: np.ndarray
    background: np.ndarray
    residual: np.ndarray
    phases: dict
    scales: np.ndarray
    design: np.ndarray
    profiles: np.ndarray
    phase_state: dict
    extracted: dict
    n_extracted: int
    rwp: float


def _enabled_phases(project):
    # Keep linear and nonlinear solves in the same basis when the displayed phase order changes.
    return sorted(((i, p) for i, p in enumerate(project['phases']) if p['enabled']), key=lambda item: item[1]['id'])


class _Model:
    def __init__(self, project, pattern, *, allow_shift=False):
        if pattern is None:
            if not project.get('pattern_path'):
                raise ValueError('Load a powder pattern before evaluating the model')
            pattern = read_pattern(project['pattern_path'])
        x, y, sigma = (np.asarray(pattern[key], dtype=float) for key in ('x', 'y', 'sigma'))
        if (x.ndim != 1 or x.shape != y.shape or y.shape != sigma.shape or not np.all(np.diff(x) > 0)
                or not all(np.isfinite(v).all() for v in (x, y, sigma)) or np.any(sigma <= 0)):
            raise ValueError('Pattern requires increasing angles, finite counts and positive standard deviations')
        self.pattern_sha256 = pattern_fingerprint(pattern)
        weight_mode = project.get('weight_mode', 'auto')
        if weight_mode not in ('auto', 'poisson', 'unit'):
            raise ValueError(f'Unknown pattern weight mode: {weight_mode}')
        self.has_explicit_sigma = bool(pattern.get('has_explicit_sigma'))
        if weight_mode == 'unit':
            sigma = np.ones_like(y)
        elif weight_mode == 'poisson' or not self.has_explicit_sigma:
            sigma = np.sqrt(np.maximum(y, 1.0))
        sampling_mode = project.get('sampling_mode', 'auto')
        if sampling_mode not in ('auto', 'point', 'bin'):
            raise ValueError(f'Unknown pattern sampling mode: {sampling_mode}')
        xmin, xmax = float(project['xmin']), float(project['xmax'])
        selected = (x >= xmin) & (x <= xmax)
        self.x, self.y, self.sigma = x[selected], y[selected], sigma[selected]
        self.active = np.ones(len(self.x), dtype=bool)
        for lo, hi in _regions(project):
            self.active &= (self.x < lo) | (self.x > hi)
        self.n_active = int(np.count_nonzero(self.active))
        if self.n_active < 2 or not np.any(self.y[self.active]):
            raise ValueError('The fit interval needs at least two active points and nonzero observed counts')
        bins = _bin_edges(x) if sampling_mode != 'point' else None
        if bins is not None:
            first, last = np.flatnonzero(selected)[[0, -1]]
            bins = bins[first:last + 2]
        self.weights = np.zeros(len(self.x))
        self.weights[self.active] = self.sigma[self.active]**-2
        self.normalizer = float(np.linalg.norm(self.y[self.active] / self.sigma[self.active]))
        self.background = _Background(self.x, self.active, self.sigma, project['background'])
        self.target = self.y - self.background.fixed
        self.projected = self.background.project(self.target)
        self.models = {}
        self.rietveld, self.lebail = [], []
        instrument = project['instrument']
        _validate_instrument(instrument)
        for idx, phase in _enabled_phases(project):
            if any(project['phases'][other]['id'] == phase['id'] for other in self.models):
                raise ValueError('Enabled phases must have distinct IDs')
            if phase['mode'] not in ('rietveld', 'lebail'):
                raise ValueError(f"Unknown phase refinement mode: {phase['mode']}")
            self.models[idx] = _PhaseModel(phase, self.x, instrument, allow_shift, sampling_mode, bins)
            (self.rietveld if phase['mode'] == 'rietveld' else self.lebail).append(idx)
        self.profile_columns = {idx: j for j, idx in enumerate(self.rietveld)}

    def calculate(self, project, token=None, *, reuse=None, changed_phase=None, keep_kernel=False, keep_intensity=False):
        instrument = project['instrument']
        phases = project['phases']
        if changed_phase is None:
            profiles = np.empty((len(self.x), len(self.rietveld)))
            changed = self.rietveld
        else:
            profiles = reuse.profiles.copy()
            changed = (changed_phase,)
        phase_state = {}
        for idx in changed:
            _check_cancel(token)
            model, phase = self.models[idx], phases[idx]
            kernels = reuse.phase_state[idx][0] if keep_kernel else model.kernel(phase, instrument)
            intensities = reuse.phase_state[idx][1] if keep_intensity else model.intensities(phase, instrument)
            profiles[:, self.profile_columns[idx]] = model.profile(phase, instrument, kernels=kernels, intensities=intensities)
            if reuse is None and not self.lebail:
                phase_state[idx] = kernels, intensities
        design = self.background.project(profiles)
        extracted = {}
        le_profiles = {}
        projected = self.projected
        target = self.target
        le_total = 0.0
        n_extracted = 0
        if self.lebail:
            kernels, seeds, seed_profiles = {}, {}, []
            for idx in self.lebail:
                _check_cancel(token)
                model = self.models[idx]
                kernels[idx] = model.kernel(phases[idx], instrument)
                seed = model.multiplicity.astype(float)
                seeds[idx] = seed
                seed_profiles.append(sum(kernel.expand(seed) for kernel in kernels[idx]))
            seed_design = self.background.project(np.column_stack(seed_profiles))
            initial = _nnls(np.column_stack((design, seed_design)), self.projected)[len(self.rietveld):]
            floor = max(1e-9, np.mean(np.abs(self.y[self.active])) * 1e-4)
            extracted = {idx: seeds[idx] * max(s, floor) for idx, s in zip(self.lebail, initial)}

            for _ in range(28):
                _check_cancel(token)
                le_profiles = {idx: sum(kernel.expand(extracted[idx]) for kernel in kernels[idx]) for idx in self.lebail}
                le_total = sum(le_profiles.values())
                target = self.target - le_total
                projected = self.projected - self.background.project(le_total)
                scales = _nnls(design, projected)
                remaining = target - profiles @ scales
                signal = self.target - (profiles @ scales + self.background.fit(remaining))
                positive = self.weights * np.maximum(0, signal)
                predicted = self.weights * (le_total - np.minimum(0, signal))
                change = 0.0
                for idx, kernels_for_phase in kernels.items():
                    numerator = sum(kernel.integrate(positive) for kernel in kernels_for_phase)
                    denominator = sum(kernel.integrate(predicted) for kernel in kernels_for_phase)
                    old = extracted[idx]
                    new = old * np.divide(numerator, denominator, out=np.zeros_like(old), where=denominator > 0)
                    change = max(change, np.linalg.norm(new - old) / max(np.linalg.norm(old), 1e-12))
                    extracted[idx] = new
                if change < 1e-5:
                    break
            le_profiles = {idx: sum(kernel.expand(extracted[idx]) for kernel in kernels[idx]) for idx in self.lebail}
            le_total = sum(le_profiles.values())
            target = self.target - le_total
            projected = self.projected - self.background.project(le_total)
            for idx, intensity in extracted.items():
                d = self.models[idx].lattice(phases[idx])[1]
                keep = intensity > 1e-7 * max(float(intensity.max(initial=0)), 1)
                n_extracted += len(np.unique(np.round(d[keep], 10)))

        scales = _nnls(design, projected)
        contribution = profiles * scales
        rietveld_total = contribution.sum(axis=1)
        remaining = target - rietveld_total
        fitted_background = self.background.fit(remaining)
        residual = self.background.project(remaining, fitted_background)
        background = fitted_background + self.background.fixed
        calculated = rietveld_total + le_total + background
        phase_profiles = {idx: contribution[:, j] for j, idx in enumerate(self.rietveld)}
        phase_profiles.update(le_profiles)
        rwp = 100 * float(np.linalg.norm(residual[:self.n_active])) / self.normalizer
        return _Evaluation(calculated, background, residual, phase_profiles, scales, design, profiles, phase_state,
                           extracted, n_extracted, rwp)

    def bragg(self, project, evaluation):
        instrument = project['instrument']
        records = []
        for idx, model in self.models.items():
            phase = project['phases'][idx]
            _, inv_d2, lines = model.lattice(phase)
            ids, theta, _, _ = lines[0]
            positions = np.rad2deg(2 * theta) + instrument['zero'] - instrument['displacement'] * np.cos(theta)
            intensity = evaluation.extracted.get(idx)
            if intensity is None:
                intensity = model.intensities(phase, instrument)[0]
            f2 = model.scattering(phase)[0] if idx in self.rietveld else np.zeros(len(model.hkls))
            limit = np.max(intensity, initial=0) * 1e-12
            for r, angle in zip(ids, positions):
                if self.x[0] <= angle <= self.x[-1] and (idx in self.lebail or intensity[r] > limit):
                    h, k, l = map(int, model.hkls[r])
                    records.append(dict(phase_id=phase['id'], phase=phase['name'], phase_name=phase['name'],
                                        h=h, k=k, l=l, hkl=[h, k, l], two_theta=float(angle),
                                        d=float(inv_d2[r]**-0.5), multiplicity=int(model.multiplicity[r]),
                                        f_squared=float(f2[r]), intensity=float(intensity[r])))
        return sorted(records, key=lambda row: row['two_theta'])

    def fractions(self, project, evaluation):
        # The unscaled powder profiles contain no 1 / V^2 factor.
        masses_volumes = np.array([project['phases'][i]['cell_mass'] * _cell(project['phases'][i]).volume
                                   for i in self.rietveld])
        amounts = masses_volumes * evaluation.scales
        total = np.sum(amounts)
        fractions = 100 * amounts / total if total > 0 else None
        return fractions, masses_volumes, total


@dataclass
class _Parameter:
    updates: tuple
    low: float
    high: float


def _get(obj, path):
    for key in path:
        obj = obj[key]
    return obj


def _phase_cell_groups(phase):
    system = phase['crystal_system']
    lengths = (('a',), ('b',), ('c',))
    if system == 'cubic':
        return (('a', 'b', 'c'),)
    if system == 'trigonal' and _spacegroup(phase['spacegroup']).ext == 'R':
        return (('a', 'b', 'c'), ('alpha', 'beta', 'gamma'))
    if system in ('trigonal', 'tetragonal', 'hexagonal'):
        return (('a', 'b'), ('c',))
    if system == 'monoclinic':
        axis = _spacegroup(phase['spacegroup']).monoclinic_unique_axis()
        return lengths + ((_CELL_KEYS[3 + 'abc'.index(axis)],),)
    if system == 'triclinic':
        return tuple((key,) for key in _CELL_KEYS)
    return lengths


def _parameters(project, original, stage):
    stages = [[] for _ in STAGES]

    def parameter(level, path, names, speed, low, high):
        base = _get(project, (*path, names[0]))
        updates = tuple(((*path, name), speed) for name in names)
        stages[level].append(_Parameter(updates, (low - base) / speed, (high - base) / speed))

    enabled = _enabled_phases(project)
    if not enabled or stage < 1:
        return stages
    if project['refine_zero']:
        parameter(1, ('instrument',), ('zero',), 0.035, -1.25, 1.25)
    if project['refine_displacement']:
        parameter(1, ('instrument',), ('displacement',), 0.045, -1.25, 1.25)
    uvw = project['refine_instrument_uvw']
    if stage >= 2 and uvw:
        for key, step, lo, hi in (('u', 12, -1000, 6000), ('v', 12, -1500, 2500), ('w', 10, 1e-5, 1800),
                                  ('sh_l', 0.02, 0, 0.22)):
            parameter(2, ('instrument',), (key,), step, lo, hi)
    profile_phases = [i for i, phase in enabled if phase['refine_profile']]
    contrasts = uvw and len(profile_phases) == len(enabled)
    if stage >= 2 and contrasts:
        # The instrument U carries the shared change. Helmert contrasts span the zero-sum phase changes.
        for n in range(1, len(profile_phases)):
            speed = 12 / math.sqrt(n * (n + 1))
            updates = tuple((('phases', i, 'profile', 'u_extra'), speed * (1 if j < n else -n))
                            for j, i in enumerate(profile_phases[:n + 1]))
            stages[2].append(_Parameter(updates, -4000 / 12, 4000 / 12))
    for i, phase in enabled:
        path = ('phases', i)
        if phase['refine_cell']:
            for names in _phase_cell_groups(phase):
                key = names[0]
                start = original['phases'][i]['cell'][key]
                speed = 0.003 * start if len(key) == 1 else 0.3
                parameter(1, (*path, 'cell'), names, speed, 0.920001 * start, 1.079999 * start)
        if stage >= 2 and phase['refine_profile']:
            for key in ('x', 'y'):
                parameter(2, (*path, 'profile'), (key,), 0.04, 0, 4.0)
            if not contrasts:
                lo = -4000 if uvw or phase['profile']['u_extra'] < 0 else 0
                parameter(2, (*path, 'profile'), ('u_extra',), 12, lo, 4000)
        if phase['mode'] == 'lebail':
            continue
        if stage >= 3 and phase['march_dollase']['enabled']:
            parameter(3, (*path, 'march_dollase'), ('ratio',), 0.12, 0.25, 4.0)
        if stage >= 4:
            _, _, rotations, translations = _phase_symmetry(phase)
            for j, atom in enumerate(phase['atoms']):
                atom_path = (*path, 'atoms', j)
                if atom['refine_xyz']:
                    _, basis = _site_constraint(np.asarray([atom[k] for k in _XYZ]), rotations, translations)
                    for direction in basis.T:
                        updates = tuple(((*atom_path, key), 0.012 * float(value))
                                        for key, value in zip(_XYZ, direction) if abs(value) > 1e-8)
                        stages[4].append(_Parameter(updates, -6.0, 6.0))
                if stage >= 5 and atom['refine_uiso']:
                    parameter(5, atom_path, ('uiso',), 0.012, 0.0001, 0.15)
    return stages


def _candidate(base, parameters, delta):
    project = base.copy()
    copies = {(): project}
    for parameter, value in zip(parameters, delta):
        if value:
            for path, multiplier in parameter.updates:
                target = project
                for i, key in enumerate(path[:-1], 1):
                    branch = path[:i]
                    if branch not in copies:
                        copies[branch] = target[key].copy()
                        target[key] = copies[branch]
                    target = copies[branch]
                key = path[-1]
                updated = target[key] + float(value) * multiplier
                target[key] = min(0.15, max(0.0001, updated)) if key == 'uiso' else updated
    return project


def _admissible(project, original, model, *, allow_bad_variance=False):
    instrument = project['instrument']
    for idx, phase_model in model.models.items():
        phase = project['phases'][idx]
        old = original['phases'][idx]
        if any(abs(phase['cell'][k] / old['cell'][k] - 1) >= 0.08 for k in _CELL_KEYS):
            return False
        try:
            _, _, lines = phase_model.lattice(phase)
        except ValueError:
            return False
        for _, theta, _, _ in lines:
            *_, left, right = _peak_window(theta, instrument, phase['profile'])
            domain = phase_model.edges if phase_model.edges is not None else model.x
            theta = theta[(left <= domain[-1]) & (right >= domain[0])]
            if len(theta):
                # Test the vertex as well as the measured reflections for a Caglioti polynomial.
                u = instrument['u'] + phase['profile']['u_extra']
                tangent = -instrument['v'] / (2 * u) if u > 0 else 0
                if np.tan(theta.min()) < tangent < np.tan(theta.max()):
                    theta = np.append(theta, np.arctan(tangent))
                gaussian, lorentzian = _profile_widths(theta, instrument, phase['profile'])
                if (not allow_bad_variance and np.any(gaussian < -1e-12)) or np.any(lorentzian < -1e-12):
                    return False
        for atom, previous in zip(phase['atoms'], old['atoms']):
            lo, hi = (0.0001, 0.15) if atom.get('refine_uiso') else (0.0, 0.25)
            if not lo <= atom['uiso'] <= hi:
                return False
            if any(atom[key] != previous[key] for key in _XYZ):
                xyz = np.asarray([atom[key] for key in _XYZ])
                orbit, _ = _site_orbit(xyz, phase_model.rotations, phase_model.translations)
                if len(orbit) != atom['multiplicity']:
                    return False
    return True


def _jacobian(model, base, parameters, delta, fit, token=None, collect=False, *, reuse_profiles=True):
    jacobian = np.zeros((len(fit.residual), len(parameters)))
    scale_grad = np.zeros((len(fit.scales), len(parameters))) if collect else None
    wt, _, _ = model.fractions(_candidate(base, parameters, delta), fit) if collect else (None, None, None)
    wt_grad = np.zeros((len(wt), len(parameters))) if wt is not None else None
    for j, parameter in enumerate(parameters):
        _check_cancel(token)
        step = min(0.001, parameter.high - delta[j])
        if step < 0.0001:
            step = -min(0.001, delta[j] - parameter.low)
        if abs(step) < 1e-8:
            continue
        shifted = delta.copy()
        shifted[j] += step
        candidate = _candidate(base, parameters, shifted)
        try:
            if reuse_profiles and fit.phase_state:
                paths = [path for path, _ in parameter.updates]
                first = paths[0][:2]
                local = (first[0] == 'phases' and first[1] in model.profile_columns
                         and all(path[:2] == first for path in paths))
                changed = first[1] if local else None
                keep_kernel = all(path[0] == 'phases' and path[2] in ('atoms', 'march_dollase') for path in paths)
                keep_intensity = all((path[0] == 'phases' and path[2] == 'profile') or
                                     (path[0] == 'instrument' and path[1] in ('zero', 'displacement', 'u', 'v', 'w', 'sh_l'))
                                     for path in paths)
                evaluation = model.calculate(candidate, token, reuse=fit, changed_phase=changed, keep_kernel=keep_kernel,
                                             keep_intensity=keep_intensity)
            else:
                evaluation = model.calculate(candidate, token)
        except ValueError:
            continue
        jacobian[:, j] = (evaluation.residual - fit.residual) / step
        if collect:
            scale_grad[:, j] = (evaluation.scales - fit.scales) / step
            fractions, _, _ = model.fractions(candidate, evaluation)
            if wt_grad is not None and fractions is not None:
                wt_grad[:, j] = (fractions - wt) / step
    return jacobian, scale_grad, wt_grad


def _optimize(model, base, original, fit, parameters, max_cycles, token, progress):
    delta = np.zeros(len(parameters))
    lower, upper = (np.asarray([getattr(p, bound) for p in parameters]) for bound in ('low', 'high'))
    best, best_fit = base, fit
    damping = 0.01
    cycles = 0
    rel_drop = 0.0
    variance = np.array([any(path[-1] in ('u', 'v', 'w', 'u_extra') for path, _ in p.updates) for p in parameters])
    for cycle in range(max_cycles):
        progress(cycle / max_cycles)
        _check_cancel(token)
        jacobian, _, _ = _jacobian(model, base, parameters, delta, fit, token)
        hessian = jacobian.T @ jacobian
        gradient = jacobian.T @ fit.residual
        diagonal = np.maximum(np.diag(hessian), 1e-10)
        free = ~(((delta <= lower + 1e-9) & (gradient >= 0)) | ((delta >= upper - 1e-9) & (gradient <= 0)))
        if not np.any(free):
            break
        cost = float(fit.residual @ fit.residual)
        accepted = False
        cycles = cycle + 1
        rel_drop = 0.0
        retry = np.any(free & variance) and np.any(free & ~variance)
        initial_damping = damping
        for active in (free, free & ~variance) if retry else (free,):
            reduced = hessian[np.ix_(active, active)]
            diag = np.diag(diagonal[active])
            damping = initial_damping
            only_variance_blocked = retry
            blocked = False
            for _ in range(9):
                _check_cancel(token)
                movement = np.linalg.solve(reduced + damping * diag, -gradient[active])
                next_delta = delta.copy()
                next_delta[active] += movement / max(1.0, np.max(abs(movement)) / 3)
                next_delta = np.clip(next_delta, lower, upper)
                if np.max(abs(next_delta - delta)) < 1e-6:
                    break
                candidate = _candidate(base, parameters, next_delta)
                if _admissible(candidate, original, model):
                    only_variance_blocked = False
                    trial = model.calculate(candidate, token)
                    trial_cost = float(trial.residual @ trial.residual)
                    if trial_cost < cost:
                        delta, fit = next_delta, trial
                        rel_drop = (cost - trial_cost) / cost
                        damping = max(1e-7, damping / 3)
                        accepted = True
                        if fit.rwp < best_fit.rwp - 1e-9:
                            best, best_fit = candidate, fit
                        break
                elif only_variance_blocked:
                    only_variance_blocked = _admissible(candidate, original, model, allow_bad_variance=True)
                    blocked = True
                damping *= 5
            if accepted or not (blocked and only_variance_blocked):
                break
        if not accepted or rel_drop < max(1e-9 / cost, 2e-7):
            break
    return best, best_fit, cycles, cycles == max_cycles and max_cycles > 0, rel_drop


def _covariance(design):
    norm = np.linalg.norm(design, axis=0)
    norm[norm == 0] = 1
    _, singular, vt = np.linalg.svd(design / norm, full_matrices=False)
    keep = singular > 1e-8 * singular.max(initial=0.0)
    directions = vt[keep]
    basis = directions / (singular[keep, None] * norm)
    return basis.T @ basis, directions, norm


def _enrich(project, model, evaluation, parameters=(), token=None):
    active_scales = evaluation.scales > 0
    scale_cov = np.zeros((len(active_scales), len(active_scales)))
    linear_cov, linear_directions, _ = _covariance(evaluation.design[:, active_scales])
    scale_cov[np.ix_(active_scales, active_scales)] = linear_cov
    linear_rank = len(linear_directions)
    if not np.all(active_scales):
        _, linear_directions, _ = _covariance(evaluation.design)
    identifiable = active_scales & (np.sum(linear_directions**2, axis=0) > 1 - 1e-10)
    fractions, masses_volumes, total = model.fractions(project, evaluation)
    wt_cov = None
    if fractions is not None:
        sensitivity = (np.eye(len(fractions)) - fractions[:, None] / 100) * masses_volumes[None, :] * (100 / total)
        wt_cov = sensitivity @ scale_cov @ sensitivity.T
    nonlinear_rank, errors = 0, {}
    if parameters:
        jacobian, scale_grad, wt_grad = _jacobian(model, project, parameters, np.zeros(len(parameters)), evaluation,
                                                 token, collect=True)
        covariance, directions, norm = _covariance(jacobian)
        nonlinear_rank = len(directions)
        scale_cov += scale_grad @ covariance @ scale_grad.T
        if wt_cov is not None:
            wt_cov += wt_grad @ covariance @ wt_grad.T
        gradients = {}
        for j, parameter in enumerate(parameters):
            for path, speed in parameter.updates:
                gradients.setdefault(path, np.zeros(len(parameters)))[j] = speed
        for path, gradient in gradients.items():
            normalized = gradient / norm
            missing = normalized - (normalized @ directions.T) @ directions
            if np.linalg.norm(missing) <= 1e-7 * np.linalg.norm(normalized):
                errors[path] = float(gradient @ covariance @ gradient)

    n = model.n_active
    free = model.background.degrees + linear_rank + evaluation.n_extracted + nonlinear_rank
    dof = n - free
    rexp = 100 * math.sqrt(dof) / model.normalizer if dof > 0 else None
    gof = evaluation.rwp / rexp if rexp else None
    residual = model.y - evaluation.calculated
    metrics = dict(rwp=evaluation.rwp,
                   rp=float(100 * abs(residual[model.active]).sum() / abs(model.y[model.active]).sum()),
                   rexp=rexp, gof=gof, chi2=gof**2 if gof is not None else None, n_points=n, n_parameters=free)

    def sigma(variance):
        return math.sqrt(max(variance, 0)) * gof if gof is not None else None

    qpa = {}
    for j, idx in enumerate(model.rietveld):
        phase = project['phases'][idx]
        wt = float(fractions[j]) if fractions is not None else None
        wt_error = sigma(wt_cov[j, j]) if wt_cov is not None and len(model.rietveld) > 1 and identifiable[j] else None
        qpa[phase['id']] = dict(phase_id=phase['id'], name=phase['name'], scale=float(evaluation.scales[j]),
                                scale_sigma=sigma(scale_cov[j, j]) if identifiable[j] else None,
                                wt_pct=wt, wt_sigma=wt_error)
    sizes, strains = {}, {}
    phase_profiles = {project['phases'][i]['id']: curve for i, curve in evaluation.phases.items()}
    wavelength = project['instrument']['wavelength1']
    for idx in model.models:
        phase = project['phases'][idx]
        x, y = phase['profile']['x'], phase['profile']['y']
        sizes[phase['id']] = 0.9 * wavelength / (10 * math.radians(x)) if x > 0 else None
        strains[phase['id']] = 25 * math.radians(y)
    result = dict(x=model.x, y_obs=model.y, y_calc=evaluation.calculated, y_bkg=evaluation.background,
                  y_diff=residual, sigma=model.sigma, weight=model.weights, active_mask=model.active,
                  pattern_sha256=model.pattern_sha256, has_explicit_sigma=model.has_explicit_sigma,
                  phase_profiles=phase_profiles,
                  bragg=model.bragg(project, evaluation), metrics=metrics, qpa=qpa,
                  crystallite_nm=sizes, microstrain_pct=strains)
    return result, {p: sigma(v) for p, v in errors.items()}


def evaluate_model(project: dict, pattern: dict | None = None) -> dict:
    model = _Model(project, pattern)
    return _enrich(project, model, model.calculate(project))[0]


def _update_results(project, result, errors):
    for i, phase in enumerate(project['phases']):
        row = result['qpa'].get(phase['id'], {})
        if row:
            phase['scale'] = row['scale']
        phase.update(scale_sigma=row.get('scale_sigma'), weight_fraction=row.get('wt_pct'), weight_sigma=row.get('wt_sigma'))
        phase['cell_sigma'] = {key: errors[('phases', i, 'cell', key)] for key in _CELL_KEYS
                               if ('phases', i, 'cell', key) in errors and errors[('phases', i, 'cell', key)] is not None}
        for j, atom in enumerate(phase['atoms']):
            atom['sigma'] = {key: errors[('phases', i, 'atoms', j, key)] for key in (*_XYZ, 'uiso')
                             if ('phases', i, 'atoms', j, key) in errors
                             and errors[('phases', i, 'atoms', j, key)] is not None}
    project['model_version'] = MODEL_VERSION
    project['last_result'] = dict(model_version=MODEL_VERSION, pattern_sha256=result['pattern_sha256'],
                                  config_digest=_config_digest(project, result.get('has_explicit_sigma', False)),
                                  metrics=result['metrics'], qpa=result['qpa'])


def run_refinement(project: dict, pattern: dict | None = None, mode: str = 'auto', max_cycles: int = 25,
                   token=None) -> tuple[dict, dict]:
    if mode not in ('auto', 'step'):
        raise ValueError(f'Unknown refinement run mode: {mode}')
    max_cycles = max(0, int(max_cycles))
    best = deepcopy(project)
    model = _Model(best, pattern, allow_shift=True)
    fit = model.calculate(best)
    cursor = min(len(STAGES), max(0, int(best['stage_cursor'])))
    stages = list(range(len(STAGES))) if mode == 'auto' else [cursor]
    levels = {stage: i for i, (stage, _) in enumerate(STAGES)}
    levels['Joint'] = len(STAGES) - 1
    last_accepted = max((levels.get(row['stage'], 0) for row in best['history'] if row['accepted']), default=0)
    continuation = False
    primary_stages = len(stages)
    stage_text = ''

    def progress(fraction):
        if token is None:
            return
        if mode == 'step':
            percent = 100 * fraction
        elif i < primary_stages:
            percent = 90 * (i + fraction) / primary_stages
        else:
            percent = 90 + 5 * (i - primary_stages + fraction)
        token.progress(percent, stage_text)

    try:
        for i, stage in enumerate(stages):
            group = min(stage, len(STAGES) - 1)
            name, title = STAGES[group] if stage < len(STAGES) else ('Joint', 'Joint Refinement')
            stage_text = f'{name} {title}'
            _check_cancel(token)
            progress(0)
            _check_cancel(token)
            by_stage = _parameters(best, project, group)
            parameters = [p for fields in by_stage for p in fields]
            has_new = bool(by_stage[group]) if stage < len(STAGES) else bool(parameters)
            before = fit.rwp
            cycles, hit_limit, rel_drop = 0, False, 0.0
            if stage == 0:
                status = 'accepted'
                reason = 'Scale and background fitted'
                last_accepted = 0
            elif not has_new or not max_cycles:
                status = 'skipped'
                reason = 'No selected parameters' if not has_new else 'No refinement cycles requested'
            else:
                candidate, trial, cycles, hit_limit, rel_drop = _optimize(
                    model, best, project, fit, parameters, max_cycles, token, progress)
                _check_cancel(token)
                status = 'accepted' if trial.rwp < fit.rwp - 1e-9 else 'rejected'
                reason = 'Rwp improved' if status == 'accepted' else 'No improvement within the physical limits'
                if status == 'accepted':
                    best, fit, last_accepted = candidate, trial, group
            if status != 'rejected':
                best['stage_cursor'] = min(len(STAGES), max(best['stage_cursor'], stage + 1))
            best['history'].append(dict(stage=name, name=title, status=status, accepted=status == 'accepted',
                                        before_rwp=before, after_rwp=fit.rwp, reason=reason, cycles=cycles,
                                        hit_limit=hit_limit, rel_drop=rel_drop))
            still_improving = status == 'accepted' and hit_limit and rel_drop >= 2e-7
            continuation = (continuation or still_improving) if i < primary_stages else still_improving
            if mode == 'auto' and i == len(stages) - 1 and continuation and len(stages) < primary_stages + 2:
                stages.append(len(STAGES))
    except _Cancelled:
        pass
    # Complete covariance for the same accepted parameter/fit checkpoint even if Stop was requested.
    parameters = [p for fields in _parameters(best, project, last_accepted) for p in fields]
    result, errors = _enrich(best, model, fit, parameters)
    _update_results(best, result, errors)
    if token is not None and not token.cancelled:
        token.progress(100, stage_text)
    return best, result


def summarize_fit_quality(project: dict, eval_result: dict | None) -> dict:
    if eval_result is None:
        return dict(level='idle', summary_key='等待导入数据', advice_key='', hit_limit_stages=[], zero_shift_large=False)

    rwp = float(eval_result['metrics']['rwp'])
    history = project.get('history', [])
    hit_limit_stages = [item['stage'] for item in history if item.get('hit_limit')]
    instrument = project.get('instrument') or {}
    zero_shift = abs(float(instrument.get('zero_shift', instrument.get('zero', 0.0)) or 0.0))
    zero_shift_large = zero_shift >= 0.25
    calibrated = bool(instrument.get('calibrated', False))

    if rwp < 6.0:
        level, summary_key = 'excellent', '拟合优秀'
    elif rwp < 10.0:
        level, summary_key = 'good', '拟合良好'
    elif rwp < 18.0:
        level, summary_key = 'fair', '拟合一般'
    else:
        level, summary_key = 'poor', '偏差较大'

    if not history:
        advice_key = '点击「开始精修」执行分阶段自动拟合。'
    elif hit_limit_stages:
        advice_key = '部分阶段达到最大迭代步数，可点击「单步阶段」继续收敛。'
    elif zero_shift_large:
        advice_key = '零点偏移偏大，请核对仪器波长或样品高度位移。'
    elif not calibrated and rwp >= 10.0:
        advice_key = '当前未加载 .instprm 仪器参数，导入标定文件可改善峰形。'
    elif rwp >= 18.0:
        advice_key = '建议检查物相 CIF 是否缺失杂质相、或调整背景阶数与排除区间。'
    else:
        advice_key = '收敛稳定，可导出精修图、CIF 与定量结果表。'

    return dict(level=level, summary_key=summary_key, advice_key=advice_key, hit_limit_stages=hit_limit_stages,
                zero_shift_large=zero_shift_large)


def make_rietveld_figure(project: dict, eval_result: dict, fig=None, subtract_bkg: bool = False,
                         show_phase_curves: bool = False, zoom_range: tuple[float, float] | None = None,
                         title: str = '', width_cm: float = 18.0, height_cm: float = 11.5,
                         font_size: float = 10.0) -> Figure:
    size = (width_cm / 2.54, height_cm / 2.54)
    if not all(np.isfinite(value) and value > 0 for value in (*size, font_size)):
        raise ValueError('Figure dimensions and font size must be finite and positive')
    if fig is None:
        fig = Figure(figsize=size)
    else:
        fig.clear(keep_observers=True)
        fig.set_size_inches(*size, forward=False)

    x = eval_result['x']
    phases = [p for p in project['phases'] if p['enabled']]
    layout = fig.add_gridspec(3, 1, height_ratios=(5, max(0.34, 0.26 * len(phases)), 1.3), hspace=0.08)
    main = fig.add_subplot(layout[0])
    ticks = fig.add_subplot(layout[1], sharex=main)
    diff = fig.add_subplot(layout[2], sharex=main)
    background = eval_result['y_bkg']
    baseline = background if subtract_bkg else 0
    main.plot(x, eval_result['y_obs'] - baseline, linestyle='none', marker='o', markersize=2.5,
              markeredgewidth=0.6, markeredgecolor='#25436d', markerfacecolor='none', label='Observed')
    main.plot(x, eval_result['y_calc'] - baseline, color='#b93c41', linewidth=1.05, label='Calculated')
    main.plot(x, background - baseline, color='#63717e', ls='--', lw=0.8, label='Background')
    observed_info = eval_result['metrics']
    info = [f'$R_{{wp}}$ {observed_info["rwp"]:.2f}%']
    if observed_info['chi2'] is not None:
        info.append(f'$\\chi^2$ {observed_info["chi2"]:.2f}')
    palette = ('#237b6b', '#714dad', '#b16c21', '#2b6599', '#ad3c72', '#6a7623')
    for j, phase in enumerate(phases):
        phase_id = phase['id']
        short_name = phase['name'] if len(phase['name']) <= 18 else phase['name'][:17] + '…'
        color = palette[j % len(palette)]
        y = len(phases) - 1 - j
        bragg = [r['two_theta'] for r in eval_result['bragg'] if r['phase_id'] == phase_id]
        ticks.vlines(bragg, y - 0.32, y + 0.32, color=color, linewidth=0.65)
        ticks.text(1.012, y, short_name, transform=ticks.get_yaxis_transform(), va='center',
                   color=color, fontsize=max(6, 0.75 * font_size))
        if show_phase_curves:
            curve = eval_result['phase_profiles'].get(phase_id)
            if curve is not None:
                main.plot(x, curve + (background - baseline), color=color, linewidth=0.7, alpha=0.85,
                          label=short_name)
        weight = eval_result['qpa'].get(phase_id, {}).get('wt_pct')
        if weight is not None:
            info.append(f'{short_name} {weight:.1f} wt%')

    ylo, yhi = main.get_ylim()
    if len(phases) > 1 or show_phase_curves:
        main.set_ylim(ylo, yhi + 0.14 * max(1.0, yhi - ylo))
    main.legend(loc='upper left', frameon=False, fontsize=0.8 * font_size, markerscale=1.4)
    main.text(0.985, 0.965, '\n'.join(info), transform=main.transAxes, ha='right', va='top',
              fontsize=0.86 * font_size, linespacing=1.35,
              bbox=dict(boxstyle='round,pad=0.45,rounding_size=0.12', facecolor='white', edgecolor='#d4d4cf',
                        linewidth=0.75, alpha=0.92))
    if title:
        main.set_title(title, fontsize=1.15 * font_size)
    main.set_ylabel('Intensity (counts)', fontsize=font_size)
    diff.plot(x, eval_result['y_diff'], color='#3c627f', lw=0.8)
    diff.axhline(0, color='#63717e', ls='--', lw=0.65, alpha=0.65)
    diff.set_ylabel('Difference', fontsize=0.86 * font_size)
    diff.set_xlabel(r'$2\theta$ (degrees)', fontsize=font_size)
    ticks.set_ylim(-0.5, max(0.5, len(phases) - 0.5))
    ticks.set_axis_off()
    for ax in (main, diff):
        for spine in ax.spines.values():
            spine.set_linewidth(0.8)
        ax.tick_params(axis='both', labelsize=0.86 * font_size, direction='in', width=0.7, length=3.2)
        for lo, hi in _regions(project):
            ax.axvspan(lo, hi, facecolor='#9aa3ad', edgecolor='none', alpha=0.12, linewidth=0, zorder=0)
    main.tick_params(axis='x', labelbottom=False)
    diff.set_xlim(*(zoom_range or (x[0], x[-1])))
    fig.subplots_adjust(left=0.13, right=0.82 if phases else 0.97, top=0.91 if title else 0.97, bottom=0.12)
    return fig


def _file_stem(text, default):
    return (re.sub(r'[^\w.-]+', '_', str(text)).strip('._') or default)[:100]


def _refined_cif_text(phase):
    group, operations, _, _ = _phase_symmetry(phase)
    document = gemmi.cif.Document()
    block = document.add_new_block(_file_stem(phase['name'], 'phase'))
    block.set_pair('_pd_phase_name', gemmi.cif.quote(phase['name']))
    if phase['formula']:
        block.set_pair('_chemical_formula_sum', gemmi.cif.quote(phase['formula']))
    block.set_pair('_cell_formula_units_Z', str(phase['Z']))
    for key in _CELL_KEYS:
        tag = f'_cell_{"length" if len(key) == 1 else "angle"}_{key}'
        block.set_pair(tag, str(phase['cell'][key]))
    block.set_pair('_cell_volume', str(_cell(phase).volume))
    block.set_pair('_space_group_IT_number', str(group.number))
    block.set_pair('_space_group_name_H-M_alt', gemmi.cif.quote(group.xhm()))
    loop = block.init_loop('_space_group_symop_', ['id', 'operation_xyz'])
    for i, operation in enumerate(operations, 1):
        loop.add_row([str(i), operation.triplet()])
    loop = block.init_loop('_atom_site_', ['label', 'type_symbol', 'fract_x', 'fract_y', 'fract_z', 'occupancy',
                                         'ADP_type', 'U_iso_or_equiv', 'symmetry_multiplicity'])
    for atom in phase['atoms']:
        loop.add_row([gemmi.cif.quote(atom['label']), atom.get('type_symbol', atom['symbol']),
                      *(str(atom[k]) for k in (*_XYZ, 'occ')),
                      'Uiso', str(atom['uiso']), str(atom['multiplicity'])])
    return document.as_string()


def export_refined_cif(phase: dict, out_path) -> Path:
    path = Path(out_path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, _refined_cif_text(phase))
    return path


def _csv_text(header, rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue()


def export_results_bundle(project: dict, eval_result: dict, out_dir, prefix: str = 'rietveld') -> list[str]:
    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    prefix = _file_stem(prefix, 'rietveld')
    metrics = eval_result['metrics']
    phases = [p for p in project['phases'] if p['enabled']]
    summary, parameters = [], []
    for phase in phases:
        phase_id, name = phase['id'], phase['name']
        row = eval_result['qpa'].get(phase_id, {})
        summary.append([phase_id, name, phase['mode'], row.get('scale'), row.get('scale_sigma'),
                        row.get('wt_pct'), row.get('wt_sigma'), eval_result['crystallite_nm'].get(phase_id),
                        eval_result['microstrain_pct'].get(phase_id), *metrics.values()])
        parameters.extend([phase_id, name, 'cell', '', '', key, phase['cell'][key], phase['cell_sigma'].get(key)]
                          for key in _CELL_KEYS)
        parameters.extend([phase_id, name, 'atom', atom['label'], atom['element'], key, atom[key], atom['sigma'].get(key)]
                          for atom in phase['atoms'] for key in (*_XYZ, 'occ', 'uiso'))
    if not summary:
        summary.append([None] * 9 + list(metrics.values()))
    reflection_fields = ('phase_id', 'phase', 'h', 'k', 'l', 'two_theta', 'd', 'multiplicity', 'f_squared', 'intensity')
    residual_columns = ('y_obs', 'y_calc', 'y_bkg', 'y_diff', 'sigma', 'weight')
    residual_values = [eval_result[key] for key in ('x', *residual_columns, 'active_mask')]
    if len({len(values) for values in residual_values}) != 1:
        raise ValueError('Pattern and residual columns must have the same length')
    tables = {
        'summary_phases': (('phase_id', 'phase', 'mode', 'scale', 'scale_sigma', 'wt_pct', 'wt_sigma',
                            'crystallite_nm', 'microstrain_pct', *metrics), summary),
        'cells_atoms': (('phase_id', 'phase', 'kind', 'site', 'element', 'parameter', 'value', 'sigma'), parameters),
        'pattern_residuals': (('2theta', *residual_columns, 'active'),
                              zip(*residual_values[:-1], np.asarray(residual_values[-1], dtype=int))),
        'bragg_reflections': (reflection_fields, ([row[k] for k in reflection_fields] for row in eval_result['bragg'])),
    }
    files = []
    with TemporaryDirectory(prefix=f'.{prefix}-', dir=out) as directory:
        staged = Path(directory)
        for name, (header, rows) in tables.items():
            path = staged / f'{prefix}_{name}.csv'
            atomic_write_text(path, _csv_text(header, rows), encoding='utf-8-sig')
            with path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.reader(stream, strict=True)
                if next(reader, None) != list(header) or any(len(row) != len(header) for row in reader):
                    raise ValueError(f'Invalid exported CSV: {path.name}')
            files.append(path)
        for i, phase in enumerate(phases, 1):
            path = staged / f'{prefix}_{i:02d}_{_file_stem(phase["name"], "phase")}.cif'
            export_refined_cif(phase, path)
            gemmi.cif.read(str(path)).sole_block()
            files.append(path)
        manifest = staged / f'{prefix}_manifest.json'
        contents = [dict(name=path.name, sha256=sha256(path.read_bytes()).hexdigest()) for path in files]
        atomic_write_text(manifest, json.dumps(dict(model_version=MODEL_VERSION, files=contents), indent=2) + '\n')
        with _EXPORT_LOCK:
            _publish_bundle(out, staged, [*files, manifest])
    return [str(out / path.name) for path in files]


def _publish_bundle(out, staged, files):
    backup = staged / 'previous'
    backup.mkdir()
    saved = set()
    for path in files:
        target = out / path.name
        if target.exists() or target.is_symlink():
            shutil.copy2(target, backup / path.name, follow_symlinks=False)
            saved.add(target)
    published = []
    try:
        # The manifest is replaced last so readers can check the hashes against the committed batch.
        for path in files:
            target = out / path.name
            os.replace(path, target)
            published.append(target)
    except BaseException:
        for target in reversed(published):
            if target in saved:
                os.replace(backup / target.name, target)
            else:
                target.unlink()
        raise

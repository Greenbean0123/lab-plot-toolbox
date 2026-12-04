"""Periodic crystal geometry and supersampled Pillow ball-and-stick renders."""
from __future__ import annotations

import itertools
import math
from functools import lru_cache

import gemmi
import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

from .core import _XYZ, _cell, _phase_symmetry, _site_orbit


PRESET_VIEWS = ('iso', 'a', 'b', 'c', '111')
_ANGLES = ((32.0, 20.0, 0.0), (0.0, 0.0, 0.0), (90.0, 0.0, 0.0), (0.0, 90.0, 0.0),
           (45.0, math.degrees(math.asin(1 / math.sqrt(3))), 0.0))
_CORNERS = np.asarray(list(itertools.product((0, 1), repeat=3)))
_EDGES = [(i, j) for i in range(8) for j in range(i + 1, 8) if (i ^ j) in (1, 2, 4)]
# Jmol's CPK colors indexed by atomic number.
_CPK = ('ff1493 ffffff d9ffff cc80ff c2ff00 ffb5b5 909090 3050f8 ff0d0d 90e050 b3e3f5 ab5cf2 '
        '8aff00 bfa6a6 f0c8a0 ff8000 ffff30 1ff01f 80d1e3 8f40d4 3dff00 e6e6e6 bfc2c7 a6a6ab '
        '8a99c7 9c7ac7 e06633 f090a0 50d050 c88033 7d80b0 c28f8f 668f8f bd80e3 ffa100 a62929 '
        '5cb8d1 702eb0 00ff00 94ffff 94e0e0 73c2c9 54b5b5 3b9e9e 248f8f 0a7d8c 006985 c0c0c0 '
        'ffd98f a67573 668080 9e63b5 d47a00 940094 429eb0 57178f 00c900 70d4ff ffffc7 d9ffc7 '
        'c7ffc7 a3ffc7 8fffc7 61ffc7 45ffc7 30ffc7 1fffc7 00ff9c 00e675 00d452 00bf38 00ab24 '
        '4dc2ff 4da6ff 2194d6 267dab 266696 175487 d0d0e0 ffd123 b8b8d0 a6544d 575961 9e4fb5 '
        'ab5c00 754f45 428296 420066 007d00 70abfa 00baff 00a1ff 008fff 0080ff 006bff 545cf2 '
        '785ce3 8a4fe3 a136d4 b31fd4 b31fba b30da6 bd0d87 c70066 cc0059 d1004f d90045 e00038 '
        'e6002e eb0026').split()


def preset_angles(preset: str = 'iso', phase: dict | None = None,
                  scene: dict | None = None) -> tuple[float, float, float]:
    index = PRESET_VIEWS.index(preset)
    if not index or (phase is None and scene is None):
        return _ANGLES[index]
    axes = np.asarray(scene['axis_vectors'] if scene is not None else _cell(phase).orth.mat.tolist())
    if scene is None:
        axes = axes.T
    x, y, z = axes.sum(axis=0) if preset == '111' else axes[index - 1]
    return math.degrees(math.atan2(y, x)), math.degrees(math.atan2(z, math.hypot(x, y))), 0.0


def _wrap(coordinates):
    return np.remainder(np.round(np.remainder(coordinates, 1), 10), 1)


def _bond_key(i, j, shift):
    shift = tuple(round(float(n)) for n in shift)
    if i < j or (i == j and shift > (0, 0, 0)):
        return i, j, shift
    return j, i, tuple(-n for n in shift)


def _periodic_bonds(fractional, lattice, radii, scale):
    if not len(fractional) or not scale:
        return {}
    cutoff = scale * (radii[:, None] + radii[None, :])
    limits = np.ceil(cutoff.max() * np.linalg.norm(np.linalg.inv(lattice), axis=0)).astype(int)
    cartesian = fractional @ lattice
    deltas = cartesian[None, :, :] - cartesian[:, None, :]
    upper = np.triu(np.ones(cutoff.shape, dtype=bool), 1)
    diag = np.eye(len(fractional), dtype=bool)
    bonds = {}
    for shift in itertools.product(*(range(-n, n + 1) for n in limits)):
        allowed = upper | diag if shift > (0, 0, 0) else upper
        diff = deltas + np.array(shift) @ lattice
        square = np.einsum('ijk,ijk->ij', diff, diff)
        left, right = np.where(allowed & (square >= 0.6**2) & (square <= cutoff**2))
        for i, j, distance in zip(left, right, np.sqrt(square[left, right])):
            bonds[int(i), int(j), shift] = float(distance)
    return bonds


def _bond_geometry(bonds, fractional, source, labels, occupancies, rotations, translations):
    if not bonds:
        return []
    lookup = {(site, tuple(xyz)): i for i, (site, xyz) in enumerate(zip(source, fractional))}
    source = np.asarray(source)
    images, offsets = [], []
    for rotation, translation in zip(rotations, translations):
        moved = fractional @ rotation.T + translation
        folded = _wrap(moved)
        mapped = []
        for site, xyz in zip(source, folded):
            target = lookup.get((site, tuple(xyz)))
            if target is None:
                candidates = np.flatnonzero(source == site)
                delta = fractional[candidates] - xyz
                target = candidates[np.argmin(np.max(abs(delta - np.rint(delta)), axis=1))]
            mapped.append(target)
        images.append(mapped)
        offsets.append(np.rint(moved - fractional[mapped]).astype(int))
    images, offsets = np.asarray(images), np.asarray(offsets)
    remaining = set(bonds)
    table = []
    for i, j, shift in bonds:
        if (i, j, shift) not in remaining:
            continue
        shifts = rotations @ shift + offsets[:, j] - offsets[:, i]
        orbit = {_bond_key(a, b, delta) for a, b, delta in zip(images[:, i], images[:, j], shifts)} & remaining
        remaining.difference_update(orbit)
        a, b = sorted((i, j), key=labels.__getitem__)
        table.append(dict(site1=labels[a], site2=labels[b], count=len(orbit), distance_A=bonds[i, j, shift],
                          occ1=float(occupancies[a]), occ2=float(occupancies[b])))
    return sorted(table, key=lambda row: (row['site1'], row['site2'], row['distance_A']))


def _cooccupancy_groups(points):
    order = np.argsort(points[:, 0], kind='stable')
    sorted_points = points[order]
    stops = np.searchsorted(sorted_points[:, 0], sorted_points[:, 0] + 0.05)
    parent = list(range(len(points)))

    def root(i):
        while parent[i] != i:
            i = parent[i]
        return i

    for i in np.flatnonzero(stops > np.arange(len(points)) + 1):
        offset = sorted_points[i + 1:stops[i]] - sorted_points[i]
        for j in np.flatnonzero(np.einsum('ij,ij->i', offset, offset) < 0.05**2) + i + 1:
            parent[root(j)] = root(i)
    groups = {}
    for i, original in enumerate(order):
        groups.setdefault(root(i), []).append(int(original))
    return [tuple(sorted(group)) for group in groups.values() if len(group) > 1]


def build_crystal_scene(phase: dict, supercell: tuple[int, int, int] = (1, 1, 1),
                        bond_cutoff_scale: float = 1.22) -> dict:
    repeat = tuple(supercell)
    if len(repeat) != 3 or any(not isinstance(n, (int, np.integer)) or n < 1 for n in repeat):
        raise ValueError('Supercell requires three positive integer repeats')
    if not np.isfinite(bond_cutoff_scale) or bond_cutoff_scale < 0:
        raise ValueError('Bond cutoff scale must be finite and non-negative')
    cell = _cell(phase)
    lattice = np.asarray(cell.orth.mat.tolist()).T
    _, _, rotations, translations = _phase_symmetry(phase)

    fractional, sources = [], []
    for j, atom in enumerate(phase['atoms']):
        if atom['occ'] <= 0:
            continue
        xyz = np.asarray([atom[k] for k in _XYZ])
        orbit, _ = _site_orbit(xyz, rotations, translations)
        fractional.extend(_wrap(orbit))
        sources.extend([j] * len(orbit))
    fractional = np.asarray(fractional).reshape(-1, 3)
    asymmetric_atoms = [phase['atoms'][j] for j in sources]
    elements = [gemmi.Element(atom['element']) for atom in asymmetric_atoms]
    covalent = np.asarray([max(0.2, element.covalent_r) for element in elements])
    labels = [atom['label'] for atom in asymmetric_atoms]
    occupancies = np.asarray([atom['occ'] for atom in asymmetric_atoms], dtype=float)
    periodic_bonds = _periodic_bonds(fractional, lattice, covalent, bond_cutoff_scale)
    geometry = _bond_geometry(periodic_bonds, fractional, sources, labels, occupancies, rotations, translations)

    displayed, by_site, points, indices = {}, [[] for _ in fractional], [], []
    boundary = 0.02 + 1e-10
    for i, xyz in enumerate(fractional):
        shifts = [range(math.ceil(-boundary - f), math.floor(n + boundary - f) + 1) for f, n in zip(xyz, repeat)]
        for shift in itertools.product(*shifts):
            displayed[i, shift] = len(points)
            by_site[i].append(shift)
            points.append(xyz + shift)
            indices.append(i)
    indices = np.asarray(indices, dtype=int)
    bonds = []
    for i, j, offset in periodic_bonds:
        for shift in by_site[i]:
            target = tuple(a + b for a, b in zip(shift, offset))
            if (j, target) in displayed:
                bonds.append((displayed[i, shift], displayed[j, target]))
    corners = (_CORNERS * repeat) @ lattice
    colors = [f'#{_CPK[min(elements[i].atomic_number, len(_CPK) - 1)]}' for i in indices]
    points = np.asarray(points).reshape(-1, 3) @ lattice
    return dict(atoms_cart=points, elements=[elements[i].name for i in indices], labels=[labels[i] for i in indices],
                colors=colors, radii=np.clip(covalent[indices] * 0.33, 0.19, 0.66), occupancies=occupancies[indices],
                cooccupancy_groups=_cooccupancy_groups(points), bonds=bonds,
                box_edges=corners[np.asarray(_EDGES)], axis_vectors=lattice, geometry_table=geometry,
                formula=phase['formula'], spacegroup=phase['spacegroup'])


def _rotation(angles):
    yaw, pitch, roll = np.deg2rad(angles)
    depth = np.array([np.cos(yaw) * np.cos(pitch), np.sin(yaw) * np.cos(pitch), np.sin(pitch)])
    right = np.array([-np.sin(yaw), np.cos(yaw), 0])
    up = np.cross(depth, right)
    return np.column_stack((np.cos(roll) * right + np.sin(roll) * up,
                            -np.sin(roll) * right + np.cos(roll) * up, depth))


@lru_cache(maxsize=160)
def _sphere(colors, radius, highlights=True, sectors=()):
    y, x = np.ogrid[-radius:radius + 1, -radius:radius + 1]
    xx, yy = x / radius, y / radius
    square = xx**2 + yy**2
    z = np.sqrt(np.maximum(0.0, 1 - square))
    diffuse = np.maximum(0.0, -0.42 * xx - 0.5 * yy + 0.76 * z)
    if sectors:
        angle = (np.arctan2(yy, xx) / (2 * np.pi) + 0.25) % 1
        base = np.asarray([ImageColor.getrgb(color) for color in colors])[np.searchsorted(sectors, angle)]
    else:
        base = np.asarray(ImageColor.getrgb(colors))
    light = base * (0.34 + 0.65 * diffuse[..., None])
    if highlights:
        shine = np.maximum(0.0, -0.24 * xx - 0.29 * yy + 0.926 * z)**30
        light += 100 * shine[..., None]
    alpha = np.clip((1 - np.sqrt(square)) * radius + 0.5, 0, 1) * 255
    rgba = np.dstack((np.clip(light, 0, 255), alpha)).astype('uint8')
    return Image.fromarray(rgba)


@lru_cache(maxsize=8)
def _font(size):
    return ImageFont.load_default(size=size)


def _line(draw, p1, p2, color, width, dashed=False, dash_scale=1):
    if not dashed:
        draw.line([tuple(p1), tuple(p2)], fill=color, width=width)
        return
    length = float(np.linalg.norm(p2 - p1))
    if length > 0:
        direction = (p2 - p1) / length
        for start in range(0, int(length), max(1, round(15 * dash_scale))):
            draw.line([tuple(p1 + start * direction), tuple(p1 + min(start + 8 * dash_scale, length) * direction)],
                      fill=color, width=width)


def render_crystal_pil(scene: dict, size: tuple[int, int] = (640, 520),
                       angles: tuple[float, float, float] = (32.0, 20.0, 0.0), zoom: float = 1.0,
                       show_bonds: bool = True, show_cell: bool = True, show_labels: bool = False,
                       bg_color: str = '#ffffff', text_color: str = '#1f2328',
                       interactive: bool = False) -> Image.Image:
    w, h = map(int, size)
    if min(w, h) < 1 or not np.isfinite(zoom) or zoom <= 0 or not np.isfinite(angles).all():
        raise ValueError('Render size and zoom must be positive, and view angles must be finite')
    resolution = 0.5 if interactive else 2
    cw, ch = max(1, round(w * resolution)), max(1, round(h * resolution))
    pixels = resolution / 2
    image = Image.new('RGB', (cw, ch), bg_color)
    draw = ImageDraw.Draw(image)
    rotation = _rotation(angles)
    box = np.asarray(scene['box_edges'])
    center = box.reshape(-1, 3).mean(axis=0)
    scale = 0.42 * min(cw, ch) * zoom / (np.linalg.norm(box - center, axis=2).max() + max(scene['radii'], default=0.0))

    def project(points):
        return ((points - center) @ rotation) * (scale, -scale, 1) + (cw / 2, ch / 2, 0)

    points = project(np.asarray(scene['atoms_cart']))
    ball_radii = np.maximum(max(1, round(2 * pixels)), np.rint(np.asarray(scene['radii']) * scale).astype(int))
    elements = []
    if show_cell:
        edges = project(box)
        elements.extend((float(edge[:, 2].mean()), 0, edge) for edge in edges)
    if show_bonds:
        bonds = np.asarray(scene['bonds'], dtype=int).reshape(-1, 2)
        endpoints = points[bonds]
        middle = endpoints.mean(axis=1)
        depths = (endpoints[:, :, 2] + middle[:, None, 2]) / 2
        if not interactive and len(bonds):
            near_depth = float(depths.max())
            fade_per_depth = 0.18 / max(1e-9, near_depth - float(depths.min()))
        elements.extend((depth, 1, (atom, midpoint)) for depth, atom, midpoint in
                        zip(depths.ravel().tolist(), bonds.ravel().tolist(), np.repeat(middle[:, :2], 2, axis=0)))
    groups = scene.get('cooccupancy_groups', ())
    grouped = {member for group in groups for member in group}
    elements.extend((float(p[2]), 2, (i,)) for i, p in enumerate(points) if i not in grouped)
    elements.extend((float(points[list(group), 2].mean()), 2, group) for group in groups)
    background_rgb = ImageColor.getrgb(bg_color)
    background, text = np.array(background_rgb), np.array(ImageColor.getrgb(text_color))
    back, front = (tuple(np.rint(background * (1 - opacity) + text * opacity).astype(int)) for opacity in (0.26, 0.53))
    colors, occupancies, labels = scene['colors'], scene['occupancies'], scene['labels']
    bond_colors = {color: tuple(int(0.64 * value) for value in ImageColor.getrgb(color)) for color in set(colors)}
    bond_width = max(1, round(max(2 * pixels, 0.16 * scale)))
    font = _font(max(6, round(22 * pixels)))
    label_stroke = dict(stroke_width=max(1, round(1.8 * pixels)), stroke_fill=bg_color) if show_labels else {}
    edge_width = max(1, round(2 * pixels))
    for depth, kind, item in sorted(elements, key=lambda element: element[:2]):
        if kind == 0:
            a, b = item[:, :2]
            _line(draw, a, b, back if depth < 0 else front, edge_width, dashed=depth < 0, dash_scale=pixels)
        elif kind == 1:
            i, end = item
            start, color = points[i, :2], colors[i]
            if interactive:
                _line(draw, start, end, bond_colors[color], bond_width)
            else:
                fade = (near_depth - depth) * fade_per_depth
                base, highlight = (tuple(round(fg + fade * (bg - fg)) for fg, bg in zip(rgb, background_rgb))
                                   for rgb in (bond_colors[color], ImageColor.getrgb(color)))
                _line(draw, start, end, base, bond_width)
                offset = (0.0, -0.19 * bond_width)
                _line(draw, start + offset, end + offset, highlight, max(1, bond_width // 3))
        else:
            i = item[0]
            if len(item) == 1:
                position, r, color, occupancy = points[i, :2], int(ball_radii[i]), colors[i], occupancies[i]
                sectors = ()
            else:
                members = list(item)
                position, r = points[members, :2].mean(axis=0), int(ball_radii[members].max())
                color = tuple(colors[j] for j in members)
                cumulative = np.cumsum(occupancies[members])
                occupancy = cumulative[-1]
                sectors = tuple(cumulative[:-1] / occupancy)
            px, py = map(round, position)
            if px + r < 0 or px - r > cw or py + r < 0 or py - r > ch:
                continue
            sprite = _sphere(color, r, not interactive, sectors)
            image.paste(sprite, (px - r, py - r), sprite)
            if occupancy < 0.999:
                draw.arc((px - r, py - r, px + r, py + r), -90, -90 + 360 * occupancy, fill=text_color,
                         width=edge_width)
            if show_labels:
                draw.text((px + r + 3 * pixels, py), '/'.join(labels[j] for j in item), font=font, fill=text_color,
                          anchor='lm', **label_stroke)

    origin = np.array([max(24, min(w, 83)) * pixels, ch - max(22, min(h, 80)) * pixels])
    axes = np.asarray(scene['axis_vectors'])
    axes = axes / np.linalg.norm(axes, axis=1)[:, None] @ rotation
    length = min(48, max(17, 0.12 * min(w, h))) * pixels
    for i in np.argsort(axes[:, 2]):
        label, color = (('a', '#c74347'), ('b', '#298747'), ('c', '#3169bb'))[i]
        direction = axes[i, :2] * (1, -1)
        end = origin + length * direction
        _line(draw, origin, end, color, max(1, round(3 * pixels)))
        dot = 2.5 * pixels
        draw.ellipse((end[0] - dot, end[1] - dot, end[0] + dot, end[1] + dot), fill=color)
        offset = 12 * direction if np.linalg.norm(direction) > 0.1 else np.array([8, 12])
        draw.text(tuple(end + offset * pixels), label, font=font, fill=color, anchor='mm', **label_stroke)
    frame = image.resize((w, h), Image.Resampling.BILINEAR if interactive else Image.Resampling.LANCZOS)
    frame.putpixel((0, 0), background_rgb)
    return frame

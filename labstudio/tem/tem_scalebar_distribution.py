"""TEM annotation and diameter histograms; see --help and README.md."""
from __future__ import annotations

import argparse
import copy
import csv
from contextlib import closing
from io import StringIO
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import tifffile
from PIL import Image, ImageDraw, ImageFont
from ..numerics import normal_fit, normal_pdf  # same results as SciPy norm.fit / norm.pdf
from ..paths import atomic_output, decode_text
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
# Explicit import also makes the optional PDF writer visible to PyInstaller.
from matplotlib.backends import backend_pdf  # noqa: F401
from matplotlib.backends import backend_svg  # noqa: F401


MAX_RENDER_PIXELS = 100_000_000


def positive(s):
    v = float(s)
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError('Must be finite and positive')
    return v


def calibration(tf):
    """Use explicit physical units only; ordinary TIFF print resolution is ignored."""
    units = {'nm': 1, 'um': 1000, 'µm': 1000, 'μm': 1000, 'micron': 1000, 'microns': 1000,
             'å': .1, 'angstrom': .1, 'ångström': .1, 'mm': 1e6, 'm': 1e9}
    if tf.ome_metadata:
        try:
            p = ET.fromstring(tf.ome_metadata).find('.//{*}Pixels')
        except ET.ParseError:
            p = None
        if p is not None and p.get('PhysicalSizeX'):
            ux = p.get('PhysicalSizeXUnit', 'µm').strip().lower()
            uy = p.get('PhysicalSizeYUnit', 'µm').strip().lower()
            if ux in units and uy in units:
                try:
                    x = float(p.get('PhysicalSizeX')) * units[ux]
                    y = float(p.get('PhysicalSizeY')) * units[uy] if 'PhysicalSizeY' in p.attrib else x
                except ValueError:
                    pass
                else:
                    if math.isfinite(x) and math.isfinite(y) and min(x, y) > 0:
                        if not math.isclose(x, y, rel_tol=1e-4):
                            raise ValueError('Anisotropic pixels: resample before drawing a scale bar')
                        return x, 'OME PhysicalSizeX'
    md = tf.imagej_metadata or {}
    unit = str(md.get('unit', '')).strip().lower()
    page = tf.pages[0]
    xres, yres = page.tags.get('XResolution'), page.tags.get('YResolution')
    if unit in units and xres:
        num, den = xres.value
        ynum, yden = yres.value if yres else (num, den)
        if num > 0 and den > 0 and ynum > 0 and yden > 0:
            if not math.isclose(den / num, yden / ynum, rel_tol=0.001):
                raise ValueError('Anisotropic pixels: resample before drawing a scale bar')
            return units[unit] * den / num, 'ImageJ unit / XResolution'
    desc = page.description
    if desc:
        try:
            obj = json.loads(desc)
            if 'nm_per_pixel' in obj:
                scale = float(obj['nm_per_pixel'])
                if math.isfinite(scale) and scale > 0:
                    return scale, 'JSON nm_per_pixel'
        except (ValueError, TypeError):
            pass
    return None, None


def rectangle(s):
    try:
        v = tuple(map(int, s.split(',')))
        if len(v) != 4 or v[2] <= v[0] or v[3] <= v[1]:
            raise ValueError()
        return v
    except ValueError:
        raise argparse.ArgumentTypeError('Use x0,y0,x1,y1 (exclusive right/bottom)')


def export_stem(directory, name, default, extensions):
    """Resolve a portable filename without allowing directories or device names."""
    name = (name or '').strip() or default
    if Path(name).suffix.lower() in extensions:
        name = name[: -len(Path(name).suffix)]
    if (not name or name in {'.', '..'} or name.endswith(('.', ' ')) or
            any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name) or
            name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *[f'COM{i}' for i in range(1, 10)], *[f'LPT{i}' for i in range(1, 10)]}):
        raise ValueError('Enter a filename only, without folders or characters <>:"/\\|?*.')
    return Path(directory)/name


def export_formats(formats, allowed):
    formats = list(dict.fromkeys(formats))
    if not formats or not set(formats) <= set(allowed):
        raise ValueError('Select at least one supported output format: '+', '.join(allowed))
    return formats


def planned_tem_outputs(path, args) -> tuple[Path, list[str], list[str]]:
    """Validate output names and protect input files without opening the image."""
    path = Path(path)
    out = export_stem(args.output_dir, getattr(args, 'tem_name', None), path.stem+'_scalebar',
                      {'.tif', '.tiff', '.png', '.pdf', '.svg'})
    formats = export_formats(getattr(args, 'tem_formats', ['png', 'tif']), ['png', 'tif', 'pdf', 'svg'])
    outputs = [f'{out}.{ext}' for ext in formats]
    protected = {Path(p).resolve() for p in (getattr(args, 'protected_inputs', None) or getattr(args, 'tiff', None) or [])}
    protected.add(path.resolve())
    if any(Path(output).resolve() in protected for output in outputs):
        raise ValueError('Output must differ from input')
    return out, formats, outputs


def progress(args, value, message):
    callback = getattr(args, 'progress', None)
    if callback:
        callback(value, message)


def _grayscale_u8(array):
    floating = array.dtype.kind == 'f'
    if floating:
        finite = np.isfinite(array)
        if not finite.any():
            return np.zeros(array.shape, dtype=np.uint8)
        low = float(array.min(where=finite, initial=np.inf))
        high = float(array.max(where=finite, initial=-np.inf))
    else:
        low, high = int(array.min()), int(array.max())
    if high == low:
        level = 128 if high > 0 else 0
        return np.where(finite, np.uint8(level), np.uint8(0)) if floating else np.full(array.shape, level, np.uint8)
    result = np.empty(array.shape, dtype=np.uint8)
    rows = max(1, (256 * 1024) // array.shape[1])
    wide_integer = not floating and array.dtype.itemsize == 8
    span = high - low
    halve = not math.isfinite(span)
    if halve:
        low, span = low / 2, high / 2 - low / 2
    for start in range(0, len(array), rows):
        section = slice(start, start + rows)
        if wide_integer:
            offsets = array[section].astype(np.uint64) - np.uint64(low % (1 << 64))
            values = offsets.astype(float)
        else:
            values = array[section].astype(float)
            if halve:
                values /= 2
            if floating:
                values[~finite[section]] = low
            values -= low
        values /= span
        values *= 255
        result[section] = np.rint(values, out=values)
    return result


def _tem_pixels(array, miniswhite=False, associated_alpha=False):
    if array.ndim == 3 and array.shape[2] == 1:
        array = array[..., 0]
    if array.ndim == 2 and array.size and array.dtype.kind in 'biuf':
        if array.dtype == bool:
            array = array.astype(np.uint8) * 255
        elif array.dtype != np.uint8:
            array = _grayscale_u8(array)
        return 255 - array if miniswhite else array
    if array.ndim == 3 and array.size and array.dtype == np.uint8:
        channels = array.shape[2]
        if channels == 3:
            return array
        if channels in (2, 4):
            pixels = array[..., :-1].astype(np.uint16)
            alpha = array[..., -1:]
            if associated_alpha:
                if miniswhite:
                    pixels = 255 - pixels
                else:
                    np.minimum(pixels + (255 - alpha), 255, out=pixels)
            else:
                if miniswhite:
                    pixels = 255 - pixels
                pixels = (pixels * alpha + 255 * (255 - alpha.astype(np.uint16)) + 127) // 255
            return pixels[..., 0].astype(np.uint8) if channels == 2 else pixels.astype(np.uint8)
    raise ValueError('Use a single-channel grayscale or 8-bit RGB TIFF')


def normalize_tem_pil(im_or_arr, miniswhite=False) -> Image.Image:
    """Use the same display pixels for original previews and annotated TIFFs."""
    associated_alpha = False
    if isinstance(im_or_arr, Image.Image):
        image = im_or_arr
        if image.mode == 'RGB' or (image.mode == 'L' and not miniswhite):
            return image
        associated_alpha = image.mode in ('La', 'RGBa')
        if image.mode == 'PA':
            image = image.convert('RGBA')
        elif image.mode not in ('L', 'LA', 'La', 'RGBA', 'RGBa', 'I', 'F', '1') and not image.mode.startswith('I;16'):
            return image.convert('RGB')
        im_or_arr = np.asarray(image)
    return Image.fromarray(_tem_pixels(np.asarray(im_or_arr), miniswhite, associated_alpha))


def load_tem_image(path, *, strict_calibration=True) -> tuple[np.ndarray, float | None, str | None]:
    """Decode a single TIFF frame to display pixels, with its separate physical calibration."""
    with tifffile.TiffFile(path) as tf:
        if len(tf.pages) != 1:
            raise ValueError('Only single-frame TIFF supported; export the desired frame first')
        try:
            scale, source = calibration(tf)
        except ValueError:
            if strict_calibration:
                raise
            scale = source = None
        page = tf.pages[0]
        photometric = getattr(page, 'photometric', None)
        if photometric is None and (tag := page.tags.get(262)) is not None:
            photometric = tag.value
        miniswhite = photometric == 0
        try:
            pixels = page.asarray() if photometric in (None, 0, 1, 2, 3) else None
        except (ValueError, NotImplementedError):  # Pillow can decode LZW without imagecodecs.
            pixels = None
        if pixels is None:
            with closing(Image.open(path)) as image:
                # Pillow has already inverted its 1-bit and 8-bit MINISWHITE modes.
                pixels = np.asarray(normalize_tem_pil(image, miniswhite and
                                    (image.mode in ('I', 'F') or image.mode.startswith('I;16'))))
        else:
            if pixels.ndim == 3 and 'S' in page.axes:
                pixels = np.moveaxis(pixels, page.axes.index('S'), -1)
            colormap = page.colormap
            alpha = page.extrasamples[0] if page.extrasamples else None
            if colormap is not None:
                colors = (colormap.T >> 8).astype(np.uint8)
                pixels = colors[pixels]
            elif photometric == 3:
                with closing(Image.open(path)) as image:
                    pixels = np.asarray(image.convert('RGB'))
            elif pixels.ndim == 3 and photometric in (0, 1, 2):
                channels = (3 if photometric == 2 else 1) + (alpha in (1, 2))
                pixels = pixels[..., :channels]
            pixels = _tem_pixels(pixels, miniswhite, associated_alpha=alpha == 1)
    return pixels, scale, source


def redraw(path, args, render_only=False):
    progress(args, 5, 'Reading TEM image')
    path = Path(path)
    a, scale, source = load_tem_image(path)
    measured_pixels = None
    progress(args, 15, 'Calibrating original scale bar')
    recognized_text = None
    label_reader = None
    gray = a if a.ndim == 2 else a.mean(axis=2)
    if scale is None and args.measure_original_bar:
        region = args.measure_box
        if region is None:
            for y in range(int(a.shape[0]*.85), a.shape[0]-4):
                level = gray[y, 0]
                if np.all(gray[y] == level) and np.all(gray[y:, :8] == level) and np.all(gray[y:, -8:] == level):
                    region = (0, y, a.shape[1], a.shape[0])
                    break
        if region is None:
            if args.erase_box:
                region = args.erase_box
            else:
                rw, rh = min(args.erase_width, a.shape[1]), min(args.erase_height, a.shape[0])
                rx = a.shape[1]-rw if 'right' in args.original_corner else 0
                ry = a.shape[0]-rh if 'bottom' in args.original_corner else 0
                region = (rx, ry, rx+rw, ry+rh)
        rx0, ry0, rx1, ry1 = region
        if not (0 <= rx0 < rx1 <= a.shape[1] and 0 <= ry0 < ry1 <= a.shape[0]):
            raise ValueError('Measurement region outside image')
        patch = gray[ry0:ry1, rx0:rx1]
        background = float(np.median(patch))
        # Measure repeated horizontal runs, requiring high contrast to the footer.
        mask = patch > background+100 if background < 128 else patch < background-100
        runs = []
        for row in mask:
            edges = np.diff(np.r_[False, row, False].astype(int))
            runs.extend((int(s), int(e)) for s, e in zip(np.where(edges == 1)[0], np.where(edges == -1)[0]) if e-s >= 30)
        if not runs:
            raise ValueError('No high-contrast bar detected in measurement region')
        candidates = {r: runs.count(r) for r in set(runs)}
        repeated = [r for r, count in candidates.items() if count >= 3]
        if not repeated:
            raise ValueError('No bar with >=3 identical scan lines; provide manual pixel measurement')
        best = max(repeated, key=lambda r: r[1]-r[0])
        measured_pixels = best[1]-best[0]
        if not args.original_bar_nm:
            from .scale_ocr import read_scale_label
            args.original_bar_nm, recognized_text, label_reader = read_scale_label(a, region, default_unit=getattr(args, 'ocr_default_unit', 'nm'))
        args.original_bar_px = measured_pixels
    if scale is None:
        scale = args.nm_per_pixel
        source = 'CLI nm_per_pixel'
        if scale is None and args.original_bar_nm and args.original_bar_px:
            scale = args.original_bar_nm / args.original_bar_px
            source = 'original_bar_nm / measured_pixels' if measured_pixels else 'CLI original_bar_nm / original_bar_px'
    if scale is None or not math.isfinite(scale) or scale <= 0:
        raise ValueError(f'{path.name}: no valid physical calibration; supply --nm-per-pixel or both --original-bar-*')
    im = Image.fromarray(a)
    w, h = im.size
    # A separate footer is safe to clear automatically only when a flat
    # full-width separator and uniform side margins delimit it.
    roi = args.erase_box
    footer = None
    for y in range(int(h * .85), h - 4):
        level = gray[y, 0]
        if np.all(gray[y] == level) and np.all(gray[y:, :8] == level) and np.all(gray[y:, -8:] == level):
            footer = (0, y, w, h)
            break
    if roi is None:
        roi = footer
    if roi is None:
        rw, rh = args.erase_width, args.erase_height
        x = w - rw if 'right' in args.original_corner else 0
        y = h - rh if 'bottom' in args.original_corner else 0
        roi = (x, y, x + rw, y + rh)
    x0, y0, x1, y1 = roi
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        raise ValueError('Erase region outside image')
    patch = a[y0:y1, x0:x1]
    bg = int(np.median(patch)) if a.ndim == 2 else tuple(np.median(patch, axis=(0, 1)).astype(int))
    if args.background is not None:
        bg = args.background if a.ndim == 2 else (args.background,) * 3
    draw = ImageDraw.Draw(im)
    draw.rectangle((x0, y0, x1-1, y1-1), fill=bg)
    removed_footer = None
    if footer and not getattr(args, 'keep_original_footer', False):
        _, fy, _, _ = footer
        footer_pixels = gray[fy:]
        # Crop only a separate, overwhelmingly black annotation strip.
        # Other erase boxes remain local fills inside the microscopy image.
        if gray[fy, 0] <= 8 and float(np.mean(footer_pixels <= 8)) >= .85:
            removed_footer = footer
            im = im.crop((0, 0, w, fy))
            h = fy
            draw = ImageDraw.Draw(im)
    footer_height = getattr(args, 'footer_height', 0)
    if footer_height and not removed_footer and x0 == 0 and x1 == w and y1 == h:
        # Extend the annotation footer instead of covering the microscopy area.
        new_h = max(h, y0 + footer_height)
        if new_h > h:
            expanded = Image.new(im.mode, (w, new_h), bg)
            expanded.paste(im, (0, 0))
            im, h = expanded, new_h
            draw = ImageDraw.Draw(im)
    inset_roi = getattr(args, 'inset_roi', None)
    clean_source = im.copy() if inset_roi else None
    choices = [n for n in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000) if n/scale <= w-2*args.margin]
    matched = args.original_bar_nm if getattr(args, 'match_original_bar', False) else None
    if args.bar_nm is None and matched is None and not choices:
        raise ValueError('No automatic nm length fits this image; enter a smaller custom Length (nm)')
    length = args.bar_nm or matched or min(choices, key=lambda n: abs(n / scale - args.target_width))
    pixels = int(math.floor(length / scale + .5))
    if pixels < 1:
        raise ValueError('Bar rounds to less than one pixel')
    font = ImageFont.truetype(args.font, args.font_size) if args.font else ImageFont.load_default(size=args.font_size)
    label = f'{length / 1000:g} µm' if length >= 1000 else f'{length:g} nm'
    tb = draw.textbbox((0, 0), label, font=font)
    tw, th = tb[2]-tb[0], tb[3]-tb[1]
    bw = max(pixels, tw)
    bh = th + args.gap + args.thickness
    if bw + 2*args.margin > w or bh + 2*args.margin > h:
        raise ValueError('Bar/label does not fit image')
    left = w-args.margin-bw if 'right' in args.corner else args.margin
    top = h-args.margin-bh if 'bottom' in args.corner else args.margin
    if getattr(args, 'bar_x', None) is not None:
        left = args.bar_x
    if getattr(args, 'bar_y', None) is not None:
        top = args.bar_y
        if removed_footer:
            top = min(top, h-bh)
    if not (0 <= left <= w-bw and 0 <= top <= h-bh):
        raise ValueError('Bar/label position outside image')
    by = top+th+args.gap if args.label_position == 'above' else top
    ty = top if args.label_position == 'above' else top+args.thickness+args.gap
    bx = left + (bw-pixels)//2
    color = 255 if args.color == 'white' else 0
    if a.ndim == 3:
        color = (color,)*3
    draw.rectangle((bx, by, bx+pixels-1, by+args.thickness-1), fill=color)
    draw.text((left+(bw-tw)/2-tb[0], ty-tb[1]), label, font=font, fill=color)
    out, formats, outputs = planned_tem_outputs(path, args)
    report = {'input': str(path), 'output_stem': str(out), 'output_files': outputs, 'nm_per_pixel': scale, 'calibration_source': source,
            'measured_original_bar_pixels': measured_pixels,
            'original_bar_nm': args.original_bar_nm, 'recognized_scale_text': recognized_text,
            'label_reader': label_reader,
            'erase_box': roi, 'bar_nm': length, 'bar_pixels': pixels,
            'ideal_bar_pixels': length/scale, 'bar_box': [bx, by, bx+pixels, by+args.thickness],
            'annotation_box': [left, top, left+bw, top+bh], 'output_size': [w, h],
            'removed_black_footer': removed_footer,
            'pixel_rounding_error': abs(pixels-length/scale)}
    if inset_roi:
        from .tem_inset import compose
        position = None if args.inset_x is None or args.inset_y is None else (args.inset_x, args.inset_y)
        im, report['inset'] = compose(im, clean_source, scale, inset_roi,
            args.inset_width, position, args.inset_color, args.inset_border,
            not args.inset_no_connector, args.inset_bar_nm,
            args.inset_connector_width, args.inset_connector_color, not args.inset_no_scalebar)
    base = im
    progress(args, 30, 'TEM scale bar and inset ready')
    if getattr(args, 'overlay_distribution', False):
        from .distribution_overlay import compose
        im, report['distribution_overlay'] = compose(im, args, report['annotation_box'])
    if render_only:
        progress(args, 90, 'Overlay composed; preparing preview')
        return im, report
    progress(args, 85, 'Writing image files')
    if 'tif' in formats:
        result = np.asarray(im)
        with atomic_output(f'{out}.tif') as stream:
            tifffile.imwrite(stream, result, metadata={'nm_per_pixel': scale},
                             photometric='minisblack' if result.ndim == 2 else 'rgb')
    if 'png' in formats:
        with atomic_output(f'{out}.png') as stream:
            im.save(stream, format='PNG')
    if any(ext in formats for ext in ('pdf', 'svg')):
        progress(args, 90, 'Writing vector PDF / SVG')
        from .distribution_overlay import save_vector
        save_vector(base, args, report.get('distribution_overlay'), out, formats)
    progress(args, 100, 'Export complete')
    return report


def distribution_figure(args):
    with StringIO(decode_text(args.csv.read_bytes()), newline='') as f:
        reader = csv.DictReader(f)
        if args.column not in (reader.fieldnames or []):
            raise ValueError(f'CSV missing {args.column!r}; columns: {reader.fieldnames}')
        values = []
        for rownum, row in enumerate(reader, 2):
            try:
                v = float(row[args.column])
                if not math.isfinite(v) or v <= 0:
                    raise ValueError()
                values.append(v)
            except (ValueError, TypeError):
                raise ValueError(f'Invalid diameter at CSV row {rownum}; all values must be positive and finite')
    if len(values) < 2:
        raise ValueError('At least two diameters required')
    data = np.asarray(values)
    mu, sigma = normal_fit(data)
    if sigma == 0:
        raise ValueError('Gaussian fit requires nonzero variation')
    max_bins = 500
    if args.bin_width is None:
        edges = np.histogram_bin_edges(data, bins=min(args.bins, max_bins))
    else:
        width = float(args.bin_width)
        if not math.isfinite(width) or width <= 0:
            raise ValueError('Bin width must be finite and positive')
        low, high = float(data.min()), float(data.max())
        start = low - low % width
        count = (high - start) / width
        if count > max_bins:
            edges = np.histogram_bin_edges(data, bins=max_bins)
        else:
            edges = start + np.arange(max(1, math.ceil(count)) + 1) * width
            edges[-1] = max(edges[-1], high)
    n = len(data)
    fig = Figure(figsize=(6.4, 4.8), constrained_layout=True)
    FigureCanvasAgg(fig)
    ax = fig.subplots()
    fig.patch.set_alpha(getattr(args, 'overlay_background_alpha', 1))
    ax.patch.set_alpha(0)
    weights = np.full(n, 100/n) if args.y_mode == 'frequency' else None
    ax.hist(data, bins=edges, weights=weights, density=args.y_mode == 'density', color=getattr(args, 'overlay_bar_color', '#ff5555'), edgecolor='white', alpha=getattr(args, 'overlay_bar_alpha', .65), label='Measured diameters')
    x = np.linspace(min(edges[0], mu-3.5*sigma), max(edges[-1], mu+3.5*sigma), 700)
    multiplier = 1 if args.y_mode == 'density' else (100 if args.y_mode == 'frequency' else n)*np.diff(edges)[0]
    ax.plot(x, normal_pdf(x, mu, sigma)*multiplier, color=getattr(args, 'overlay_curve_color', '#203bff'), alpha=getattr(args, 'overlay_curve_alpha', 1), lw=2, label='Gaussian fit (MLE)')
    ax.text(.97, .96, f'Mean ± std = {mu:.2f} ± {sigma:.2f} nm\nN = {n}', transform=ax.transAxes,
            ha='right', va='top', bbox={'facecolor': 'white', 'alpha': .9*getattr(args, 'overlay_background_alpha', 1), 'edgecolor': 'none'})
    ax.set(xlabel='Diameter (nm)', ylabel='Probability density (1/nm)' if args.y_mode == 'density' else 'Frequency (%)' if args.y_mode == 'frequency' else 'Count')
    ax.set_ylim(bottom=0)
    ax.legend(loc='upper left', frameon=False)
    ax.spines[['top', 'right']].set_visible(False)
    return fig, {'column': args.column, 'N': n, 'mean_nm': mu, 'std_nm': sigma,
            'std_definition': 'population / Gaussian MLE, ddof=0', 'bin_edges': edges.tolist(), 'y_mode': args.y_mode}


def validate_figure_pixels(fig, dpi=None):
    dpi = fig.dpi if dpi is None else dpi
    width, height = fig.get_size_inches() * dpi
    if not (math.isfinite(width) and math.isfinite(height) and width >= 1 and height >= 1 and
            width * height <= MAX_RENDER_PIXELS):
        raise ValueError(f'Render dimensions must be positive and within {MAX_RENDER_PIXELS:,} total pixels')


def figure_to_pil(fig, dpi: float | None = None) -> Image.Image:
    validate_figure_pixels(fig, dpi)
    original_canvas, original_dpi = fig.canvas, fig.dpi
    try:
        if dpi is not None:
            fig.set_dpi(dpi)
        canvas = FigureCanvasAgg(fig)
        canvas.draw()
        return Image.frombuffer('RGBA', canvas.get_width_height(), canvas.buffer_rgba(), 'raw', 'RGBA', 0, 1)
    finally:
        fig.set_canvas(original_canvas)
        if fig.dpi != original_dpi:
            fig.set_dpi(original_dpi)


def distribution(args):
    stem = export_stem(args.output_dir, getattr(args, 'distribution_name', None), 'size_distribution', {'.png', '.pdf', '.svg'})
    formats = getattr(args, 'distribution_formats', None)
    formats = export_formats(formats if formats is not None else ['png']+(['pdf'] if args.pdf else []), ['png', 'pdf', 'svg'])
    fig, report = distribution_figure(args)
    validate_figure_pixels(fig, args.dpi)
    for extension in formats:
        with atomic_output(f'{stem}.{extension}') as stream:
            fig.savefig(stream, format=extension, dpi=args.dpi)
    return dict(report, output_stem=str(stem), output_files=[str(stem)+'.'+ext for ext in formats])


def create_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument('--tiff', type=Path, nargs='+', help='Single-frame grayscale or 8-bit RGB TIFF files')
    p.add_argument('--csv', type=Path)
    p.add_argument('--column', default='diameter_nm', help='Diameter column, values in nm')
    p.add_argument('--output-dir', type=Path, default=Path('outputs'))
    p.add_argument('--tem-name', help='Single TEM export filename, without extension; blank uses input_scalebar')
    p.add_argument('--distribution-name', help='Distribution export filename; blank uses size_distribution')
    p.add_argument('--tem-formats', nargs='+', choices=['png', 'tif', 'pdf', 'svg'], default=['png', 'tif'])
    p.add_argument('--distribution-formats', nargs='+', choices=['png', 'pdf', 'svg'], help='Explicit formats; otherwise PNG plus optional --pdf')
    p.add_argument('--overlay-distribution', action='store_true', help='Overlay CSV histogram on TEM; PDF/SVG retain vector chart elements')
    p.add_argument('--overlay-width', type=int, default=800, help='Chart panel width in original TEM pixels')
    p.add_argument('--overlay-x', type=int, help='Blank uses lower-right placement')
    p.add_argument('--overlay-y', type=int, help='Blank uses lower-right placement, avoiding main scale bar')
    p.add_argument('--overlay-background', choices=['white', 'transparent', 'plot only'], default='plot only')
    p.add_argument('--overlay-bar-color', default='#ff5555')
    p.add_argument('--overlay-curve-color', default='#203bff')
    p.add_argument('--overlay-bar-alpha', type=float, default=.65)
    p.add_argument('--overlay-curve-alpha', type=float, default=1)
    p.add_argument('--overlay-background-alpha', type=float, default=1)
    p.add_argument('--overlay-label-size', type=positive, default=10, help='Overlay axis label font size (pt in the chart template)')
    p.add_argument('--overlay-tick-size', type=positive, default=10)
    p.add_argument('--overlay-stats-size', type=positive, default=10)
    p.add_argument('--nm-per-pixel', type=positive)
    p.add_argument('--original-bar-nm', type=positive)
    p.add_argument('--original-bar-px', type=positive, help='Measured original bar width in pixels')
    p.add_argument('--ocr-default-unit', choices=['nm', 'um'], default='nm', help='Unit used for an unambiguous OCR number when unit text is unreadable')
    p.add_argument('--measure-original-bar', action='store_true', help='Measure original bar per image and read its nm/um text with OS OCR when --original-bar-nm is omitted')
    p.add_argument('--measure-box', type=rectangle, help='Original bar-only search rectangle; otherwise detect separate footer')
    p.add_argument('--image-config', type=Path, help='JSON mapping image filename to per-image option overrides (underscore keys)')
    p.add_argument('--bar-nm', type=positive, help='Explicit new length; otherwise select a readable length from 1 to 5000 nm')
    p.add_argument('--match-original-bar', action='store_true', help='Default the new nm length to the detected or supplied original label')
    p.add_argument('--target-width', type=positive, default=250)
    corners = ['bottom-right', 'bottom-left', 'top-right', 'top-left']
    p.add_argument('--corner', choices=corners, default='bottom-right')
    p.add_argument('--original-corner', choices=corners, default='bottom-right')
    p.add_argument('--erase-box', type=rectangle, help='Explicit original annotation rectangle; overrides footer detection')
    p.add_argument('--erase-width', type=int, default=420)
    p.add_argument('--erase-height', type=int, default=130)
    p.add_argument('--background', type=int, choices=range(256), metavar='0..255', help='Default: median of erased region')
    p.add_argument('--color', choices=['black', 'white'], default='white')
    p.add_argument('--thickness', type=int, default=36)
    p.add_argument('--font-size', type=int, default=128)
    p.add_argument('--font', help='Optional TrueType font file')
    p.add_argument('--margin', type=int, default=9)
    p.add_argument('--gap', type=int, default=5)
    p.add_argument('--bar-x', type=int, help='Custom annotation left coordinate, in full-resolution pixels')
    p.add_argument('--bar-y', type=int, help='Custom annotation top coordinate, in full-resolution pixels')
    p.add_argument('--footer-height', type=int, default=0, help='Minimum height of a full-width annotation footer; extends canvas without covering microscopy')
    p.add_argument('--keep-original-footer', action='store_true', help='Keep the original black annotation footer instead of cropping it off')
    p.add_argument('--label-position', choices=['above', 'below'], default='above')
    p.add_argument('--inset-roi', type=rectangle, help='Inset source rectangle x0,y0,x1,y1, in cleaned image pixels')
    p.add_argument('--inset-width', type=int, default=500)
    p.add_argument('--inset-x', type=int)
    p.add_argument('--inset-y', type=int)
    p.add_argument('--inset-color', choices=['white', 'black'], default='white')
    p.add_argument('--inset-border', type=int, default=4)
    p.add_argument('--inset-no-connector', action='store_true')
    p.add_argument('--inset-no-scalebar', action='store_true', help='Hide only the zoom inset scale bar and label; retain main image scale bar')
    p.add_argument('--inset-connector-width', type=int, default=4)
    p.add_argument('--inset-connector-color', choices=['white', 'black'], default='white')
    p.add_argument('--inset-bar-nm', type=positive, help='Inset bar length; default selects a readable length automatically')
    bins = p.add_mutually_exclusive_group()
    bins.add_argument('--bins', type=int, default=12)
    bins.add_argument('--bin-width', type=positive)
    p.add_argument('--y-mode', choices=['count', 'frequency', 'density'], default='count')
    p.add_argument('--dpi', type=int, default=300)
    p.add_argument('--pdf', action='store_true')
    return p


def main():
    p = create_parser()
    args = p.parse_args()
    if not args.tiff and not args.csv:
        p.error('Provide --tiff and/or --csv')
    if args.tem_name and args.tem_name.strip() and len(args.tiff or []) > 1:
        p.error('--tem-name is for a single TIFF; batch exports use each input filename')
    if any(getattr(args, k) <= 0 for k in ('thickness', 'font_size', 'erase_width', 'erase_height', 'bins')) or args.margin < 0 or args.gap < 0 or args.dpi < 300:
        p.error('Sizes/bins must be positive; margin/gap >= 0; dpi >= 300')
    args.output_dir.mkdir(parents=True, exist_ok=True)
    try:
        config = json.loads(args.image_config.read_text(encoding='utf-8-sig')) if args.image_config else {}
        images = []
        for path in args.tiff or []:
            local = copy.copy(args)
            for key, value in config.get(path.name, {}).items():
                if key not in {'nm_per_pixel', 'original_bar_nm', 'original_bar_px', 'measure_original_bar', 'measure_box', 'erase_box', 'bar_nm', 'match_original_bar', 'ocr_default_unit', 'keep_original_footer', 'corner', 'original_corner', 'color', 'background', 'font_size', 'thickness', 'margin', 'gap', 'label_position', 'target_width'}:
                    raise ValueError(f'Unsupported per-image option: {key}')
                setattr(local, key, value)
            images.append(redraw(path, local))
        report = {'images': images}
        if args.csv:
            report['distribution'] = distribution(args)
        report_path = args.output_dir / 'run_report.json'
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        print(json.dumps(report, indent=2, ensure_ascii=False))
    except (ValueError, OSError) as e:
        p.exit(2, f'Error: {e}\n')


if __name__ == '__main__':
    main()

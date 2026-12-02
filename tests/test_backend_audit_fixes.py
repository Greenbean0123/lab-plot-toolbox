"""Regression tests for scientific calculations and backend failure paths."""
from argparse import Namespace
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import venv

from matplotlib import rcParams
from matplotlib._pylab_helpers import Gcf
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
import numpy as np
from PIL import Image
import tifffile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from labstudio import dnd, paths  # noqa: E402
from labstudio.nmr import core as nmr  # noqa: E402
from labstudio.tem import distribution_overlay as overlay, scale_ocr, tem_inset  # noqa: E402
from labstudio.tem import tem_scalebar_distribution as tem  # noqa: E402
from labstudio.update import cleanup, installer, updater  # noqa: E402
from labstudio.uvvis.core import decimate_spectrum, read_spectrum  # noqa: E402
from labstudio.xrd import card_cache, phase, xrd_core  # noqa: E402


class BackendAuditTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()

    def replace_contents(self, path, raw):
        before = path.stat()
        replacement = path.with_suffix('.replacement')
        replacement.write_bytes(raw)
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, path)
        after = path.stat()
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))

    def test_scherrer_recovers_widths_and_deduplicates_scan_points(self):
        lines = np.array([[28.4, 100], [33, 35], [47.4, 60], [56.3, 30], [69.2, 12]])
        for size in (8, 20, 50, 100):
            with self.subTest(size_nm=size):
                scan = phase.broaden(lines, size, xmin=10, xmax=80)
                x, y = np.repeat(scan, 3, axis=0).T
                peaks = phase.sample_peaks(x, y, 10, 80)
                self.assertEqual(len(peaks), len(lines))
                for peak in peaks:
                    measured = phase.scherrer_size(peak['two_theta'], peak['fwhm'])
                    self.assertLess(abs(measured / size - 1), 0.05, peak)
        self.assertEqual(phase.sample_peaks(np.ones(25), np.arange(25), 0, 2), [])
        x = np.arange(10, 80, .02)
        width = float(phase.scherrer_fwhm(28.41, 100))
        z = (x - 28.41) / (width / 2)
        y = .5 * (1 / (1 + z ** 2) + np.exp(-np.log(2) * z ** 2))
        (peak,) = phase.sample_peaks(x, y, 10, 80)
        self.assertLess(abs(phase.scherrer_size(peak['two_theta'], peak['fwhm']) / 100 - 1), 0.05)

    def test_scherrer_retains_positions_without_measuring_truncated_or_overlapping_peaks(self):
        x = 29 + np.arange(401) * .005
        width = float(phase.scherrer_fwhm(30, 50))

        def gaussian(center):
            return np.exp(-4 * np.log(2) * ((x - center) / width) ** 2)

        y = gaussian(30)
        isolated, = phase.sample_peaks(x, y, 29, 31)
        self.assertTrue(isolated['fwhm_reliable'])
        self.assertAlmostEqual(float(phase.scherrer_size(isolated['two_theta'], isolated['fwhm'])), 50, delta=.1)
        for profile, low, high, expected in ((y, 29, 30.10, [30]),
                                               (y, 29.90, 30.10, [30]),
                                               (y + .65 * gaussian(30.23), 29, 31, [30, 30.23])):
            with self.subTest(low=low, high=high, expected=expected):
                found = phase.sample_peaks(x, profile, low, high)
                np.testing.assert_allclose([p['two_theta'] for p in found], expected, atol=.006)
                self.assertTrue(all(p['height'] > 0 and not p['fwhm_reliable'] for p in found))
                self.assertTrue(all(np.isnan(phase.scherrer_size(p['two_theta'], p['fwhm'])) for p in found))
                reference = dict(label='test', peaks=np.column_stack((expected, np.ones(len(expected)))))
                ranked, _ = phase.match(found, [reference], low, high)
                self.assertEqual(ranked[0]['lines_found'], len(expected))

    def test_phase_scores_ignore_negative_weights_and_format_indices(self):
        card = {'label': 'Reference', 'peaks': np.array([[20, 100], [40, 50], [60, 80]]),
                'records': [dict(h='-1', k='1', l='1'), dict(h=10, k=0, l=0), dict(h=1, k=1, l=1)]}
        self.assertEqual([entry['hkl'] for entry in phase.card_lines(card, 0, 80)], ['(-1 1 1)', '(10 0 0)', '(111)'])
        sample = [dict(two_theta=20, height=-1), dict(two_theta=25, height=3)]
        scores, _ = phase.match(sample, [card], 0, 80)
        self.assertEqual(scores[0]['score'], 0)
        self.assertEqual(scores[0]['explained'], 0)

    def test_xrd_decoding_and_background_from_unit_bearing_headers(self):
        path = self.tmp / 'scan.csv'
        for encoding, note in (('utf-8-sig', '测试'), ('utf-16', '测试'), ('gbk', '测试'),
                               ('cp1252', 'Café'), ('latin-1', '\x81')):
            with self.subTest(encoding=encoding):
                path.write_bytes((f'# {note}\n# 2-Theta [deg],Yobs (cps),Bkg {{cps}},note\n'
                                  f'32,11,3,{note}\n31,4,5,{note}\n').encode(encoding))
                self.assertEqual(xrd_core.classify_xrd_file(path), 'sample')
                sample = xrd_core.read_sample(path)
                np.testing.assert_array_equal(sample['x'], [31, 32])
                np.testing.assert_array_equal(sample['corrected'], [-1, 8])
        whitespace = self.tmp / 'scan.txt'
        whitespace.write_text('2Theta (deg) Yobs [cps] Bkg (cps)\n20 5 3\n30 8 7\n', encoding='utf-8')
        np.testing.assert_array_equal(xrd_core.read_sample(whitespace)['corrected'], [2, 1])
        for heading in ('2θ (°),Intensity (cps),Bkg (cps)', '2Theta,Yobs,Bkg/cps',
                        '2Θ/degree,Intensity/a.u.,Background/s'):
            with self.subTest(heading=heading):
                path.write_text(heading + '\n20,10,4\n21,15,5\n', encoding='utf-8')
                sample = xrd_core.read_sample(path)
                np.testing.assert_array_equal(sample['background'], [4, 5])
                np.testing.assert_array_equal(sample['corrected'], [6, 10])
                for background in ('', 'invalid', 'nan', 'inf'):
                    path.write_text(f'{heading}\n20,10,4\n21,15,{background}\n', encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, 'invalid background on line 3'):
                        xrd_core.read_sample(path)

    def test_cif_representatives_and_reference_cache_keys(self):
        path = self.tmp / 'silicon.cif'
        path.write_text('''data_Si
_cell_length_a 5.431
_cell_length_b 5.431
_cell_length_c 5.431
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'F d -3 m:2'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
Si1 Si 0.125 0.125 0.125
''', encoding='utf-8')
        before = card_cache._load.cache_info()
        first = xrd_core.read_card(path, 1.54059001, 90)
        self.assertEqual([line['hkl'] for line in phase.card_lines(first, 0, 75)][:4], ['(111)', '(220)', '(311)', '(400)'])
        first['records'][0]['h'] = -99
        first['calculation_range'][1] = -99
        with self.assertRaises(ValueError):
            first['peaks'][0, 0] = 0
        with self.assertRaises(ValueError):
            first['peaks'].setflags(write=True)
        second = xrd_core.read_card(path, 1.54058999, 55)
        self.assertEqual((second['records'][0]['h'], second['calculation_range'][1]), (1, 100.0))
        self.assertTrue(np.shares_memory(first['peaks'], second['peaks']))
        after = card_cache._load.cache_info()
        self.assertEqual((after.misses - before.misses, after.hits - before.hits), (1, 1))
        with patch.dict(os.environ, LABSTUDIO_DATA_DIR=str(self.tmp)):
            self.assertEqual(card_cache.cache_directory(), self.tmp / 'cache' / 'references-v1')

    def test_cif_equal_d_spacing_labels_the_contributing_family(self):
        path = self.tmp / 'low-symmetry.cif'
        path.write_text('''data_P1
_cell_length_a 4.1
_cell_length_b 4.1
_cell_length_c 6.3
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'P 1'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
Si1 Si 0.13 0.21 0.17
Si2 Si 0.63 0.21 0.41
''', encoding='utf-8')
        card = xrd_core.read_card(path)
        row, = [r for r in card['records'] if abs(r['2theta'] - 21.657808) < 1e-5]
        self.assertAlmostEqual(abs(np.exp(2j * np.pi * np.array([.13, .63])).sum()) ** 2, 0)
        self.assertAlmostEqual(abs(np.exp(2j * np.pi * np.array([.21, .21])).sum()) ** 2, 4)
        self.assertEqual((row['h'], row['k'], row['l'], row['multiplicity']), (0, 1, 0, 2))

    def test_xrd_classification_and_card_validation(self):
        xy = self.tmp / 'Refined_CuO.xy'
        xy.write_bytes('角度 强度\n20 4\n30 8\n'.encode('gbk'))
        self.assertEqual(xrd_core.classify_xrd_file(xy), 'sample')
        reference = xy.rename(self.tmp / 'CuO_JCPDS.xy')
        self.assertEqual(xrd_core.classify_xrd_file(reference), 'card')
        first = xrd_core.read_card(reference, 1.0, 50)
        self.assertTrue(np.shares_memory(first['peaks'], xrd_core.read_card(reference, 2.0, 150)['peaks']))
        np.testing.assert_array_equal(first['peaks'], [[20, 4], [30, 8]])

        scan = self.tmp / 'short.csv'
        scan.write_text('2theta,intensity,d\n20,4,2\n21,8,3\n22,5,5\n', encoding='utf-8')
        self.assertEqual(xrd_core.classify_xrd_file(scan), 'sample')
        card = self.tmp / 'ref.csv'
        card.write_bytes('2theta,rel_int,d_spacing,phase\n20,4,2,氧化铜,备注\n23.5,10,4,氧化铜\n31,5,5,氧化铜\n'.encode('gbk'))
        self.assertEqual(xrd_core.classify_xrd_file(card), 'card')
        data = xrd_core.read_card(card)
        self.assertEqual(data['records'][0]['phase'], '氧化铜')
        self.assertEqual(data['records'][0]['notes'], '备注')
        data['records'][0]['notes'] = 'edited'
        self.assertEqual(xrd_core.read_card(card)['records'][0]['notes'], '备注')
        for i, body in enumerate(('', '25,0\n', '25,nan\n', 'inf,40\n')):
            invalid = self.tmp / f'invalid-{i}.csv'
            invalid.write_text('2theta,intensity\n' + body, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'card needs finite peaks'):
                xrd_core.read_card(invalid)
        xrd_core.export_data(self.tmp / 'export', [], [dict(first, records=[])], {})
        self.assertIn('30.0,8.0', (self.tmp / 'export' / 'card_01_peaks.csv').read_text(encoding='utf-8-sig'))

    def test_xrd_uneven_card_keeps_all_rows_and_exports_atomically(self):
        path = self.tmp / 'reference.csv'
        path.write_text('2theta,intensity,h,k,l\n20,4,1,0,0\n21,8,0,1,0,first,second\n', encoding='utf-8')
        card = xrd_core.read_card(path)
        self.assertNotIn(None, card['records'][1])
        target = self.tmp / 'card_01_peaks.csv'
        xrd_core.export_data(self.tmp, [], [card], {})
        with target.open(encoding='utf-8-sig', newline='') as stream:
            records = list(csv.DictReader(stream))
        self.assertEqual([(r['2theta'], r['notes']) for r in records], [('20', ''), ('21', 'first, second')])
        before = target.read_bytes()
        with patch.object(paths.os, 'replace', side_effect=PermissionError('destination denied')):
            with self.assertRaises(PermissionError):
                xrd_core.export_data(self.tmp, [], [card], {})
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse(list(self.tmp.glob('.labstudio-write-*')))

    def test_xrd_fingerprints_distinguish_equal_size_and_mtime_replacements(self):
        for suffix, read, fields in (('.csv', xrd_core.read_sample, lambda s: s['obs']),
                                     ('.xy', xrd_core.read_card, lambda s: s['peaks'][:, 1])):
            with self.subTest(suffix=suffix):
                path = self.tmp / f'pattern{suffix}'
                path.write_bytes(b'20,1\n21,2\n')
                cached = fields(read(path))
                np.testing.assert_array_equal(cached, [1, 2])
                self.replace_contents(path, b'20,8\n21,9\n')
                np.testing.assert_array_equal(fields(read(path)), [8, 9])
                np.testing.assert_array_equal(cached, [1, 2])

    def test_xrd_pdf_is_imported_on_first_parse_and_uses_the_persistent_cache(self):
        path = self.tmp / 'pattern.pdf'
        fig = Figure()
        for index, line in enumerate(('No. 2Theta d Intensity h k l', '1 20.00 4.40 100.00 1 0 0',
                                      '2 30.00 2.98 50.00 0 1 0')):
            fig.text(.1, .9 - .06 * index, line)
        fig.savefig(path)
        script = """
import sys
from unittest.mock import patch
from labstudio.xrd import card_cache, xrd_core
assert 'pdfplumber' not in sys.modules
card = xrd_core.read_card(sys.argv[1])
assert 'pdfplumber' in sys.modules
assert card['peaks'].tolist() == [[20, 100], [30, 50]]
card_cache._load.cache_clear()
with patch.object(xrd_core, '_parse_pdf', side_effect=AssertionError('PDF cache missed')):
    assert xrd_core.read_card(sys.argv[1])['peaks'].tolist() == card['peaks'].tolist()
"""
        result = subprocess.run([sys.executable, '-B', '-c', script, str(path)], cwd=ROOT, capture_output=True,
                                env=dict(os.environ, LABSTUDIO_DATA_DIR=str(self.tmp)), text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def tem_args(self, *extra):
        return tem.create_parser().parse_args(['--output-dir', str(self.tmp), '--erase-box', '0,230,256,256',
                                               '--font-size', '12', '--thickness', '3', *extra])

    def test_tem_agg_raster_and_vector_exports_can_overlap(self):
        path = self.tmp / 'diameters.csv'
        path.write_bytes('粒径\n12\n13\n14\n18\n'.encode('gbk'))
        args = self.tem_args('--csv', str(path), '--column', '粒径', '--overlay-background', 'transparent',
                             '--overlay-width', '240', '--distribution-formats', 'png', 'pdf', 'svg')
        base = Image.new('L', (480, 360), 10)

        def compose(_):
            pixels, report = overlay.compose(base, args)
            return pixels.tobytes(), report

        def vector(index):
            stem = self.tmp / f'vector-{index}'
            overlay.save_vector(base, args, report, stem, ['pdf', 'svg'])
            return stem

        managers = tuple(Gcf.get_all_fig_managers())
        with patch.object(Gcf, 'set_active', side_effect=AssertionError('pyplot registered a figure')):
            with ThreadPoolExecutor(max_workers=3) as pool:
                with patch.object(overlay, 'panel_figure', wraps=overlay.panel_figure) as render:
                    first, second, third = list(pool.map(compose, range(3)))
                    self.assertEqual(render.call_count, 1)
                pixels, report = first
                self.assertEqual(pixels, second[0])
                self.assertEqual(report, third[1])
                second[1]['bin_edges'].clear()
                self.assertGreater(len(compose(0)[1]['bin_edges']), 1)
                standalone = pool.submit(tem.distribution, args)
                stems = list(pool.map(vector, range(2)))
                stems.append(Path(standalone.result()['output_stem']))
        for stem in stems:
            self.assertTrue(stem.with_suffix('.pdf').read_bytes().startswith(b'%PDF'))
            self.assertIn('<svg', stem.with_suffix('.svg').read_text(encoding='utf-8'))
        self.assertTrue(stems[-1].with_suffix('.png').read_bytes().startswith(b'\x89PNG'))
        self.assertEqual(tuple(Gcf.get_all_fig_managers()), managers)

    def test_tem_bin_limit_still_covers_every_diameter(self):
        path = self.tmp / 'diameters.csv'
        path.write_text('diameter_nm\n1\n3\n10\n', encoding='utf-8')
        for flag, value in (('--bins', '1000000000'), ('--bin-width', '1e-310')):
            with self.subTest(limit=flag):
                fig, stats = tem.distribution_figure(self.tem_args('--csv', str(path), flag, value))
                self.assertIsInstance(fig.canvas, FigureCanvasAgg)
                self.assertLessEqual(len(stats['bin_edges']), 501)
                self.assertEqual(sum(bar.get_height() for bar in fig.axes[0].patches), 3)

    def test_tem_lzw_fallback_and_high_bit_depth_grayscale(self):
        row = np.arange(256, dtype=np.uint8)
        pixels = np.tile(row, (256, 1))
        compressed = self.tmp / 'compressed.tif'
        Image.fromarray(pixels).save(compressed, compression='tiff_lzw')
        args = self.tem_args('--nm-per-pixel', '.5', '--bar-nm', '20')
        with patch.object(tifffile.TiffPage, 'asarray', side_effect=ValueError('LZW requires imagecodecs')):
            image, report = tem.redraw(compressed, args, render_only=True)
        self.assertEqual(report['bar_pixels'], 40)
        np.testing.assert_array_equal(np.asarray(image)[0], row)
        for i, data in enumerate((pixels.astype(np.uint16) * 220 + 11,
                                  pixels.astype(np.int32) * 100 - 5000,
                                  pixels.astype(np.float32) * .25 - 10)):
            with self.subTest(dtype=data.dtype):
                path = self.tmp / f'grayscale-{i}.tif'
                tifffile.imwrite(path, data, photometric='minisblack')
                image, _ = tem.redraw(path, args, render_only=True)
                self.assertEqual(image.mode, 'L')
                np.testing.assert_array_equal(np.asarray(image)[0], row)

    def test_tem_tiff_original_redraw_and_exports_agree_pixel_for_pixel(self):
        gradient = np.tile(np.arange(256, dtype=np.uint8), (256, 1))
        palette = np.zeros((256, 3), dtype=np.uint8)
        palette[1:4] = [[255, 0, 0], [0, 255, 0], [0, 0, 255]]
        indices = gradient % 4
        rgba = np.zeros((256, 256, 4), dtype=np.uint8)
        rgba[..., 0] = 255
        rgba[..., 3] = gradient
        composed = np.full((256, 256, 3), 255, dtype=np.uint8)
        composed[..., 1:] = (255 - gradient)[..., None]
        la = np.dstack((np.full_like(gradient, 20), np.full_like(gradient, 128)))
        samples = (
            ('miniswhite', gradient, 'miniswhite', 255 - gradient),
            ('miniswhite16', gradient.astype(np.uint16) * 210, 'miniswhite', 255 - gradient),
            ('constant16', np.full_like(gradient, 2000, dtype=np.uint16), 'minisblack', np.full_like(gradient, 128)),
            ('rgba', rgba, 'rgb', composed),
            ('la', la, 'minisblack', np.full_like(gradient, 137)),
        )
        for name, raw, photometric, _ in samples:
            tifffile.imwrite(self.tmp / f'{name}.tif', raw, photometric=photometric,
                             extrasamples=['unassalpha'] if raw.ndim == 3 else None)
        indexed = Image.fromarray(indices)
        indexed.putpalette(palette.ravel().tolist())
        indexed.save(self.tmp / 'palette.tif')
        expected = [(name, pixels) for name, _, _, pixels in samples] + [('palette', palette[indices])]
        args = self.tem_args('--nm-per-pixel', '.5', '--bar-nm', '20', '--keep-original-footer')
        for name, pixels in expected:
            with self.subTest(name=name):
                path = self.tmp / f'{name}.tif'
                source_hash = hashlib.sha256(path.read_bytes()).digest()
                original, _, _ = tem.load_tem_image(path)
                np.testing.assert_array_equal(original, pixels)
                if name in ('miniswhite', 'miniswhite16', 'palette'):
                    with patch.object(tifffile.TiffPage, 'asarray', side_effect=ValueError('use Pillow')):
                        np.testing.assert_array_equal(tem.load_tem_image(path)[0], pixels)
                redraw, _ = tem.redraw(path, args, render_only=True)
                np.testing.assert_array_equal(np.asarray(redraw)[:200], pixels[:200])
                report = tem.redraw(path, args)
                for output in report['output_files']:
                    with closing(Image.open(output)) as exported:
                        np.testing.assert_array_equal(np.asarray(exported), np.asarray(redraw))
                self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), source_hash)
        np.testing.assert_array_equal(np.asarray(tem.normalize_tem_pil(indexed)), palette[indices])
        raw = np.array([[np.nan, np.inf, -np.inf, 2.0, 2.0]])
        np.testing.assert_array_equal(np.asarray(tem.normalize_tem_pil(raw)), [[0, 0, 0, 128, 128]])
        np.testing.assert_array_equal(np.asarray(tem.normalize_tem_pil(np.full((2, 2), -2000))), np.zeros((2, 2)))

    def test_tem_calibration_rejects_invalid_resolution_and_normalizes_units(self):
        xres, yres = Namespace(value=(0, 0)), Namespace(value=(2, 1))
        page = Namespace(tags={'XResolution': xres, 'YResolution': yres}, description='')
        metadata = Namespace(ome_metadata='<invalid-xml', imagej_metadata={'unit': ' Angstrom '}, pages=[page])
        self.assertEqual(tem.calibration(metadata), (None, None))
        xres.value = (2, 1)
        self.assertEqual(tem.calibration(metadata), (.05, 'ImageJ unit / XResolution'))
        yres.value = (3, 1)
        with self.assertRaisesRegex(ValueError, 'Anisotropic pixels'):
            tem.calibration(metadata)
        for unit, scale in ((' NM ', 2), (' Å ', .2), ('MICRONS', 2000), (' µm ', 2000)):
            with self.subTest(unit=unit):
                metadata.ome_metadata = (f'<OME><Image><Pixels PhysicalSizeX="2" PhysicalSizeY="2" '
                                         f'PhysicalSizeXUnit="{unit}" PhysicalSizeYUnit="{unit}"/></Image></OME>')
                self.assertEqual(tem.calibration(metadata), (scale, 'OME PhysicalSizeX'))

    def test_tem_ome_uses_the_y_units_default_independently(self):
        for name, x, y in (('anisotropic', 1, 1), ('isotropic', 500, .5)):
            path = self.tmp / f'{name}.ome.tif'
            tifffile.imwrite(path, np.zeros((32, 32), np.uint8), ome=True,
                             metadata={'axes': 'YX', 'PhysicalSizeX': x, 'PhysicalSizeXUnit': 'nm', 'PhysicalSizeY': y})
            with tifffile.TiffFile(path) as tiff:
                self.assertNotIn('PhysicalSizeYUnit', tiff.ome_metadata)
                if name == 'anisotropic':
                    with self.assertRaisesRegex(ValueError, 'Anisotropic pixels'):
                        tem.calibration(tiff)
                else:
                    self.assertEqual(tem.calibration(tiff), (500, 'OME PhysicalSizeX'))

    def test_tem_distribution_guards_render_sizes_and_keeps_previews_in_memory(self):
        path = self.tmp / 'diameters.csv'
        path.write_bytes('diameter_nm\n1\n2\n3\n'.encode())
        args = self.tem_args('--csv', str(path), '--dpi', '10000', '--distribution-formats', 'png', 'pdf', 'svg')
        fig, stats = tem.distribution_figure(args)
        original_canvas, original_dpi = fig.canvas, fig.dpi
        with patch.object(Figure, 'savefig') as save:
            image = tem.figure_to_pil(fig, 80)
            self.assertEqual((image.mode, image.size), ('RGBA', (512, 384)))
            self.assertIs(fig.canvas, original_canvas)
            self.assertEqual(fig.dpi, original_dpi)
            self.assertEqual(stats['mean_nm'], 2)
            with self.assertRaisesRegex(ValueError, '100,000,000'):
                tem.figure_to_pil(fig, args.dpi)
            with self.assertRaisesRegex(ValueError, '100,000,000'):
                tem.distribution(args)
            with self.assertRaisesRegex(ValueError, '100,000,000'):
                overlay.save_vector(Namespace(size=(20000, 10000)), args, None, self.tmp / 'TEM', ['pdf'])
            save.assert_not_called()
        self.assertEqual(list(self.tmp.iterdir()), [path])
        args.dpi, args.distribution_formats = 300, ['png']
        report = tem.distribution(args)
        self.assertEqual(report['bin_edges'], stats['bin_edges'])
        with Image.open(report['output_files'][0]) as exported:
            self.assertEqual(exported.size, (1920, 1440))

    def test_xrd_fonts_do_not_change_tem_and_preview_keeps_trace_extrema(self):
        path = self.tmp / 'diameters.csv'
        path.write_text('diameter_nm\n2\n3\n4\n', encoding='utf-8')
        args = self.tem_args('--csv', str(path))
        x = np.linspace(10, 90, 40_001)
        y = np.zeros_like(x)
        y[10123], y[10127] = 1, -.5
        keys = ('font.family', 'font.sans-serif', 'font.size', 'pdf.fonttype', 'svg.fonttype')
        original = {key: rcParams[key] for key in keys}
        before, _ = tem.distribution_figure(args)
        sample = dict(x=x, normalized=y, label='XRD')
        preview = xrd_core.make_figure([sample], [], preview_bins=300).axes[0].lines[0]
        full = xrd_core.make_figure([sample], []).axes[0].lines[0]
        after, _ = tem.distribution_figure(args)
        self.assertEqual({key: rcParams[key] for key in keys}, original)
        np.testing.assert_array_equal(np.asarray(tem.figure_to_pil(before)), np.asarray(tem.figure_to_pil(after)))
        self.assertLessEqual(len(preview.get_xdata()), 1200)
        self.assertEqual(len(full.get_xdata()), len(x))
        self.assertEqual((preview.get_ydata().min(), preview.get_ydata().max()), (-.5, 1))
        for decimate in (decimate_spectrum, nmr.decimate_trace):
            xx, yy = decimate(x[::-1], y[::-1], 300)
            self.assertTrue(np.all(np.diff(xx) < 0))
            self.assertEqual((xx[0], xx[-1]), (90, 10))
            self.assertEqual((yy.min(), yy.max()), (-.5, 1))

    def test_tem_automatic_scale_for_high_and_low_magnification(self):
        path = self.tmp / 'tem.tif'
        tifffile.imwrite(path, np.full((256, 256), 128, dtype=np.uint8), photometric='minisblack')
        for scale, length in ((.02, 2), (20, 2000)):
            args = self.tem_args('--nm-per-pixel', str(scale), '--target-width', '100')
            base, report = tem.redraw(path, args, render_only=True)
            self.assertEqual((report['bar_nm'], report['bar_pixels']), (length, 100))
            _, inset = tem_inset.compose(base, base, scale, (0, 0, 40, 40), width=60, show_scalebar=False)
            self.assertEqual(inset['box'][2] - inset['box'][0], 80)

    def test_tem_ocr_units_nullable_confidence_and_windows_failures(self):
        self.assertEqual(scale_ocr.parse_scale_text([{'text': '50'}, {'text': 'Å'}])[0], 5)
        self.assertEqual(scale_ocr.parse_scale_text([{'text': '20 angstrom'}])[0], 2)
        with patch.object(scale_ocr.sys, 'platform', 'win32'):
            with patch.object(scale_ocr, 'windows_text', return_value=[{'text': '0.5 micron', 'confidence': None}]) as read:
                value, _, engine = scale_ocr.read_scale_label(np.zeros((40, 80), dtype=np.uint8), (0, 0, 80, 40))
            self.assertEqual((value, engine, read.call_count), (500, 'Windows OCR', 1))
        with patch.object(scale_ocr.subprocess, 'run', side_effect=subprocess.TimeoutExpired('ocr', 30)):
            with self.assertRaisesRegex(ValueError, 'timed out'):
                scale_ocr.windows_text(self.tmp / 'scale.png')
        with patch.object(scale_ocr.subprocess, 'run', return_value=Namespace(returncode=0, stdout='not JSON')):
            with self.assertRaisesRegex(ValueError, 'invalid output'):
                scale_ocr.windows_text(self.tmp / 'scale.png')

    def test_uvvis_even_length_gbk_and_utf16(self):
        path = self.tmp / 'uv.txt'
        data = '波长,吸收\n350,0.5\n320,0.2\n'
        gbk = data.encode('gbk')
        if len(gbk) % 2:
            gbk += b'\n'
        for content in (gbk, data.encode('utf-16'), data.encode('utf-16-le'), data.encode('utf-16-be')):
            path.write_bytes(content)
            x, y = read_spectrum(path)
            np.testing.assert_array_equal(x, [320, 350])
            np.testing.assert_array_equal(y, [.2, .5])

    def test_uvvis_long_utf16_preamble_without_bom(self):
        text = '仪器校准说明' * 120 + '\n350,0.5\n320,0.2\n'
        path = self.tmp / 'spectrum.csv'
        for encoding in ('utf-16-le', 'utf-16-be'):
            with self.subTest(encoding=encoding):
                content = text.encode(encoding)
                self.assertLess(content.count(b'\0') / len(content), 1 / 8)
                path.write_bytes(content)
                x, y = read_spectrum(path)
                np.testing.assert_array_equal(x, [320, 350])
                np.testing.assert_array_equal(y, [.2, .5])

    def test_bruker_onedrive_flags_keep_scan_and_siblings_offline(self):
        carbon = Path(nmr.write_demo_bruker(self.tmp / 'sample' / '1', nuc='13C', n=32))
        dept = Path(nmr.write_demo_bruker(self.tmp / 'sample' / '2', nuc='13C', pulprog='dept135', n=32))
        acqus = carbon.parents[1] / 'acqus'
        real_stat = os.stat
        for blocked, flags in ((acqus, 0x1000), (carbon / '1r', 0x40000), (carbon / '1r', 0x400000),
                               (carbon / 'procs', 0x400000)):
            def stat(path, *args, **kwargs):
                result = real_stat(path, *args, **kwargs)
                if Path(path) == blocked:
                    return Namespace(st_mode=result.st_mode, st_file_attributes=flags)
                return result

            with self.subTest(flags=flags), patch.object(nmr.sys, 'platform', 'win32'), \
                    patch.object(nmr.os, 'stat', side_effect=stat), patch.object(nmr, 'read_jcamp', wraps=nmr.read_jcamp) as read:
                self.assertTrue(nmr._is_dataless(blocked))
                self.assertEqual([item['kind'] for item in nmr.scan(self.tmp)], ['offline', 'DEPT-135'])
                self.assertIsNone(nmr.sibling_13c(dept))
                self.assertNotIn(acqus, [Path(call.args[0]) for call in read.call_args_list])
        cancel = Mock(side_effect=[False, False, True])
        self.assertEqual(len(nmr.scan(self.tmp / 'sample', cancel_check=cancel)), 1)

    def test_bruker_procs_missing_and_offline_states_match_scan_and_read(self):
        pdata = Path(nmr.write_demo_bruker(self.tmp / 'exp', n=32))
        procs = pdata / 'procs'
        with patch.object(nmr, 'read_jcamp', wraps=nmr.read_jcamp) as read:
            self.assertEqual(nmr.scan(self.tmp)[0]['kind'], '1H')
            self.assertEqual(nmr.scan(self.tmp)[0]['kind'], '1H')
            read.assert_called_once_with(str(pdata.parents[1] / 'acqus'))
        placeholder = procs.rename(pdata / '.procs.icloud')
        self.assertEqual(nmr.scan(self.tmp)[0]['kind'], 'offline')
        with self.assertRaisesRegex(ValueError, 'Download.*procs'):
            nmr.read_bruker(pdata)
        placeholder.rename(self.tmp / 'saved-procs')
        self.assertEqual(nmr.scan(self.tmp), [])
        with self.assertRaisesRegex(FileNotFoundError, 'Missing.*procs'):
            nmr.read_bruker(pdata)

    def test_bruker_file_revisions_invalidate_each_cached_input(self):
        pdata = Path(nmr.write_demo_bruker(self.tmp / 'exp', n=32))
        original = nmr.read_bruker(pdata)
        cached = nmr.read_bruker(str(pdata))
        self.assertIsNot(original, cached)
        for name in ('d', 'ppm'):
            self.assertTrue(np.shares_memory(original[name], cached[name]))
            with self.assertRaises(ValueError):
                original[name][0] = 0
            with self.assertRaises(ValueError):
                original[name].setflags(write=True)
        original['nuc'] = 'changed'
        self.assertEqual(nmr.read_bruker(pdata)['nuc'], '1H')

        spectrum = pdata / '1r'
        self.replace_contents(spectrum, np.arange(32, dtype='<i4').tobytes())
        np.testing.assert_array_equal(nmr.read_bruker(pdata)['d'], np.arange(32))
        procs = pdata / 'procs'
        self.replace_contents(procs, procs.read_bytes().replace(b'OFFSET= 11.0', b'OFFSET= 17.0'))
        self.assertEqual(nmr.read_bruker(pdata)['ppm'][0], 17.0)
        acqus = pdata.parents[1] / 'acqus'
        self.assertEqual(nmr.scan(self.tmp)[0]['nuc'], '1H')
        self.replace_contents(acqus, acqus.read_bytes().replace(b'<1H>', b'<2H>'))
        self.assertEqual(nmr.read_bruker(pdata)['nuc'], '2H')
        self.assertEqual(nmr.scan(self.tmp)[0]['nuc'], '2H')

        initial_procs = procs.read_text().replace('SI= 32', 'SI= 3')
        for dtype_id, endian, dtype in ((1, 1, '>f4'), (2, 0, '<f8')):
            procs.write_text(initial_procs.replace('DTYPP= 0', f'DTYPP= {dtype_id}')
                             .replace('BYTORDP= 0', f'BYTORDP= {endian}'), encoding='latin-1')
            np.array([1.25, -2.5, 3.75, 0, 0], dtype=dtype).tofile(spectrum)
            np.testing.assert_array_equal(nmr.read_bruker(pdata)['d'], [1.25, -2.5, 3.75])

    def test_bruker_si_padding_and_noise_cache_share_one_real_path(self):
        pdata = Path(nmr.write_demo_bruker(self.tmp / 'exp', n=32))
        spectrum = pdata / '1r'
        raw = spectrum.read_bytes()
        spectrum.write_bytes(raw + bytes(1024 - len(raw)))
        with patch.object(nmr, 'noise_of', wraps=nmr.noise_of) as noise:
            data = nmr.read_bruker(pdata)
            self.assertEqual(len(data['d']), 32)
            self.assertAlmostEqual(data['ppm'][16], 5)
            self.assertEqual(data['sigma'], nmr.spectrum(pdata, shift=1.0, flip=True)[2])
            alias = self.tmp / 'alias'
            if os.name == 'nt':
                subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(alias), str(pdata)],
                               check=True, capture_output=True)
                self.addCleanup(alias.rmdir)
            else:
                alias.symlink_to(pdata, target_is_directory=True)
                self.addCleanup(alias.unlink)
            self.assertTrue(np.shares_memory(nmr.read_bruker(alias)['d'], data['d']))
            noise.assert_called_once()
        for content, error in ((raw[:-4], 'shorter than procs SI'),
                               (raw + b'\x01\0\0\0', 'non-zero data beyond procs SI')):
            spectrum.write_bytes(content)
            with self.assertRaisesRegex(ValueError, error):
                nmr.read_bruker(pdata)

    def test_nmr_preview_preserves_signed_peaks_on_both_sides_of_a_break(self):
        pdata = Path(nmr.write_demo_bruker(self.tmp / 'exp', n=65536))
        values = np.zeros(65536, dtype='<i4')
        values[[14000, 14002, 43000, 43002]] = [100, -50, 200, -110]
        values.tofile(pdata / '1r')
        doc = nmr.default_doc()
        doc.update(signed=True, segments=[[10, 6], [5, 1]],
                   traces=[dict(id='signal', path=str(pdata))])
        preview = nmr.render(doc, Figure(), preview=True)['traces']['signal']['lines']
        full = nmr.render(doc, Figure())['traces']['signal']['lines']
        self.assertEqual(len(preview), len(full))
        for shown, exported in zip(preview, full):
            self.assertLess(len(shown.get_xdata()), len(exported.get_xdata()))
            self.assertLess(shown.get_ydata().min(), 0)
            self.assertGreater(shown.get_ydata().max(), 0)
            self.assertEqual(shown.get_ydata().min(), exported.get_ydata().min())
            self.assertEqual(shown.get_ydata().max(), exported.get_ydata().max())
            self.assertEqual((shown.get_xdata()[0], shown.get_xdata()[-1]),
                             (exported.get_xdata()[0], exported.get_xdata()[-1]))

    def test_nmr_negative_integrals_short_noise_and_doublet_of_doublets(self):
        for length in (0, 1, 6, 32, 63):
            self.assertTrue(np.isfinite(nmr.noise_of(np.arange(length))))
        self.assertEqual(nmr.noise_of([np.nan, np.inf, 3]), 0)
        ppm = np.linspace(5, 0, 101)
        d = -10000 * np.exp(-((ppm - 2.5) / .2) ** 2)
        fig = Figure()
        ax = fig.subplots()
        doc = nmr.default_doc()
        doc['integration'].update(ranges=[{'id': 'peak', 'hi': 1, 'lo': 4}], show_curves=True, show_values=False)
        with patch.object(nmr, 'trace_integrals', return_value=(doc['integration']['ranges'], [-100], [None])):
            nmr.draw_integrals(doc, {'id': 'trace'}, ppm, d, 0, [ax], [(0, 5)], None, .6)
        curve = ax.lines[0].get_ydata() - .05
        self.assertAlmostEqual(float(curve.min()), -.45)
        self.assertLessEqual(float(np.abs(curve).max()), .45000001)
        self.assertEqual(len(nmr.pick_peaks(ppm, -d, 0, 500)), 1)

        sf = 500
        ppm = 5 - np.arange(1000) * .0001
        centers = 4.95 + np.array([0, 3, 5.5, 8.5]) / sf
        d = sum(np.exp(-.5 * ((ppm - center) * sf / .55) ** 2) for center in centers)
        (record,) = nmr.auto_ranges(ppm, d, 0, sf)
        self.assertEqual((record['mult'], record['J'], record['J2']), ('dd', 3.0, 5.5))
        self.assertIsInstance(nmr.multiplicity(nmr.pick_peaks(ppm, d, 0, sf), sf)[1], float)

    def test_macos_rollback_launches_executable_declared_in_compat_bundle(self):
        target, staged = self.tmp / 'XRD Plotter.app', self.tmp / 'staging.app'
        for bundle, executable in ((target, 'XRD Plotter'), (staged, 'Lab Plot Toolbox')):
            contents = bundle / 'Contents'
            (contents / 'MacOS').mkdir(parents=True)
            (contents / 'Info.plist').write_bytes(plistlib.dumps({'CFBundleExecutable': executable}))
            (contents / 'MacOS' / executable).touch()
        proc = Namespace(poll=lambda: 1)
        with patch.object(installer.sys, 'platform', 'darwin'), patch.object(installer.subprocess, 'Popen', return_value=proc) as popen:
            with self.assertRaisesRegex(RuntimeError, 'exited before it was ready'):
                installer.replace_and_restart(target, staged, self.tmp / 'health')
            launched = [Path(call.args[0][0]).name for call in popen.call_args_list]
            self.assertEqual(launched, ['Lab Plot Toolbox', 'XRD Plotter'])
            self.assertTrue((target / 'Contents' / 'MacOS' / 'XRD Plotter').is_file())
            (target / 'Contents' / 'Info.plist').unlink()
            installer.launch(target)
            self.assertEqual(Path(popen.call_args.args[0][0]).name, 'Lab Plot Toolbox')

    def test_windows_update_probes_writability_and_leaves_no_probe_file(self):
        executable = self.tmp / 'Lab Plot Toolbox.exe'
        executable.touch()
        with patch.object(updater.sys, 'platform', 'win32'), patch.object(updater.sys, 'frozen', True, create=True), \
                patch.object(updater.sys, 'executable', str(executable)), patch.object(updater, 'is_onefile', return_value=True), \
                patch.object(updater.os, 'access', return_value=True):
            self.assertEqual(updater.installed_target(), executable)
            with patch.object(paths.os, 'open', side_effect=PermissionError('write denied')) as opened:
                started = time.perf_counter()
                with self.assertRaisesRegex(ValueError, 'not writable'):
                    updater.installed_target()
                self.assertLess(time.perf_counter() - started, .05)
                opened.assert_called_once()
        self.assertEqual(list(self.tmp.iterdir()), [executable])

    @unittest.skipUnless(os.name == 'nt', 'NTFS ACL check')
    def test_actual_windows_acl_denial_reaches_os_open_once(self):
        blocked = self.tmp / 'blocked'
        blocked.mkdir()
        account = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True, check=True)
        sid = next(csv.reader([account.stdout.decode('ascii', errors='replace').strip()]))[-1]
        account = f'*{sid}'
        subprocess.run(['icacls', str(blocked), '/deny', f'{account}:(WD)'], capture_output=True, check=True)
        try:
            for action in (lambda: paths.probe_writable_dir(blocked),
                           lambda: paths.atomic_write_text(blocked / 'old.json', 'updated')):
                with patch.object(paths.os, 'open', wraps=os.open) as opened:
                    started = time.perf_counter()
                    with self.assertRaises(PermissionError):
                        action()
                    elapsed = time.perf_counter() - started
                self.assertLessEqual(opened.call_count, 2)
                self.assertGreater(opened.call_count, 0)
                self.assertLess(elapsed, .05)
        finally:
            subprocess.run(['icacls', str(blocked), '/remove:d', account], capture_output=True, check=True)
        self.assertFalse(list(blocked.iterdir()))

    def test_cancel_and_timeout_remove_staged_update_without_replacing_app(self):
        target = self.tmp / 'Toolbox.exe'
        target.write_bytes(b'installed')
        package = self.tmp / 'package.exe'
        package.write_bytes(b'new build')
        release = {'asset': {'format': 'exe', 'size': package.stat().st_size, 'sha256': updater.file_sha256(package)}}
        result = self.tmp / 'result.json'
        job = self.tmp / 'job.json'
        job.write_text(json.dumps({'package': str(package), 'target': str(target), 'release': {'envelope': {}},
                                   'result': str(result), 'ready': str(self.tmp / 'ready'), 'parent_pid': 1,
                                   'parent_bootloader_pid': 2, 'health': str(self.tmp / 'health')}), encoding='utf-8')
        (self.tmp / 'install-approved').touch()
        cancel = self.tmp / 'cancel'
        cancel.touch()
        with patch.object(installer.sys, 'platform', 'win32'), patch.object(updater, 'verify_manifest', return_value=release), \
                patch.object(installer, 'check_windows_executable'), patch.object(installer, 'replace_and_restart') as replace, \
                patch.object(installer, 'process_alive', return_value=False), patch('tkinter.Tk', side_effect=RuntimeError), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(installer.run(job), 1)
            self.assertIn('cancelled', json.loads(result.read_text())['error'])
            self.assertEqual(list(self.tmp.glob('.labstudio-update-*')), [])
            cancel.unlink()
            with patch.object(installer, 'process_alive', return_value=True), patch.object(installer.time, 'monotonic', side_effect=[0, 91]):
                self.assertEqual(installer.run(job), 1)
            self.assertIn('did not exit', json.loads(result.read_text())['error'])
            replace.assert_not_called()
        self.assertEqual(target.read_bytes(), b'installed')
        self.assertEqual(list(self.tmp.glob('.labstudio-update-*')), [])

    def test_failed_extraction_and_abandoned_update_cleanup(self):
        package, target = self.tmp / 'package.zip', self.tmp / 'Toolbox.app'
        release = {'asset': {'format': 'app-zip'}}
        with patch.object(installer, 'validate_zip'), \
                patch.object(installer.subprocess, 'run', side_effect=subprocess.TimeoutExpired('ditto', 120)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                installer.prepare_replacement(package, target, release)
        self.assertFalse(Path(run.call_args.args[0][-1]).exists())
        self.assertEqual(list(self.tmp.glob('.labstudio-update-*')), [])
        stale, fresh = (self.tmp / f'.labstudio-update-{char * 32}.app' for char in 'ab')
        unrelated = self.tmp / '.labstudio-update-document.app'
        for path in (stale, fresh, unrelated):
            path.mkdir()
        now = time.time()
        past, future = now - 48 * 60 * 60, now + 48 * 60 * 60
        os.utime(stale, (past, past))
        os.utime(unrelated, (past, past))
        cleanup._cleanup_staged(target)
        self.assertTrue(stale.exists())
        os.utime(fresh, (future, future))
        with patch.object(cleanup.time, 'time', return_value=future):
            cleanup._cleanup_staged(target)
        self.assertEqual(set(self.tmp.iterdir()), {fresh, unrelated})

    def test_preference_writes_use_unique_atomic_paths(self):
        with patch.dict(os.environ, LABSTUDIO_DATA_DIR=str(self.tmp)), patch.object(paths.os, 'replace', wraps=os.replace) as replace:
            prefs = paths.Preferences()
            prefs.set('tool', 'xrd')
            prefs.set('tool', 'nmr')
            updater.save_preferences(True)
            updater.save_preferences(False)
        sources = [call.args[0] for call in replace.call_args_list]
        self.assertEqual(len(set(sources)), 4)
        self.assertTrue(all(source.parent == self.tmp and not source.exists() for source in sources))
        self.assertEqual(json.loads((self.tmp / 'preferences.json').read_text()), {'tool': 'nmr'})
        self.assertEqual(json.loads((self.tmp / 'updates.json').read_text()), {'automatic': False})

    def test_native_drop_callbacks_handle_null_and_do_not_partially_register_cocoa(self):
        target = object.__new__(dnd._OleDropTarget)
        target.active = target.has_files = True
        target.schedule_drag = Mock()
        target.schedule_drop = Mock(side_effect=RuntimeError('callback failure'))
        self.assertEqual(target.drag_over(None, 0, 0, None), 0)
        target.schedule_drag.assert_called_once_with(True, 0, 0)
        effect = [1]
        self.assertLess(target.drop(None, None, 0, 0, effect), 0)
        self.assertEqual(effect, [0])
        self.assertLess(target.drop(None, None, 0, 0, None), 0)

        cocoa = Namespace(selector=lambda name: name, superclass=lambda _: 2,
                          instance_method=lambda cls, name: 10 if cls == 1 and name == b'performDragOperation:' else None,
                          implementation=lambda cls, name: 20, add_method=Mock(return_value=True))
        self.assertFalse(dnd._install_cocoa_methods(cocoa, 1))
        cocoa.add_method.assert_not_called()

    def test_cocoa_partial_registration_is_inactive_and_retries_only_new_methods(self):
        methods = {}
        failed = b'prepareForDragOperation:'
        calls = []

        def add_method(cls, name, address, signature):
            calls.append(name)
            if name == failed:
                return False
            methods[name] = address
            return True

        cocoa = Namespace(selector=lambda name: name, superclass=lambda _: 2,
                          instance_method=lambda cls, name: methods.get(name),
                          implementation=lambda cls, name: methods.get(name), add_method=add_method)
        target = Namespace(entered=Mock(return_value=1))
        with patch.object(dnd, '_COCOA_METHODS', ()), patch.object(dnd, '_COCOA_ACTIVE', False), \
                patch.dict(dnd._LIVE_COCOA_TARGETS, {123: target}):
            self.assertFalse(dnd._install_cocoa_methods(cocoa, 1))
            self.assertEqual(len(methods), 3)
            self.assertFalse(dnd._COCOA_ACTIVE)
            entered = dnd._COCOA_METHODS[0][2]
            self.assertEqual(entered(123, None, None), 0)
            target.entered.assert_not_called()
            failed = None
            calls.clear()
            self.assertTrue(dnd._install_cocoa_methods(cocoa, 1))
            self.assertEqual(len(methods), 5)
            self.assertEqual(calls, [b'prepareForDragOperation:', b'performDragOperation:'])
            self.assertEqual(entered(123, None, None), 1)
            target.entered.assert_called_once_with(None)

    def test_migration_notes_and_release_dependency(self):
        feed = ast.parse((ROOT / 'tools' / 'xrd_plotter_feed.py').read_text(encoding='utf-8'))
        messages = {node.targets[0].id: ast.unparse(node.value) for node in feed.body
                    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}
        self.assertIn('XRD + TEM + UV-Vis + NMR', messages['notes'])
        self.assertIn('XRD, TEM, UV-Vis and NMR', messages['body'])
        workflow = (ROOT / '.github' / 'workflows' / 'build.yml').read_text(encoding='utf-8')
        self.assertIn('python -m pip install "cryptography==50.0.2"', workflow)

    def test_launcher_retries_failed_install_and_then_uses_marker(self):
        self.assertNotIn(b'\r', (ROOT / '启动.command').read_bytes())
        windows = sys.platform == 'win32'
        extension = '.bat' if windows else '.command'
        launcher = self.tmp / ('launch' + extension)
        launcher.write_bytes((ROOT / ('启动' + extension)).read_bytes())
        environment = self.tmp / '.venv'
        venv.EnvBuilder(with_pip=False).create(environment)
        stub = self.tmp / 'pip'
        stub.mkdir()
        (stub / '__init__.py').touch()
        (stub / '__main__.py').write_text('''from pathlib import Path
import sys
if '-r' in sys.argv:
    attempts = Path('attempts')
    count = int(attempts.read_text()) + 1 if attempts.exists() else 1
    attempts.write_text(str(count))
    sys.exit(int(count == 1))
''', encoding='utf-8')
        (self.tmp / 'main.py').write_text(
            'from pathlib import Path\nwith Path("launches").open("a") as f: f.write("ok\\n")\n', encoding='utf-8')
        command = ['cmd.exe', '/d', '/c', 'call', '.\\' + launcher.name] if windows else ['bash', launcher.name]
        env = dict(os.environ, PYTHONPATH=str(self.tmp))
        marker = environment / '.deps-installed'
        launches = self.tmp / 'launches'
        for count, expected in enumerate((1, 0, 0)):
            result = subprocess.run(command, cwd=self.tmp, env=env, input=b'\n', capture_output=True, timeout=15)
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            self.assertEqual(marker.is_file(), expected == 0)
            if expected == 0:
                limit = time.monotonic() + 5
                while (not launches.exists() or launches.read_text().count('ok') < count) and time.monotonic() < limit:
                    time.sleep(.05)
                self.assertTrue(launches.exists() and launches.read_text().count('ok') >= count)
        self.assertEqual((self.tmp / 'attempts').read_text(), '2')


if __name__ == '__main__':
    unittest.main(verbosity=2)

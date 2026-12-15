"""Run with .venv/Scripts/python.exe tests/test_gcms.py."""

import csv
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labstudio.gcms import core as gcms  # noqa: E402
from labstudio.paths import atomic_output  # noqa: E402


REAL_SAMPLE = Path(os.environ['LABSTUDIO_REAL_GCMS_DIR']) if os.environ.get('LABSTUDIO_REAL_GCMS_DIR') else None


def write_ms(path, first_ion=10):
    """Build type 2 DATA.MS with the duplicated base peak and three indexed records."""
    scans = [(300000, [(1400, first_ion), (1390, 0x4000 | 100), (1380, 0x8000 | 100)]),
             (306000, [(1800, 0xC000 | 7), (1400, 60), (1390, 20), (1380, 1000)]),
             (312000, [(1440, 13), (1410, 40), (1400, 50), (1390, 100)])]
    data = bytearray(5768)
    for offset, text in {0: b'2', 4: b'GC / MS DATA FILE', 24: b' Example run ', 148: b'Operator',
                         178: b'03 Dec 26  3:18 pm', 208: b'GCMS', 218: b'GC', 228: b'40250-25'}.items():
        data[offset:offset + 1 + len(text)] = bytes([len(text)]) + text
    entries = []
    for rt_ms, pairs in scans:
        ions = [(packed & 0x3FFF) * 8 ** (packed >> 14) for _, packed in pairs]
        scan_tic = sum(ions)
        base = pairs[ions.index(max(ions))]
        words = 14 + 2 * len(pairs)
        entries.append((len(data) // 2 + 1, rt_ms, scan_tic))
        data.extend(struct.pack('>Hi6H', words, rt_ms, words - 8, 1, 0, len(pairs), *base))
        for mass, packed in pairs:
            data.extend(struct.pack('>HH', mass, packed))
        data.extend(struct.pack('>HHHi', 5, 4, 0, scan_tic))
    struct.pack_into('>i', data, 248, 2)
    struct.pack_into('>ii', data, 260, len(data) // 2 + 1, entries[0][0])
    struct.pack_into('>iii', data, 278, len(entries), entries[0][1], entries[-1][1])
    for entry in entries:
        data.extend(struct.pack('>iii', *entry))
    data.extend(b'\0' * 32)
    path.write_bytes(data)


def save_figure(figure, path):
    with atomic_output(path) as stream:
        figure.savefig(stream, format=path.suffix[1:], dpi=figure.dpi)


class GCMSBackendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / 'DEMO-1-130C.D'
        self.run_dir.mkdir()
        self.ms_path = self.run_dir / 'DATA.MS'
        write_ms(self.ms_path)
        (self.run_dir / 'tic_front.csv').write_text(
            'Instrument run\nStart of data points\n5.0,7210\n5.1,4664\n5.2,203\n', encoding='utf-8')

    def test_agilent_v2_header_directory_and_centroids(self):
        ms = gcms.read_agilent_ms(self.ms_path)
        self.assertEqual((ms['sample_name'], ms['operator'], ms['date_time'], ms['instrument'],
                          ms['method'], ms['file_type'], ms['scan_count']),
                         ('Example run', 'Operator', '03 Dec 26  3:18 pm', 'GCMS', '40250-25', 'GC / MS DATA FILE', 3))
        np.testing.assert_array_equal(ms['rt'], [5.0, 5.1, 5.2])
        np.testing.assert_array_equal(ms['tic'], [7210, 4664, 203])
        self.assertEqual(ms['rt'].dtype, np.float64)
        raw = gcms.read_chromatogram_csv(self.run_dir / 'tic_front.csv')
        np.testing.assert_array_equal(ms['tic'], raw['y'])
        for rt, tic in zip(ms['rt'], ms['tic']):
            spec = gcms.extract_spectrum(ms, rt)
            self.assertEqual(spec['tic'], tic)
        with self.assertRaises(ValueError):
            self.ms_path.write_bytes(self.ms_path.read_bytes()[:290])
            gcms.read_agilent_ms(self.ms_path)

    def test_eic_limits_cache_and_file_changes(self):
        ms = gcms.read_agilent_ms(self.ms_path)
        rt, eic = gcms.extract_eic(ms, 70, tol=0.5)
        np.testing.assert_array_equal(rt, [5, 5.1, 5.2])
        np.testing.assert_array_equal(eic, [810, 80, 190])
        np.testing.assert_array_equal(gcms.extract_eic(ms, 70, tol=0)[1], [10, 60, 50])
        np.testing.assert_array_equal(gcms.extract_eic(ms, 1000)[1], [0, 0, 0])
        self.assertFalse(np.shares_memory(rt, ms['rt']))
        for mz, tol in ((0, 0.5), (70, -1), (float('nan'), 0.5)):
            with self.assertRaises(ValueError):
                gcms.extract_eic(ms, mz, tol)
        trace = dict(gcms.scan_gcms_paths([self.run_dir])[0], channel='eic', eic_mz=70)
        with patch.object(gcms, 'extract_eic', wraps=gcms.extract_eic) as extract:
            processed = gcms.process_trace(trace, dict(norm_mode='max1'))
            np.testing.assert_allclose(processed['y'], eic / eic.max())
            processed['raw_y'][:] = -1
            processed['x'][:] = -1
            np.testing.assert_array_equal(gcms.process_trace(trace, {})['raw_y'], eic)
            self.assertEqual(extract.call_count, 1)
            write_ms(self.ms_path, first_ion=15)
            np.testing.assert_array_equal(gcms.process_trace(trace, {})['y'], [815, 80, 190])
            self.assertEqual(extract.call_count, 2)
            with self.assertRaises(OSError):
                gcms.extract_eic(ms, 70)

    def test_spectrum_nearest_average_and_background(self):
        ms = gcms.read_agilent_ms(self.ms_path)
        spec = gcms.extract_spectrum(ms, 5.09)
        self.assertEqual(spec['rt'], 5.1)
        np.testing.assert_array_equal(spec['mz'], [69, 69.5, 70, 90])
        np.testing.assert_array_equal(spec['intensity'], [1000, 20, 60, 3584])
        self.assertEqual(spec['base_peak_mz'], 90)
        self.assertEqual(spec['base_peak_intensity'], 3584)
        np.testing.assert_allclose(spec['rel_intensity'], spec['intensity'] * 100 / 3584)
        average = gcms.extract_spectrum(ms, 5.05, window=0.11)
        np.testing.assert_array_equal(average['intensity'], [3700, 410, 35, 1792])
        self.assertAlmostEqual(average['rt'], 5.05)
        corrected = gcms.extract_spectrum(ms, 5.05, window=0.11, bg_rt=5)
        np.testing.assert_array_equal(corrected['intensity'], [0, 0, 25, 1792])
        self.assertEqual(corrected['tic'], 1817)
        empty = gcms.extract_spectrum(ms, 5.2, bg_rt=5.2)
        self.assertEqual(empty['base_peak_intensity'], 0)
        self.assertTrue(np.all(empty['rel_intensity'] == 0))
        self.assertEqual(gcms.extract_spectrum(ms, 6, window=0.01)['rt'], 5.2)

    def test_chromatogram_and_spectrum_table_readers(self):
        fixtures = [
            ('shimadzu.csv', '[Header]\nNumber of runs,12\n[Chromatogram (Ch1)]\n'
             'Number of Points,2\nRow,R.Time,Intensity\n0,2,30\n1,1,20\n', 'chromatogram', [1, 2], [20, 30]),
            ('shimadzu.tsv', 'Ret.Time\tIntensity\n2\t3\n1\t2\n', 'chromatogram', [1, 2], [2, 3]),
            ('generic.xy', '# retention time\n3 5 55\n1 2 22\n2 4 44\n', 'chromatogram', [1, 2, 3], [2, 4, 5]),
            ('spectrum.txt', 'Intensity;m/z;Note\n9;91;tall\n2;55;short\n', 'spectrum', [55, 91], [2, 9]),
        ]
        for filename, content, kind, x, y in fixtures:
            with self.subTest(filename=filename):
                path = self.root / filename
                path.write_text(content, encoding='utf-8')
                trace = gcms.read_chromatogram_csv(path)
                self.assertEqual(trace['kind'], kind)
                self.assertEqual(trace['label'], path.stem)
                np.testing.assert_array_equal(trace['x'], x)
                np.testing.assert_array_equal(trace['y'], y)
                self.assertEqual(trace['x'].dtype, np.float64)

    def test_folder_scanner_deduplication_fallback_and_metadata(self):
        (self.run_dir / 'tic_back.csv').write_text('Time,Intensity\n5,99\n6,28\n', encoding='utf-8')
        (self.run_dir / 'acqmeth.txt').write_text(
            '  C:\\MSDCHEM\\40250-25.M\nOven\n(Initial) 40 °C\n#1 Rate 25 °C/min\n'
            '#1 Value 250 °C\n#1 Hold Time 4.5 min\nALS\n(Initial) 250 °C\n', encoding='utf-8')
        fallback = self.root / 'nested' / 'DEMO-1-RT.D'
        fallback.mkdir(parents=True)
        (fallback / 'data.ms').write_bytes(b'Invalid')
        (fallback / 'TIC_FRONT.CSV').write_text('Incomplete\n5,1\n', encoding='utf-8')
        (fallback / 'TIC_BACK.CSV').write_text('Time,Intensity\n5,3\n6,4\n', encoding='utf-8')
        deep = self.root / 'nested' / 'deeper' / 'third'
        deep.mkdir(parents=True)
        (deep / 'too-deep.xy').write_text('5 10\n6 2\n', encoding='utf-8')
        standalone = self.root / 'nested' / 'standalone.csv'
        standalone.write_text('m/z,intensity\n34,9\n35,2\n', encoding='utf-8')
        traces = gcms.scan_gcms_paths([self.root, self.run_dir / 'tic_back.csv', fallback, standalone])
        self.assertEqual(len(traces), 3)
        self.assertEqual(len({trace['id'] for trace in traces}), 3)
        indexed, rt, spectrum = traces
        self.assertEqual(indexed['source_kind'], 'agilent_d')
        self.assertEqual((indexed['label'], indexed['group'], indexed['badge']), ('DEMO-1-130C', 'DEMO-1', '130°C'))
        self.assertEqual(indexed['color'], '#d62728')
        self.assertTrue(indexed['has_ms'])
        self.assertEqual(indexed['meta']['method_name'], '40250-25.M')
        self.assertEqual(indexed['meta']['oven_initial_temp'], 40)
        self.assertEqual(indexed['meta']['oven_ramp'], [dict(rate=25, temperature=250, hold_min=4.5)])
        self.assertEqual((rt['badge'], rt['color'], rt['has_ms'], rt['ms_path']), ('25°C', '#181816', False, None))
        np.testing.assert_array_equal(rt['y'], [3, 4])
        self.assertEqual(spectrum['channel'], 'spectrum')
        self.assertEqual(len(gcms.scan_gcms_paths([self.root, deep])), 4)
        binary = self.root / 'sample.ms'
        write_ms(binary)
        self.assertEqual(gcms.scan_gcms_paths([binary])[0]['source_kind'], 'agilent_ms')

    def test_baseline_smoothing_normalization_and_input_arrays(self):
        x = np.linspace(0, 10, 501)
        y = -3 + 0.2 * x + 12 * np.exp(-((x - 5) / 0.32) ** 2)
        reference = y.copy()
        baseline = gcms.snip_baseline(y)
        self.assertLess(baseline.max(), 0)
        self.assertLess(baseline[250], y[250] - 10)
        for mode in gcms.BASELINE_MODES:
            corrected, baseline = gcms.subtract_baseline(x, y, mode)
            np.testing.assert_allclose(corrected + baseline, y, atol=1e-14)
            self.assertFalse(np.shares_memory(corrected, y))
        np.testing.assert_allclose(gcms.smooth_signal(x ** 2, 4), x ** 2, atol=1e-12)
        np.testing.assert_allclose(gcms.smooth_signal(x[:8] ** 2, 100), x[:8] ** 2, atol=1e-12)
        self.assertFalse(np.shares_memory(gcms.smooth_signal(y, 0), y))
        for mode, scale in [('max1', 1), ('pct100', 100), ('range', 1)]:
            normalized, divisor = gcms.normalize_signal(x, y, mode, 4.5, 5.5)
            self.assertEqual(float(normalized.max()), scale)
            self.assertEqual(divisor, y.max())
        with self.assertRaisesRegex(ValueError, 'No data points'):
            gcms.normalize_signal(x, y, 'range', 11, 12)
        np.testing.assert_array_equal(y, reference)

    def test_peak_detection_and_trapezoid_integration(self):
        x = np.arange(9, dtype=float)
        y = np.array([0, 0, 2, 4, 2, 0, 3, 0, 0], dtype=float)
        peaks = gcms.detect_peaks(x, y)
        self.assertEqual([p['rt'] for p in peaks], [3, 6])
        self.assertEqual([p['area'] for p in peaks], [8, 3])
        self.assertAlmostEqual(sum(p['area_pct'] for p in peaks), 100)
        self.assertEqual([p['rt'] for p in gcms.detect_peaks(x, y, min_distance_x=3.1)], [3])
        self.assertEqual([p['rt'] for p in gcms.detect_peaks(x, y, x_range=(5, 8))], [6])
        tilted = y + x / 2 + 3
        peak = gcms.integrate_peak(x, tilted, 1.5, 4.5)
        self.assertEqual(peak['rt_apex'], 3)
        self.assertEqual(peak['height'], 3)
        self.assertEqual(peak['area'], 4.5)
        self.assertEqual((peak['baseline_y0'], peak['baseline_y1']), (4.75, 6.25))

    def test_layouts_styles_ms_panel_and_figure_exports(self):
        trace = gcms.scan_gcms_paths([self.run_dir])[0]
        x = np.linspace(5, 5.2, 201)
        signal = 2 + 15 * np.exp(-((x - 5.14) / 0.025) ** 2)
        traces = [dict(trace, id=f'run-{i}', x=x, y=signal * (i + 1) - 5 * i, panel_title=f'Panel {i + 1}',
                       annotations=[dict(rt=5.14, text='Reference ion', rotation=15)] if i == 0 else [])
                  for i in range(6)]
        for layout, size in [('stack', 2), ('overlay', 2), ('grid', 7)]:
            with self.subTest(layout=layout):
                figure = Figure()
                FigureCanvasAgg(figure)
                options = dict(layout=layout, show_ms_panel=True, xmin=5.08, xmax=5.19, show_peak_labels=True)
                info = gcms.render_gcms(traces, options, figure, purpose='export')
                self.assertEqual(info['axes_count'], size)
                self.assertEqual(info['x_range'], (5.08, 5.19))
                self.assertEqual(info['ms_spectrum']['rt'], 5.1)
                self.assertEqual(len(info['peaks_by_trace']), 6)
                ax = figure.axes[0]
                self.assertFalse(ax.spines['top'].get_visible())
                self.assertFalse(ax.get_yticklabels())
                self.assertTrue(any(text.get_text() == 'Reference ion' for text in ax.texts))
                if layout == 'stack':
                    for first, second in zip(ax.lines, ax.lines[1:]):
                        self.assertLess(first.get_ydata().max(), second.get_ydata().min())
                elif layout == 'overlay':
                    self.assertIsNotNone(ax.get_legend())
                else:
                    self.assertEqual([a.texts[0].get_text() for a in figure.axes[:6]], [f'{c})' for c in 'abcdef'])
                    self.assertEqual(figure.axes[1].get_subplotspec().rowspan.start, 1)
                    self.assertEqual(figure.axes[2].get_subplotspec().colspan.start, 1)
                suffix = {'stack': '.png', 'overlay': '.svg', 'grid': '.pdf'}[layout]
                output = self.root / f'gcms{suffix}'
                save_figure(figure, output)
                raw = output.read_bytes()
                self.assertIn({'.png': b'PNG', '.svg': b'<svg', '.pdf': b'%PDF'}[suffix], raw[:1024])
        gcms.render_gcms(traces, dict(layout='grid', grid_order='row'), figure)
        self.assertEqual(figure.axes[1].get_subplotspec().rowspan.start, 0)
        gcms.render_gcms(traces, dict(layout='grid', grid_rows=3, grid_cols=2), figure)
        self.assertEqual(figure.axes[2].get_subplotspec().rowspan.start, 2)

    def test_preview_decimation_and_atomic_data_exports(self):
        trace = dict(id='trace', label='Test', channel='tic', x=np.linspace(1, 20, 1200),
                     y=2 + np.sin(np.linspace(0, 10, 1200)) ** 2, show=True, export=True)
        figure = Figure()
        gcms.render_gcms([trace], {}, figure, max_points=64)
        self.assertLessEqual(len(figure.axes[0].lines[0].get_xdata()), 64)
        result = gcms.render_gcms([trace], {}, figure, purpose='export', max_points=64)
        self.assertEqual(len(figure.axes[0].lines[0].get_xdata()), 1200)
        path = self.root / 'processed.csv'
        hidden = dict(trace, show=False, id='hidden')
        disabled = dict(trace, export=False, id='disabled')
        count = gcms.export_gcms_csv(path, [hidden, disabled], dict(baseline_mode='min', norm_mode='max1'))
        self.assertEqual(count, 1200)
        with path.open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[0]['trace_id'], 'hidden')
        self.assertEqual(float(rows[0]['baseline']), 2)
        self.assertEqual(float(rows[0]['raw_y']), 2)
        self.assertAlmostEqual(max(float(row['y']) for row in rows), 1)
        peaks = self.root / 'peaks.csv'
        self.assertEqual(gcms.export_peaks_csv(peaks, result['peaks_by_trace']), 3)
        with peaks.open(encoding='utf-8-sig', newline='') as stream:
            self.assertAlmostEqual(sum(float(row['area_pct']) for row in csv.DictReader(stream)), 100)

    @unittest.skipUnless(REAL_SAMPLE is not None and REAL_SAMPLE.is_dir(), 'Local Agilent samples are unavailable')
    def test_real_agilent_runs_and_reference_grid(self):
        traces = gcms.scan_gcms_paths([REAL_SAMPLE])
        self.assertEqual(len(traces), 14)
        max_relative_error, scans = 0.0, 0
        for trace in traces:
            self.assertTrue(trace['has_ms'], trace['label'])
            ms = gcms.read_agilent_ms(trace['ms_path'])
            exported = gcms.read_chromatogram_csv(Path(trace['path']) / 'tic_front.csv')
            np.testing.assert_allclose(ms['rt'], exported['x'], atol=5.1e-5, rtol=0)
            np.testing.assert_array_equal(ms['tic'], exported['y'])
            _, ion_sum = gcms.extract_eic(ms, 5000, 5000)
            max_relative_error = max(max_relative_error, float(np.max(np.abs(ion_sum - ms['tic']) / ms['tic'])))
            self.assertEqual(np.argmax(ion_sum), np.argmax(ms['tic']))
            scans += ms['scan_count']
        self.assertLess(max_relative_error, 0.0025)
        groups = sorted({trace['group'] for trace in traces})[:3]
        sample = [dict(trace, panel_title=group) for group in groups for badge in ('25°C', '130°C')
                  for trace in traces if trace['group'] == group and trace['badge'] == badge]
        self.assertEqual(len(sample), 6)
        figure = Figure()
        FigureCanvasAgg(figure)
        options = dict(layout='grid', grid_rows=2, grid_cols=3, xmin=5, xmax=15,
                       width_in=11.5, height_in=5.5, show_peak_labels=True, peak_min_rel=0.16)
        result = gcms.render_gcms(sample, options, figure, purpose='export')
        self.assertEqual(result['axes_count'], 6)
        output = Path(tempfile.mkdtemp(prefix='labstudio-gcms-')) / 'gcms-rt-130c-grid.png'
        save_figure(figure, output)
        with Image.open(output) as image:
            self.assertEqual(image.size, (3450, 1650))
            image.verify()
        print(f'\nReal Agilent verification: {len(traces)} runs, {scans} scans, exact TIC counts, '
              f'max ion-sum error {max_relative_error:.4%}\nGrid PNG: {output}', flush=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Run with .venv/Scripts/python.exe tests/test_csvplot.py."""

import codecs
import csv
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labstudio.csvplot import core as plot  # noqa: E402
from labstudio.paths import atomic_output  # noqa: E402


class CSVPlotBackendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def table(self, filename, text, encoding='utf-8'):
        path = self.root / filename
        path.write_bytes(text.encode(encoding))
        return plot.read_csv_table(path)

    def series(self):
        table = self.table('curves.csv', 'Time,Detector A,Detector B\n1,5,4\n2,12,8\n3,8,5\n4,5,4\n')
        return plot.make_series_from_table(table)

    def test_formats_encodings_and_preambles(self):
        fixtures = [
            ('comma.csv', 'Time,"Signal, A",B\n2,3,4\n1,2,3\n', 'utf-8-sig', ',', ['Time', 'Signal, A', 'B']),
            ('tab.tsv', 'Time\tA\tB\n2\t3\t4\n1\t2\t3\n', 'utf-16', '\t', ['Time', 'A', 'B']),
            ('no-bom.txt', 'Time\tA\tB\n2\t3\t4\n1\t2\t3\n', 'utf-16-be', '\t', ['Time', 'A', 'B']),
            ('semicolon.csv', '\u65f6\u95f4;A;B\n2;3;4\n1;2;3\n', 'gb18030', ';', ['\u65f6\u95f4', 'A', 'B']),
            ('spaces.txt', '2   3 4\n1 2   3\n', 'utf-8', ' ', ['Column 1', 'Column 2', 'Column 3']),
            ('spectrum.xy', '% Header\n// Source\n! Remark\n# Skip\nTitle: Demo\nXYDATA\nTime,A,B\n2,3,4\n1,2,3\n',
             'utf-8', ',', ['Time', 'A', 'B']),
            ('instrument.csv', 'Sample: Instrument test\nStart of data points\n2,3,4\n1,2,3\n',
             'utf-8', ',', ['Column 1', 'Column 2', 'Column 3']),
            ('preamble.txt', 'Signal: Detector\n\nTime A B\n2 3 4\n1 2 3\n',
             'utf-8', ' ', ['Time', 'A', 'B']),
        ]
        for name, text, encoding, delimiter, headers in fixtures:
            with self.subTest(name=name):
                table = self.table(name, text, encoding)
                self.assertEqual(table['delimiter'], delimiter)
                self.assertEqual(table['headers'], headers)
                self.assertEqual(table['numeric_columns'], [0, 1, 2])
                self.assertEqual(table['row_count'], 2)
                self.assertEqual(table['name'], Path(name).stem)
                np.testing.assert_array_equal(table['columns'][1], [3, 2])
                if name == 'spectrum.xy':
                    self.assertEqual(table['preamble'], ['% Header', '// Source', '! Remark', '# Skip', 'Title: Demo', 'XYDATA'])

    def test_sparse_columns_quoted_fields_and_stable_pairs(self):
        table = self.table('gaps.csv', 'Time,A,B,Sparse,Note\n3,20,0,,"a\nb"\n1,,12,,ok\n'
                           '1,10,18,,ok\n2,inf,9,,ok\n4,NA,4,1,ok\n,30,3,,ok\n')
        self.assertEqual(table['row_count'], 6)
        self.assertEqual(table['numeric_columns'], [0, 1, 2])
        np.testing.assert_array_equal(table['columns'][1], [20, np.nan, 10, np.nan, np.nan, 30])
        x, y, x_name, y_name = plot.extract_xy(table, 0, 2, sort_x=True)
        np.testing.assert_array_equal(x, [1, 1, 2, 3, 4])
        np.testing.assert_array_equal(y, [12, 18, 9, 0, 4])
        self.assertEqual((x_name, y_name), ('Time', 'B'))
        x, y, *_ = plot.extract_xy(table, 0, 1, drop_nan=False)
        self.assertFalse(np.shares_memory(x, table['columns'][0]))
        self.assertFalse(np.shares_memory(y, table['columns'][1]))
        self.assertTrue(np.isnan(y[1]))
        with self.assertRaisesRegex(ValueError, 'numeric'):
            plot.extract_xy(table, 0, 4)
        separate = self.table('separate.csv', 'x,y\n1,\n2,\n,3\n,4\n')
        with self.assertRaisesRegex(ValueError, 'paired finite'):
            plot.extract_xy(separate, 0, 1)
        early_gap = self.table('early_gap.csv', 'x,y\n,NA\n3,10\n4,12\n')
        self.assertEqual(early_gap['headers'], ['x', 'y'])
        np.testing.assert_array_equal(early_gap['columns'][0], [np.nan, 3, 4])

    def test_single_numeric_series_and_invalid_tables(self):
        table = self.table('one_column.txt', 'Signal\n10\n12\n14\n')
        self.assertEqual(table['numeric_columns'], [0])
        series = plot.make_series_from_table(table)[0]
        self.assertEqual((series['x_col'], series['x_name'], series['y_col']), (-1, 'Index', 0))
        np.testing.assert_array_equal(series['x'], [0, 1, 2])
        table = self.table('one_numeric.csv', 'Name,Signal\nfirst,10\nsecond,NA\nthird,14\n')
        series = plot.make_series_from_table(table, palette=['#abcdef'], color_offset=1)[0]
        self.assertEqual((series['y_col'], series['color']), (1, '#abcdef'))
        np.testing.assert_array_equal(series['x'], [0, 2])
        for text in ('Value\n1\n', 'Time,Signal\nNo,Data\n', 'a,b\n2,\n,3\n'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'two finite values'):
                self.table('invalid.csv', text)

    def test_all_normalization_baseline_and_smoothing_modes(self):
        x = np.arange(7, dtype=float)
        y = np.array([2, 2, 4, 10, 5, 2, 2], dtype=float)
        original = y.copy()
        series = dict(x=x, y=y)
        expected = {'raw': y, 'max1': y / 10, 'pct100': y * 10, 'minmax': (y - 2) / 8,
                    'zscore': (y - y.mean()) / y.std(), 'range': y / 5}
        for mode in plot.NORM_MODES:
            with self.subTest(norm=mode):
                data = plot.process_series(series, dict(norm_mode=mode, norm_low=4, norm_high=5))
                np.testing.assert_allclose(data['y'], expected[mode])
                np.testing.assert_array_equal(data['raw_y'], original)
        for mode in plot.BASELINE_MODES:
            data = plot.process_series(series, dict(baseline_mode=mode))
            np.testing.assert_allclose(data['y'] + data['baseline'], original)
            if mode == 'none':
                np.testing.assert_array_equal(data['baseline'], np.zeros_like(y))
            else:
                self.assertAlmostEqual(data['y'][0], 0)
        smoothed = plot.process_series(series, dict(smooth_window=4))
        self.assertLess(smoothed['peak_max'], y.max())
        np.testing.assert_allclose(plot.process_series(dict(x=x, y=x ** 2), dict(smooth_window=5))['y'], x ** 2, atol=1e-12)
        np.testing.assert_array_equal(y, original)
        self.assertFalse(np.shares_memory(smoothed['x'], x))
        for mode in ('zscore', 'minmax'):
            np.testing.assert_array_equal(plot.process_series(dict(x=x, y=np.ones(7)), dict(norm_mode=mode))['y'], np.zeros(7))

    def test_all_styles_all_layouts_and_series_overrides(self):
        series = self.series()
        figure = Figure()
        for layout in plot.LAYOUTS:
            for style in plot.PLOT_STYLES:
                with self.subTest(layout=layout, style=style):
                    opts = dict(layout=layout, plot_style=style, open_axes=True, outward_ticks=True)
                    info = plot.render_csv(series, opts, figure)
                    self.assertEqual(info['axes_count'], 2 if layout == 'grid' else 1)
                    self.assertEqual(info['rendered_series'], 2)
                    self.assertEqual(figure.axes[0].get_xlabel(), 'Time')
                    self.assertEqual(figure.axes[0].get_ylabel(), 'Detector A')
                    self.assertFalse(figure.axes[0].spines['right'].get_visible())
                    ax = figure.axes[0]
                    if style in ('line', 'line_marker', 'stem', 'area'):
                        self.assertTrue(ax.lines)
                    if style in ('scatter', 'stem', 'area'):
                        self.assertTrue(ax.collections)
                    if layout == 'stack' and style == 'stem':
                        lower = np.array(ax.collections[0].get_segments())[:, :, 1]
                        upper = np.array(ax.collections[1].get_segments())[:, :, 1]
                        self.assertLess(lower.max(), upper.min())
        series[0].update(style='line_marker', linewidth=2.5, marker='D', linestyle='--')
        plot.render_csv([series[0]], dict(plot_style='scatter', norm_mode='max1', legend_loc='upper right'), figure)
        ax = figure.axes[0]
        line = ax.lines[0]
        self.assertEqual((line.get_linewidth(), line.get_linestyle(), line.get_marker()), (2.5, '--', 'D'))
        self.assertEqual(ax.get_ylabel(), 'Detector A (normalized)')
        self.assertIsNotNone(ax.get_legend())

    def test_inverted_log_axes_and_validation(self):
        figure = Figure()
        series = self.series()[0]
        opts = dict(x_scale='log', y_scale='log', invert_x=True, invert_y=True, plot_style='area',
                    xmin=1, xmax=5, ymin=1, ymax=20)
        info = plot.render_csv([series], opts, figure)
        ax = figure.axes[0]
        self.assertEqual((ax.get_xscale(), ax.get_yscale()), ('log', 'log'))
        self.assertTrue(ax.xaxis_inverted() and ax.yaxis_inverted())
        self.assertEqual((info['x_range'], info['y_range']), ((5, 1), (20, 1)))
        self.assertGreater(ax.collections[0].get_paths()[0].vertices[:, 1].min(), 0)
        old_axes = ax
        for axis in ('x', 'y'):
            bad = dict(series, **{axis: np.array([-1, 2, 3, 4])})
            with self.subTest(axis=axis), self.assertRaisesRegex(ValueError, f'Logarithmic {axis.upper()} axis'):
                plot.render_csv([bad], opts, figure)
        with self.assertRaisesRegex(ValueError, 'positive plotted values and limits'):
            plot.render_csv([series], dict(opts, xmin=0), figure)
        self.assertIs(figure.axes[0], old_axes)

    def test_preview_decimation_only_on_monotonic_lines_and_areas(self):
        x = np.linspace(1, 20, 2000)
        y = np.sin(x)
        series = dict(x=x, y=y)
        figure = Figure()
        for style in ('line', 'area'):
            opts = dict(plot_style=style)
            plot.render_csv([series], opts, figure, max_points=60)
            self.assertLessEqual(len(figure.axes[0].lines[0].get_xdata()), 60)
            plot.render_csv([series], opts, figure, purpose='export', max_points=60)
            self.assertEqual(len(figure.axes[0].lines[0].get_xdata()), len(x))
        plot.render_csv([dict(series, x=np.r_[x[:1000], x[1000:][::-1]])], {}, figure, max_points=60)
        self.assertEqual(len(figure.axes[0].lines[0].get_xdata()), len(x))
        plot.render_csv([series], dict(plot_style='line_marker'), figure, max_points=60)
        self.assertEqual(len(figure.axes[0].lines[0].get_xdata()), len(x))

    def test_figure_formats_and_atomic_processed_csv(self):
        series = self.series()
        figure = Figure()
        FigureCanvasAgg(figure)
        opts = dict(plot_style='area', baseline_mode='min', norm_mode='pct100', width_in=5, height_in=4, dpi=120)
        plot.render_csv(series, opts, figure, purpose='export')
        for extension, signature in [('png', b'PNG'), ('svg', b'<svg'), ('pdf', b'%PDF')]:
            out = self.root / f'figure.{extension}'
            with atomic_output(out) as stream:
                figure.savefig(stream, format=extension, dpi=opts['dpi'])
            self.assertIn(signature, out.read_bytes()[:1024])
            if extension == 'png':
                with Image.open(out) as image:
                    self.assertEqual(image.size, (600, 480))
                    image.verify()
        series[0]['show'], series[1]['export'] = False, False
        destination = self.root / 'processed.csv'
        self.assertEqual(plot.export_csv_data(destination, series, opts), 4)
        before = destination.read_bytes()
        self.assertTrue(before.startswith(codecs.BOM_UTF8))
        with destination.open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([float(row['y']) for row in rows], [0, 100, 100 * 3 / 7, 0])
        self.assertEqual([float(row['raw_y']) for row in rows], [5, 12, 8, 5])
        self.assertEqual([float(row['baseline']) for row in rows], [5, 5, 5, 5])
        with self.assertRaises(ValueError):
            plot.export_csv_data(destination, [series[0], dict(series[1], export=True, y=np.array([0]))], opts)
        self.assertEqual(destination.read_bytes(), before)


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Regression tests for the shared backend and its Tk lifecycle."""
import builtins
import io
import json
import os
import plistlib
import runpy
import sys
import tempfile
import time
import tkinter as tk
import unittest
import warnings
from argparse import Namespace
from contextlib import ExitStack, suppress
from pathlib import Path
from threading import Event, get_ident
from tkinter import messagebox
from unittest.mock import patch

import numpy as np
import tifffile
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from labstudio import dnd, state_sync  # noqa: E402
from labstudio.async_tasks import TaskRunner  # noqa: E402
from labstudio.i18n import T, get_language, set_language  # noqa: E402
from labstudio.nmr import core as nmr_core  # noqa: E402
from labstudio.tem import tem_scalebar_distribution as tem_core  # noqa: E402
from labstudio.xrd import xrd_core  # noqa: E402


def xrd_sample(path):
    path.write_text('2theta,Yobs,Bkg\n20,2,1\n30,5,1\n40,3,1\n', encoding='utf-8')
    return path


def pixels(figure):
    image = io.BytesIO()
    figure.savefig(image, format='png', dpi=100)
    image.seek(0)
    with Image.open(image) as result:
        return np.array(result)


def allocate_hdrop(paths):
    import ctypes as ct
    import struct
    from ctypes import wintypes as win

    kernel32 = ct.WinDLL('kernel32', use_last_error=True)
    kernel32.GlobalAlloc.argtypes, kernel32.GlobalAlloc.restype = (win.UINT, ct.c_size_t), win.HGLOBAL
    kernel32.GlobalLock.argtypes, kernel32.GlobalLock.restype = (win.HGLOBAL,), ct.c_void_p
    kernel32.GlobalUnlock.argtypes, kernel32.GlobalUnlock.restype = (win.HGLOBAL,), win.BOOL
    kernel32.GlobalFree.argtypes, kernel32.GlobalFree.restype = (win.HGLOBAL,), win.HGLOBAL
    names = ('\0'.join(map(str, paths)) + '\0\0').encode('utf-16-le')
    data = struct.pack('<IiiII', 20, 0, 0, 0, 1) + names
    block = kernel32.GlobalAlloc(2, len(data))
    if not block:
        raise ct.WinError(ct.get_last_error())
    address = kernel32.GlobalLock(block)
    if not address:
        error = ct.WinError(ct.get_last_error())
        kernel32.GlobalFree(block)
        raise error
    ct.memmove(address, data, len(data))
    kernel32.GlobalUnlock(block)
    return block, kernel32.GlobalFree


class BackendCase(unittest.TestCase):
    def setUp(self):
        self.context = ExitStack()
        self.addCleanup(self.context.close)
        self.addCleanup(set_language, get_language())


class DataTests(BackendCase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(self.context.enter_context(tempfile.TemporaryDirectory()))

    def test_bruker_metadata_reads_close_files(self):
        experiment = self.tmp / 'Sample' / '1'
        pdata = Path(nmr_core.write_demo_bruker(str(experiment)))
        (pdata / 'title').write_text('Café sample\nSecond line', encoding='latin-1')

        # File finalizers report warnings raised as errors through the unraisable hook.
        with warnings.catch_warnings(), patch.object(sys, 'unraisablehook') as unraisable:
            warnings.simplefilter('error', ResourceWarning)
            parameters = nmr_core.read_jcamp(experiment / 'acqus')
            items = nmr_core.scan(self.tmp)

        self.assertEqual(parameters['NUC1'], '1H')
        self.assertEqual([item['title'] for item in items], ['Café sample'])
        unraisable.assert_not_called()

    def test_scan_icloud_placeholders_and_dataless_files_without_opening_them(self):
        root = self.tmp / 'Bruker'
        dataless, readable = set(), set()
        cases = (
            ('offline', '.acqus.icloud', '1r', None),
            ('offline', 'acqus', '.1r.icloud', None),
            ('offline', '.acqus.icloud', '.1r.icloud', None),
            ('offline', 'acqus', '1r', 'acqus'),
            ('offline', 'acqus', '1r', '1r'),
            ('1H', 'acqus', '1r', 'title'),
            ('1H', 'acqus', '1r', None),
            (None, 'acqus', '1r', None),
        )
        for number, (kind, acqus, signal, flagged) in enumerate(cases, 1):
            exp = root / str(number)
            pdata = exp / 'pdata' / '1'
            pdata.mkdir(parents=True)
            (exp / acqus).write_text('##$NUC1= <1H>\n##$SOLVENT= <CDCl3>\n', encoding='latin-1')
            (pdata / signal).write_bytes(b'\0' * 4)
            (pdata / 'procs').write_text('##$SI= 1\n', encoding='latin-1')
            (pdata / 'title').write_text('Local title\n', encoding='latin-1')
            if flagged:
                dataless.add((exp if flagged == 'acqus' else pdata) / flagged)
            if kind == '1H':
                readable.add(exp / acqus)
                if flagged != 'title':
                    readable.add(pdata / 'title')
            if kind is None:
                (exp / '.acqu2s.icloud').touch()

        real_stat = os.stat

        def stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if Path(path) in dataless:
                return Namespace(st_mode=result.st_mode, st_flags=0x40000000)
            return result

        def read(path, *args, **kwargs):
            self.assertIn(Path(path), readable)
            return builtins.open(path, *args, **kwargs)

        with patch.object(nmr_core.os, 'stat', side_effect=stat) as stat_call:
            with patch.object(nmr_core, 'open', side_effect=read, create=True) as opened:
                items = nmr_core.scan(root)
            for path in dataless:
                stat_call.assert_any_call(str(path), follow_symlinks=False)
        self.assertCountEqual((Path(call.args[0]) for call in opened.call_args_list), readable)
        self.assertEqual([(item['expno'], item['kind']) for item in items],
                         [(str(i), case[0]) for i, case in enumerate(cases, 1) if case[0] is not None])
        self.assertEqual([item['title'] for item in items], [''] * 6 + ['Local title'])
        self.assertTrue(nmr_core._is_dataless(root / 'missing'))

    def test_mac_packaging_writes_document_types_and_hidden_imports(self):
        module = runpy.run_path(str(ROOT / 'packaging' / 'build.py'))
        self.assertLessEqual({'labstudio.dnd', 'labstudio.async_tasks', 'labstudio.state_sync'}, set(module['HIDDEN']))
        self_tested = []

        def build_app(onefile, name, bundle_id):
            self.assertFalse(onefile)
            contents = self.tmp / 'dist' / f'{name}.app' / 'Contents'
            contents.mkdir(parents=True)
            (contents / 'Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier': bundle_id}))

        def run(args):
            if args[0] == 'ditto':
                args[-1].touch()

        build_mac = module['build_mac']
        with patch.dict(build_mac.__globals__, ROOT=self.tmp, RELEASE=self.tmp / 'release', ARCH='arm64',
                        pyinstaller=build_app, self_test=lambda executable, variant: self_tested.append((executable, variant)),
                        run=run):
            build_mac(xrd_compat=True)
        contents = self.tmp / 'dist' / 'XRD Plotter.app' / 'Contents'
        info = plistlib.loads((contents / 'Info.plist').read_bytes())
        self.assertEqual(info['CFBundleIdentifier'], module['XRD_BUNDLE_ID'])
        self.assertEqual(info['CFBundleShortVersionString'], module['VERSION'])
        self.assertIs(info['NSRequiresAquaSystemAppearance'], False)
        self.assertEqual(info['LSApplicationCategoryType'], 'public.app-category.education')
        entries = info['CFBundleDocumentTypes']
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(entry['CFBundleTypeRole'] == 'Viewer' and entry['LSHandlerRank'] == 'Alternate'
                            for entry in entries))
        self.assertEqual(entries[0]['CFBundleTypeExtensions'],
                         ['csv', 'tsv', 'txt', 'dat', 'xy', 'xye', 'xra', 'asc', 'cif', 'instprm', 'prm', 'pdf', 'tif', 'tiff', 'ms', 'json'])
        for mod in ('labstudio.rietveld.view', 'labstudio.gcms.view', 'labstudio.csvplot.view'):
            self.assertIn(mod, module['HIDDEN'])
        self.assertEqual(entries[1]['LSItemContentTypes'], ['public.data', 'public.content', 'public.folder'])
        self.assertEqual(self_tested, [(contents / 'MacOS' / 'XRD Plotter', 'xrd-compat')])

    def test_cocoa_point_and_pasteboard_file_reference_urls(self):
        top = Namespace(winfo_rootx=lambda: -150, winfo_rooty=lambda: 40, winfo_height=lambda: 480)
        window = Namespace(winfo_toplevel=lambda: top)
        self.assertEqual(dnd._cocoa_screen_point(window, dnd._NSPoint(-12.75, 95.25)), (-163, 425))

        calls = {
            (20, b'pasteboardItems'): 21,
            (22, b'stringForType:', 41): 23,
            (51, b'URLWithString:', 23): 24,
            (24, b'filePathURL'): 25,
            (25, b'path'): 26,
            (20, b'propertyListForType:', 42): 27,
        }
        arrays = {None: (), 21: (22,), 27: (28, 29)}
        text = {26: '/Volumes/样品/e\u0301 pattern.csv', 28: '/Users/test/My Data'}
        objc = Namespace(
            cls={b'NSURL': 51, b'NSArray': 52, b'NSString': 53}.__getitem__,
            string={b'public.file-url': 41, b'NSFilenamesPboardType': 42}.__getitem__,
            send=lambda obj, name, result=None, *args: calls[(obj, name, *(arg.value for arg in args))],
            elements=arrays.__getitem__,
            is_kind=lambda obj, cls: (obj, cls) in ((27, 52), (28, 53)),
            text=text.__getitem__,
        )
        self.assertEqual(dnd._cocoa_drop_paths(objc, 20), [Path(text[26])])
        calls[20, b'pasteboardItems'] = None
        self.assertEqual(dnd._cocoa_drop_paths(objc, 20), [Path(text[28])])

    def test_sample_cache_uses_file_revision_and_keeps_metadata_private(self):
        source = xrd_sample(self.tmp / 'sample.csv')
        xrd_core.clear_sample_cache()
        self.addCleanup(xrd_core.clear_sample_cache)
        with patch.object(xrd_core, 'open', wraps=builtins.open, create=True) as read:
            first = xrd_core.read_sample(source)
            first.update(label='edited', color='red', order_id='edited')
            cached = xrd_core.read_sample(str(source))
            self.assertEqual(read.call_count, 1)
            self.assertIsNot(first, cached)
            self.assertEqual(cached['label'], 'sample')
            self.assertNotIn('color', cached)
            self.assertNotIn('order_id', cached)
            self.assertIs(first['normalized'], cached['normalized'])
            self.assertFalse(cached['normalized'].flags.writeable)

            stat = source.stat()
            source.write_text(source.read_text().replace('30,5,1', '30,9,1'), encoding='utf-8')
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            self.assertEqual(source.stat().st_size, stat.st_size)
            self.assertEqual(xrd_core.read_sample(source)['normalization_max'], 8)
            self.assertEqual(read.call_count, 2)

            stat = source.stat()
            with source.open('a', encoding='utf-8') as stream:
                stream.write('50,20,1\n')
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(xrd_core.read_sample(source)['normalization_max'], 19)
            self.assertEqual(read.call_count, 3)
            xrd_core.clear_sample_cache()
            xrd_core.read_sample(source)
            self.assertEqual(read.call_count, 4)

    def test_two_column_xrd_patterns_and_comment_handling(self):
        xrd_core.clear_sample_cache()
        self.addCleanup(xrd_core.clear_sample_cache)
        cases = {
            'scan.csv': 'intensity,2theta\n10,30\n5,20\n',
            'scan.txt': 'Instrument 1 Series\n# note\n! note\n30 10\n; note\n20 5\n',
            'scan.dat': 'Detector counts\n// note\n* note\n30 10\n20 5\n',
            'scan.xy': '# 2theta;counts;"Detector, mode"\n30;10\n; note\n20;5\n',
            'scan.asc': '2theta\ty\n30\t10\n20\t5\n',
        }
        for filename, text in cases.items():
            with self.subTest(filename=filename):
                path = self.tmp / filename
                path.write_text(text, encoding='utf-8-sig')
                with patch.object(xrd_core, 'open', wraps=builtins.open, create=True) as read:
                    row = xrd_core.read_sample(path)
                    cached = xrd_core.read_sample(path)
                    self.assertEqual(read.call_count, 1)
                self.assertIsNot(row, cached)
                for key, expected in (('x', [20, 30]), ('obs', [5, 10]), ('background', [0, 0]),
                                      ('corrected', [5, 10]), ('normalized', [.5, 1])):
                    np.testing.assert_array_equal(row[key], expected)
                    self.assertFalse(row[key].flags.writeable)
                    self.assertIs(row[key], cached[key])

        path = self.tmp / 'refined.csv'
        path.write_text('"# 2theta",Yobs,Bkg,comment\n30,10,3,"first\n# second"\n20,6,2\n', encoding='utf-8')
        row = xrd_core.read_sample(path)
        np.testing.assert_array_equal(row['corrected'], [4, 7])
        np.testing.assert_array_equal(row['background'], [2, 3])
        self.assertEqual(row['normalization_max'], 7)

        path = self.tmp / 'broken.dat'
        path.write_text('Instrument data\n20 5\nnot data\n30 10\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'invalid data on line 3'):
            xrd_core.read_sample(path)
        path.write_text('20 5\n30 nan\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'need at least two finite data rows'):
            xrd_core.read_sample(path)

    def test_xrd_file_classification(self):
        def scan_csv(count):
            return '# Scan\n# Two_Theta,Intensity\nbad,row\n' + ''.join(f'{i / 2},100\n' for i in range(count))

        cases = {
            'refinement.csv': ('2theta,Yobs,Bkg\n20,10,2\n30,8,1\n', 'sample'),
            'continuous.csv': (scan_csv(100), 'sample'),
            'short-continuous.csv': (scan_csv(99), 'sample'),
            'discrete.csv': ('2theta,rel_int\n20,30\n28,90\n42.5,15\n', 'card'),
            'hkl.csv': ('twotheta,intensity,h,k,l\n20,5,1,0,0\n', 'card'),
            'headerless.csv': ('20,4\n30,8\n', 'sample'),
            'counts.csv': ('2theta,Counts\n20,4\n30,8\n', 'sample'),
            'notes.txt': ('20 4\n30 8\n', 'sample'),
            'data.dat': ('', 'sample'),
            'data.asc': ('', 'sample'),
            'raw.xy': ('', 'sample'),
            'Phase_REF.xy': ('', 'card'),
            'powder-card.xy': ('', 'card'),
            'powderCard.xy': ('20 50\n30 100\n', 'card'),
            'Refined_CuO.xy': ('20 4\n21 8\n', 'sample'),
            'scan_with_d.csv': ('2theta,intensity,d\n20,4,4.4\n21,8,4.2\n22,5,4.0\n', 'sample'),
            'sparse-reflections.csv': ('2theta,intensity,d\n20,4,4.4\n23,8,3.9\n37,5,2.4\n', 'card'),
            'ref.PDF': ('', 'card'),
            'structure.cif': ('', 'card'),
            'README.TXT': ('', None),
            'unrelated.svg': ('', None),
        }
        for filename, (text, expected) in cases.items():
            with self.subTest(filename=filename):
                path = self.tmp / filename
                path.write_text(text, encoding='utf-8')
                self.assertEqual(xrd_core.classify_xrd_file(str(path)), expected)
        self.assertIsNone(xrd_core.classify_xrd_file(self.tmp / 'missing.txt'))
        self.assertIsNone(xrd_core.classify_xrd_file(self.tmp))
        for spacing in ('d', 'd_spacing'):
            alias_card = self.tmp / f'aliased-{spacing}.csv'
            alias_card.write_text(f'Two_Theta;Intensity;{spacing}\n! reflection list\n20;50;4.44\n30;100;2.98\n', encoding='utf-8')
            self.assertEqual(xrd_core.classify_xrd_file(alias_card), 'card')
            np.testing.assert_array_equal(xrd_core.read_card(alias_card)['peaks'], [[20, 50], [30, 100]])

    def test_reused_figure_matches_fresh_pixels_and_retains_canvas(self):
        sample = xrd_core.read_sample(xrd_sample(self.tmp / 'sample.csv'))
        cards = [{'label': 'Standard', 'peaks': np.array([[20, 90], [30, 100]])}]
        existing = Figure(figsize=(3, 2), facecolor='red')
        canvas = FigureCanvasAgg(existing)
        existing.add_subplot().plot([1, 2])
        existing.suptitle('Previous title')
        for samples, references, options in (
                ([sample], cards, {'width_cm': 17, 'height_cm': 9, 'title': 'New title'}),
                ([sample], [], {'width_cm': 13}),
                ([], [], {'width_cm': 12})):
            with self.subTest(options=options):
                fresh = xrd_core.make_figure(samples, references, **options)
                reused = xrd_core.make_figure(samples, references, **options, fig=existing)
                self.assertIs(reused, existing)
                self.assertIs(reused.canvas, canvas)
                np.testing.assert_array_equal(pixels(fresh), pixels(reused))

    def test_tem_output_planning_never_opens_image_and_protects_all_originals(self):
        source = self.tmp / 'source.tif'
        args = Namespace(output_dir=self.tmp / 'export')
        stem = args.output_dir / 'source_scalebar'
        self.assertEqual(tem_core.planned_tem_outputs(source, args),
                         (stem, ['png', 'tif'], [f'{stem}.png', f'{stem}.tif']))
        self.assertFalse(args.output_dir.exists())
        args.tem_name, args.tem_formats = ' Figure 1.PDF ', ['svg', 'png', 'svg']
        stem = args.output_dir / 'Figure 1'
        self.assertEqual(tem_core.planned_tem_outputs(source, args),
                         (stem, ['svg', 'png'], [f'{stem}.svg', f'{stem}.png']))
        args.output_dir, args.tem_formats = self.tmp, ['tif']
        args.tem_name = source.name
        with self.assertRaisesRegex(ValueError, '^Output must differ from input$'):
            tem_core.planned_tem_outputs(source, args)
        args.protected_inputs = [self.tmp / 'other.tif']
        args.tem_name = 'other'
        with self.assertRaisesRegex(ValueError, '^Output must differ from input$'):
            tem_core.planned_tem_outputs(source, args)

    def test_nmr_core_notes_in_both_languages(self):
        dept = nmr_core.write_demo_bruker(str(self.tmp / 'sample' / '2'), nuc='13C', pulprog='dept90')
        carbon = self.tmp / 'sample' / '1'
        selenium = nmr_core.write_demo_bruker(str(self.tmp / 'se' / '1'), nuc='77Se', solvent='Acetone')
        for language, missing_carbon, unknown_solvent, inherited in (
                ('en', 'TopSpin referencing (no 13C spectrum of this sample)',
                 'TopSpin referencing (no solvent rule for 77Se / Acetone)',
                 'from 13C of the same sample (cdcl3 13C 77.16 ppm)'),
                ('zh', 'TopSpin 原始定标（该样品无 13C 谱）',
                 'TopSpin 原始定标（无 77Se / Acetone 溶剂规则）',
                 '来自同一样品的 13C 谱（cdcl3 13C 77.16 ppm）')):
            with self.subTest(language=language):
                set_language(language)
                with patch.object(nmr_core, 'sibling_13c', return_value=None):
                    self.assertEqual(nmr_core.auto_reference(dept), (0, missing_carbon))
                self.assertEqual(nmr_core.auto_reference(selenium), (0, unknown_solvent))
                nmr_core.write_demo_bruker(str(carbon), nuc='13C', sw=200, offset=190, sf=125.7,
                                           peaks=((77.12, 1.0, .02),))
                shift, note = nmr_core.auto_reference(dept)
                self.assertAlmostEqual(shift, .04, delta=.01)
                self.assertEqual(note, inherited)

    def test_nmr_overlap_messages_in_both_languages(self):
        figure = Figure()
        ax = figure.add_subplot(xlim=(0, 1), ylim=(0, 1))
        left = ax.text(.1, .4, 'A', fontsize=16, va='bottom')
        right = ax.text(.1, .4, 'B', fontsize=16, va='bottom')
        outside = figure.text(1.02, .5, 'C')
        lines_x = np.linspace(.05, .5, 200)
        line, = ax.plot(lines_x, np.full_like(lines_x, .42))
        line._nmr_trace = 'trace'
        labels = [left, right, outside]
        for label in labels:
            label._nmr_id = label.get_text()
        for language, expected in (
                ('en', {'"A" overlaps "B"', '"A" crosses a spectrum', '"C" is outside the figure'}),
                ('zh', {'「A」与「B」重叠', '「A」穿过谱线', '「C」超出图框'})):
            with self.subTest(language=language):
                set_language(language)
                issues = nmr_core.check_overlaps(figure, labels, [ax])
                self.assertLessEqual(expected, {issue['msg'] for issue in issues})

    def test_cdcl3_default_trace_name_avoids_solvent_peak(self):
        set_language('en')
        pdata = nmr_core.write_demo_bruker(str(self.tmp / 'Sample_A' / '1'),
                                           peaks=((7.26, 1.0, .003), (2.15, .45, .005)))
        doc = nmr_core.default_doc()
        trace = nmr_core.new_trace(pdata)
        doc['traces'] = [trace]
        label_id = 'name:' + trace['id']
        message = '"Sample_A" crosses a spectrum'
        fig = Figure(figsize=doc['figsize'])
        auto = nmr_core.render(doc, fig)
        self.assertGreater(next(t for t in auto['labels'] if t._nmr_id == label_id).get_position()[1], doc['name_y'])
        self.assertFalse(any(issue['msg'] == message for issue in auto['issues']))
        self.assertEqual(doc['offsets'], {})
        doc['offsets'][label_id] = [0, 0]
        manual = nmr_core.render(doc, fig)
        self.assertEqual(next(t for t in manual['labels'] if t._nmr_id == label_id).get_position()[1], doc['name_y'])
        self.assertIn({'ids': [label_id], 'msg': message}, manual['issues'])


class TkTests(BackendCase):
    def setUp(self):
        super().setUp()
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.destroy_root)

    def destroy_root(self):
        with suppress(tk.TclError):
            for job in self.after_jobs():
                self.root.after_cancel(job)
            self.root.destroy()

    def after_jobs(self):
        return self.root.tk.splitlist(self.root.tk.call('after', 'info'))

    def wait_until(self, condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.005)
        self.assertTrue(condition())

    def make_runner(self):
        runner = TaskRunner(self.root)
        self.addCleanup(runner.close)
        self.assertFalse(self.after_jobs())
        return runner

    def test_update_status_refreshes_without_restarting_work(self):
        from labstudio.paths import APP_VERSION
        from labstudio.update.manager import UpdateManager

        self.root.show_update_button = lambda release: None
        self.root.status = lambda *args, **kwargs: None
        set_language('en')
        manager = UpdateManager(self.root)
        status = manager.status

        def check_status(english, chinese):
            self.assertEqual(status.get(), english)
            for language, text in (('zh', chinese), ('en', english)):
                set_language(language)
                manager.refresh_language()
                self.assertIs(manager.status, status)
                self.assertEqual(status.get(), text)

        check_status(f'Version {APP_VERSION}', f'当前版本 {APP_VERSION}')
        with patch.object(manager, 'work') as work:
            manager.check(manual=False)
            check_status('Checking for updates…', '正在检查更新…')
            self.assertTrue(manager.busy)
            work.assert_called_once()

        manager.on_checked(None)
        check_status(f'Version {APP_VERSION} is up to date.', f'当前版本 {APP_VERSION} 已是最新。')
        release = {'version': '0.2.0'}
        manager.on_checked(release)
        check_status('Version 0.2.0 is available.', '有新版本 0.2.0 可以更新。')

        manager.busy = True
        manager.on_progress((50, 100))
        check_status('Downloading update… 50%', '正在下载更新… 50%')
        self.assertTrue(manager.busy)
        self.assertIs(manager.release, release)

        manager.manual = True
        with patch.object(messagebox, 'showerror'):
            manager.on_error('Connection lost')
        check_status('Update failed: Connection lost', '更新失败：Connection lost')

        folder = Path(self.context.enter_context(tempfile.TemporaryDirectory()))
        ready = folder / 'ready'
        process = Namespace(poll=lambda: 1)
        manager.on_installer((process, ready))
        check_status('Verifying and preparing the replacement…', '正在校验并准备替换…')
        with patch.object(messagebox, 'showerror'):
            self.assertFalse(manager.watch_installer())
        log = folder / 'installer.log'
        check_status(f'Update failed: The installer did not become ready. Details: {log}',
                     f'更新失败：安装程序没有准备好，详情见 {log}')

        ready.touch()
        self.root.close = lambda: None
        manager.on_installer((Namespace(poll=lambda: None), ready))
        self.assertTrue(manager.watch_installer())
        self.assertTrue((folder / 'install-approved').is_file())
        check_status('Restarting to finish the update…', '正在重启以完成更新…')

    def test_task_runner_concurrent_results_errors_and_tk_thread_progress(self):
        runner = self.make_runner()
        results, errors, progress, worker_threads = [], [], [], []
        started = [Event(), Event()]
        finished = Event()
        self.addCleanup(finished.set)
        main_thread = get_ident()

        def work(token, value):
            worker_threads.append(get_ident())
            started[value].set()
            if not finished.wait(5):
                raise TimeoutError()
            token.progress(value, 'test')
            if value:
                raise ValueError('bad input')
            return value

        for value in range(2):
            runner.run(work, value, key=value, on_result=lambda val: results.append((val, get_ident())),
                       on_error=lambda err: errors.append((err, get_ident())),
                       on_progress=lambda val, text: progress.append((val, text, get_ident())))
        self.wait_until(lambda: all(event.is_set() for event in started))
        self.assertEqual(len(set(worker_threads)), 2)
        self.assertNotIn(main_thread, worker_threads)
        finished.set()
        self.wait_until(lambda: not self.after_jobs())
        self.assertEqual(results, [(0, main_thread)])
        self.assertEqual([(str(exc), thread) for exc, thread in errors], [('bad input', main_thread)])
        self.assertIsInstance(errors[0][0], ValueError)
        self.assertCountEqual(progress, [(0, 'test', main_thread), (1, 'test', main_thread)])

    def test_same_key_cancels_old_callbacks_and_close_removes_timer(self):
        self.root.bind('<Destroy>', 'set other_handler 1')
        runner = self.make_runner()
        started, resume, finished = Event(), Event(), Event()
        self.addCleanup(resume.set)
        received = []

        def old_work(token):
            token.progress(0, 'old')
            started.set()
            resume.wait(5)
            token.progress(1, 'old')
            finished.set()
            return 'old'

        stale = runner.run(old_work, key='scan', on_progress=lambda _, text: received.append(text),
                           on_result=received.append)
        self.assertTrue(started.wait(5))
        runner.run(lambda token: 'new', key='scan', on_result=received.append)
        self.assertTrue(stale.cancelled)
        resume.set()
        self.wait_until(lambda: finished.is_set() and not self.after_jobs())
        self.assertEqual(received, ['new'])

        resume.clear()
        one = runner.run(old_work, key='one', on_result=received.append)
        two = runner.run(old_work, key='two', on_result=received.append)
        runner.cancel('one')
        self.assertTrue(one.cancelled)
        self.assertFalse(two.cancelled)
        self.assertEqual(len(self.after_jobs()), 1)
        runner.close()
        runner.close()
        self.assertTrue(two.cancelled)
        self.assertFalse(self.after_jobs())
        self.assertEqual(self.root.bind('<Destroy>'), 'set other_handler 1')
        self.assertEqual(received, ['new'])

    def test_cancel_token_and_window_destroy_leave_no_poll(self):
        runner = self.make_runner()
        resume = Event()
        self.addCleanup(resume.set)
        token = runner.run(lambda token: resume.wait(5), on_result=self.fail)
        token.cancel()
        self.wait_until(lambda: not self.after_jobs())
        pending = runner.run(lambda token: resume.wait(5))
        self.root.destroy()
        self.assertTrue(pending.cancelled)
        self.assertFalse(self.after_jobs())

    def test_cross_runner_paths_release_only_when_the_cancelled_writer_exits(self):
        old, new = self.make_runner(), self.make_runner()
        started, release, waiting_entered = Event(), Event(), Event()
        self.addCleanup(release.set)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'same.png'
            alias = output.parent / '..' / output.parent.name / output.name

            def write_old(token):
                started.set()
                if not release.wait(5):
                    raise TimeoutError()
                output.write_bytes(b'old')

            def write_new(token):
                waiting_entered.set()
                output.write_bytes(b'new')

            old.run(write_old, paths=[output])
            self.assertTrue(started.wait(5))
            old.close()
            self.assertFalse(new.acquire_paths([alias]))
            cancelled = new.run(write_new, key='cancelled', paths=[alias])
            cancelled.cancel()
            done = Event()
            new.run(write_new, paths=[alias], on_result=lambda _: done.set())
            self.assertFalse(waiting_entered.wait(.10))
            release.set()
            self.wait_until(done.is_set)
            self.assertEqual(output.read_bytes(), b'new')
            self.assertTrue(TaskRunner.acquire_paths([output]))
            TaskRunner.release_paths([output])

    def test_task_runner_start_failure_clears_timer_and_preserves_previous_task(self):
        runner = self.make_runner()
        with patch('labstudio.async_tasks.Thread.start', side_effect=RuntimeError('start failed')):
            with self.assertRaisesRegex(RuntimeError, 'start failed'):
                runner.run(lambda token: None, paths=['output.png'])
        self.assertFalse(self.after_jobs())
        released = Event()
        self.addCleanup(released.set)
        old = runner.run(lambda token: released.wait(5))
        with patch('labstudio.async_tasks.Thread.start', side_effect=RuntimeError('start failed')):
            with self.assertRaisesRegex(RuntimeError, 'start failed'):
                runner.run(lambda token: None)
        self.assertFalse(old.cancelled)
        released.set()
        self.wait_until(lambda: not self.after_jobs())

    def test_macos_open_document_routes_and_restores_the_previous_handler(self):
        interpreter = self.root.tk
        name = '::tk::mac::OpenDocument'
        interpreter.call('namespace', 'eval', '::tk::mac', '')
        interpreter.call('proc', name, 'args', 'return [linsert $args 0 original]')
        first, second = [], []
        paths = ['/Users/test/with space.csv', '/Users/test/显微图像.tif']
        cleanup_first = dnd._enable_macos_open_document(self.root, lambda *args: first.append(args))
        self.addCleanup(cleanup_first)
        interpreter.call(name, paths[0], '', paths[1])
        self.assertEqual(first, [])
        self.root.update_idletasks()
        self.assertEqual(first, [(list(map(Path, paths)), None, None)])

        cleanup_second = dnd._enable_macos_open_document(self.root, lambda *args: second.append(args))
        self.addCleanup(cleanup_second)
        cleanup_first()
        interpreter.call(name, *paths)
        self.root.update_idletasks()
        self.assertEqual(second, [(list(map(Path, paths)), None, None)])
        interpreter.call(name, *paths)
        self.assertTrue(self.after_jobs())
        cleanup_second()
        self.assertFalse(self.after_jobs())
        self.assertEqual(interpreter.call(name, *paths), ('original', *paths))
        self.root.update_idletasks()
        self.assertEqual(len(second), 1)

        interpreter.call('rename', name, '')
        cleanup = dnd._enable_macos_open_document(self.root, lambda *args: self.fail('empty drop'))
        self.addCleanup(cleanup)
        interpreter.call(name, '', '')
        self.assertFalse(self.after_jobs())
        cleanup()
        self.assertFalse(interpreter.call('info', 'commands', name))

    @unittest.skipUnless(sys.platform == 'darwin', 'Native macOS Aqua file drop')
    def test_macos_cocoa_registers_when_the_tk_window_maps(self):
        if self.root.tk.call('tk', 'windowingsystem') != 'aqua':
            self.skipTest('Tk Aqua required')
        self.root.title(f'Cocoa file-drop test {id(self.root)}')
        with patch.object(dnd, '_enable_tkdnd', return_value=None):
            cleanup = dnd.enable_file_drop(self.root, lambda paths: None)
        self.addCleanup(cleanup)

        def registered():
            return [view for view, target in dnd._LIVE_COCOA_TARGETS.items() if target.top is self.root]

        self.assertFalse(registered())
        self.root.deiconify()
        self.wait_until(registered)
        cleanup()
        self.assertFalse(registered())
        self.assertFalse(self.after_jobs())

    def test_tkdnd_list_and_cleanup_keep_other_bindings(self):
        raw = r'{C:\a b\c.csv} D:/d.csv'
        expected = [Path(r'C:\a b\c.csv'), Path('D:/d.csv')]
        self.assertEqual(dnd.parse_tkdnd_files(None, raw), expected)
        self.assertEqual(dnd.parse_tkdnd_files(self.root, raw), expected)
        self.assertEqual(dnd.parse_tkdnd_files(None, ''), [])
        calls, received = [], []
        self.root.tk.call('namespace', 'eval', 'tkdnd', '')
        self.root.tk.createcommand('tkdnd::drop_target', lambda *args: calls.append(args))
        self.root.bind('<<Drop>>', 'set test_drop 1')
        cleanup = dnd.enable_file_drop(self.root, received.append)
        self.addCleanup(cleanup)
        command = self.root.bind('<<Drop>>').splitlines()[-1].split()[0]
        self.assertEqual(self.root.tk.call(command, raw), 'copy')
        self.assertEqual(received, [expected])
        cleanup()
        self.assertEqual(self.root.bind('<<Drop>>'), 'set test_drop 1')
        self.assertEqual(calls, [('register', '.', 'DND_Files'), ('unregister', '.')])

        events = []
        cleanup = dnd.enable_file_drop(self.root, lambda *args: events.append(args),
                                       on_drag_state=lambda *args: events.append(args))
        self.addCleanup(cleanup)
        motion = self.root.bind('<<DropPosition>>').split()[0]
        command = self.root.bind('<<Drop>>').splitlines()[-1].split()[0]
        self.assertEqual(self.root.tk.call(motion, -10, 50), 'copy')
        self.assertEqual(self.root.tk.call(command, raw, -25, 60), 'copy')
        self.assertEqual(events, [(True, -10, 50), (False, None, None), (expected, -25, 60)])
        cleanup()
        self.assertEqual(self.root.bind('<<DropPosition>>'), '')

    @unittest.skipUnless(sys.platform == 'win32', 'Native Windows file drop')
    def test_native_drop_delivers_unicode_and_cleans_up_pending_idle(self):
        import ctypes
        from ctypes import wintypes as win

        user32 = ctypes.WinDLL('user32')
        user32.GetParent.argtypes, user32.GetParent.restype = (win.HWND,), win.HWND
        user32.GetWindowLongW.argtypes, user32.GetWindowLongW.restype = (win.HWND, ctypes.c_int), ctypes.c_long
        user32.SendMessageW.argtypes = (win.HWND, win.UINT, win.WPARAM, win.LPARAM)
        user32.SendMessageW.restype = ctypes.c_ssize_t

        self.root.update_idletasks()
        inner = self.root.winfo_id()
        window = user32.GetParent(inner) or inner
        paths = [Path('C:/with space/测试.csv'), Path('C:/directory')]

        def send_drop():
            block, _ = allocate_hdrop(paths)
            user32.SendMessageW(window, 0x0233, block, 0)

        received = []
        with patch.object(dnd, '_enable_tkdnd', return_value=None):
            with patch.object(dnd, '_register_ole_target', return_value=None):
                cleanup = dnd.enable_file_drop(self.root, received.append)
        self.addCleanup(cleanup)
        self.assertTrue(user32.GetWindowLongW(window, -20) & 0x10)
        send_drop()
        self.assertEqual(received, [])
        self.root.update_idletasks()
        self.assertEqual(received, [paths])
        send_drop()
        self.assertTrue(self.after_jobs())
        cleanup()
        self.assertFalse(user32.GetWindowLongW(window, -20) & 0x10)
        self.assertFalse(hasattr(self.root, '_file_drop_wndproc'))
        self.assertFalse(self.after_jobs())
        self.root.update_idletasks()
        self.assertEqual(received, [paths])

    @unittest.skipUnless(sys.platform == 'win32', 'Native Windows OLE file drop')
    def test_ole_drop_target_vtable_coordinates_and_medium_release(self):
        import ctypes as ct
        from ctypes import wintypes as win
        from uuid import UUID

        hresult, ptr = ct.c_long, ct.c_void_p
        paths = [Path('C:/测试 folder/data.csv'), Path('D:/Bruker folder')]
        formats, media, released = [], {}, []

        def check_format(fmt):
            f = fmt.contents
            formats.append((f.cfFormat, f.ptd, f.dwAspect, f.lindex, f.tymed))

        def release_medium(this):
            block, free = media.pop('current')
            released.append(free(block))
            return 0

        release = ct.WINFUNCTYPE(win.ULONG, ptr)(release_medium)
        owner_table = (ptr * 3)(None, None, ct.cast(release, ptr).value)
        owner = ct.pointer(ct.cast(owner_table, ct.POINTER(ptr)))

        supports_files = False

        def query_data(this, fmt):
            check_format(fmt)
            return 0 if supports_files else -2147221404  # DV_E_FORMATETC

        def get_data(this, fmt, medium):
            check_format(fmt)
            media['current'] = allocate_hdrop(paths)
            medium[0] = dnd._StgMedium(1, media['current'][0], ct.cast(owner, ptr))
            return 0

        def free_remaining_medium():
            if 'current' in media:
                block, free = media.pop('current')
                free(block)

        self.addCleanup(free_remaining_medium)
        fmt_ptr, medium_ptr = ct.POINTER(dnd._FormatEtc), ct.POINTER(dnd._StgMedium)
        query = ct.WINFUNCTYPE(hresult, ptr, fmt_ptr)(query_data)
        get = ct.WINFUNCTYPE(hresult, ptr, fmt_ptr, medium_ptr)(get_data)
        table = (ptr * 6)(None, None, None, ct.cast(get, ptr).value, None, ct.cast(query, ptr).value)
        data = ct.pointer(ct.cast(table, ct.POINTER(ptr)))
        effect = win.DWORD()
        effect_ptr = ct.POINTER(win.DWORD)
        # Use the Windows structure in the caller to verify the packed callback ABI.
        data_event = ct.WINFUNCTYPE(hresult, ptr, ptr, win.DWORD, win.POINT, effect_ptr)
        motion_event = ct.WINFUNCTYPE(hresult, ptr, win.DWORD, win.POINT, effect_ptr)
        events = []

        def drop_files(files, x, y):
            events.append(('drop', files, x, y))

        def drag_state(active, x, y):
            events.append(('drag', active, x, y))

        with patch.object(dnd, '_enable_tkdnd', return_value=None):
            cleanup = dnd.enable_file_drop(self.root, drop_files, on_drag_state=drag_state)
        self.addCleanup(cleanup)
        target = self.root._file_drop_ole_target
        this, vtbl = ct.byref(target.interface), target.interface.lpVtbl.contents
        enter = data_event(ct.cast(vtbl.DragEnter, ptr).value)
        over = motion_event(ct.cast(vtbl.DragOver, ptr).value)
        drop = data_event(ct.cast(vtbl.Drop, ptr).value)

        for iid in ('00000000-0000-0000-C000-000000000046', '00000122-0000-0000-C000-000000000046'):
            identifier = ct.create_string_buffer(UUID(iid).bytes_le)
            queried = ptr()
            self.assertEqual(vtbl.QueryInterface(this, identifier, ct.byref(queried)), 0)
            self.assertEqual(queried.value, target.address)
            self.assertEqual(vtbl.Release(queried), target.references)

        self.assertEqual(enter(this, data, 0, win.POINT(80, -105), ct.byref(effect)), 0)
        self.assertEqual(effect.value, 0)
        self.assertFalse(self.after_jobs())

        supports_files = True
        self.assertEqual(enter(this, data, 0, win.POINT(80, -105), ct.byref(effect)), 0)
        self.assertEqual(effect.value, 1)
        self.assertEqual(events, [])
        self.root.update_idletasks()
        self.assertEqual(events, [('drag', True, 80, -105)])

        for x in range(-25, -5):
            self.assertEqual(over(this, 0, win.POINT(x, 45000), ct.byref(effect)), 0)
            self.assertEqual(effect.value, 1)
        self.assertEqual(len(self.after_jobs()), 1)
        self.root.update_idletasks()
        self.assertEqual(events[-1], ('drag', True, -6, 45000))
        self.assertEqual(len(events), 2)
        self.assertEqual(vtbl.DragLeave(this), 0)
        self.root.update_idletasks()
        self.assertEqual(events[-1], ('drag', False, None, None))

        self.assertEqual(enter(this, data, 0, win.POINT(-70000, 320), ct.byref(effect)), 0)
        self.root.update_idletasks()
        self.assertEqual(events[-1], ('drag', True, -70000, 320))
        self.assertEqual(drop(this, data, 0, win.POINT(-150, -80000), ct.byref(effect)), 0)
        self.assertEqual(effect.value, 1)
        self.assertEqual(released, [None])
        self.assertEqual(events[-1], ('drag', True, -70000, 320))
        self.root.update_idletasks()
        self.assertEqual(events[-2:], [('drag', False, None, None), ('drop', paths, -150, -80000)])
        self.assertEqual(formats, [(15, None, 1, -1, 1)] * 4)

        self.assertEqual(enter(this, data, 0, win.POINT(123, 456), ct.byref(effect)), 0)
        self.assertTrue(self.after_jobs())
        cleanup()
        self.assertFalse(self.after_jobs())
        self.assertEqual(target.references, 0)

        received = []
        with patch.object(dnd, '_enable_tkdnd', return_value=None):
            cleanup_legacy = dnd.enable_file_drop(self.root, received.append)
        self.addCleanup(cleanup_legacy)
        target = self.root._file_drop_ole_target
        this, vtbl = ct.byref(target.interface), target.interface.lpVtbl.contents
        drop = data_event(ct.cast(vtbl.Drop, ptr).value)
        self.assertEqual(drop(this, data, 0, win.POINT(20, 30), ct.byref(effect)), 0)
        self.root.update_idletasks()
        self.assertEqual(received, [paths])
        self.assertEqual(released, [None, None])
        cleanup_legacy()
        self.assertFalse(self.after_jobs())

    def test_four_views_keep_data_and_settings_after_rebuild(self):
        from labstudio.app import LabStudio
        from labstudio.nmr.view import NMRView
        from labstudio.paths import Preferences
        from labstudio.tem.view import TEMView
        from labstudio.theme import Theme
        from labstudio.uvvis.view import UVVisView
        from labstudio.widgets import Segmented
        from labstudio.xrd.view import XRDView

        root = self.root
        tmp = Path(self.context.enter_context(tempfile.TemporaryDirectory()))
        self.context.enter_context(patch.dict(os.environ, {'LABSTUDIO_DATA_DIR': str(tmp / 'prefs')}))
        for method in ('showerror', 'showwarning'):
            self.context.enter_context(patch.object(messagebox, method, side_effect=self.fail))
        root.prefs = Preferences()
        root.theme = Theme(root)
        root.status = lambda *args, **kwargs: None
        root.defer_if_hidden = lambda *args: True
        self.context.enter_context(patch.object(root, 'report_callback_exception', side_effect=self.fail))
        xrd_folder = tmp / 'xrd'
        xrd_folder.mkdir()
        root.prefs.set('xrd_startup_folder', str(xrd_folder))
        source = xrd_sample(xrd_folder / 'Pattern_20C_run.csv')
        xrd_sample(xrd_folder / 'Zeta_25C.csv')
        spectrum = tmp / 'absorbance.txt'
        spectrum.write_text('nm,abs\n400,0.3\n500,0.5\n600,1.0\n700,0.9\n', encoding='utf-8')
        pdata = nmr_core.write_demo_bruker(str(tmp / 'bruker' / 'Sample_A' / '1'),
                                           peaks=((7.26, 1.0, .003), (2.15, .45, .005)))

        def create_views(language):
            set_language(language)
            root.theme.set_language(language)
            root.theme.apply()
            classes = {'xrd': XRDView, 'tem': TEMView, 'uvvis': UVVisView, 'nmr': NMRView}
            views = {key: view_class(root, root) for key, view_class in classes.items()}
            uvvis = views['uvvis']
            if not hasattr(uvvis, 'pages'):
                uvvis.pages = next(w for w in uvvis.layout.controls.winfo_children() if isinstance(w, Segmented))
            return views

        def destroy_views(views):
            for view in views.values():
                view.close()
            LabStudio.cancel_timers_of(root, views.values())
            for view in views.values():
                view.destroy()
            root.theme.listeners.clear()

        views = create_views('en')
        xrd, tem, uv, nmr = views.values()
        self.assertFalse(state_sync.has_unsaved_work(views))
        nmr.doc['traces'] = [nmr_core.new_trace(pdata)]
        self.assertTrue(state_sync.has_unsaved_work(views))
        nmr.items = nmr_core.scan(str(tmp / 'bruker'))
        nmr.folder.set(str(tmp / 'bruker'))
        nmr.history.append(nmr._saved)
        nmr.future.append(json.dumps(dict(nmr.doc, title='Redo title')))
        nmr.doc['title'] = 'Current title'
        nmr.set_mode('region')
        nmr.pages.select(1, animate=False)

        xrd.load_defaults()
        self.assertEqual(xrd.layers[0]['path'], str(source))
        self.assertEqual(xrd.layers[0]['label'], '20C')
        self.assertFalse(state_sync.has_unsaved_work({'xrd': xrd}))
        xrd.layers.reverse()
        self.assertTrue(state_sync.has_unsaved_work({'xrd': xrd}))
        xrd.layers.reverse()
        for name, value in (('color', '#aa2255'), ('visible', False), ('label', 'Edited layer')):
            with self.subTest(edited_layer_field=name):
                old_value = xrd.layers[0][name]
                xrd.layers[0][name] = value
                self.assertTrue(state_sync.has_unsaved_work({'xrd': xrd}))
                xrd.layers[0][name] = old_value
        xrd.layers[0].update(label='Renamed pattern', color='#aa2255', style={'font_size': 12})
        xrd.vars['title'].set('Shifted plot')
        xrd.palette, xrd.palette_index = ['#335577', '#882244'], 1
        xrd.broaden_on.set(True)
        xrd.phase_vars['size'].set('18.5')
        xrd.mark_peaks.set(False)
        xrd.match_sample.set('1. Renamed pattern')
        xrd.match = {
            'layer': xrd.layers[0]['id'], 'sample': 'Renamed pattern', 'k': .9,
            'results': [dict(label='Reference', score=.7, lines_found=2, lines=3, explained=.5, shift=.1)],
            'assignments': [], 'sizes': [], 'signature': xrd._match_signature(),
        }
        xrd.pages.select(3, animate=False)

        tem_image = (Path(tem.temp.name) / 'demo.tif').resolve()
        tifffile.imwrite(tem_image, np.full((480, 640), 170, dtype=np.uint8), metadata={'nm_per_pixel': .5})
        diameter_csv = tmp / 'sizes.csv'
        diameter_csv.write_text('radius,diameter_nm\n2,4\n3,6\n4,8\n', encoding='utf-8')
        with patch.object(tem, 'refresh_tem'):
            tem.load_files([tem_image])
        tem.set_csv(diameter_csv)
        tem.vars['column'].set('radius')
        tem.vars['bins'].set('6')
        tem.vars['original_bar_nm'].set('13.00')
        tem.vars['nm_per_pixel'].set('0.5000')
        tem.pdf.set(False)
        tem.pages.select(2, animate=False)
        tem.view = 'tem'

        uv.load_paths([str(spectrum)])
        uv.vars['title'].set('Edited UV')
        uv.legend.set(False)
        uv.grid_lines.set(False)
        uv.pages.select(1, animate=False)

        snapshot = state_sync.capture_all_views(views)
        xrd.layers[0]['style']['font_size'] = 40
        uv.spectra[0]['y'][0] = 42
        nmr.doc['traces'][0]['label'] = 'Edited after capture'
        destroy_views(views)
        self.assertFalse(tem_image.exists())

        new_views = create_views('zh')
        try:
            for key, view in new_views.items():
                state_sync.restore_view_state(key, view, snapshot[key])
            new_xrd, new_tem, new_uv, new_nmr = new_views.values()
            self.assertEqual(new_xrd.layers, snapshot['xrd']['layers'])
            self.assertEqual(new_xrd.layers[0]['style']['font_size'], 12)
            self.assertTrue(new_xrd.loaded_defaults)
            self.assertEqual(len(new_xrd.phase_tree.get_children()), 1)
            self.assertIsNotNone(new_tem.preview_image)
            self.assertIsNotNone(new_tem.report)
            self.assertEqual(new_tem.listbox.get(0, 'end'), ('demo.tif',))
            self.assertEqual(new_tem.listbox.curselection(), (0,))
            self.assertEqual(new_tem.column_widget.cget('values'), ('radius', 'diameter_nm'))
            self.assertTrue(new_tem.current.is_file())
            self.assertEqual(new_tem.current, (Path(new_tem.temp.name) / tem_image.name).resolve())
            self.assertEqual(new_tem.files, [new_tem.current])
            self.assertEqual(new_tem.vars['nm_per_pixel'].get(), '0.5000')
            self.assertEqual(new_uv.tree.get_children(), ('0',))
            self.assertEqual(len(new_nmr.items_tree.get_children()), 1)
            self.assertIn(T('全部类型'), new_nmr.kind_box.cget('values'))
            self.assertEqual(new_nmr.doc['traces'][0]['label'], 'Sample_A')
            self.assertIsNotNone(new_nmr.meta)

            after = state_sync.capture_all_views(new_views)
            self.assertEqual(after['xrd'], snapshot['xrd'])
            self.assertEqual(after['nmr'], snapshot['nmr'])
            np.testing.assert_array_equal(after['uvvis']['spectra'][0]['y'], snapshot['uvvis']['spectra'][0]['y'])
            self.assertEqual(float(after['uvvis']['spectra'][0]['y'][0]), .3)
            for key in ('vars', 'legend', 'grid_lines', 'page'):
                self.assertEqual(after['uvvis'][key], snapshot['uvvis'][key])
            for key in ('csv_path', 'vars', 'pdf', 'view', 'page'):
                self.assertEqual(after['tem'][key], snapshot['tem'][key])
            self.assertEqual(after['tem']['settings'][str(new_tem.current)],
                             snapshot['tem']['settings'][str(tem_image)])
            self.assertEqual(new_tem.current.read_bytes(), snapshot['tem']['temp_sources'][tem_image][1])
            for preview in ('original', 'distribution'):
                snapshot['tem']['view'] = preview
                state_sync.restore_view_state('tem', new_tem, snapshot['tem'])
                self.assertEqual(new_tem.view, preview)
                self.assertIsNotNone(new_tem.preview_image)
        finally:
            destroy_views(new_views)


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Regression tests for frontend audit fixes (NMR, TEM, XRD, UV-Vis, state_sync, theme, Win64 ctypes, UpdateManager)."""
import ast
import csv
import gc
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
import weakref
from contextlib import ExitStack, suppress
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import tifffile
from matplotlib.figure import Figure
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from labstudio import app as app_mod  # noqa: E402
from labstudio import state_sync, theme as theme_mod, widgets  # noqa: E402
from labstudio.async_tasks import TaskRunner  # noqa: E402
from labstudio.i18n import T, T_short, get_language, set_language  # noqa: E402
from labstudio.nmr import core as nmr_core  # noqa: E402
from labstudio.nmr.view import NMRView, parse_segment_part  # noqa: E402
from labstudio.paths import Preferences  # noqa: E402
from labstudio.settings import SettingsWindow  # noqa: E402
from labstudio.tem import tem_scalebar_distribution as tem_core  # noqa: E402
from labstudio.tem.view import TEMView, _to_display_rgb  # noqa: E402
from labstudio.update.manager import UpdateManager  # noqa: E402
from labstudio.uvvis import core as uvvis_core  # noqa: E402
from labstudio.uvvis.view import UVVisView  # noqa: E402
from labstudio.xrd.view import XRDView, discover  # noqa: E402


def _make_host(test_case, tmp: Path, root: tk.Tk):
    """Reset a shared hidden Tk root with fresh Preferences, Theme and TaskRunner."""
    root.geometry('1200x800+0+0')
    root.withdraw()
    test_case.context.enter_context(patch.dict(os.environ, {
        'LABSTUDIO_DATA_DIR': str(tmp / 'data'),
        'LOCALAPPDATA': str(tmp / 'local'),
        'LABSTUDIO_NO_UPDATE_CHECK': '1',
    }))
    root.prefs = Preferences()
    if getattr(root, 'theme', None) is None:
        root.theme = theme_mod.Theme(root)
    root.theme.listeners.clear()
    root.theme.set_language(get_language())
    root.theme.set(mode='light', scale='100%')
    root.tasks = TaskRunner(root)
    root.updates = UpdateManager(root)
    root.status_messages = []
    root.status = lambda text, kind='info', timeout=8000: root.status_messages.append((text, kind))
    root.defer_if_hidden = lambda view, cb: False
    root.show_update_button = lambda release: None
    root.set_theme = lambda mode: root.theme.set(mode=mode)
    root.set_scale = lambda scale: root.theme.set(scale=scale)
    root.change_language = lambda lang: set_language(lang)

    def cleanup():
        with suppress(Exception):
            root.updates.stop()
        with suppress(Exception):
            root.tasks.close()
        with suppress(tk.TclError):
            app_mod.LabStudio.cancel_timers_of(root, root.winfo_children())
            for job in root.tk.splitlist(root.tk.call('after', 'info')):
                root.after_cancel(job)
            for child in list(root.winfo_children()):
                child.destroy()
            root.theme.listeners.clear()
            root.withdraw()

    test_case.addCleanup(cleanup)
    return root


def _pump(root, n=6):
    for _ in range(n):
        root.update()


def _wait_until(root, condition, timeout=6):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        root.update()
        time.sleep(.01)
    return bool(condition())


def _tem_image(path, nm_per_pixel=1, **state):
    tifffile.imwrite(path, np.full((256, 256), 125, dtype=np.uint8), metadata={'nm_per_pixel': nm_per_pixel})
    return TEMView.default_image_settings() | dict(
        cal_mode='nm per pixel', nm_per_pixel=str(nm_per_pixel), bar_nm='30', match_original='false',
        erase_box='0,220,45,255', margin='12', thickness='3', font_size='12') | state


class PureFrontendTests(unittest.TestCase):
    def test_nmr_parse_segment_part_preserves_negative_signs(self):
        cases = [
            ('10–-2', (10.0, -2.0)),
            ('-10–-50', (-10.0, -50.0)),
            ('5.0 - -1.0', (5.0, -1.0)),
            ('8.5-0.5', (8.5, 0.5)),
            ('8.5--0.5', (8.5, -0.5)),
            ('10 -2', (10.0, -2.0)),
            ('10 to -2', (10.0, -2.0)),
            ('10~-2', (10.0, -2.0)),
            ('1e2–-5e-1', (100.0, -0.5)),
            ('-1.5e1 - -2.5e1', (-15.0, -25.0)),
            ('１０～－２', (10.0, -2.0)),
            ('10–−2', (10.0, -2.0)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_segment_part(raw), expected)

        for bad in ('', '5–5', 'abc', '10-2-3', 'nan–1', 'inf–0', '10'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_segment_part(bad)

    def test_tem_to_display_rgb_normalizes_16bit_and_float(self):
        # 16-bit image with pixels well above 255 (previously clipped to all 255 white)
        arr16 = np.linspace(1000, 60000, 64 * 64, dtype=np.uint16).reshape(64, 64)
        im16 = Image.fromarray(arr16)
        rgb16 = np.asarray(_to_display_rgb(im16))
        self.assertEqual(rgb16.dtype, np.uint8)
        self.assertEqual(rgb16.shape, (64, 64, 3))
        self.assertEqual(int(rgb16.min()), 0)
        self.assertEqual(int(rgb16.max()), 255)
        self.assertLess(float(rgb16.mean()), 200.0)

        # Float32 image
        arrf = np.linspace(500.0, 1500.0, 32 * 32, dtype=np.float32).reshape(32, 32)
        imf = Image.fromarray(arrf)
        rgbf = np.asarray(_to_display_rgb(imf))
        self.assertEqual(rgbf.dtype, np.uint8)
        self.assertEqual(int(rgbf.min()), 0)
        self.assertEqual(int(rgbf.max()), 255)

    def test_xrd_discover_supports_patterns_extensions_and_root_classifier(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / 'patterns').mkdir()
            (root / 'references').mkdir()
            (root / 'patterns' / 'a.txt').write_text('20 10\n30 20\n', encoding='utf-8')
            (root / 'patterns' / 'b.dat').write_text('20 10\n30 20\n', encoding='utf-8')
            (root / 'patterns' / 'c.xy').write_text('20 10\n30 20\n', encoding='utf-8')
            (root / 'patterns' / 'd.asc').write_text('20 10\n30 20\n', encoding='utf-8')
            (root / 'patterns' / 'README.txt').write_text('ignore\n', encoding='utf-8')
            (root / 'Refined_CuO.xy').write_text('20 10\n30 20\n', encoding='utf-8')
            (root / 'Phase_REF.xy').write_text('20 100\n30 50\n', encoding='utf-8')
            (root / 'card_root.csv').write_text('2theta,intensity,h,k,l\n20,100,1,0,0\n', encoding='utf-8')
            (root / 'sample_root.csv').write_text('2theta,Yobs,Bkg\n20,10,1\n30,20,1\n', encoding='utf-8')
            for name in ('root.txt', 'root.dat', 'root.asc', 'README-data.dat'):
                (root / name).write_text('20 10\n30 20\n', encoding='utf-8')

            samples, cards = discover(root)
            sample_names = [p.name for p in samples]
            card_names = [p.name for p in cards]
            for expected in ('a.txt', 'b.dat', 'c.xy', 'd.asc', 'Refined_CuO.xy', 'sample_root.csv',
                             'root.txt', 'root.dat', 'root.asc'):
                self.assertIn(expected, sample_names)
            self.assertNotIn('README.txt', sample_names)
            self.assertNotIn('README-data.dat', sample_names)
            self.assertIn('Phase_REF.xy', card_names)
            self.assertIn('card_root.csv', card_names)

    @unittest.skipUnless(sys.platform == 'win32', 'Win64 ctypes signature check')
    def test_win64_high_hwnd_does_not_raise_overflow_error(self):
        import ctypes
        high_hwnd = 0x1_0000_0001
        user32 = app_mod._win32_user32()
        # Passing a >32-bit HWND must convert cleanly as wintypes.HWND (no ArgumentError / OverflowError)
        user32.SendMessageW(high_hwnd, 0x000B, 1, 0)
        user32.RedrawWindow(high_hwnd, None, None, 0x0100)

        chrome_user32, dwmapi = theme_mod._win32_chrome_dlls()
        chrome_user32.GetParent(high_hwnd)
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(high_hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))
        chrome_user32.SetWindowPos(high_hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)

    def test_i18n_ast_checker_catches_unwrapped_chinese(self):
        import tests.test_i18n as ti
        bad_code = (
            "from tkinter import ttk, messagebox\n"
            "ttk.Button(root, text='未翻译按钮')\n"
            "messagebox.showerror('标题', '错误内容')\n"
            "ttk.Button(root, text=T('确定'))\n"
            "messagebox.showinfo(T('导出'), T('完成'))\n"
            "root.title('导出')\n"
            "tree.heading('col', text='名称')\n"
            "root.wm_title(T('标题'))\n"
            "labels = {'col': '名称'}\n"
            "tree.heading('col', text=T(labels['col']))\n"
        )
        found = ti.find_untranslated_ui_calls(ast.parse(bad_code), 'sample.py')
        self.assertEqual(len(found), 5, found)
        self.assertTrue(any('未翻译按钮' in item for item in found))
        self.assertTrue(any('标题' in item for item in found))
        self.assertTrue(any('错误内容' in item for item in found))
        self.assertTrue(any("title('导出')" in item for item in found))
        self.assertTrue(any("text='名称'" in item for item in found))

    def test_csv_atomic_write_preserves_bom_and_previous_file_on_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / 'result.csv'
            for fallback in (False, True):
                with self.subTest(fallback=fallback), ExitStack() as stack:
                    if fallback:
                        stack.enter_context(patch.object(widgets.paths, 'atomic_write_text', None, create=True))
                    widgets.write_csv_atomic(path, 'a,b\r\n1,2\r\n')
                    expected = 'a,b\r\n1,2\r\n'.encode('utf-8-sig')
                    self.assertEqual(path.read_bytes(), expected)
                    with patch.object(os, 'replace', side_effect=PermissionError('test denied')):
                        with self.assertRaises(PermissionError):
                            widgets.write_csv_atomic(path, 'new')
                    self.assertEqual(path.read_bytes(), expected)
                    self.assertEqual(list(path.parent.iterdir()), [path])

    def test_i18n_short_labels_for_nmr_modes(self):
        prev = get_language()
        self.addCleanup(set_language, prev)
        set_language('en')
        self.assertEqual((T_short('定标'), T_short('断轴'), T_short('积分')), ('Ref.', 'Break', 'Integral'))
        set_language('zh')
        self.assertEqual((T_short('定标'), T_short('断轴'), T_short('积分')), ('定标', '断轴', '积分'))

    def test_shell_audit_in_isolated_process(self):
        import subprocess
        subprocess.run([sys.executable, str(Path(__file__).resolve()), '--shell-only'], check=True)


class TkFrontendAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._shared_root = tk.Tk()
        cls._shared_root.geometry('1200x800+0+0')
        cls._shared_root.withdraw()

    @classmethod
    def tearDownClass(cls):
        with suppress(tk.TclError):
            for job in cls._shared_root.tk.splitlist(cls._shared_root.tk.call('after', 'info')):
                cls._shared_root.after_cancel(job)
            cls._shared_root.destroy()

    def setUp(self):
        self.context = ExitStack()
        self.addCleanup(self.context.close)
        self.addCleanup(set_language, get_language())
        set_language('en')
        self.tmp = Path(self.context.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = _make_host(self, self.tmp, self.__class__._shared_root)

    # ---- NMR ----
    def test_nmr_negative_segments_roundtrip_validation_and_empty_break_guard(self):
        pdata = nmr_core.write_demo_bruker(str(self.tmp / 'nmr' / 'NegSample' / '1'),
                                           peaks=((7.26, 1.0, .004), (-1.5, 0.8, .005)))
        view = NMRView(self.root, self.root)
        view.pack(fill='both', expand=True)
        self.addCleanup(view.close)
        view.add_trace(pdata)
        _pump(self.root)

        # Round-trip negative ppm segments + unrelated field edit must NOT drop minus signs
        view.fv['segments'].set('10–-2, -10–-50')
        self.assertEqual(view.doc['segments'], [[10.0, -2.0], [-10.0, -50.0]])
        view.sync_figure_form()
        self.assertEqual(view.fv['segments'].get(), '10–-2, -10–-50')
        view.fv['title'].set('Edited Title')
        self.assertEqual(view.doc['segments'], [[10.0, -2.0], [-10.0, -50.0]])

        # Invalid margin (ml >= mr) and non-positive width must mark invalid and NOT push to undo history
        hist_len = len(view.history)
        saved_doc = json.dumps(view.doc)
        view.fv['ml'].set('0.99')
        self.assertEqual(str(view.fig_widgets['ml'].cget('style')), 'Invalid.TEntry')
        self.assertEqual(str(view.fig_widgets['mr'].cget('style')), 'Invalid.TEntry')
        self.assertEqual(len(view.history), hist_len)
        self.assertEqual(json.dumps(view.doc), saved_doc)
        view.fv['ml'].set('0.06')

        hist_len = len(view.history)
        view.fv['w'].set('0')
        self.assertEqual(str(view.fig_widgets['w'].cget('style')), 'Invalid.TEntry')
        self.assertEqual(len(view.history), hist_len)
        view.fv['w'].set('7.2')

        # Empty break_segment guard: dragging across entire segment preserves segments
        view.doc['segments'] = [[10.0, -2.0]]
        view.sync_figure_form()
        view.update_plot(quiet=True)
        ax = view.meta['axes'][0]
        span = ax.axvspan(10.0, -2.0, alpha=0.1)
        view.drag = {'kind': 'break', 'k': 0, 'x0': 11.0, 'x1': -3.0, 'span': span}
        view.on_release(SimpleNamespace())
        self.assertEqual(view.doc['segments'], [[10.0, -2.0]])

        # Export pixel cap (>100M pixels) rejected
        with patch.object(messagebox, 'showerror') as err_box:
            res = view.export_figure(path=str(self.tmp / 'huge.png'), dpi=5000)
        self.assertIsNone(res)
        err_box.assert_called_once()

        # UTF-8 BOM + partial nested dict deep merge load
        bom_doc = self.tmp / 'partial_bom.json'
        bom_doc.write_text(json.dumps({
            'traces': view.doc['traces'],
            'segments': [[10.0, -2.0]],
            'margins': {'l': 0.1},
            'norm': {'mode': 'common'},
            'integration': {'decimals': 3},
        }), encoding='utf-8-sig')
        with patch.object(messagebox, 'showerror', side_effect=self.fail):
            view._load_doc_path(str(bom_doc))
        self.assertEqual(view.doc['margins']['l'], 0.1)
        self.assertIn('r', view.doc['margins'])
        self.assertIn('width', view.doc['norm'])
        self.assertIn('ranges', view.doc['integration'])

        # save_doc OSError caught gracefully
        with patch.object(filedialog, 'asksaveasfilename', return_value=str(self.tmp / 'no_such_dir' / 'doc.json')):
            with patch.object(messagebox, 'showerror') as err_box:
                view.save_doc()
        err_box.assert_called_once()

    def test_nmr_language_switch_preserves_dpi_pick_peaks_kind_and_unsaved_ranges(self):
        pdata = nmr_core.write_demo_bruker(str(self.tmp / 'nmr' / 'Sample1' / '1'),
                                           peaks=((7.26, 1.0, .004), (2.10, 0.7, .005)))
        view = NMRView(self.root, self.root)
        self.addCleanup(view.close)
        # has_unsaved_work checks integration.ranges even when traces list is empty
        self.assertFalse(state_sync.has_unsaved_work({'nmr': view}))
        view.doc['integration']['ranges'] = [{'id': 'r1', 'hi': 3.0, 'lo': 2.0, 'nuclei': 1.0}]
        self.assertTrue(state_sync.has_unsaved_work({'nmr': view}))

        view.items = nmr_core.scan(str(self.tmp / 'nmr'))
        view.folder.set(str(self.tmp / 'nmr'))
        view.add_trace(pdata)
        view.fv['dpi'].set('1200')
        view.pick['thr'].set('25')
        view.pick['ratio'].set('1.5')
        view.pick['hi'].set('8')
        view.pick['lo'].set('1')
        view.search.set('Sample1')
        view.set_kind_key('1H')
        view.find_peaks()
        self.assertGreater(len(view.peak_list), 0)
        peak_count = len(view.peak_list)

        snap = state_sync.capture_all_views({'nmr': view})
        self.assertEqual(snap['nmr']['kind'], '1H')
        self.assertEqual(snap['nmr']['dpi'], '1200')
        self.assertEqual(snap['nmr']['pick']['thr'], '25')

        set_language('zh')
        rebuilt = NMRView(self.root, self.root)
        self.addCleanup(rebuilt.close)
        state_sync.restore_view_state('nmr', rebuilt, snap['nmr'])
        self.assertEqual(rebuilt.fv['dpi'].get(), '1200')
        self.assertEqual(rebuilt.pick['thr'].get(), '25')
        self.assertEqual(rebuilt.pick['ratio'].get(), '1.5')
        self.assertEqual(rebuilt.pick['hi'].get(), '8')
        self.assertEqual(rebuilt.pick['lo'].get(), '1')
        self.assertEqual(rebuilt.search.get(), 'Sample1')
        self.assertEqual(rebuilt.kind_key(), '1H')
        self.assertEqual(len(rebuilt.peak_list), peak_count)
        self.assertEqual(len(rebuilt.pktree.get_children()), peak_count)

    def test_nmr_title_retains_second_segment_and_bad_project_retains_history(self):
        source = nmr_core.write_demo_bruker(str(self.tmp / 'Sample' / '1'), n=2048)
        view = NMRView(self.root, self.root)
        self.addCleanup(view.close)
        view.add_trace(source)
        view.fv['segments'].set('１０～－２，－１０～－５０')
        self.assertEqual(view.doc['segments'], [[10, -2], [-10, -50]])
        header = {'segment': 1, 'text': 'Second', 'color': 'red', 'size': 11, 'offset': [2, 3]}
        view.doc.update(xticks={'1': '-10 -20 -30'}, seg_headers=[header])
        view.sync_figure_form()
        self.assertEqual(view.fv['xticks'].get(), ' | -10 -20 -30')
        self.assertEqual(view.fv['seg_headers'].get(), ' | Second')
        view.fv['title'].set('Manuscript 2b')
        self.assertEqual(view.doc['xticks'], {'1': '-10 -20 -30'})
        self.assertEqual(view.doc['seg_headers'], [header])
        view.fv['seg_headers'].set(' | Revised')
        self.assertEqual(view.doc['seg_headers'], [dict(header, text='Revised')])

        path = self.tmp / 'candidate.nmrfig.json'
        expected_doc = json.dumps(view.doc)
        previous = (view._saved, view.history[:], view.future[:])
        for broken in ({'margins': None}, {'integration': {'ref_value': float('nan')}},
                       {'norm': {'width': 0}}, {'segments': [[4, 4]]}, {'traces': [{}]}):
            with self.subTest(broken=broken):
                path.write_text(json.dumps(broken), encoding='utf-8')
                with patch.object(messagebox, 'showerror') as error:
                    view._load_doc_path(path)
                error.assert_called_once()
                self.assertEqual(json.dumps(view.doc), expected_doc)
                self.assertEqual((view._saved, view.history, view.future), previous)
                self.assertEqual(view.tree.get_children(), ('0',))

    def test_nmr_integral_export_keeps_previous_csv_when_second_trace_disappears(self):
        view = NMRView(self.root, self.root)
        self.addCleanup(view.close)
        for i in (1, 2):
            source = nmr_core.write_demo_bruker(str(self.tmp / 'Sample' / str(i)), n=2048)
            view.add_trace(source)
        view.add_range(7.5, 7)
        target = self.tmp / 'integrals.csv'
        self.assertEqual(view.export_integrals(target), target)
        self.assertEqual(len(target.read_text(encoding='utf-8-sig').splitlines()), 3)
        old_digest = hashlib.sha256(target.read_bytes()).digest()
        (Path(source) / '1r').unlink()
        with patch.object(messagebox, 'showerror') as error:
            self.assertIsNone(view.export_integrals(target))
        error.assert_called_once()
        self.assertEqual(hashlib.sha256(target.read_bytes()).digest(), old_digest)

    # ---- TEM ----
    def test_tem_drag_reorder_duplicate_names_project_paths_16bit_and_hidden_fields(self):
        d1, d2 = self.tmp / 'dir1', self.tmp / 'dir2'
        d1.mkdir()
        d2.mkdir()
        f1, f2 = (d1 / 'sample.tif').resolve(), (d2 / 'sample.tif').resolve()
        tifffile.imwrite(f1, np.full((128, 128), 120, dtype=np.uint8), metadata={'nm_per_pixel': 0.5})
        tifffile.imwrite(f2, np.full((128, 128), 180, dtype=np.uint8), metadata={'nm_per_pixel': 0.8})

        tem = TEMView(self.root, self.root)
        tem.pack(fill='both', expand=True)
        self.addCleanup(tem.close)
        with patch.object(tem, 'refresh_tem'):
            tem.load_files([str(f1), str(f2)])
        _pump(self.root)
        # Currently editing f2 (last loaded, index 1)
        self.assertEqual(tem.files, [f1, f2])
        self.assertEqual(tem.current, f2)
        children = tem.file_tree.get_children()
        self.assertEqual(len(set(children)), 2)

        # Simulate drag-reordering row 0 below row 1 (even with identical filenames 'sample.tif')
        # Set _reorder_dragged as B1-Motion does, move tree item, then trigger release order
        tem.file_tree._reorder_dragged = True
        tem.file_tree.move(children[0], '', 1)
        # select_file runs on <ButtonRelease-1> BEFORE _on_files_reordered — must NOT clobber order
        tem.select_file(SimpleNamespace())
        tem._on_files_reordered(list(tem.file_tree.get_children()))
        tem.file_tree._reorder_dragged = False

        self.assertEqual(tem.files, [f2, f1])
        self.assertEqual(tem.current, f2)
        self.assertEqual(tem.listbox.curselection(), (0,))

        # Project loading with forward-slash paths preserves settings
        proj = self.tmp / 'proj.json'
        fwd = str(f1).replace('\\', '/')
        custom = tem.default_image_settings()
        custom['nm_per_pixel'] = '1.234'
        custom['bar_nm'] = '50'
        proj.write_text(json.dumps({'version': 1, 'images': {fwd: custom}}), encoding='utf-8')
        with patch.object(tem, 'refresh_tem'):
            tem._open_project_path(proj)
        self.assertIn(str(f1), tem.settings)
        self.assertEqual(tem.settings[str(f1)]['nm_per_pixel'], '1.234')
        self.assertEqual(tem.settings[str(f1)]['bar_nm'], '50')

        # 16-bit TIFF original view renders non-all-white preview
        f16 = (self.tmp / 'img16.tif').resolve()
        arr16 = np.linspace(2000, 50000, 64 * 64, dtype=np.uint16).reshape(64, 64)
        tifffile.imwrite(f16, arr16)
        tem.current = f16
        tem.show_original()
        arr_preview = np.asarray(tem.preview_image)
        self.assertEqual(arr_preview.dtype, np.uint8)
        self.assertEqual(int(arr_preview.min()), 0)
        self.assertEqual(int(arr_preview.max()), 255)

        # Hidden inset & overlay invalid fields must NOT block get_args when disabled
        tem.vars['inset_enabled'].set('No')
        tem.vars['inset_width'].set('BAD_INT')
        tem.vars['overlay_enabled'].set('No')
        tem.vars['overlay_width'].set('BAD_INT')
        tem.vars['overlay_bar_alpha'].set('BAD_FLOAT')
        args = tem.get_args()
        self.assertEqual(args.inset_width, 500)
        self.assertEqual(args.overlay_width, 800)

        # When enabled, invalid inset_width raises and marks field invalid
        tem.vars['inset_enabled'].set('Yes')
        with self.assertRaises(ValueError):
            tem.get_args()
        self.assertEqual(str(tem.field_widgets['inset_width'].cget('style')), 'Invalid.TEntry')
        tem.vars['inset_enabled'].set('No')

        # Wheel zoom with delta == 0 returns 'break' without zooming
        tem.preview_zoom = None
        res = tem.wheel_zoom(SimpleNamespace(num=0, delta=0, x_root=100, y_root=100))
        self.assertEqual(res, 'break')
        self.assertIsNone(tem.preview_zoom)

    def test_tem_relative_project_csv_order_style_and_failed_open_are_consistent(self):
        folder = self.tmp / 'project'
        folder.mkdir()
        a, b = folder / 'a.tif', folder / 'b.tif'
        a_state = _tem_image(a, 1, original_bar_px='12', inset_roi='0,0,12,12', bar_x='20')
        b_state = _tem_image(b, .5, color='black', thickness='5', corner='top-right', bar_nm='40',
                             original_bar_px='42', inset_roi='4,6,12,16')
        sizes = folder / 'sizes.csv'
        sizes.write_bytes('粒径\n12\n14\n15\n'.encode('gbk'))
        project = folder / 'project.json'
        candidate = {'version': 1, 'images': {a.name: a_state, b.name: b_state}, 'csv': sizes.name}
        project.write_text(json.dumps(candidate), encoding='utf-8')
        tem = TEMView(self.root, self.root)
        self.addCleanup(tem.close)
        with patch.object(messagebox, 'showerror', side_effect=self.fail):
            tem._open_project_path(project)
        self.assertEqual(tem.files, [a, b])
        self.assertEqual(tem.csv_path, sizes)
        self.assertEqual(tem.vars['column'].get(), '粒径')
        self.assertIsNotNone(tem.preview_image)
        self.assertIsNotNone(tem.report)
        tem.vars['overlay_enabled'].set('Yes')
        tem.vars['overlay_bar_color'].set('#224466')
        tem.apply_style_to_all()
        for key in ('color', 'thickness', 'corner', 'overlay_enabled', 'overlay_bar_color'):
            self.assertEqual(tem.settings[str(a)][key], tem.settings[str(b)][key])
        for key in ('nm_per_pixel', 'cal_mode', 'bar_nm', 'erase_box', 'original_bar_px', 'inset_roi', 'bar_x'):
            self.assertEqual(tem.settings[str(a)][key], a_state[key])
        tem.refresh_tem()
        self.assertEqual(tem.report['nm_per_pixel'], .5)

        tree = tem.file_tree
        original_order = tree.get_children()
        tree.move(original_order[1], '', 0)
        tem._on_files_reordered(tree.get_children())
        saved = folder / 'saved.json'
        with patch.object(filedialog, 'asksaveasfilename', return_value=str(saved)):
            tem.save_project()
        data = json.loads(saved.read_text(encoding='utf-8'))
        self.assertEqual(data['file_order'], [str(b), str(a)])
        self.assertEqual(list(data['images']), data['file_order'])
        with patch.object(messagebox, 'showerror', side_effect=self.fail):
            tem._open_project_path(saved)
        self.assertEqual(tem.files, [b, a])
        self.assertEqual(tem.current, a)
        self.assertEqual(tem.report['nm_per_pixel'], 1)

        before = tem.files, tem.settings, tem.current, tem.csv_path, tem.preview_image, tem.report
        invalid = folder / 'broken.json'
        for overrides in ({'csv': 'missing.csv'}, {'images': {'missing.tif': a_state}},
                          {'distribution': {'column': 'missing'}}):
            with self.subTest(overrides=overrides):
                invalid.write_text(json.dumps(candidate | overrides), encoding='utf-8')
                with patch.object(messagebox, 'showerror') as error:
                    tem._open_project_path(invalid)
                error.assert_called_once()
                self.assertEqual((tem.files, tem.settings, tem.current, tem.csv_path, tem.preview_image, tem.report), before)

        empty = folder / 'empty.json'
        empty.write_text('{"images": {}, "csv": null}', encoding='utf-8')
        tem._open_project_path(empty)
        self.assertEqual(tem.files, [])
        self.assertEqual(tem.settings, {})
        self.assertIsNone(tem.csv_path)
        self.assertFalse(tem.column_widget.cget('values'))
        self.assertEqual(tem.vars['column'].get(), '')
        self.assertIsNone(tem.preview_image)
        self.assertIsNone(tem.report)
        self.assertEqual(tem.canvas.find_all(), ())

    def test_tem_histogram_draws_in_memory_with_export_dpi_only_used_for_export(self):
        tem = TEMView(self.root, self.root)
        self.addCleanup(tem.close)
        sizes = self.tmp / 'sizes.csv'
        sizes.write_bytes('粒径\n12\n14\n15\n'.encode('gbk'))
        tem.vars['dpi'].set('10000')
        options = dict(directory=self.tmp, name='plot', formats=['png'], report=True)
        with patch.object(tem, 'choose_export', return_value=options), patch.object(Figure, 'savefig') as save:
            with patch.object(filedialog, 'askopenfilename', return_value=str(sizes)):
                tem.open_csv()
            self.assertEqual(tem.vars['column'].get(), '粒径')
            self.assertEqual(tem.view, 'distribution')
            self.assertIn('N = 3', tem.info.get())
            self.assertLessEqual(tem.preview_image.width, 922)
            self.assertFalse(list(Path(tem.temp.name).glob('*.png')))
            with patch.object(messagebox, 'showerror') as error:
                tem.export_distribution()
            error.assert_called_once()
            save.assert_not_called()

        tem.vars['dpi'].set('600')
        with patch.object(tem, 'choose_export', return_value=options), patch.object(messagebox, 'showinfo'):
            tem.export_distribution()
        with Image.open(self.tmp / 'plot.png') as exported:
            self.assertEqual(exported.size, (3840, 2880))
        report = json.loads((self.tmp / 'plot_report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['N'], 3)
        self.assertAlmostEqual(report['mean_nm'], 41 / 3)
        tem.handle_drop([sizes])
        self.assertEqual(tem.column_widget.cget('values'), ('粒径',))

    def test_tem_original_preview_matches_tiff_pixels_and_export(self):
        tem = TEMView(self.root, self.root)
        self.addCleanup(tem.close)
        names = ['inverted', 'palette', 'constant', 'wide_inverted']
        paths = [self.tmp / f'{name}.tif' for name in names]
        ramp = np.tile(np.arange(256, dtype=np.uint8), (256, 1))
        tifffile.imwrite(paths[0], ramp, photometric='miniswhite')
        palette = Image.new('P', (256, 256), 1)
        palette.putpalette([0, 0, 0, 255, 0, 0] + [0] * (256 * 3 - 6))
        palette.save(paths[1])
        tifffile.imwrite(paths[2], np.full((256, 256), 2000, dtype=np.uint16))
        tifffile.imwrite(paths[3], ramp.astype(np.uint16) * 200, photometric='miniswhite')
        pixels = [(255, 255, 255), (255, 0, 0), (128, 128, 128), (255, 255, 255)]
        for source, expected in zip(paths, pixels):
            with self.subTest(source=source):
                tem.current = source
                tem.show_original()
                self.assertEqual(tem.preview_image.getpixel((0, 0)), expected)
                integrated = hasattr(tem_core, 'load_tem_image')
                with patch.object(tem_core, 'load_tem_image', None, create=True), \
                     patch.object(tem_core, 'normalize_tem_pil', None, create=True):
                    tem.show_original()
                    self.assertEqual(tem.preview_image.getpixel((0, 0)), expected)
                if integrated:
                    tem.loading = True
                    for key, value in dict(cal_mode='nm per pixel', nm_per_pixel='1', bar_nm='32', match_original='false',
                                           erase_box='0,220,40,256', margin='12', font_size='12', thickness='3').items():
                        tem.vars[key].set(value)
                    tem.loading = False
                    options = dict(directory=self.tmp, name=source.stem + '_out', formats=['png', 'tif'], report=False)
                    with patch.object(tem, 'choose_export', return_value=options), patch.object(messagebox, 'showinfo'), \
                         patch.object(messagebox, 'showerror', side_effect=self.fail):
                        tem.refresh_tem()
                        tem.export_tem()
                    self.assertEqual(tem.preview_image.convert('RGB').getpixel((0, 0)), expected)
                    for ext in ('png', 'tif'):
                        with Image.open(self.tmp / f'{options["name"]}.{ext}') as exported:
                            self.assertEqual(exported.convert('RGB').getpixel((0, 0)), expected)

    def test_tem_closed_runner_rolls_back_the_batch_overlay(self):
        tem = TEMView(self.root, self.root)
        self.addCleanup(tem.close)
        path = self.tmp / 'a.tif'
        project = self.tmp / 'project.json'
        project.write_text(json.dumps({'images': {str(path): _tem_image(path)}}), encoding='utf-8')
        tem._open_project_path(project)
        options = dict(directory=self.tmp, name='batch', formats=['png'], report=False, files=[path])
        self.root.tasks.close()
        with patch.object(tem, 'choose_export', return_value=options), patch.object(messagebox, 'showerror') as error:
            tem.export_all()
        error.assert_called_once()
        self.assertFalse(tem._batch_active)
        self.assertIsNone(tem._batch_token)
        self.assertIsNone(tem._cancel_batch_action)
        self.assertEqual(tem.progress_row.winfo_manager(), '')
        self.assertFalse(self.root._active_tem_outputs)

    def test_tem_batch_export_cancel_reports_real_done_count(self):
        files = []
        for idx in range(3):
            p = (self.tmp / f'batch_{idx}.tif').resolve()
            tifffile.imwrite(p, np.full((64, 64), 128, dtype=np.uint8), metadata={'nm_per_pixel': 1.0})
            files.append(p)
        tem = TEMView(self.root, self.root)
        self.addCleanup(tem.close)
        with patch.object(tem, 'refresh_tem'):
            tem.load_files([str(p) for p in files])

        first_done = threading.Event()
        release_second = threading.Event()
        calls = [0]

        def slow_redraw(path, args):
            calls[0] += 1
            stem, _, outputs = tem_core.planned_tem_outputs(path, args)
            for output in outputs:
                Path(output).write_bytes(b'export')
            if calls[0] == 2:
                first_done.set()
                release_second.wait(5)
            return {'output_stem': str(stem), 'output_files': outputs}

        tem.choose_export = lambda kind, batch=False: dict(
            directory=self.tmp / 'out', name='b', formats=['png'], report=False, files=list(tem.files))
        with patch.object(tem_core, 'redraw', side_effect=slow_redraw):
            tem.export_all()
            self.assertTrue(first_done.wait(5))
            tem.cancel_batch()
            # Re-entry while worker hasn't exited yet must be blocked
            self.assertTrue(tem._batch_active)
            tem.export_all()
            release_second.set()
            deadline = time.monotonic() + 5
            while tem._batch_active and time.monotonic() < deadline:
                self.root.update()
                time.sleep(0.01)

        self.assertFalse(tem._batch_active)
        cancel_msgs = [msg for msg, _ in self.root.status_messages if 'cancelled' in msg.lower() or '已取消' in msg]
        self.assertTrue(cancel_msgs, self.root.status_messages)
        # Must report real completed count (>= 1/3, never 0/3)
        self.assertNotIn('0/3', cancel_msgs[-1])
        self.assertTrue(('1/3' in cancel_msgs[-1]) or ('2/3' in cancel_msgs[-1]), cancel_msgs[-1])

    # ---- XRD, UV-Vis & Theme ----
    def test_dark_theme_refreshes_shadows_and_xrd_peak_tree_tag_and_stale_match(self):
        self.root.deiconify()
        xrd = XRDView(self.root, self.root)
        xrd.pack(fill='both', expand=True)
        self.addCleanup(xrd.close)
        _pump(self.root, 10)
        xrd.load_defaults(ROOT / 'demo-data' / 'xrd', shorten_labels=False)
        _pump(self.root, 10)
        xrd.run_match()
        self.assertIsNotNone(xrd.match)
        self.assertEqual(xrd.stage._shadow_key[2], 'light')

        # Switch to dark mode -> shadow key & peak_tree 'none' tag foreground must update
        self.root.theme.set(mode='dark')
        _pump(self.root, 6)
        self.assertEqual(xrd.stage._shadow_key[2], 'dark')
        self.assertEqual(str(xrd.peak_tree.tag_configure('none', 'foreground')), self.root.theme.c['danger'])

        # Changing xmax clears stale match
        xrd.vars['xmax'].set('85')
        self.assertIsNone(xrd.match)
        self.assertEqual(len(xrd.phase_tree.get_children()), 0)

        # Validation on width_cm <= 0 and export pixel cap
        xrd.vars['width_cm'].set('-5')
        with self.assertRaises(ValueError):
            xrd.settings()
        self.assertEqual(str(xrd.field_widgets['width_cm'].cget('style')), 'Invalid.TEntry')
        xrd.vars['width_cm'].set('34.29')
        xrd.vars['dpi'].set('5000')
        with patch.object(messagebox, 'showerror') as err_box:
            xrd.export_image()
        err_box.assert_called_once()

    def test_xrd_match_dependency_changes_and_unknown_fwhm_export(self):
        xrd = XRDView(self.root, self.root)
        self.addCleanup(xrd.close)
        xrd.load_defaults(ROOT / 'demo-data' / 'xrd', shorten_labels=False)
        xrd.run_match()
        result = xrd.match
        self.assertIsNotNone(result)
        xrd.vars['title'].set('Manuscript 2b')
        xrd.vars['pattern_linewidth'].set('1.4')
        xrd.vars['spacing'].set('1.5')
        xrd.vars['color'].set('#2277aa')
        self.assertTrue(xrd.draw())
        self.assertIs(xrd.match, result)
        result['assignments'][0]['fwhm'] = float('nan')
        xrd.show_match()
        row = xrd.peak_tree.get_children()[0]
        self.assertEqual(xrd.peak_tree.item(row, 'values')[1], '—')
        path = self.tmp / 'match.csv'
        with patch.object(filedialog, 'asksaveasfilename', return_value=str(path)):
            xrd.export_match()
        rows = list(csv.reader(io.StringIO(path.read_text(encoding='utf-8-sig'))))
        peaks = next(i for i, row in enumerate(rows) if row and row[0] == 'two_theta_deg')
        self.assertEqual(rows[peaks + 1][2], '')

        second = list(xrd.sample_choices())[1]
        changes = [(xrd.match_sample, second), (xrd.phase_vars['tolerance'], '0.01'),
                   (xrd.phase_vars['prominence'], '0.06'), (xrd.phase_vars['instrument'], '0.1'),
                   (xrd.phase_vars['k'], '0.71'), (xrd.vars['xmax'], '80'), (xrd.vars['wavelength'], '1.6')]
        for field, changed in changes:
            with self.subTest(changed=changed):
                old = field.get()
                field.set(changed)
                self.assertIsNone(xrd.match)
                self.assertFalse(xrd.peak_tree.get_children())
                with patch.object(filedialog, 'asksaveasfilename') as ask:
                    xrd.export_match()
                ask.assert_not_called()
                field.set(old)
                xrd.run_match()
                self.assertIsNotNone(xrd.match)
        card = next(layer for layer in xrd.layers if layer['kind'] == 'card')
        xrd._toggle_layer_visible(card['id'])
        self.assertIsNone(xrd.match)

    def test_uvvis_drag_release_color_seq_and_dark_shadow(self):
        self.root.deiconify()
        spec1 = self.tmp / 's1.txt'
        spec2 = self.tmp / 's2.txt'
        spec3 = self.tmp / 's3.txt'
        for p in (spec1, spec2, spec3):
            p.write_text('nm,abs\n400,0.2\n500,1.0\n600,0.5\n', encoding='utf-8')
        uv = UVVisView(self.root, self.root)
        uv.pack(fill='both', expand=True)
        self.addCleanup(uv.close)
        _pump(self.root, 10)
        uv.load_paths([str(spec1)])
        # Single import should not leave an extra pending scheduled redraw
        self.assertIsNone(uv._pending)
        uv.load_paths([str(spec2)])
        c1, c2 = uv.spectra[0]['color'], uv.spectra[1]['color']
        self.assertNotEqual(c1, c2)
        # Remove first curve and add a third: must NOT collide with c2
        uv.tree.selection_set('0')
        uv.remove()
        uv.load_paths([str(spec3)])
        self.assertNotEqual(uv.spectra[0]['color'], uv.spectra[1]['color'])

        # Drag release on column #1 must NOT flip visibility
        uv.tree._reorder_dragged = True
        with patch.object(uv.tree, 'identify_row', return_value='0'), \
             patch.object(uv.tree, 'identify_column', return_value='#1'):
            uv.tree_click(SimpleNamespace(x=10, y=10))
        self.assertTrue(uv.spectra[0]['show'])
        uv.tree._reorder_dragged = False

        # Dark theme refreshes shadow
        _pump(self.root, 10)
        self.assertEqual(uv.stage._shadow_key[2], 'light')
        self.root.theme.set(mode='dark')
        _pump(self.root, 6)
        self.assertEqual(uv.stage._shadow_key[2], 'dark')

    def test_uvvis_real_drag_keeps_tree_selection_and_visibility_in_order(self):
        self.root.deiconify()
        uv = UVVisView(self.root, self.root)
        uv.pack(fill='both', expand=True)
        self.addCleanup(uv.close)
        callbacks = []
        self.root.report_callback_exception = lambda *error: callbacks.append(error)
        files = [self.tmp / f'trace{i}.csv' for i in range(3)]
        for index, file in enumerate(files):
            file.write_text(f'400,{index + 1}\n500,{index + 2}\n600,{index + 3}\n', encoding='utf-8')
        uv.load_paths([str(file) for file in files])
        _pump(self.root)
        tree = uv.tree
        uv.tree.selection_set('0')
        x0, y0, _, h0 = tree.bbox('0', '#3')
        x2, y2, _, h2 = tree.bbox('2', '#1')
        tree.event_generate('<ButtonPress-1>', x=x0 + 8, y=y0 + h0 // 2)
        tree.event_generate('<B1-Motion>', x=x2 + 8, y=y2 + h2 // 2)
        tree.event_generate('<ButtonRelease-1>', x=x2 + 8, y=y2 + h2 // 2)
        _pump(self.root)
        self.assertFalse(callbacks, callbacks)
        labels = ['trace1', 'trace2', 'trace0']
        self.assertEqual([item['label'] for item in uv.spectra], labels)
        self.assertEqual([tree.item(row, 'values')[2] for row in tree.get_children()], labels)
        self.assertEqual(tree.selection(), ('2',))
        x, y, _, h = tree.bbox('0', '#1')
        tree.event_generate('<ButtonPress-1>', x=x + 8, y=y + h // 2)
        tree.event_generate('<ButtonRelease-1>', x=x + 8, y=y + h // 2)
        _pump(self.root)
        self.assertEqual([item['show'] for item in uv.spectra], [False, True, True])
        self.assertFalse(callbacks, callbacks)

    def test_uvvis_display_decimates_only_preview_and_localizes_numeric_error(self):
        uv = UVVisView(self.root, self.root)
        self.addCleanup(uv.close)
        x = np.linspace(400, 700, 10001)
        y = np.ones_like(x)
        y[1933], y[7237] = -8, 5
        uv.spectra.append(dict(x=x, y=y, color='#224466', label='dense', show=True, export=True))
        uv.mode.set(uvvis_core.MODES[2])

        def fallback_decimate(x, y, _bins):
            keep = sorted({0, len(x) - 1, y.argmin(), y.argmax()})
            return x[keep], y[keep]

        decimate = getattr(uvvis_core, 'decimate_spectrum', fallback_decimate)
        with patch.object(uvvis_core, 'decimate_spectrum', wraps=decimate, create=True) as decimator:
            uv.update_plot()
            decimator.assert_called_once()
            preview = uv.figure.axes[0].lines[0].get_ydata()
            self.assertLess(len(preview), len(y))
            self.assertEqual((preview.min(), preview.max()), (-8, 5))
            out = Figure(layout='tight')
            uv.draw_on(out, 'export')
            np.testing.assert_array_equal(out.axes[0].lines[0].get_ydata(), y)
            decimator.assert_called_once()

        set_language('zh')
        uv.mode.set(uvvis_core.MODES[0])
        uv.spectra[0]['y'] = -np.ones_like(y)
        with patch.object(messagebox, 'showerror') as error:
            uv.update_plot()
        self.assertEqual(error.call_args.args, ('无法绘图', 'dense: 归一化要求最大吸光度大于零。'))

    def test_settings_window_does_not_leak_theme_listeners_and_chip_cache_bounded(self):
        base_listeners = len(self.root.theme.listeners)
        for _ in range(5):
            win = SettingsWindow(self.root)
            _pump(self.root, 2)
            win.destroy()
            _pump(self.root, 2)
        self.assertEqual(len(self.root.theme.listeners), base_listeners)

        # Color chip cache stays bounded
        for i in range(300):
            self.root.theme.color_chip(f'#{i % 256:02x}{(i * 3) % 256:02x}{(i * 7) % 256:02x}')
        chip_count = sum(1 for k in self.root.theme.images if k.startswith('chip.'))
        self.assertLessEqual(chip_count, theme_mod._COLOR_CHIP_CACHE_LIMIT)

    def test_segmented_destroy_unsubscribes_and_font_families_are_cached(self):
        theme = self.root.theme
        before = len(theme.listeners)
        segmented = widgets.Segmented(self.root, theme)
        ref = weakref.ref(segmented)
        with patch.object(segmented, 'redraw', wraps=segmented.redraw) as redraw:
            theme.apply()
            self.assertTrue(redraw.called)
        del redraw
        segmented.destroy()
        del segmented
        gc.collect()
        self.assertEqual(len(theme.listeners), before)
        self.assertIsNone(ref())
        del self.root._ui_font_families
        with patch.object(theme_mod.tkfont, 'families', wraps=theme_mod.tkfont.families) as families:
            for lang in ('en', 'zh', 'en'):
                theme.set_language(lang)
            families.assert_called_once_with(self.root)

    def test_activity_rows_hold_color_chips_after_theme_cache_eviction(self):
        xrd = XRDView(self.root, self.root)
        uv = UVVisView(self.root, self.root)
        nmr = NMRView(self.root, self.root)
        for view in (xrd, uv, nmr):
            self.addCleanup(view.close)
        xrd.layers.append(dict(xrd.new_layer('sample', self.tmp / 'unused', 'XRD'), color='#609cee'))
        uv.spectra.append(dict(label='UV', color='#fe6d4c', show=True, export=True))
        data = nmr_core.write_demo_bruker(str(self.tmp / 'Sample' / '1'), n=2048)
        nmr.add_trace(data)
        xrd.refresh_tree()
        uv.refresh_list()
        rows = [(view.tree, view.tree.get_children()[0]) for view in (xrd, uv, nmr)]
        chips = [str(tree.item(iid, 'image')[0]) for tree, iid in rows]
        for i in range(theme_mod._COLOR_CHIP_CACHE_LIMIT + 32):
            self.root.theme.color_chip(f'#{i:06x}')
        gc.collect()
        names = self.root.tk.splitlist(self.root.tk.call('image', 'names'))
        for chip in chips:
            self.assertIn(chip, names)

    def test_update_manager_idle_zero_poll_and_install_reentrancy(self):
        mgr = self.root.updates
        mgr.start()
        self.assertIsNone(mgr._poll_job)
        self.assertIsNone(mgr._startup_check_job)

        # Reentrancy guard during install() modal dialog
        mgr.release = {'version': '9.9.9', 'notes': 'Test'}
        reentered = []

        def fake_askyesno(*args, **kwargs):
            # Attempt reentrant install() and check() while modal is open
            with patch.object(mgr, 'work') as w:
                mgr.install()
                mgr.check(manual=True)
                reentered.append(w.call_count)
            return False

        with patch('labstudio.update.updater.installed_target', return_value=Path('app.exe')), \
             patch.object(messagebox, 'askyesno', side_effect=fake_askyesno):
            mgr.install()
        self.assertEqual(reentered, [0])
        self.assertFalse(mgr._prompting)
        self.assertFalse(mgr.busy)
        self.assertIsNone(mgr._poll_job)

    def test_update_handshake_handles_early_exit_write_errors_and_success(self):
        mgr = self.root.updates
        self.root.close = Mock()
        for case in ('early', 'approve_io', 'cancel_io', 'success'):
            with self.subTest(case=case):
                folder = self.tmp / case
                folder.mkdir()
                ready = folder / 'ready'
                approved = folder / 'install-approved'
                process = SimpleNamespace(poll=Mock(return_value=1 if case == 'early' else None),
                                          terminate=Mock())
                mgr.busy = mgr.manual = True
                if case != 'cancel_io':
                    ready.touch()
                if case == 'early':
                    (folder / 'result.json').write_text('{"error": "installer exited"}', encoding='utf-8')
                if case == 'approve_io':
                    approved.mkdir()
                if case == 'cancel_io':
                    (folder / 'cancel').mkdir()
                mgr.installer = (process, ready, time.monotonic() + (-1 if case == 'cancel_io' else 10))
                with patch.object(messagebox, 'showerror') as error:
                    mgr._ensure_polling()
                    self.assertTrue(_wait_until(self.root, lambda: mgr._poll_job is None))
                if case == 'success':
                    self.root.close.assert_called_once()
                    error.assert_not_called()
                    self.assertEqual(approved.read_text(), 'approved')
                else:
                    self.root.close.assert_not_called()
                    error.assert_called_once()
                    self.assertFalse(approved.is_file())
                    self.assertFalse(mgr.busy)
                    self.assertIsNone(mgr.installer)
                    if case == 'early':
                        self.assertEqual(error.call_args.args[-1], 'installer exited')
                        process.terminate.assert_not_called()
                    else:
                        process.terminate.assert_called_once()
        mgr.installer = None

    def test_undo_shortcut_excludes_combobox(self):
        combo = ttk.Combobox(self.root, values=['Arial', 'Helvetica'])
        combo.pack()
        _pump(self.root, 2)
        called = []
        fake_view = SimpleNamespace(undo=lambda: called.append('undo'), redo=lambda: called.append('redo'))
        self.root.views = {'nmr': fake_view}
        self.root.current = 'nmr'
        # Bound method test with event and with event=None (macOS menu)
        app_mod.LabStudio._shortcut_undo(self.root, SimpleNamespace(widget=combo))
        app_mod.LabStudio._shortcut_redo(self.root, SimpleNamespace(widget=combo))
        with patch.object(self.root, 'focus_get', return_value=combo):
            app_mod.LabStudio._shortcut_undo(self.root)
            app_mod.LabStudio._shortcut_redo(self.root)
        self.assertEqual(called, [])


class _ShellAuditMixin:
    def setUp(self):
        self.context = ExitStack()
        self.addCleanup(self.context.close)
        self.addCleanup(set_language, get_language())
        set_language('en')
        self.tmp = Path(self.context.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.context.enter_context(patch.dict(os.environ, {
            'LABSTUDIO_DATA_DIR': str(self.tmp / 'shell_data'),
            'LOCALAPPDATA': str(self.tmp / 'shell_local'),
            'LABSTUDIO_NO_UPDATE_CHECK': '1',
        }))
        for modal in ('showerror', 'showwarning', 'showinfo'):
            self.context.enter_context(patch.object(messagebox, modal, side_effect=lambda *a, **kw: self.fail(f'{a}')))

    def test_shell_double_language_switch_close_guard_tem_batch_lock_and_copy_image(self):
        # 1. R01 + R25 + R30: Real LabStudio double language switch without visiting background views + close guard
        startup_xrd = self.tmp / 'startup_xrd'
        startup_xrd.mkdir()
        (startup_xrd / 'sample.csv').write_text('2theta,Yobs,Bkg\n20,10,1\n30,20,2\n', encoding='utf-8')
        uv_file = self.tmp / 'uv_curve.txt'
        uv_file.write_text('nm,abs\n400,0.3\n500,0.8\n', encoding='utf-8')
        nmr_root = self.tmp / 'nmr_root'
        pdata1 = nmr_core.write_demo_bruker(str(nmr_root / 'S1' / '1'), n=512)
        pdata2 = nmr_core.write_demo_bruker(str(nmr_root / 'S2' / '1'), n=512)
        offline_exp = nmr_root / 'OfflineS3' / '1' / 'pdata' / '1'
        offline_exp.mkdir(parents=True)
        (nmr_root / 'OfflineS3' / '1' / '.acqus.icloud').touch()
        (offline_exp / '.1r.icloud').touch()
        (offline_exp / '.procs.icloud').touch()

        set_language('en')
        with patch.dict(os.environ, {'LABSTUDIO_DATA_DIR': str(self.tmp / 'shell_data')}):
            prefs = Preferences()
            prefs.set('language', 'en')
            prefs.set('xrd_startup_folder', str(startup_xrd))
            shell = app_mod.LabStudio()
            shell.withdraw()
            closed = [False]

            def safe_close():
                if not closed[0]:
                    closed[0] = True
                    with suppress(Exception):
                        shell.close()

            self.addCleanup(safe_close)
            time.sleep(0.05)
            _pump(shell, 6)
            if 'xrd' not in shell.views:
                shell.show('xrd')
                _pump(shell, 4)
            # Cancel background preload so background views stay uninstantiated on rebuild
            shell.cancel_animations()

            # Startup XRD untouched -> request_close does NOT prompt; editing title/K/xmax DOES prompt (R30)
            with patch.object(messagebox, 'askyesno', return_value=False) as ask_close, \
                 patch.object(shell, 'close') as mock_close:
                shell.request_close()
                ask_close.assert_not_called()
                mock_close.assert_called_once()

            xrd_view = shell.views['xrd']
            xrd_view.vars['title'].set('Manuscript 2b')
            xrd_view.phase_vars['k'].set('0.71')
            xrd_view.vars['xmax'].set('70')
            self.assertTrue(state_sync.has_unsaved_work(shell.views, shell._restoring_snapshots))
            with patch.object(messagebox, 'askyesno', return_value=False) as ask_close, \
                 patch.object(shell, 'close') as mock_close:
                shell.request_close()
                ask_close.assert_called_once()
                mock_close.assert_not_called()

            # Load data into UV-Vis and NMR ('All types' and 'offline' filter round-trip R25)
            shell.show('uvvis')
            _pump(shell, 4)
            shell.views['uvvis'].load_paths([str(uv_file)])

            shell.show('nmr')
            _pump(shell, 4)
            nmr_v = shell.views['nmr']
            nmr_v.folder.set(str(nmr_root))
            nmr_v.scan()
            nmr_v.set_kind_key('ALL')
            nmr_v.fill_items()
            all_groups = len(nmr_v.items_tree.get_children())
            self.assertEqual(all_groups, 2)
            nmr_v.add_trace(pdata1)
            nmr_v.add_trace(pdata2)

            # Switch back to XRD so UV-Vis and NMR become background tabs on rebuild
            shell.show('xrd')
            _pump(shell, 4)
            shell.cancel_animations()

            # Switch #1 (en -> zh): do NOT open UV-Vis or NMR; verify close guard still prompts!
            shell.change_language('zh')
            shell.cancel_animations()
            self.assertEqual(set(shell.views.keys()), {'xrd'})
            self.assertIn('nmr', shell._restoring_snapshots)
            self.assertIn('uvvis', shell._restoring_snapshots)
            with patch.object(messagebox, 'askyesno', return_value=False) as ask_close, \
                 patch.object(shell, 'close') as mock_close:
                shell.request_close()
                ask_close.assert_called_once()
                mock_close.assert_not_called()

            # Switch #2 (zh -> en) WITHOUT ever visiting UV-Vis or NMR in zh!
            shell.change_language('en')
            shell.cancel_animations()
            self.assertIn('nmr', shell._restoring_snapshots)
            self.assertIn('uvvis', shell._restoring_snapshots)

            # Now visit UV-Vis and NMR and verify 0 data lost + 'All types' & 'Cloud' filter round-trip
            shell.show('uvvis')
            _pump(shell, 4)
            self.assertEqual(len(shell.views['uvvis'].spectra), 1)
            self.assertEqual(shell.views['uvvis'].spectra[0]['label'], 'uv_curve')

            shell.show('nmr')
            _pump(shell, 4)
            restored_nmr = shell.views['nmr']
            self.assertEqual(len(restored_nmr.doc['traces']), 2)
            self.assertEqual(restored_nmr.kind_key(), 'ALL')
            self.assertEqual(len(restored_nmr.items_tree.get_children()), 2)
            # Test 'offline' ('Cloud' <-> '云端') filter across en -> zh -> en
            restored_nmr.set_kind_key('offline')
            restored_nmr.fill_items()
            self.assertEqual(len(restored_nmr.items_tree.get_children()), 1)
            shell.change_language('zh')
            shell.cancel_animations()
            self.assertEqual(shell.views['nmr'].kind_key(), 'offline')
            self.assertEqual(len(shell.views['nmr'].items_tree.get_children()), 1)
            shell.change_language('en')
            shell.cancel_animations()
            self.assertEqual(shell.views['nmr'].kind_key(), 'offline')
            self.assertEqual(len(shell.views['nmr'].items_tree.get_children()), 1)

            # 2. Opt #7: copy_image across all 4 tools routes to _copy_dib / clipboard without error
            with patch.object(widgets, '_copy_dib') as mock_dib, \
                 patch('subprocess.run') as mock_sub:
                shell.show('xrd')
                _pump(shell, 4)
                shell.views['xrd'].copy_image()
                shell.show('uvvis')
                _pump(shell, 4)
                shell.views['uvvis'].copy_image()
                shell.show('nmr')
                _pump(shell, 4)
                shell.views['nmr'].copy_image()
                tem_src = self.tmp / 'copy_tem.tif'
                tifffile.imwrite(tem_src, np.full((512, 512), 180, dtype=np.uint8))
                shell.show('tem')
                _pump(shell, 4)
                tem_v = shell.views['tem']
                with patch.object(tem_v, 'refresh_tem'):
                    tem_v.load_files([str(tem_src)])
                tem_v.vars['cal_mode'].set('nm per pixel')
                tem_v.vars['nm_per_pixel'].set('1.0')
                tem_v.vars['bar_nm'].set('50')
                tem_v.vars['match_original'].set('false')
                tem_v.vars['margin'].set('12')
                tem_v.vars['font_size'].set('14')
                tem_v.vars['thickness'].set('3')
                tem_v.vars['erase_box'].set('0,440,80,512')
                tem_v.store()
                tem_v.copy_image()
                if sys.platform == 'win32':
                    self.assertEqual(mock_dib.call_count, 4)
                elif sys.platform == 'darwin':
                    self.assertEqual(mock_sub.call_count, 4)

            # 3. R08: Cross-rebuild TEM batch export never lets old cancelled batch overwrite new batch PNG
            out_dir = self.tmp / 'r08_out'
            entered_old = threading.Event()
            release_old = threading.Event()
            real_redraw = tem_core.redraw
            call_seq = [0]

            def gated_redraw(path, args, *a, **kw):
                if getattr(args, 'render_only', False) or kw.get('render_only', False):
                    return real_redraw(path, args, *a, **kw)
                call_seq[0] += 1
                idx = call_seq[0]
                res = real_redraw(path, args, *a, **kw)
                if idx == 1:
                    entered_old.set()
                    release_old.wait(5)
                return res

            tem1 = shell.views['tem']
            tem1.vars['color'].set('white')
            tem1.choose_export = lambda kind, batch=False: dict(
                directory=out_dir, name='same', formats=['png'], report=False, files=[tem_src.resolve()])
            with patch.object(tem_core, 'redraw', side_effect=gated_redraw), \
                 patch.object(messagebox, 'showinfo'):
                tem1.export_all()
                self.assertTrue(entered_old.wait(5))
                # Language switch destroys tem1 and cancels its token while old worker is paused!
                shell.change_language('zh')
                shell.cancel_animations()
                tem2 = shell.views['tem']
                tem2.vars['color'].set('black')
                tem2.choose_export = lambda kind, batch=False: dict(
                    directory=out_dir, name='same', formats=['png'], report=False, files=[tem_src.resolve()])
                tem2.export_all()
                # Release old worker AFTER new batch is submitted
                release_old.set()
                self.assertTrue(_wait_until(shell, lambda: not tem2._batch_active and not shell._active_tem_outputs, timeout=8))

            # Compare final PNG on disk against fresh black-bar render (must NOT be white-bar old batch!)
            final_png = out_dir / 'same_001.png'
            self.assertTrue(final_png.is_file())
            ref_args = tem2.get_args(tem2.settings[str(tem_src.resolve())], self.tmp / 'ref_chk', with_ui_progress=False)
            ref_im, _ = tem_core.redraw(tem_src.resolve(), ref_args, render_only=True)
            with Image.open(final_png) as disk_im:
                np.testing.assert_array_equal(np.asarray(disk_im), np.asarray(ref_im))

            safe_close()


if __name__ == '__main__':
    if '--shell-only' in sys.argv:
        sys.argv.remove('--shell-only')
        case_cls = type('ShellAuditTests', (_ShellAuditMixin, unittest.TestCase), {})
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(case_cls)
        runner = unittest.TextTestRunner(verbosity=2)
        sys.exit(0 if runner.run(suite).wasSuccessful() else 1)
    unittest.main(verbosity=2)

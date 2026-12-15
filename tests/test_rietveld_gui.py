"""Exercise Rietveld through the Tk shell, real refinement engine and exports."""
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path
from tkinter import filedialog, messagebox
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageChops, ImageColor

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from labstudio import state_sync, widgets
from labstudio.app import LabStudio
from labstudio.i18n import get_language, set_language
from labstudio.paths import DEMO_DATA, Preferences


DEMO = DEMO_DATA / 'rietveld'
LOCKED_CIF = """data_halide
_cell_length_a 5.64
_cell_length_b 5.64
_cell_length_c 5.64
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_space_group_name_H-M_alt 'F m -3 m'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
Na1 Na 0 0 0
Cl1 Cl 0.5 0.5 0.5
"""

SECOND_HALIDE_CIF = """data_sylvite
_pd_phase_name 'KCl'
_cell_length_a 6.29
_cell_length_b 6.29
_cell_length_c 6.29
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_space_group_name_H-M_alt 'F m -3 m'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_U_iso_or_equiv
K1 K 0 0 0 0.015
Cl2 Cl 0.5 0.5 0.5 0.015
"""

HEXAGONAL_DISORDERED_CIF = """data_hex_disordered
_pd_phase_name 'HexDisordered'
_cell_length_a 3.60
_cell_length_b 3.60
_cell_length_c 5.40
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 120
_space_group_name_H-M_alt 'P 63/m m c'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
Cu1 Cu 0.333333 0.666667 0.25 0.5 0.01
Ni1 Ni 0.333333 0.666667 0.25 0.5 0.01
Se1 Se 0 0 0 1.0 0.01
"""

MONOCLINIC_CIF = """data_monoclinic
_pd_phase_name 'MonoTest'
_cell_length_a 5.10
_cell_length_b 6.20
_cell_length_c 5.40
_cell_angle_alpha 90
_cell_angle_beta 108.5
_cell_angle_gamma 90
_space_group_name_H-M_alt 'P 21/c'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_U_iso_or_equiv
Fe1 Fe 0.25 0.25 0.25 0.01
O1 O 0.10 0.40 0.35 0.012
"""


class RietveldGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.dont_write_bytecode = True
        mpl = tempfile.TemporaryDirectory(prefix='rietveld-gui-mpl-')
        cls.addClassCleanup(mpl.cleanup)
        init_dir = Path(mpl.name).resolve() / 'boot'
        (init_dir / 'startup').mkdir(parents=True)
        env = patch.dict(os.environ, {
            'PYTHONDONTWRITEBYTECODE': '1',
            'MPLCONFIGDIR': str(Path(mpl.name).resolve() / 'mpl'),
            'LABSTUDIO_DATA_DIR': str(init_dir / 'preferences'),
            'LOCALAPPDATA': str(init_dir / 'local'),
            'LABSTUDIO_NO_UPDATE_CHECK': '1',
        })
        env.start()
        cls.addClassCleanup(env.stop)
        prefs = Preferences()
        prefs.set('language', 'en')
        prefs.set('xrd_startup_folder', str(init_dir / 'startup'))
        cls.app = LabStudio('xrd')
        cls._initial_geometry = cls.app.geometry()
        cls.addClassCleanup(cls.app.close)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='rietveld-gui-')
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        env = patch.dict(os.environ, {
            'LABSTUDIO_DATA_DIR': str(self.tmp / 'preferences'),
            'LOCALAPPDATA': str(self.tmp / 'local'),
            'LABSTUDIO_NO_UPDATE_CHECK': '1',
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(set_language, get_language())
        self.errors, self.callback_errors = [], []
        for modal in ('showerror', 'showwarning'):
            patched = patch.object(messagebox, modal, side_effect=lambda *args, **kw: self.errors.append(args))
            patched.start()
            self.addCleanup(patched.stop)
        empty_startup = self.tmp / 'startup'
        empty_startup.mkdir()
        prefs = Preferences()
        prefs.set('language', 'en')
        prefs.set('theme', 'light')
        prefs.set('scale', '100%')
        prefs.set('sidebar_expanded', True)
        prefs.set('xrd_startup_folder', str(empty_startup))
        self.app = self.__class__.app
        self.app.prefs = prefs
        set_language('en')
        self.app.theme.mode = 'light'
        self.app.theme.scale = '100%'
        self.app.sidebar_expanded = True
        self.app.current = 'xrd'
        self.app.geometry(self.__class__._initial_geometry)
        self.app.report_callback_exception = lambda *exc: self.callback_errors.append(''.join(traceback.format_exception(*exc)))
        self.app.rebuild(preserve_state=False)
        self.wait(lambda: 'xrd' in self.app.views)
        xrd = self.app.views['xrd']
        deadline = time.monotonic() + 0.25
        while not xrd.loaded_defaults and time.monotonic() < deadline:
            self.app.update()
            if xrd.loaded_defaults:
                break
            time.sleep(.012)
        if not xrd.loaded_defaults:
            if xrd._startup_job is not None:
                try:
                    xrd.after_cancel(xrd._startup_job)
                except tk.TclError:
                    pass
                xrd._startup_job = None
            xrd._load_startup()
            self.app.update()
        self.app.cancel_animations()
        self.cif = self.tmp / 'Halide.cif'
        self.cif.write_text(LOCKED_CIF, encoding='utf-8')

    def tearDown(self):
        self.assertFalse(self.callback_errors, self.callback_errors)
        self.assertFalse(self.errors, self.errors)

    def wait(self, condition, timeout=20):
        deadline = time.monotonic() + timeout
        while not condition():
            self.app.update()
            if condition():
                return
            if time.monotonic() >= deadline:
                self.fail(f'Timed out after {timeout}s. Tk errors: {self.callback_errors}. Dialogs: {self.errors}')
            time.sleep(.012)

    def demo(self):
        self.app.nav_buttons['rietveld'].invoke()
        view = self.app.views['rietveld']
        view.demo_button.invoke()
        self.wait(lambda: view.result is not None and view.canvas.get_tk_widget().winfo_ismapped())
        return view

    def test_sidebar_xrd_transfer_and_drop_routing(self):
        app = self.app
        self.assertEqual(list(app.nav_buttons), ['xrd', 'rietveld', 'tem', 'uvvis', 'nmr', 'gcms', 'csvplot'])
        self.assertTrue(all(button.cget('image') for button in app.nav_buttons.values()))
        original_size = app.geometry()
        width, height = app.minsize()
        app.geometry(f'{width}x{height}')
        app.show('rietveld')
        app.update()
        view = app.views['rietveld']
        self.assertLessEqual(view.empty.winfo_reqwidth(), view.plot_stage.winfo_width())
        app.geometry(original_size)
        for key in ('tem', 'uvvis', 'nmr', 'xrd'):
            app.nav_buttons[key].invoke()
            self.assertEqual(app.current, key)
            self.wait(app.views[key].winfo_ismapped)
        xrd = app.views['xrd']
        sample = DEMO / 'PbSO4.csv'
        other_sample = DEMO_DATA / 'xrd' / 'Synthetic Demo B.csv'
        cif = DEMO / 'PbSO4-Wyckoff.cif'
        xrd.add_paths('sample', [str(sample), str(other_sample)], redraw=False)
        xrd.add_paths('card', [str(cif), str(self.cif)], redraw=False)
        xrd.layers[-1]['visible'] = False
        xrd.refresh_tree(xrd.layers[0]['id'])
        xrd.vars['wavelength'].set('1.54056')
        xrd.pages.select(1, animate=False)
        self.assertEqual(xrd.send_to_rietveld_button.cget('text'), 'Send to Rietveld')
        xrd.send_to_rietveld_button.invoke()
        self.assertEqual(app.current, 'rietveld')
        view = app.views['rietveld']
        self.wait(lambda: view.canvas.get_tk_widget().winfo_ismapped())
        self.assertEqual(Path(view.pattern['path']), sample)
        self.assertEqual([Path(phase['path']) for phase in view.project['phases']], [cif])
        self.assertEqual(view.project['instrument']['wavelength1'], 1.54056)
        self.assertAlmostEqual(view.project['instrument']['wavelength2'], 1.54439, places=5)
        self.assertEqual(view.project['instrument']['kalpha_ratio'], 0.5)
        self.assertEqual(len(view.figure.axes), 3)
        np.testing.assert_array_equal(view.figure.axes[0].lines[0].get_xdata(), view.result['x'])

        for extension in ('.xye', '.xra'):
            path = self.tmp / ('copied' + extension)
            shutil.copyfile(sample, path)
            app.show('xrd')
            app.on_file_drop([path])
            self.assertEqual(app.current, 'rietveld')
            self.assertEqual(Path(view.pattern['path']), path)
        app.show('xrd')
        app.on_file_drop([DEMO / 'INST_XRY.PRM', self.cif])
        self.assertEqual(app.current, 'rietveld')
        self.assertTrue(view.project['instrument']['calibrated'])
        self.assertEqual(len(view.project['phases']), 2)

        # Ambiguous extensions go to the current workbench.
        local_csv = self.tmp / 'powder.csv'
        shutil.copyfile(sample, local_csv)
        app.on_file_drop([local_csv])
        self.assertEqual(Path(view.pattern['path']), local_csv)
        self.assertEqual(view.selected_phase_id, view.project['phases'][-1]['id'])
        self.assertIn('Uiso/Biso missing', view.warning.get())
        self.assertEqual(view.atom_tree.item('0', 'values')[1], '—')
        view.pages.select(1, animate=False)
        app.update()
        tree = view.atom_tree
        self.click_cell(tree, '0', 'xyz')
        self.assertFalse(view.project['phases'][-1]['atoms'][0]['refine_xyz'])
        self.click_cell(tree, '0', 'u_flag')
        self.assertTrue(view.project['phases'][-1]['atoms'][0]['refine_uiso'])
        view.undo()
        self.assertFalse(view.project['phases'][-1]['atoms'][0]['refine_uiso'])
        view.redo()
        self.assertTrue(view.project['phases'][-1]['atoms'][0]['refine_uiso'])

    def click_cell(self, tree, row, column):
        tree.see(row)
        self.app.update_idletasks()
        x, y, width, height = tree.bbox(row, column)
        tree.event_generate('<ButtonPress-1>', x=x + width // 2, y=y + height // 2)
        tree.event_generate('<ButtonRelease-1>', x=x + width // 2, y=y + height // 2)
        self.app.update()

    def test_real_fit_step_and_cooperative_stop(self):
        from labstudio.rietveld import core

        view = self.demo()
        initial = view.result['metrics']['rwp']
        self.assertIn('PbSO4', view.pattern['name'])
        view.step_buttons[0].invoke()
        self.wait(lambda: view._fit_stop is None)
        self.assertEqual([item['stage'] for item in view.project['history']], ['S0'])
        view.demo_button.invoke()

        view.pages.select(2, animate=False)
        view.fit_buttons[1].invoke()
        self.assertEqual(view.fit_buttons[0].cget('text'), 'Stop')
        self.wait(lambda: view._fit_stop is None, timeout=240)
        final = view.result['metrics']['rwp']
        self.assertLess(final, .45 * initial)
        self.assertEqual(view.metric_values['rwp'].get(), f'{final:.2f}')
        wt_cell = view.phase_tree.item(view.selected_phase_id, 'values')[4]
        self.assertEqual(wt_cell, '100.00')
        self.assertIn(' ± ', view.cell_values['a'].get())
        self.assertIn('x =', view.profile_summary.get())
        self.assertIn('ΔU =', view.profile_summary.get())
        self.assertGreaterEqual(len(view.history_tree.get_children()), 6)
        self.assertIn('Accepted', [view.history_tree.item(row, 'values')[3] for row in view.history_tree.get_children()])
        self.assertTrue(view.micro_tree.get_children())
        print(f'PbSO4 full fit Rwp {initial:.3f}% -> {final:.3f}%', flush=True)

        view.demo_button.invoke()
        entered, release = threading.Event(), threading.Event()
        real_fit = core.run_refinement

        def gated_fit(*args, token, **kwargs):
            class StageToken:
                @property
                def cancelled(self):
                    return token.cancelled

                def progress(self, value, message):
                    token.progress(value, message)
                    if message.startswith('S2 ') and not entered.is_set():
                        entered.set()
                        release.wait(30)

            return real_fit(*args, token=StageToken(), **kwargs)

        with patch.object(core, 'run_refinement', side_effect=gated_fit):
            view.fit_buttons[0].invoke()
            try:
                self.wait(entered.is_set, timeout=45)
                view.fit_buttons[1].invoke()
                self.assertTrue(view._fit_stop.is_set())
            finally:
                release.set()
            self.wait(lambda: view._fit_stop is None)
        self.assertEqual([item['stage'] for item in view.project['history']], ['S0', 'S1'])
        self.assertLess(view.result['metrics']['rwp'], initial)
        self.assertIn('Accepted results were kept', view.fit_status.get())
        self.assertEqual(view.fit_buttons[0].cget('text'), 'Fit')
        self.assertNotIn('rietveld_fit', self.app.tasks._tasks)
        self.assertIsNone(self.app.tasks._after_id)

    def test_crystal_rotation_zoom_theme_and_geometry(self):
        from labstudio.rietveld import structure3d

        view = self.demo()
        view.switch.buttons['crystal3d'].invoke()
        canvas = view.crystal_canvas
        self.wait(lambda: view._crystal_photo is not None)
        geometry = view.geometry_tree.get_children()
        self.assertGreater(len(geometry), 0)
        self.assertGreater(float(view.geometry_tree.item(geometry[0], 'values')[3]), 0)
        start, photo = view.angles, view._crystal_photo
        fixed_size = (340, 260)
        pixels = view._crystal_image(fixed_size)
        canvas.event_generate('<ButtonPress-1>', x=90, y=90)
        canvas.event_generate('<B1-Motion>', x=142, y=115)
        canvas.event_generate('<ButtonRelease-1>', x=142, y=115)
        self.wait(lambda: view._crystal_photo is not photo)
        self.assertNotEqual(view.angles, start)
        self.assertIsNotNone(ImageChops.difference(pixels, view._crystal_image(fixed_size)).getbbox())
        self.assertEqual(view.geometry_tree.get_children(), geometry)
        view.direction_buttons['111'].invoke()
        self.assertEqual(view.angles, view._preset_angles_for_current('111'))
        canvas.event_generate('<MouseWheel>', delta=120, x=90, y=90)
        self.assertGreater(view.zoom, 1)
        scene = view._scene
        view.supercell.set('2×2×2')
        self.wait(lambda: view._scene is not scene)
        self.assertGreater(len(view._scene['atoms_cart']), len(scene['atoms_cart']))
        view.geometry_button.invoke()
        self.assertFalse(view.geometry_panel.winfo_ismapped())
        view.geometry_button.invoke()
        self.app.update()
        self.assertTrue(view.geometry_panel.winfo_ismapped())
        for mode in ('dark', 'light'):
            self.app.set_theme(mode)
            self.assertEqual(canvas.cget('background'), self.app.theme.c['surface'])
            self.assertEqual(view._crystal_image(fixed_size).getpixel((0, 0)), ImageColor.getrgb(self.app.theme.c['surface']))

    def test_language_round_trip_saved_state_and_exports(self):
        app = self.app
        view = self.demo()
        view._inputs['exclude'][1].set('28.1–28.6, 44.0–45.2')
        self.assertTrue(view._apply_inputs(report=True))
        view._inputs['order'][1].set('8')
        self.assertTrue(view._apply_inputs(report=True))
        view.undo()
        view.vars['title'].set('PbSO4 refinement')
        view.vars['show_phase_curves'].set(True)
        view.vars['zoom_min'].set('25')
        view.vars['zoom_max'].set('70')
        view.vars['show_labels'].set(True)
        view.pages.select(3, animate=False)
        view.switch_preview('crystal3d')
        view.set_crystal_view('b')
        view.zoom = 1.6
        view.toggle_geometry()
        before = view.capture_state()
        self.assertTrue(before['edited'])
        self.assertGreater(len(before['history']), 1)
        self.assertEqual(len(before['future']), 1)

        app.show('xrd')
        for language in ('zh', 'en'):
            app.change_language(language)
            app.cancel_animations()
            self.assertNotIn('rietveld', app.views)
            self.assertIn('rietveld', app._restoring_snapshots)
            self.assertTrue(state_sync.has_unsaved_work(app.views, app._restoring_snapshots))
        with patch.object(messagebox, 'askyesno', return_value=False) as confirm:
            app.request_close()
            confirm.assert_called_once()
        app.show('rietveld')
        view = app.views['rietveld']
        after = view.capture_state()
        for key in ('project', 'page', 'preview_mode', 'angles', 'zoom', 'selected_phase_id', 'vars', '_geometry_open'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(len(after['history']), len(before['history']))
        self.assertEqual(len(after['future']), len(before['future']))
        for key in ('x', 'y', 'sigma'):
            np.testing.assert_array_equal(after['pattern'][key], before['pattern'][key])
        self.assertEqual(after['pattern']['path'], before['pattern']['path'])

        app.change_language('zh')
        app.cancel_animations()
        view = app.views['rietveld']
        self.assertEqual(view.pages.titles[0], '数据与仪器')
        self.assertEqual(view.figure.axes[0].get_ylabel(), '强度 (计数)')
        app.change_language('en')
        app.cancel_animations()
        view = app.views['rietveld']
        self.assertEqual(view.figure.axes[0].get_ylabel(), 'Intensity (counts)')
        view.switch_preview('rietveld')
        self.assertEqual(view.figure.axes[-1].get_xlim(), (25, 70))
        self.assertEqual(view.figure.axes[0].get_title(), 'PbSO4 refinement')

        project = self.tmp / 'analysis.rietveld.json'
        with patch.object(filedialog, 'asksaveasfilename', return_value=str(project)):
            self.assertEqual(app.shortcut('shortcut_save'), 'break')
        self.assertTrue(project.is_file())
        self.assertFalse(view.has_edits())
        self.assertFalse(state_sync.has_unsaved_work(app.views, app._restoring_snapshots))
        view.vars['title'].set('Unsaved title')
        self.assertTrue(view.has_edits())
        app.show('xrd')
        app.on_file_drop([project])
        self.assertEqual(app.current, 'rietveld')
        self.assertEqual(view.vars['title'].get(), 'PbSO4 refinement')
        self.assertFalse(view.has_edits())
        # Legacy .xrefine.json drop & legacy tool key alias compatibility + recent project tracking
        legacy_project = self.tmp / 'legacy.xrefine.json'
        shutil.copyfile(project, legacy_project)
        app.show('xrd')
        app.on_file_drop([legacy_project])
        self.assertEqual(app.current, 'rietveld')
        self.assertEqual(view.vars['title'].get(), 'PbSO4 refinement')
        app.show('xrd')
        app.show('xrefine')
        self.assertEqual(app.current, 'rietveld')
        if callable(getattr(app.prefs, 'recent', None)):
            recents = [Path(p).resolve() for p in app.prefs.recent('rietveld_projects')]
            self.assertIn(project.resolve(), recents)
            self.assertIn(legacy_project.resolve(), recents)

        for suffix in ('png', 'pdf', 'svg', 'tiff'):
            path = self.tmp / f'plot.{suffix}'
            self.assertEqual(view.export_figure(path), path)
            self.assertGreater(path.stat().st_size, 1000)
        with Image.open(self.tmp / 'plot.png') as image:
            self.assertAlmostEqual(image.info['dpi'][0], 300, delta=.1)
        view.vars['width_cm'].set('1000')
        self.assertIsNone(view.export_figure(self.tmp / 'too-wide.png'))
        self.assertIn('100 million pixels', self.errors.pop()[1])
        view.vars['width_cm'].set('18')
        cif = self.tmp / 'refined.cif'
        self.assertEqual(view.export_cif(cif), cif)
        self.assertIn('_atom_site_fract_x', cif.read_text(encoding='utf-8'))
        files = view.export_results(self.tmp / 'results')
        self.assertEqual({Path(path).stem for path in files if Path(path).suffix == '.csv'}, {
            'rietveld_summary_phases', 'rietveld_cells_atoms', 'rietveld_pattern_residuals', 'rietveld_bragg_reflections',
        })
        self.assertTrue(all(Path(path).stat().st_size > 0 for path in files))

        if sys.platform == 'win32':
            clipboard = patch.object(widgets, '_copy_dib')
        elif sys.platform == 'darwin':
            clipboard = patch.object(widgets.subprocess, 'run')
        else:
            clipboard = patch.object(view, 'clipboard_append')
        with clipboard as sink:
            app.shortcut('copy_image')
            view.switch_preview('crystal3d')
            app.update()
            self.assertEqual(view.save_crystal(self.tmp / 'structure.png'), self.tmp / 'structure.png')
            app.shortcut('copy_image')
            self.assertEqual(sink.call_count, 2)
            if sys.platform == 'win32':
                for call in sink.call_args_list:
                    self.assertEqual(struct.unpack_from('<ii', call.args[1], 24), (11811, 11811))

    def test_stale_reopen_recomputes_metrics_and_exports(self):
        import csv
        import io

        pattern_copy = self.tmp / 'mutable_pbso4.csv'
        shutil.copyfile(DEMO / 'PbSO4.csv', pattern_copy)
        self.app.show('rietveld')
        view = self.app.views['rietveld']
        self.assertTrue(view._import_files([pattern_copy, DEMO / 'PbSO4-Wyckoff.cif', DEMO / 'INST_XRY.PRM']))
        view._inputs['xmax'][1].set('70')
        self.assertTrue(view._apply_inputs(report=True))
        view.step_buttons[0].invoke()
        self.wait(lambda: view._fit_stop is None, timeout=30)
        saved_rwp = view.result['metrics']['rwp']
        self.assertIsNotNone(view.project.get('last_result'))
        project_file = self.tmp / 'stale_check.rietveld.json'
        self.assertEqual(view.save_project(project_file), project_file)

        # Modify the underlying pattern on disk so the saved Rwp is stale.
        lines = pattern_copy.read_text(encoding='utf-8').splitlines()
        mutated = [lines[0]]
        for idx, line in enumerate(lines[1:]):
            parts = line.split(',')
            if len(parts) >= 3:
                y_new = 100.0 + (50000.0 if idx % 11 == 0 else 0.0)
                mutated.append(f'{parts[0]},{y_new:.2f},{max(1.0, np.sqrt(y_new)):.2f}')
            else:
                mutated.append(line)
        pattern_copy.write_text('\n'.join(mutated) + '\n', encoding='utf-8')

        self.assertTrue(view.open_project(project_file))
        new_rwp = view.result['metrics']['rwp']
        self.assertGreater(abs(new_rwp - saved_rwp), 15.0)
        self.assertEqual(view.metric_values['rwp'].get(), f'{new_rwp:.2f}')
        self.assertIsNone(view.project.get('last_result'))
        self.assertIn('changed on disk', self.app.status_var.get())

        out_dir = self.tmp / 'stale_export'
        files = view.export_results(out_dir)
        summary_csv = next(Path(p) for p in files if Path(p).name.endswith('summary_phases.csv'))
        rows = list(csv.DictReader(io.StringIO(summary_csv.read_text(encoding='utf-8-sig'))))
        self.assertAlmostEqual(float(rows[0]['rwp']), new_rwp, places=3)

    def test_two_phase_fit_shows_positive_wt_sigma(self):
        from labstudio.rietveld import core

        cif2 = self.tmp / 'KCl.cif'
        cif2.write_text(SECOND_HALIDE_CIF, encoding='utf-8')
        p1 = core.load_cif_phase(self.cif)
        p2 = core.load_cif_phase(cif2)
        inst = core.default_instrument('cu_ka1')
        x = np.arange(20.0, 75.01, 0.05)
        u1 = core._PhaseModel(p1, x, inst, False).profile(p1, inst)
        u2 = core._PhaseModel(p2, x, inst, False).profile(p2, inst)
        rng = np.random.default_rng(42)
        y_clean = 120.0 + 0.008 * u1 + 0.005 * u2
        y_obs = np.maximum(5.0, y_clean + rng.normal(0.0, np.sqrt(y_clean)))
        pattern_path = self.tmp / 'two_phase.csv'
        lines = ['2theta,Yobs,Sigma'] + [f'{xv:.4f},{yv:.3f},{np.sqrt(yv):.3f}' for xv, yv in zip(x, y_obs)]
        pattern_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

        self.app.show('rietveld')
        view = self.app.views['rietveld']
        self.assertTrue(view._import_files([pattern_path, self.cif, cif2], fresh=True, wavelength=0.82656))
        view._inputs['wavelength1'][1].set('1.54056')
        self.assertTrue(view._apply_inputs(report=True))
        view.fit_buttons[0].invoke()
        self.wait(lambda: view._fit_stop is None, timeout=60)
        wt_cells = [view.phase_tree.item(ph['id'], 'values')[4] for ph in view.project['phases']]
        total_wt = 0.0
        for ph, text in zip(view.project['phases'], wt_cells):
            self.assertIn(' ± ', text, f'Expected ± sigma for {ph["name"]}, got {text!r}')
            row = view.result['qpa'][ph['id']]
            self.assertIsNotNone(row['wt_sigma'])
            self.assertGreater(row['wt_sigma'], 0.0)
            total_wt += row['wt_pct']
        self.assertAlmostEqual(total_wt, 100.0, places=2)

    def test_xrd_wavelength_presets_weights_uvw_and_instprm_warnings(self):
        xrd = self.app.views['xrd']
        sample = DEMO / 'PbSO4.csv'
        xrd.add_paths('sample', [str(sample)], redraw=False)
        xrd.add_paths('card', [str(self.cif)], redraw=False)
        xrd.refresh_tree(xrd.layers[0]['id'])

        cases = [
            ('1.54059', 1.54059, 1.54439, 0.5),
            ('1.54056', 1.54056, 1.54439, 0.5),
            ('0.70930', 0.70930, 0.71359, 0.5),
            ('1.78897', 1.78897, 1.79285, 0.5),
            ('0.82656', 0.82656, None, 0.0),
        ]
        for raw, lam1, lam2, ratio in cases:
            with self.subTest(wavelength=raw):
                self.app.show('xrd')
                xrd.vars['wavelength'].set(raw)
                xrd.send_to_rietveld()
                self.assertEqual(self.app.current, 'rietveld')
                view = self.app.views['rietveld']
                inst = view.project['instrument']
                self.assertAlmostEqual(inst['wavelength1'], lam1, places=5)
                if lam2 is None:
                    self.assertIsNone(inst['wavelength2'])
                else:
                    self.assertAlmostEqual(inst['wavelength2'], lam2, places=5)
                self.assertAlmostEqual(inst['kalpha_ratio'], ratio, places=5)

        view = self.app.views['rietveld']
        self.assertFalse(view.project['refine_instrument_uvw'])
        view._inputs['refine_instrument_uvw'][1].set(True)
        self.assertTrue(view._apply_inputs(report=True))
        self.assertTrue(view.project['refine_instrument_uvw'])

        rwp_auto = view.result['metrics']['rwp']
        view._inputs['weight_mode'][1].set('unit')
        self.assertTrue(view._apply_inputs(report=True))
        self.assertEqual(view.project['weight_mode'], 'unit')
        self.assertNotAlmostEqual(view.result['metrics']['rwp'], rwp_auto, places=3)

        for order in ('0', '24'):
            view._inputs['order'][1].set(order)
            self.assertTrue(view._apply_inputs(report=True))
            self.assertEqual(view.project['background']['order'], int(order))

        instprm = self.tmp / 'custom.instprm'
        instprm.write_text('#GSAS-II instrument parameter file\nType:PXC\nLam:1.54056\nU:10\nV:-4\nW:8\nFooParam:2.5\n',
                           encoding='utf-8')
        self.assertTrue(view._import_files([instprm]))
        self.assertIn('FooParam', view.instrument_warning.get())

    def test_language_switch_during_fit_preserves_accepted_stages(self):
        from labstudio.rietveld import core

        view = self.demo()
        initial_rwp = view.result['metrics']['rwp']
        initial_cell = dict(view.project['phases'][0]['cell'])
        entered, release = threading.Event(), threading.Event()
        real_fit = core.run_refinement

        def gated_fit(*args, token, **kwargs):
            class StageToken:
                @property
                def cancelled(self):
                    return token.cancelled

                def progress(self, value, message):
                    token.progress(value, message)
                    if message.startswith('S2 ') and not entered.is_set():
                        entered.set()
                        deadline = time.monotonic() + 30
                        while not token.cancelled and not release.is_set() and time.monotonic() < deadline:
                            time.sleep(0.01)

            return real_fit(*args, token=StageToken(), **kwargs)

        with patch.object(core, 'run_refinement', side_effect=gated_fit):
            view.fit_buttons[0].invoke()
            try:
                self.wait(entered.is_set, timeout=45)
                self.assertTrue(view.has_edits())
                self.app.change_language('zh')
                self.app.cancel_animations()
            finally:
                release.set()

        rebuilt = self.app.views['rietveld']
        self.assertEqual(get_language(), 'zh')
        self.assertEqual([item['stage'] for item in rebuilt.project['history']], ['S0', 'S1'])
        self.assertEqual(rebuilt.project['stage_cursor'], 2)
        self.assertLess(rebuilt.result['metrics']['rwp'], initial_rwp)
        self.assertNotEqual(rebuilt.project['phases'][0]['cell'], initial_cell)
        self.assertIsNone(rebuilt._fit_stop)
        self.assertNotIn('rietveld_fit', self.app.tasks._tasks)

    def test_crystal_presets_drag_interactive_occupancy_and_narrow_150_layout(self):
        hex_cif = self.tmp / 'HexDisordered.cif'
        hex_cif.write_text(HEXAGONAL_DISORDERED_CIF, encoding='utf-8')
        mono_cif = self.tmp / 'MonoTest.cif'
        mono_cif.write_text(MONOCLINIC_CIF, encoding='utf-8')

        self.app.show('rietveld')
        view = self.app.views['rietveld']
        self.assertTrue(view._import_files([hex_cif, mono_cif]))
        view.switch_preview('crystal3d')
        self.wait(lambda: view._crystal_photo is not None)

        # Hexagonal disordered occupancy display in coordination table
        view._select_phase(view.project['phases'][0]['id'])
        self.wait(lambda: view._scene is not None and view._scene['formula'] == view.project['phases'][0]['formula'])
        geom_rows = [view.geometry_tree.item(r, 'values') for r in view.geometry_tree.get_children()]
        self.assertTrue(any('(0.5)' in row[0] or '(0.5)' in row[1] for row in geom_rows), geom_rows)

        # Direction preset button highlighting for hexagonal and monoclinic cells
        for idx, phase in enumerate(view.project['phases']):
            view._select_phase(phase['id'])
            for key in ('b', 'c'):
                view.direction_buttons[key].invoke()
                self.wait(lambda: view._crystal_job is None)
                self.assertEqual(view.angles, view._preset_angles_for_current(key))
                if idx == 0 and key == 'b':
                    # Hexagonal gamma=120° [010] differs by 30° from Cartesian y (90°).
                    self.assertGreater(abs(view.angles[0] - 90.0), 20.0)
                self.assertEqual(view.direction_buttons[key].cget('style'), 'PreviewSegActive.TButton')
                for other, btn in view.direction_buttons.items():
                    if other != key and view._preset_angles_for_current(other) != view._preset_angles_for_current(key):
                        self.assertEqual(btn.cget('style'), 'PreviewTool.TButton')

        # Interactive fast render while dragging, full quality render on release
        from labstudio.rietveld import structure3d
        calls = []
        real_render = structure3d.render_crystal_pil

        def spy_render(*args, **kwargs):
            calls.append(bool(kwargs.get('interactive', False)))
            return real_render(*args, **kwargs)

        canvas = view.crystal_canvas
        with patch.object(structure3d, 'render_crystal_pil', side_effect=spy_render):
            canvas.event_generate('<ButtonPress-1>', x=80, y=80)
            canvas.event_generate('<B1-Motion>', x=120, y=105)
            self.wait(lambda: True in calls, timeout=5)
            canvas.event_generate('<ButtonRelease-1>', x=120, y=105)
            self.wait(lambda: len(calls) >= 2 and calls[-1] is False, timeout=5)
        self.assertIsNone(view._drag)

        # 150% scale + narrow window (including 1024x768 CI screen clamp 944x658): all 5 direction buttons & 3 toggle checkbuttons stay visible inside bars
        self.app.set_scale('150%')
        min_w, min_h = self.app.minsize()
        self.app.minsize(944, 658)
        self.app.geometry('944x658')
        self.app.update()
        self.wait(lambda: view.direction_buttons['111'].winfo_ismapped())
        self.app.update()
        for key, btn in view.direction_buttons.items():
            parent = btn.nametowidget(btn.winfo_parent())
            self.assertTrue(btn.winfo_ismapped(), key)
            self.assertLessEqual(btn.winfo_x() + btn.winfo_width(), parent.winfo_width() + 2, key)
        for chk in view.crystal_toggles:
            parent = chk.nametowidget(chk.winfo_parent())
            self.assertTrue(chk.winfo_ismapped())
            self.assertLessEqual(chk.winfo_x() + chk.winfo_width(), parent.winfo_width() + 2)
        u_col = view.atom_tree.column('u_flag')
        heading_w = self.app.theme.fonts['caps'].measure(view.atom_tree.heading('u_flag', 'text'))
        self.assertGreaterEqual(int(u_col['minwidth']), heading_w)
        self.app.minsize(min_w, min_h)
        self.app.set_scale('100%')

    def test_multiblock_cif_mixed_drop_hit_limit_and_zero_copy_pattern(self):
        multiblock = self.tmp / 'multi_halides.cif'
        multiblock.write_text(LOCKED_CIF + '\n' + SECOND_HALIDE_CIF, encoding='utf-8')
        dummy_pdf = self.tmp / 'unsupported_card.pdf'
        dummy_pdf.write_text('%PDF-1.4\n', encoding='utf-8')

        self.app.show('xrd')
        self.app.on_file_drop([DEMO / 'INST_XRY.PRM', dummy_pdf])
        self.assertEqual(self.app.current, 'rietveld')
        view = self.app.views['rietveld']
        self.assertTrue(view.project['instrument']['calibrated'])
        self.assertIn('unsupported_card.pdf', self.app.status_var.get())

        # Failing import must return False from handle_drop (not silently True)
        self.assertFalse(view.handle_drop([DEMO / 'INST_XRY.PRM', DEMO / 'INST_XRY.PRM']))
        self.assertTrue(self.errors)
        self.errors.clear()

        # Multi-block CIF imports all valid blocks and deduplicates on re-import
        self.assertTrue(view.handle_drop([multiblock]))
        self.assertEqual(len(view.project['phases']), 2)
        self.assertEqual([ph.get('block_index') for ph in view.project['phases']], [0, 1])
        self.assertTrue(view.handle_drop([multiblock]))
        self.assertEqual(len(view.project['phases']), 2)

        # hit_limit diagnostic message
        view.project['stage_cursor'] = 6
        view.project['history'] = [dict(stage='S2', name='Peak Profile', status='accepted', accepted=True,
                                        before_rwp=18.0, after_rwp=12.0, reason='Rwp improved', cycles=25, hit_limit=True)]
        view._refresh_diagnostics()
        self.assertIn('Step', view.stage_detail.get())
        self.assertIn('Step', view.fit_status.get())

        # P3-01: zero-copy read-only pattern arrays preserved across capture/restore and language switch
        view = self.demo()
        orig_arrays = {k: view.pattern[k] for k in ('x', 'y', 'sigma')}
        for arr in orig_arrays.values():
            self.assertFalse(arr.flags.writeable)
        view._inputs['order'][1].set('10')
        self.assertTrue(view._apply_inputs(report=True))
        snap = view.capture_state()
        for k, arr in orig_arrays.items():
            self.assertTrue(np.shares_memory(snap['pattern'][k], arr))
            self.assertFalse(snap['pattern'][k].flags.writeable)
        self.app.change_language('zh')
        self.app.cancel_animations()
        rebuilt = self.app.views['rietveld']
        for k, arr in orig_arrays.items():
            self.assertTrue(np.shares_memory(rebuilt.pattern[k], arr))
            self.assertFalse(rebuilt.pattern[k].flags.writeable)
            self.assertTrue(np.shares_memory(rebuilt.history[-1][1][k], arr))
            self.assertFalse(rebuilt.history[-1][1][k].flags.writeable)


if __name__ == '__main__':
    unittest.main(verbosity=2)

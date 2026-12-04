"""Native Rietveld regressions for measured and synthetic powder patterns."""
import csv
import json
import math
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gemmi
import numpy as np
from PIL import ImageColor, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from labstudio import rietveld
from labstudio.paths import DEMO_DATA, Preferences, canonical_tool
from labstudio.rietveld import core, structure3d


_DEMO = DEMO_DATA / 'rietveld'


class RietveldTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix='rietveld-test-')
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()

    def write(self, name, text, encoding='utf-8'):
        path = self.work / name
        path.write_text(text, encoding=encoding)
        return path

    def cif(self, name, group, a, rows):
        return self.write(f'{name}.cif', f'''data_{name}
_cell_length_a {a}
_cell_length_b {a}
_cell_length_c {a}
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_space_group_name_H-M_alt '{group}'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
_atom_site_B_iso_or_equiv
{rows}
''')

    def pyrite(self):
        return core.load_cif_phase(self.cif('NiSe2', 'P a -3', 5.96, '''Ni1 Ni2+ 0 0 0 1 0.01 .
Se1 Se2- 0.385 0.385 0.385 1 0.01 .'''))

    def silicon(self):
        return core.load_cif_phase(self.cif('Si', 'F d -3 m:2', 5.431, 'Si1 Si 0.125 0.125 0.125 1 0.01 .'))

    @staticmethod
    def mono_project(phases):
        return dict(core.default_project(), instrument=core.default_instrument('cu_ka1'), xmin=15.0, xmax=95.0,
                    phases=phases)

    @staticmethod
    def pattern(x, y):
        return dict(x=x, y=y, sigma=np.sqrt(np.maximum(y, 1)))

    def test_legacy_tool_preference_is_migrated_in_memory(self):
        self.assertEqual(canonical_tool('xrefine'), 'rietveld')
        self.assertEqual(canonical_tool(' XrEfInE '), 'rietveld')
        self.assertEqual(canonical_tool(' NMR '), 'nmr')
        self.assertIsNone(canonical_tool(None))
        saved = dict(tool='xReFiNe', language='zh')
        path = self.write('preferences.json', json.dumps(saved))
        with patch.dict(os.environ, LABSTUDIO_DATA_DIR=str(self.work)):
            prefs = Preferences()
            self.assertEqual(prefs.values, dict(saved, tool='rietveld'))
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), saved)
            prefs.set('scale', '125%')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), dict(saved, tool='rietveld', scale='125%'))

    def test_recent_preferences_filter_promote_deduplicate_and_clear(self):
        first = self.write('first.rietveld.json', '{}')
        second = self.write('second.rietveld.json', '{}')
        missing = self.work / 'missing.rietveld.json'
        saved = {'recent': {'rietveld': [str(missing), ' ', None, str(first)], 'nmr': [str(second)]}}
        path = self.write('preferences.json', json.dumps(saved))
        with patch.dict(os.environ, LABSTUDIO_DATA_DIR=str(self.work)):
            prefs = Preferences()
            self.assertEqual(prefs.recent('rietveld', limit=1), [str(first)])
            self.assertEqual(prefs.recent('rietveld', existing_only=False), [str(missing), str(first)])
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), saved)
            self.assertEqual(prefs.remember_recent('rietveld', second, limit=2), [str(second), str(missing)])
            duplicate = missing.with_name(missing.name.upper()) if os.name == 'nt' else missing
            self.assertEqual(prefs.remember_recent('rietveld', duplicate, limit=2),
                             [str(duplicate.resolve()), str(second)])
            self.assertEqual(Preferences().recent('rietveld'), [str(second)])
            before = path.read_bytes()
            with patch('labstudio.paths.os.replace', side_effect=PermissionError('locked preferences')):
                self.assertEqual(prefs.remember_recent('rietveld', first, limit=1), [str(first)])
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(list(self.work.glob('.labstudio-write-*')))
            prefs.clear_recent('rietveld')
            self.assertEqual(Preferences().recent('rietveld', existing_only=False), [])
            self.assertEqual(Preferences().recent('nmr'), [str(second)])

    def test_legacy_project_suffix_and_demo_paths(self):
        self.assertEqual(core.PROJECT_SUFFIX, '.rietveld.json')
        self.assertEqual(core.LEGACY_PROJECT_SUFFIXES, ('.xrefine.json',))
        self.assertEqual(core.PROJECT_SUFFIXES, ('.rietveld.json', '.xrefine.json'))
        self.assertIs(rietveld.is_project_file, core.is_project_file)
        self.assertTrue(core.is_project_file('Project.RIETVELD.JSON'))
        self.assertTrue(core.is_project_file(Path('Project.XREFINE.JSON')))
        self.assertFalse(core.is_project_file('Project.rietveld.json.bak'))
        self.assertFalse(core.is_project_file('Project.json'))

        old_demo = self.work / 'demo-data' / 'xrefine'
        old_file = self.write('sample.XRefine.JSON', json.dumps(dict(
            version=1, pattern_path='demo-data/xrefine/PbSO4.csv', phases=[
                {'path': str(old_demo / 'PbSO4-Wyckoff.cif')},
                {'path': r'demo-data\xrefine\PbSO4-Wyckoff.cif'},
                {'path': 'demo-data/xrefine/other.cif'},
                {'path': 'unrelated/PbSO4-Wyckoff.cif'},
            ])))
        migrated = core.load_project_file(old_file)
        self.assertEqual(migrated['pattern_path'], str((_DEMO / 'PbSO4.csv').resolve()))
        new_cif = str((_DEMO / 'PbSO4-Wyckoff.cif').resolve())
        self.assertEqual([phase['path'] for phase in migrated['phases']],
                         [new_cif, new_cif, str(old_demo / 'other.cif'), str(self.work / 'unrelated/PbSO4-Wyckoff.cif')])
        self.assertEqual(core.load_project_file(core.save_project_file(migrated, self.work / 'sample.rietveld.json')),
                         migrated)
        old_demo.mkdir(parents=True)
        old_pattern = old_demo / 'PbSO4.csv'
        old_pattern.touch()
        self.assertEqual(core.load_project_file(old_file)['pattern_path'], str(old_pattern))
        with self.assertRaisesRegex(ValueError, 'broken.rietveld.json: unsupported Rietveld project format'):
            core.load_project_file(self.write('broken.rietveld.json', '{"version": 99}'))

    def test_fit_quality_levels_at_rwp_thresholds(self):
        self.assertEqual(core.summarize_fit_quality({}, None),
                         dict(level='idle', summary_key='等待导入数据', advice_key='', hit_limit_stages=[],
                              zero_shift_large=False))
        for rwp, level, summary in ((5.99, 'excellent', '拟合优秀'), (6.0, 'good', '拟合良好'),
                                    (10.0, 'fair', '拟合一般'), (18.0, 'poor', '偏差较大')):
            with self.subTest(rwp=rwp):
                quality = core.summarize_fit_quality({}, {'metrics': {'rwp': rwp}})
                self.assertEqual((quality['level'], quality['summary_key']), (level, summary))

    def test_fit_quality_advice_priority(self):
        completed = [{'stage': 'S0'}]
        limited = [*completed, {'stage': 'S2', 'hit_limit': True}, {'stage': 'Joint', 'hit_limit': True}]
        offset_advice = '零点偏移偏大，请核对仪器波长或样品高度位移。'
        for history, instrument, rwp, advice, stages, large in (
                ([], {'zero_shift': -0.25}, 18, '点击「开始精修」执行分阶段自动拟合。', [], True),
                (limited, {'zero_shift': -0.25}, 18, '部分阶段达到最大迭代步数，可点击「单步阶段」继续收敛。',
                 ['S2', 'Joint'], True),
                (completed, {'zero_shift': -0.25}, 18, offset_advice, [], True),
                (completed, {'zero': 0.25}, 18, offset_advice, [], True),
                (completed, {'zero': 0.3, 'zero_shift': 0.1}, 10,
                 '当前未加载 .instprm 仪器参数，导入标定文件可改善峰形。', [], False),
                (completed, {'calibrated': True}, 18, '建议检查物相 CIF 是否缺失杂质相、或调整背景阶数与排除区间。',
                 [], False),
                (completed, {}, 9.99, '收敛稳定，可导出精修图、CIF 与定量结果表。', [], False)):
            with self.subTest(instrument=instrument, rwp=rwp, history=history):
                quality = core.summarize_fit_quality(dict(history=history, instrument=instrument),
                                                     {'metrics': {'rwp': rwp}})
                self.assertEqual(quality['advice_key'], advice)
                self.assertEqual(quality['hit_limit_stages'], stages)
                self.assertIs(quality['zero_shift_large'], large)

    def test_gsas_instruments_and_centidegree_conversion(self):
        classic = core.read_instrument(_DEMO / 'INST_XRY.PRM')
        self.assertTrue(classic['calibrated'])
        self.assertEqual(tuple(classic[k] for k in ('wavelength1', 'wavelength2', 'kalpha_ratio')),
                         (1.5405, 1.5443, 0.5))
        self.assertEqual(tuple(classic[k] for k in ('u', 'v', 'w', 'x', 'y', 'sh_l')), (2, -2, 5, 0.1, 0, 0.03))
        modern = core.read_instrument(self.write('doublet.instprm',
            '#GSAS-II instrument parameter file\nType:PXC; Lam1:1.54056; Lam2:1.54439; I(L2)/I(L1):0.48\n'
            'U:2D+0;V:-2.0;W:25;X:2;Y:1;Z:3;SH/L:0.03;Azimuth:90;Zero:0.004;Polariz.:0.68;foo:2;bar:0\n'))
        self.assertEqual((modern['kalpha_ratio'], modern['zero'], modern['polarization']), (0.48, 0.004, 0.68))
        self.assertEqual((modern['z'], modern['azimuth'], modern['warnings']),
                         (3, 90, ['Unsupported instrument parameter foo: 2']))
        single = core.read_instrument(self.write('single.instprm', 'Type:PXC;Lam:0.82656;W:0.5\n'))
        self.assertEqual((single['wavelength1'], single['wavelength2'], single['kalpha_ratio']), (0.82656, None, 0))
        for kind in ('PNC', 'PNT', 'TOF'):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, f'{kind}.*expected PXC'):
                core.read_instrument(self.write('bad.instprm', f'Type:{kind};Lam:1.54\n'))
        sample = dict(x=0.0, y=0.0, u_extra=0.0)
        pure = dict(modern, x=0, y=0, z=0, u=0, v=0)
        width, eta = core._tch_width(np.array([0.0]), pure, sample)
        self.assertAlmostEqual(float(width[0]), 0.11774100225, places=11)
        self.assertEqual(eta[0], 0.0)
        _, lorentzian = core._profile_widths(np.array([0.0]), modern, sample)
        self.assertAlmostEqual(float(lorentzian[0]), 0.05)
        instrument = core.default_instrument()
        for azimuth, expected in ((0, 0.7), (45, 0.5), (90, 0.3)):
            self.assertAlmostEqual(core._polarization(np.pi / 4, dict(instrument, azimuth=azimuth)), expected)
        self.assertEqual(len(core.INSTRUMENT_PRESETS), 5)

    def test_pattern_encoding_weights_and_relative_project_path(self):
        path = self.write('fit.csv', '#twotheta,yobs,ycal,bkg,diff\n25,100,98,2,2\n20,4,5,1,-1\n20,16,15,1,1\n')
        data = core.read_pattern(path)
        np.testing.assert_allclose(data['x'], [20, 25])
        np.testing.assert_allclose(data['y'], [6.4, 100])
        np.testing.assert_allclose(data['sigma'], [1 / math.sqrt(0.3125), 10])
        self.assertTrue(all(not data[key].flags.writeable for key in ('x', 'y', 'sigma')))
        explicit = core.read_pattern(self.write('std.xye', '# angle counts\n10 100 2\n11 90 4\n', 'utf-16'))
        np.testing.assert_array_equal(explicit['sigma'], [2, 4])
        self.assertTrue(explicit['has_explicit_sigma'])
        background = core.read_pattern(self.write('three.csv', '2theta;intensity;bkg\n10;100;1\n11;81;1\n'))
        np.testing.assert_array_equal(background['sigma'], [10, 9])
        self.assertFalse(background['has_explicit_sigma'])
        named = core.read_pattern(self.write('std.dat', '# twotheta yobs esd\n10 100 3\n11 81 8\n'))
        np.testing.assert_array_equal(named['sigma'], [3, 8])
        project = dict(self.mono_project([self.silicon()]), pattern_path=str(path.resolve()))
        saved = core.save_project_file(project, self.work / 'project.json')
        document = json.loads(saved.read_text(encoding='utf-8'))
        self.assertEqual(document['pattern_path'], path.name)
        self.assertEqual(document['phases'][0]['path'], 'Si.cif')
        self.assertEqual(core.load_project_file(saved), project)

    def test_gsas_std_constant_step_records(self):
        header = '  10.000   0.025   synthetic GSAS powder pattern\nBANK 1  3  1 CONST 1000 2.5 0 0 STD\n'
        for name, record, sigma in (
                ('fixed_counts', ''.join(f'{value:8d}' for value in (179, 144, 165)), np.sqrt([179, 144, 165])),
                ('fixed_pairs', ''.join(f'{m:2d}{y:6d}' for m, y in ((1, 179), (4, 144), (1, 165))),
                 np.sqrt([179, 36, 165])),
                ('space_counts', '179 144 165', np.sqrt([179, 144, 165])),
                ('space_pairs', '1 179 4 144 1 165', np.sqrt([179, 36, 165]))):
            with self.subTest(name=name):
                data = core.read_pattern(self.write(name + '.xra', header + record + '\n'))
                np.testing.assert_array_equal(data['x'], [10, 10.025, 10.05])
                np.testing.assert_array_equal(data['y'], [179, 144, 165])
                np.testing.assert_array_equal(data['sigma'], sigma)
                self.assertEqual(data['has_explicit_sigma'], name.endswith('pairs'))
        with self.assertRaisesRegex(ValueError, '3 channels'):
            core.read_pattern(self.write('short.xra', header + '179 144\n'))

    def test_result_fingerprint_rejects_changed_data_and_model(self):
        path = self.write('counts.csv', '2theta,y,sigma\n10,30,2\n11,25,4\n12,45,3\n')
        pattern = core.read_pattern(path)
        p = dict(core.default_project(), pattern_path=str(path))
        p['background']['order'] = 0
        fitted, fit = core.run_refinement(p, mode='step')
        self.assertEqual(fitted['model_version'], 2)
        self.assertEqual(fitted['last_result']['model_version'], core.MODEL_VERSION)
        self.assertEqual(fitted['last_result']['pattern_sha256'], pattern['sha256'])
        self.assertTrue(core.is_last_result_fresh(fitted, pattern))
        self.assertTrue(core.is_last_result_fresh(fitted))
        np.testing.assert_array_equal(fit['sigma'], [2, 4, 3])
        for field, value in (('weight_mode', 'unit'), ('sampling_mode', 'bin'), ('xmin', 11),
                             ('excluded_regions', [[10, 10]]), ('background', dict(p['background'], order=1)),
                             ('instrument', dict(p['instrument'], azimuth=40))):
            with self.subTest(field=field):
                self.assertFalse(core.is_last_result_fresh(dict(fitted, **{field: value}), pattern))
        for key in ('x', 'y', 'sigma'):
            self.assertFalse(core.is_last_result_fresh(fitted, dict(pattern, **{key: pattern[key] + 1})))
        self.assertFalse(core.is_last_result_fresh(fitted, dict(pattern, has_explicit_sigma=False)))
        self.assertFalse(core.is_last_result_fresh(dict(fitted, last_result={'model_version': 1}), pattern))
        path.write_text('2theta,y,sigma\n10,31,2\n11,25,4\n12,45,3\n', encoding='utf-8')
        self.assertFalse(core.is_last_result_fresh(fitted))
        path.unlink()
        self.assertFalse(core.is_last_result_fresh(fitted))
        for mode, expected in (('poisson', np.sqrt([30, 25, 45])), ('unit', np.ones(3))):
            np.testing.assert_array_equal(core.evaluate_model(dict(p, weight_mode=mode), pattern)['sigma'], expected)
        legacy = {key: value for key, value in p.items() if key not in ('weight_mode', 'sampling_mode', 'model_version')}
        legacy['instrument'] = {key: value for key, value in p['instrument'].items()
                                if key not in ('z', 'azimuth', 'warnings')}
        np.testing.assert_array_equal(core.evaluate_model(legacy, pattern)['y_calc'], fit['y_calc'])

    def test_anisotropic_cif_and_valid_block_indices(self):
        orthogonal = self.cif('orthogonal', 'P 1', 5, 'Cu1 Cu .2 .3 .4 1 . .').read_text(encoding='utf-8')
        header = '\nloop_\n_atom_site_aniso_label\n' + '\n'.join(
            '_atom_site_aniso_U_' + key for key in ('11', '22', '33', '12', '13', '23'))
        aniso = orthogonal + header + '\nCu1 0.02 0.04 0.06 0 0.01 0\n'
        beta = math.radians(104)
        monoclinic = (orthogonal.replace('data_orthogonal', 'data_monoclinic')
                      .replace('_cell_angle_beta 90', '_cell_angle_beta 104'))
        monoclinic += header.replace('_U_', '_B_') + '\nCu1 ' + ' '.join(
            str(value * 8 * math.pi**2) for value in (0.02, 0.04, 0.06, 0, 0.01, 0)) + '\n'
        hexagonal = (orthogonal.replace('data_orthogonal', 'data_hexagonal')
                     .replace('_cell_angle_gamma 90', '_cell_angle_gamma 120'))
        hexagonal += header + '\nCu1 0.02 0.04 0.06 0.012 0 0\n'
        path = self.write('many.cif', 'data_metadata\n_audit_creation_method fixture\n' + aniso + monoclinic + hexagonal)
        self.assertEqual(core.list_cif_blocks(path), [dict(index=1, name='orthogonal', formula='Cu', spacegroup='P 1'),
                                                       dict(index=2, name='monoclinic', formula='Cu', spacegroup='P 1'),
                                                       dict(index=3, name='hexagonal', formula='Cu', spacegroup='P 1')])
        with self.assertRaisesRegex(ValueError, 'valid unit cell'):
            core.load_cif_phase(path)
        a = core.load_cif_phase(path, block_index=1)
        self.assertEqual(a['block_index'], 1)
        self.assertAlmostEqual(a['atoms'][0]['uiso'], 0.04, places=12)
        self.assertIn('Cu1: converted anisotropic ADP to equivalent Uiso 0.04 square angstroms', a['warnings'])
        b = core.load_cif_phase(path, block_index=2)
        expected = (0.04 + (0.02 + 0.06 + 2 * 0.01 * math.cos(beta)) / math.sin(beta)**2) / 3
        self.assertAlmostEqual(b['atoms'][0]['uiso'], expected, places=12)
        c = core.load_cif_phase(path, block_index=3)
        expected = (0.06 + (0.02 + 0.04 - 0.012) / 0.75) / 3
        self.assertAlmostEqual(c['atoms'][0]['uiso'], expected, places=12)

    def test_fcj_area_coarse_sampling_and_external_reflection_support(self):
        instrument = dict(core.default_instrument('cu_ka1'), u=0, v=0, w=0, x=0, y=0, z=100, sh_l=0.16)
        profile = dict(x=0, y=0, u_extra=0)
        reflection = np.array([0])
        wide = np.linspace(0, 75, 7501)
        peak = core._kernel(wide, np.deg2rad([15]), reflection, 1, instrument, profile, 1, 'point')
        self.assertAlmostEqual(float(peak.values.sum() * 0.01), 1.0, delta=0.002)
        instrument.update(z=0, sh_l=0.03)
        coarse = np.arange(16, 25, 0.1)
        for angle in (20.0, 20.017, 20.029, 20.05, 20.077):
            theta = np.deg2rad([angle / 2])
            for sampling in ('auto', 'bin'):
                peak = core._kernel(coarse, theta, reflection, 1, instrument, profile, 1, sampling)
                self.assertAlmostEqual(float(peak.values.sum() * 0.1), 1.0, delta=0.002)
        silicon = self.silicon()
        instrument.update(z=100)
        x = np.linspace(29, 38, 181)
        model = core._PhaseModel(silicon, x, instrument, False)
        (ids, theta, _, _), = model.lattice(silicon)[2]
        peak, = model.kernel(silicon, instrument)
        outside = ids[np.rad2deg(2 * theta) > x[-1] + 8]
        self.assertTrue(np.any(np.isin(peak.reflections[peak.values > 0], outside)))
        background = dict(core.default_project()['background'], order=30)
        for order in (0, 30):
            fitting = core._Background(x, np.ones(len(x), dtype=bool), np.ones_like(x), dict(background, order=order))
            self.assertEqual(fitting.degrees, order + 1)

    def test_ionic_cif_displacement_and_wyckoff_constraints(self):
        source = self.cif('salt', 'P m -3 m', 4.0, '''Cs1 Cs+ 0 0 0 0.75 0.012 .
Cl1 Cl- 0.5 0.5 0.5 1 . 0.789568352087149
Ca1 Ca2+ 0.1 0.2 0.3 0.5 . .
Fe1 Fe3+ 0.21 0.31 0.42 0.1 0.015 .
O1 O2- 0.32 0.12 0.22 0.1 0.013 .
Se1 Se2- 0.13 0.28 0.37 0.2 0.011 .''')
        phase = core.load_cif_phase(source, default_uiso=0.021)
        self.assertEqual([a['element'] for a in phase['atoms']], ['Cs', 'Cl', 'Ca', 'Fe', 'O', 'Se'])
        self.assertEqual(phase['atoms'][0]['free_axes'], [False] * 3)
        self.assertEqual(phase['atoms'][2]['free_axes'], [True] * 3)
        self.assertAlmostEqual(phase['atoms'][1]['uiso'], 0.01, places=7)
        self.assertAlmostEqual(phase['atoms'][2]['uiso'], 0.021)
        self.assertTrue(any('Ca1: missing Uiso/Biso' in message for message in phase['warnings']))
        self.assertTrue(any('Se1: no ionic' in message for message in phase['warnings']))
        self.assertEqual(phase['atoms'][3]['symbol'], 'Fe3+')
        self.assertEqual(core.load_cif_phase(source)['crystal_system'], 'cubic')
        self.assertTrue(json.dumps(phase, allow_nan=False))

        phase = self.pyrite()
        ni, se = phase['atoms']
        self.assertEqual((ni['multiplicity'], se['multiplicity']), (4, 8))
        self.assertAlmostEqual(phase['cell_mass'], 4 * gemmi.Element('Ni').weight + 8 * gemmi.Element('Se').weight)
        self.assertEqual(ni['free_axes'], [False] * 3)
        self.assertEqual(se['free_axes'], [True] * 3)
        project = self.mono_project([phase])
        project.update(stage_cursor=4, refine_zero=False, refine_displacement=False)
        phase.update(refine_cell=False, refine_profile=False)
        se['refine_xyz'] = True
        true = deepcopy(phase)
        for axis in 'xyz':
            true['atoms'][1][axis] = 0.391
        x = np.linspace(project['xmin'], project['xmax'], 3101)
        unit = core._PhaseModel(true, x, project['instrument'], False).profile(true, project['instrument'])
        fitted, result = core.run_refinement(project, self.pattern(x, 75 + 0.003 * unit), mode='step', max_cycles=12)
        actual = fitted['phases'][0]['atoms'][1]
        np.testing.assert_allclose([actual[k] for k in 'xyz'], [0.391] * 3, atol=2e-5)
        self.assertLess(result['metrics']['rwp'], 0.05)
        self.assertEqual(fitted['phases'][0]['atoms'][0], ni)
        self.assertEqual(project['phases'][0]['atoms'][1]['x'], 0.385)

    def test_measured_pbso4_fit_and_atomic_exports(self):
        project = core.demo_project()
        original = deepcopy(project)
        pattern = core.read_pattern(project['pattern_path'])
        self.assertEqual(len(pattern['x']), 6001)
        fitted, result = core.run_refinement(project, pattern, mode='auto')
        self.assertEqual(project, original)
        print(f"PbSO4 cold-start Rwp = {result['metrics']['rwp']:.6f}%", flush=True)
        self.assertLess(result['metrics']['rwp'], 7.65, result['metrics'])
        phase = fitted['phases'][0]
        a, b, c = (phase['cell'][axis] for axis in 'abc')
        np.testing.assert_allclose([a, b, c], [8.474, 5.395, 6.955], atol=0.02)
        self.assertTrue(all(math.isfinite(phase['cell_sigma'][axis]) and phase['cell_sigma'][axis] > 0 for axis in 'abc'))
        stages = [item['stage'] for item in fitted['history']]
        self.assertEqual(stages[:len(core.STAGES)], [stage for stage, _ in core.STAGES])
        self.assertTrue(all(stage == 'Joint' for stage in stages[len(core.STAGES):]))
        self.assertTrue(all(type(item['hit_limit']) is bool for item in fitted['history']))
        self.assertAlmostEqual(result['qpa'][phase['id']]['wt_pct'], 100.0)
        self.assertIsNone(result['qpa'][phase['id']]['wt_sigma'])
        self.assertTrue(core.is_last_result_fresh(fitted))
        edited = deepcopy(fitted)
        edited['phases'][0]['atoms'][0]['uiso'] += 0.001
        self.assertFalse(core.is_last_result_fresh(edited, pattern))
        self.assertEqual(core.load_project_file(core.save_project_file(fitted, self.work / 'fit.json')), fitted)

        files = [Path(file) for file in core.export_results_bundle(fitted, result, self.work)]
        self.assertEqual(len(files), 5)
        self.assertTrue(all(p.is_file() for p in files))
        self.assertEqual([path.name for path in files[:-1]], ['rietveld_summary_phases.csv', 'rietveld_cells_atoms.csv',
                         'rietveld_pattern_residuals.csv', 'rietveld_bragg_reflections.csv'])
        self.assertTrue(files[-1].name.startswith('rietveld_01_'))
        with files[2].open(encoding='utf-8-sig', newline='') as stream:
            rows = csv.DictReader(stream)
            self.assertEqual(rows.fieldnames, ['2theta', 'y_obs', 'y_calc', 'y_bkg', 'y_diff', 'sigma', 'weight', 'active'])
            data = [(float(row['y_obs']), float(row['y_diff']), float(row['weight']), int(row['active'])) for row in rows]
            self.assertEqual(len(data), len(result['x']))
            obs, diff, weight, active = np.asarray(data).T
            from_csv = 100 * np.sqrt((diff**2 @ (weight * active)) / (obs**2 @ (weight * active)))
            self.assertAlmostEqual(from_csv, result['metrics']['rwp'], places=12)
        manifest = json.loads((self.work / 'rietveld_manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['files'], [dict(name=path.name, sha256=sha256(path.read_bytes()).hexdigest())
                                             for path in files])
        exported = gemmi.make_small_structure_from_block(gemmi.cif.read(str(files[-1]))[0])
        self.assertEqual(exported.spacegroup.xhm(), phase['spacegroup'])
        self.assertEqual(len(exported.symops), 8)
        np.testing.assert_array_equal(exported.cell.parameters, [phase['cell'][key] for key in core._CELL_KEYS])
        for site, atom in zip(exported.sites, phase['atoms']):
            np.testing.assert_array_equal([site.fract.x, site.fract.y, site.fract.z, site.occ, site.u_iso],
                                          [atom[k] for k in ('x', 'y', 'z', 'occ', 'uiso')])
        figure = core.make_rietveld_figure(fitted, result, show_phase_curves=True, subtract_bkg=True,
                                           zoom_range=(18, 35), title='PbSO4')
        self.assertEqual(len(figure.axes), 3)
        np.testing.assert_array_equal(figure.axes[0].lines[0].get_xdata(), result['x'])
        self.assertEqual(figure.axes[-1].get_xlim(), (18, 35))
        figure.savefig(self.work / 'pattern.svg')
        self.assertGreater((self.work / 'pattern.svg').stat().st_size, 1000)

    def test_bundle_rolls_back_if_staging_or_publication_fails(self):
        project = self.mono_project([self.silicon()])
        project.update(excluded_regions=[[50, 50]], weight_mode='unit')
        x = np.linspace(15, 95, 321)
        model = core._Model(project, self.pattern(x, np.ones_like(x)))
        phase = project['phases'][0]
        y = 80 + 0.02 * model.models[0].profile(phase, project['instrument'])
        first = core.evaluate_model(project, self.pattern(x, y))
        second = core.evaluate_model(project, self.pattern(x, 2 * y))
        files = core.export_results_bundle(project, first, self.work, prefix='...')
        with Path(files[2]).open(encoding='utf-8-sig', newline='') as stream:
            excluded, = (row for row in csv.DictReader(stream) if row['active'] == '0')
            self.assertEqual((float(excluded['2theta']), float(excluded['sigma']), float(excluded['weight'])),
                             (50, 1, 0))
        baseline = {p.name: p.read_bytes() for p in self.work.glob('rietveld_*')}
        replace = core.os.replace

        def fail_install(source, target):
            target = Path(target)
            if target == self.work / 'rietveld_pattern_residuals.csv':
                raise PermissionError('simulated destination lock')
            return replace(source, target)

        with patch.object(core, 'export_refined_cif', side_effect=OSError('simulated CIF failure')):
            with self.assertRaisesRegex(OSError, 'CIF failure'):
                core.export_results_bundle(project, second, self.work)
        self.assertEqual({p.name: p.read_bytes() for p in self.work.glob('rietveld_*')}, baseline)
        with patch.object(core.os, 'replace', side_effect=fail_install):
            with self.assertRaisesRegex(PermissionError, 'destination lock'):
                core.export_results_bundle(project, second, self.work)
        self.assertEqual({p.name: p.read_bytes() for p in self.work.glob('rietveld_*')}, baseline)
        self.assertFalse(list(self.work.glob('.rietveld-*')))

    def test_qpa_recovers_two_and_three_phase_truth_and_exclusions(self):
        phases = [self.silicon(), core.load_cif_phase(_DEMO / 'PbSO4-Wyckoff.cif'), self.pyrite()]
        for atom in phases[-1]['atoms']:
            atom['symbol'] = atom['element']
        with patch.object(core, '_anomalous', return_value=(0.0, 0.0)):
            for true in ((60, 40), (50, 35, 15)):
                project = self.mono_project(phases[:len(true)])
                x = np.linspace(project['xmin'], project['xmax'], 3601)
                y = 125 + 0.2 * (x - x[0]) + 0.1 * np.sin(x)
                for phase, weight in zip(project['phases'], true):
                    inst = project['instrument']
                    model = core._PhaseModel(phase, x, inst, False)
                    crystal = gemmi.make_small_structure_from_block(gemmi.cif.read(phase['path'])[0])
                    sites = crystal.get_all_unit_cell_sites()
                    cell, d_inverse_squared, ((selected, theta, _, _),) = model.lattice(phase)
                    scale = 25 * weight / (phase['cell_mass'] * cell.volume)
                    amplitude = np.zeros(len(model.hkls), dtype=complex)
                    for site in sites:
                        s2 = d_inverse_squared / 4
                        form = np.array([site.element.it92.calculate_sf(s) for s in s2])
                        xyz = [site.fract.x, site.fract.y, site.fract.z]
                        amplitude += site.occ * form * np.exp(-8 * np.pi**2 * site.u_iso * s2 +
                                                               2j * np.pi * (model.hkls @ xyz))
                    lp = (0.7 + 0.3 * np.cos(2 * theta)**2) / (np.sin(theta)**2 * np.cos(theta))
                    raw = np.zeros(len(model.hkls))
                    raw[selected] = lp * model.multiplicity[selected] * abs(amplitude[selected])**2
                    kernel, = model.kernel(phase, inst)
                    y += scale * kernel.expand(raw)
                project['excluded_regions'] = [[41.5, 42]]
                bad = (x >= 41.5) & (x <= 42)
                y[bad] = 1e6
                pattern = self.pattern(x, y)
                fitted, result = core.run_refinement(project, pattern, mode='step')
                ids = [phase['id'] for phase in fitted['phases']]
                actual = [result['qpa'][phase_id]['wt_pct'] for phase_id in ids]
                np.testing.assert_allclose(actual, true, atol=1.0, rtol=0)
                self.assertAlmostEqual(sum(actual), 100.0, places=10)
                self.assertTrue(all(result['qpa'][phase_id]['wt_sigma'] > 0 for phase_id in ids))
                np.testing.assert_array_equal(result['active_mask'], ~bad)
                metrics = result['metrics']
                weighted_difference = (result['y_diff'][~bad] / pattern['sigma'][~bad])**2
                weighted_observed = (y[~bad] / pattern['sigma'][~bad])**2
                self.assertAlmostEqual(metrics['rwp'], 100 * np.sqrt(weighted_difference.sum() / weighted_observed.sum()))
                self.assertAlmostEqual(metrics['chi2'], (metrics['rwp'] / metrics['rexp'])**2)
                np.testing.assert_allclose(result['y_calc'], result['y_bkg'] + sum(result['phase_profiles'].values()))

    def test_unidentifiable_qpa_and_fixed_parameter_errors(self):
        phase = self.silicon()
        phase['atoms'][0].update(uiso=0, sigma={'uiso': 9, 'x': 9})
        phase['cell_sigma'] = {'a': 9, 'alpha': 9}
        p = self.mono_project([phase])
        p.update(refine_zero=False, refine_displacement=False, weight_mode='unit', stage_cursor=1)
        x = np.linspace(15, 95, 1601)
        truth = deepcopy(phase)
        for key in 'abc':
            truth['cell'][key] += 0.02
        profile = core._PhaseModel(truth, x, p['instrument'], False).profile(truth, p['instrument'])
        pattern = self.pattern(x, 125 + 0.005 * profile + np.sin(x) * 0.05)
        fitted, result = core.run_refinement(p, pattern, mode='step', max_cycles=8)
        refined, = fitted['phases']
        self.assertLess(result['metrics']['rwp'], 0.05)
        self.assertAlmostEqual(refined['cell']['a'], truth['cell']['a'], places=4)
        self.assertEqual(refined['atoms'][0]['uiso'], 0)
        self.assertEqual(refined['atoms'][0]['sigma'], {})
        self.assertEqual(set(refined['cell_sigma']), set('abc'))
        self.assertIsNone(result['qpa'][phase['id']]['wt_sigma'])
        result_at_truth = self.pattern(x, 125 + 0.005 * profile)
        duplicate = deepcopy(truth)
        duplicate['id'] += '-repeat'
        duplicate['atoms'][0]['occ'] *= 0.5
        absent = self.pyrite()
        degenerate = core.evaluate_model(dict(p, phases=[truth, duplicate, absent]), result_at_truth)['qpa']
        self.assertEqual(degenerate[absent['id']]['scale'], 0.0)
        self.assertGreater(sum(row['scale'] for row in degenerate.values()), 0)
        for row in degenerate.values():
            self.assertIsNone(row['scale_sigma'])
            self.assertIsNone(row['wt_sigma'])

    def test_profile_contrasts_and_cached_jacobian_are_order_independent(self):
        phases = [self.silicon(), self.pyrite(), core.load_cif_phase(_DEMO / 'PbSO4-Wyckoff.cif')]
        for phase in phases:
            phase['refine_cell'] = False
        p = self.mono_project(phases)
        p.update(refine_zero=False, refine_displacement=False, refine_instrument_uvw=True, stage_cursor=2,
                 weight_mode='unit', sampling_mode='bin')
        p['instrument'].update(w=12, sh_l=0)
        x = np.linspace(15, 95, 801)
        truth = deepcopy(p)
        truth['instrument'].update(u=30)
        for phase, offset in zip(truth['phases'], (-3, -1, 4)):
            phase['profile'].update(u_extra=offset, x=0.03)
        model = core._Model(truth, self.pattern(x, np.ones_like(x)))
        y = 100 + sum(0.003 * model.models[i].profile(phase, truth['instrument'])
                      for i, phase in enumerate(truth['phases']))
        pattern = self.pattern(x, y)
        phases[1]['march_dollase']['enabled'] = True
        phases[1]['atoms'][1].update(refine_xyz=True, refine_uiso=True)
        model = core._Model(p, pattern)
        params = sum(core._parameters(p, p, 5), [])
        contrasts = [param for param in params if param.updates[0][0][-1] == 'u_extra']
        self.assertEqual(len(contrasts), 2)
        for param in contrasts:
            self.assertAlmostEqual(sum(speed for _, speed in param.updates), 0)
        delta = np.full(len(params), 0.001)
        shifted = core._candidate(p, params, delta)
        self.assertIs(shifted['phases'][0]['atoms'], p['phases'][0]['atoms'])
        self.assertIs(shifted['phases'][0]['cif_text'], p['phases'][0]['cif_text'])
        fit = model.calculate(shifted)
        with patch.object(model.models[0], 'profile', wraps=model.models[0].profile) as calculation:
            cached = core._jacobian(model, p, params, delta, fit, collect=True)
            cache_calls = calculation.call_count
            calculation.reset_mock()
            full = core._jacobian(model, p, params, delta, fit, collect=True, reuse_profiles=False)
            self.assertLess(cache_calls, calculation.call_count)
        for actual, expected in zip(cached, full):
            np.testing.assert_allclose(actual, expected, atol=1e-11, rtol=0)

        forward, fitted = core.run_refinement(p, pattern, mode='step', max_cycles=7)
        backward, reversed_fit = core.run_refinement(dict(p, phases=phases[::-1]), pattern, mode='step', max_cycles=7)
        self.assertLess(fitted['metrics']['rwp'], fit.rwp)
        np.testing.assert_array_equal(fitted['y_calc'], reversed_fit['y_calc'])
        self.assertEqual(forward['instrument'], backward['instrument'])
        self.assertEqual(forward['phases'], backward['phases'][::-1])
        self.assertAlmostEqual(sum(phase['profile']['u_extra'] for phase in forward['phases']), 0.0, places=12)

    def test_le_bail_extracts_intensity_with_no_atomic_model(self):
        phase = self.silicon()
        project = self.mono_project([phase])
        x = np.linspace(project['xmin'], project['xmax'], 2001)
        model = core._PhaseModel(phase, x, project['instrument'], False)
        kernel, = model.kernel(phase, project['instrument'])
        levels = 150 + 180 * np.arange(len(model.hkls))
        pattern = self.pattern(x, 80 + kernel.expand(levels))
        initial = core.evaluate_model(project, pattern)
        phase.update(mode='lebail', atoms=[])
        result = core.evaluate_model(project, pattern)
        self.assertLess(result['metrics']['rwp'], 1.0)
        self.assertLess(result['metrics']['rwp'], initial['metrics']['rwp'] / 5)
        self.assertEqual(result['qpa'], {})
        self.assertGreater(len(result['bragg']), 2)

    def test_whittaker_solves_the_weighted_penalized_system(self):
        y = np.array([9, 9, 7, 6, 8, 10, 14, 12.0])
        x = np.arange(len(y), dtype=float)
        project = core.default_project()
        project.update(xmin=x[0], xmax=x[-1], excluded_regions=[[3, 3]],
                       background=dict(method='whittaker', log_lambda=1.0), weight_mode='unit')
        weights = np.ones(len(y))
        weights[3] = 0
        difference = np.diff(np.eye(len(y)), n=2, axis=0)
        system = np.diag(weights) + 10 * difference.T @ difference
        expected = np.linalg.solve(system, weights * y)
        result = core.evaluate_model(project, dict(x=x, y=y, sigma=np.ones(len(y))))
        np.testing.assert_allclose(result['y_bkg'], expected)
        self.assertAlmostEqual(result['metrics']['n_parameters'], np.trace(np.linalg.solve(system, np.diag(weights))))

    def test_stop_keeps_last_accepted_stage(self):
        class Stop:
            cancelled = False

            def progress(self, _pct, stage):
                if stage.startswith('S2 '):
                    self.cancelled = True

        project = core.demo_project()
        copy = deepcopy(project)
        # Reproduce the two accepted steps independently before asking Auto to stop at S2.
        step, _ = core.run_refinement(project, mode='step', max_cycles=2)
        step, result = core.run_refinement(step, mode='step', max_cycles=2)
        stopped, stopped_result = core.run_refinement(project, max_cycles=2, token=Stop())
        self.assertEqual(project, copy)
        self.assertEqual(stopped['stage_cursor'], 2)
        self.assertEqual([row['stage'] for row in stopped['history']], ['S0', 'S1'])
        self.assertEqual(stopped['phases'][0]['cell'], step['phases'][0]['cell'])
        self.assertGreater(stopped['phases'][0]['cell_sigma']['a'], 0)
        np.testing.assert_allclose(stopped_result['y_calc'], result['y_calc'])

    def test_variance_boundary_retries_non_variance_parameters(self):
        p = self.mono_project([self.silicon()])
        p['instrument'].update(u=0, v=0, w=0, sh_l=0)
        x = np.linspace(15, 95, 161)
        model = core._Model(p, self.pattern(x, np.ones_like(x)))
        params = [core._Parameter(((('instrument', key), 1),), -2, 2) for key in ('u', 'zero')]

        def evaluate(candidate, _token=None):
            inst = candidate['instrument']
            residual = np.array([inst['u'] + 1, inst['zero'] - 1])
            return SimpleNamespace(residual=residual, rwp=np.linalg.norm(residual))

        fit = evaluate(p)
        with patch.object(core, '_jacobian', return_value=(np.eye(2), None, None)), patch.object(model, 'calculate', evaluate):
            result, final, cycles, hit_limit, rel_drop = core._optimize(model, p, p, fit, params, 1, None, lambda _: None)
        self.assertEqual((cycles, hit_limit), (1, True))
        self.assertGreater(rel_drop, 0.45)
        self.assertEqual(result['instrument']['u'], 0.0)
        self.assertGreater(result['instrument']['zero'], 0.9)
        self.assertLess(final.rwp, fit.rwp)

    def test_cycle_limit_adds_cancellable_joint_continuation(self):
        phase = self.silicon()
        p = self.mono_project([phase])
        p.update(refine_zero=False, refine_displacement=False)
        phase['refine_profile'] = False
        x = np.linspace(15, 95, 1601)
        true = deepcopy(phase)
        for key in 'abc':
            true['cell'][key] += 0.015
        profile = core._PhaseModel(true, x, p['instrument'], False).profile(true, p['instrument'])
        pattern = self.pattern(x, 100 + 0.005 * profile)

        class Stop:
            cancelled = False

            def progress(self, _pct, stage):
                if stage.startswith('Joint '):
                    self.cancelled = True

        stopped, stop_result = core.run_refinement(p, pattern, max_cycles=1, token=Stop())
        continued, result = core.run_refinement(p, pattern, max_cycles=1)
        self.assertTrue(stopped['history'][1]['hit_limit'])
        self.assertGreater(stopped['history'][1]['rel_drop'], 0)
        self.assertGreater(stopped['phases'][0]['cell_sigma']['a'], 0)
        self.assertEqual(len(stopped['history']), len(core.STAGES))
        joint = continued['history'][len(core.STAGES):]
        self.assertTrue(1 <= len(joint) <= 2)
        self.assertTrue(all(item['stage'] == 'Joint' and item['cycles'] <= 1 for item in joint))
        self.assertLess(result['metrics']['rwp'], stop_result['metrics']['rwp'])

    def test_crystal_periodic_bonds_and_render(self):
        phase = core.load_cif_phase(self.cif('CsCl', 'P m -3 m', 3.6,
                                             'Cs1 Cs+ 0 0 0 0.75 0.01 .\nCl1 Cl- 0.5 0.5 0.5 1 0.01 .'))
        scene = structure3d.build_crystal_scene(phase)
        double = structure3d.build_crystal_scene(phase, (2, 1, 1))
        self.assertEqual(scene['elements'].count('Cs'), 8)
        self.assertEqual(scene['elements'].count('Cl'), 1)
        self.assertEqual(len(scene['box_edges']), 12)
        self.assertEqual(scene['geometry_table'], double['geometry_table'])
        bond = next(row for row in scene['geometry_table'] if {row['site1'], row['site2']} == {'Cl1', 'Cs1'})
        self.assertEqual(bond['count'], 8)
        self.assertEqual((bond['occ1'], bond['occ2']), (1.0, 0.75))
        self.assertAlmostEqual(bond['distance_A'], 3.6 * math.sqrt(3) / 2)
        corners = scene['atoms_cart'][np.asarray(scene['elements']) == 'Cs']
        self.assertTrue(np.all(np.isin(corners, [0, 3.6])))
        for a, b in scene['bonds']:
            self.assertGreaterEqual(np.linalg.norm(scene['atoms_cart'][a] - scene['atoms_cart'][b]), 0.6)
        base = structure3d.render_crystal_pil(scene, show_labels=True)
        rotated = structure3d.render_crystal_pil(scene, angles=structure3d.preset_angles('111'))
        self.assertEqual((base.size, base.mode), ((640, 520), 'RGB'))
        self.assertNotEqual(base.tobytes(), rotated.tobytes())
        self.assertGreater(np.std(np.asarray(base, dtype=float)), 4)

    def test_crystal_label_strokes_and_exact_background_in_both_modes(self):
        scene = structure3d.build_crystal_scene(self.pyrite())
        bg_color = '#17202a'
        for interactive, stroke_width in ((False, 2), (True, 1)):
            with self.subTest(interactive=interactive):
                with patch.object(ImageDraw.ImageDraw, 'text', autospec=True,
                                  side_effect=ImageDraw.ImageDraw.text) as draw:
                    frame = structure3d.render_crystal_pil(scene, (320, 240), show_labels=True,
                                                           bg_color=bg_color, interactive=interactive)
                self.assertEqual((frame.size, frame.mode), ((320, 240), 'RGB'))
                self.assertEqual(frame.getpixel((0, 0)), ImageColor.getrgb(bg_color))
                self.assertTrue({'Ni1', 'Se1', 'a', 'b', 'c'}.issubset(call.args[2] for call in draw.call_args_list))
                for call in draw.call_args_list:
                    self.assertEqual((call.kwargs['stroke_width'], call.kwargs['stroke_fill']), (stroke_width, bg_color))

    def test_nonorthogonal_view_directions_align_with_projection(self):
        phase = self.silicon()
        for alpha, beta, gamma in ((90, 90, 120), (90, 106, 90), (87, 104, 72)):
            phase['cell'].update(a=4.1, b=5.6, c=6.3, alpha=alpha, beta=beta, gamma=gamma)
            lattice = np.asarray(gemmi.UnitCell(*phase['cell'].values()).orth.mat.tolist()).T
            scene = dict(axis_vectors=lattice)
            for preset, indices in (('a', [1, 0, 0]), ('b', [0, 1, 0]), ('c', [0, 0, 1]), ('111', [1, 1, 1])):
                with self.subTest(cell=(alpha, beta, gamma), preset=preset):
                    direction = np.asarray(indices) @ lattice
                    angles = structure3d.preset_angles(preset, phase=phase)
                    self.assertEqual(angles, structure3d.preset_angles(preset, scene=scene))
                    u, v, depth = direction @ structure3d._rotation(angles)
                    error = math.degrees(math.atan2(math.hypot(u, v), depth))
                    self.assertLess(error, 0.01)
        self.assertEqual(structure3d.preset_angles('b'), (90, 0, 0))

    def test_cooccupied_sites_share_pie_sphere_and_label_in_both_modes(self):
        phase = core.load_cif_phase(self.cif('alloy', 'P 1', 5, '''Cu1 Cu .5 .5 .5 .5 .01 .
Ni1 Ni .507 .5 .5 .5 .01 .
O1 O .5 .75 .5 1 .01 .'''))
        scene = structure3d.build_crystal_scene(phase)
        group, = scene['cooccupancy_groups']
        self.assertEqual([scene['labels'][i] for i in group], ['Cu1', 'Ni1'])
        self.assertEqual([row['occ1'] for row in scene['geometry_table'] if row['site2'] == 'O1'], [0.5, 0.5])
        angles = structure3d.preset_angles('a', scene=scene)
        for interactive, canvas in ((False, (640, 480)), (True, (160, 120))):
            with patch.object(ImageDraw.ImageDraw, 'text', autospec=True, side_effect=ImageDraw.ImageDraw.text) as draw:
                with patch.object(structure3d.Image, 'new', wraps=structure3d.Image.new) as allocate:
                    frame = structure3d.render_crystal_pil(scene, (320, 240), angles=angles, show_cell=False,
                                                           show_bonds=False, show_labels=True, interactive=interactive)
                self.assertEqual(allocate.call_args_list[0].args[1], canvas)
                self.assertIn('Cu1/Ni1', [call.args[2] for call in draw.call_args_list])
            self.assertEqual(frame.size, (320, 240))
            self.assertGreater(frame.getpixel((154, 120))[1], frame.getpixel((154, 120))[0])  # Nickel
            self.assertGreater(frame.getpixel((166, 120))[0], frame.getpixel((166, 120))[1])  # Copper


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Self-test for packaged builds: `Lab Plot Toolbox --self-test report.json`.

Drives all seven tools inside the frozen app, writes a JSON report and returns 0 on success.
Used on the build machines (Windows and macOS) so every published package has been exercised once.
"""
import json
import os
import platform
import sys
import tempfile
import time
import traceback
from pathlib import Path

from .paths import APP_NAME


def run(report_path):
    with tempfile.TemporaryDirectory(prefix='labstudio-selftest-') as folder:
        work = Path(folder)
        local = work / 'local'
        local.mkdir()
        isolated = {'LABSTUDIO_DATA_DIR': str(work / 'data'), 'LABSTUDIO_NO_UPDATE_CHECK': '1',
                    'LOCALAPPDATA': str(local), 'MPLCONFIGDIR': str(work / 'mpl')}
        previous = {key: os.environ.get(key) for key in isolated}
        os.environ.update(isolated)
        try:
            return _run(report_path, work)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _run(report_path, work):
    report = {'success': False, 'checks': [], 'platform': platform.platform(), 'machine': platform.machine(),
              'python': sys.version.split()[0], 'frozen': bool(getattr(sys, 'frozen', False))}
    app = None

    def check(name, ok, detail=''):
        report['checks'].append({'name': name, 'ok': bool(ok), 'detail': str(detail)})
        if not ok:
            raise RuntimeError(f'{name} failed: {detail}')

    def pump(seconds=0.3):
        end = time.time() + seconds
        while time.time() < end:
            app.update()

    try:
        from tkinter import messagebox

        def refuse(*args, **kwargs):  # a dialog would block an unattended run
            raise RuntimeError('Unexpected dialog: ' + ' / '.join(str(a) for a in args))
        messagebox.showerror = messagebox.showwarning = refuse
        messagebox.showinfo = lambda *a, **k: None
        messagebox.askyesno = lambda *a, **k: True

        import numpy as np
        from .app import LabStudio
        from .paths import APP_VERSION, DEMO_DATA
        report['version'] = APP_VERSION
        app = LabStudio('xrd')
        pump(1.0)
        check('window and theme', app.theme.elements_ready and app.current == 'xrd')

        # XRD: demo data, figure, exports, phase matching, Scherrer broadening
        xrd = app.views['xrd']
        xrd.layers = []
        xrd.load_defaults(DEMO_DATA / 'xrd', shorten_labels=False)
        pump()
        check('XRD demo data', len(xrd.layers) == 5, f'{len(xrd.layers)} layers')
        check('XRD figure', xrd.draw())
        from .xrd.xrd_core import make_figure, export_data
        r = xrd.rendered
        for fmt in ('png', 'pdf', 'svg'):
            path = work / f'xrd.{fmt}'
            make_figure(r['samples'], r['cards'], **r['settings']).savefig(path, format=fmt, dpi=150)
            check(f'XRD export {fmt.upper()}', path.stat().st_size > 1000)
        export_data(work / 'xrd_data', r['samples'], r['cards'], r['settings'])
        check('XRD processed data', (work / 'xrd_data' / 'processing.json').is_file())
        xrd.run_match()
        check('XRD phase matching', xrd.match is not None and xrd.match['results'], xrd.match_summary.get())
        xrd.broaden_on.set(True)
        check('XRD Scherrer broadening', xrd.draw() and all(c['kind'] == 'profile' for c in xrd.rendered['cards']))

        # TEM: synthetic image, calibration, inset + histogram overlay, exports
        app.show('tem')
        pump(0.6)
        tem = app.views['tem']
        tem.sample()
        pump()
        check('TEM calibration', tem.report is not None and tem.report['bar_pixels'] == 251, tem.info.get())
        tem.vars['inset_roi'].set('100,100,300,250')
        tem.vars['inset_enabled'].set('Yes')
        tem.vars['overlay_enabled'].set('Yes')
        tem.refresh_tem()
        check('TEM inset and overlay', tem.report.get('inset') and tem.report.get('distribution_overlay'))
        from .tem import tem_scalebar_distribution as core
        args = tem.get_args(out=work)
        args.tem_name, args.tem_formats = 'tem_check', ['png', 'tif', 'pdf', 'svg']
        result = core.redraw(tem.current, args)
        check('TEM export PNG/TIFF/PDF/SVG', len(result['output_files']) == 4, ', '.join(Path(f).name for f in result['output_files']))
        dist = tem.dist_args(work)
        dist.distribution_formats = ['png', 'pdf']
        stats = core.distribution(dist)
        check('TEM size distribution', stats['N'] == 103, f"mean {stats['mean_nm']:.2f} nm")

        # UV-Vis: synthetic spectra, normalization, exports
        app.show('uvvis')
        pump(0.6)
        uv = app.views['uvvis']
        x = np.arange(300, 1100, 2.0)
        paths = []
        for i, centre in enumerate((450, 620)):
            path = work / f'spectrum_{i}.csv'
            path.write_text('nm,abs\n' + '\n'.join(f'{a},{np.exp(-((a - centre) / 60) ** 2) + .05:.5f}' for a in x), encoding='utf-8')
            paths.append(str(path))
        uv.load_paths(paths)
        pump()
        processed = uv.update_plot()
        check('UV-Vis normalization', processed and all(abs(y.max() - 1) < 1e-9 for _, y, _ in processed))
        from matplotlib.figure import Figure
        figure = Figure(figsize=(6, 4), layout='tight')
        uv.draw_on(figure, 'export')
        figure.savefig(work / 'uv.svg')
        check('UV-Vis export', (work / 'uv.svg').stat().st_size > 1000)

        # NMR: synthetic Bruker experiment, solvent referencing, figure, exports
        app.show('nmr')
        pump(0.6)
        nmr = app.views['nmr']
        from .nmr import core as nmr_core
        pdata = nmr_core.write_demo_bruker(str(work / 'nmr' / 'demo' / '1'), solvent='CDCl3',
                                           peaks=((7.20, 1.0, 0.003), (5.80, 0.6, 0.004), (4.95, 0.5, 0.004)))
        nmr.add_trace(pdata)
        pump()
        trace = nmr.doc['traces'][0]
        check('NMR Bruker reader and referencing', abs(trace['shift'] - 0.06) < 0.005, trace['ref_note'])
        meta = nmr.update_plot()
        check('NMR figure', meta is not None and len(meta['traces']) == 1)
        for fmt in ('png', 'pdf', 'svg'):
            nmr.export_figure(str(work / f'nmr.{fmt}'), dpi=150)
            check(f'NMR export {fmt.upper()}', (work / f'nmr.{fmt}').stat().st_size > 1000)

        # GC-MS: synthetic TIC chromatograms, peak RT toggle, grid layout, SVG & CSV export
        app.show('gcms')
        pump(0.6)
        gcms = app.views['gcms']
        rt = np.linspace(5.0, 15.0, 400)
        gcms_paths = []
        for tag, centre in (('Demo-RT', 7.6), ('Demo-130C', 8.3)):
            p = work / f'{tag}.csv'
            y = 100.0 + 4000.0 * np.exp(-((rt - centre) / 0.12) ** 2)
            p.write_text('C:\\MSDCHEM\\DEMO.D\nStart of data points\n' +
                         '\n'.join(f'{t:.5f},{v:.1f}' for t, v in zip(rt, y)), encoding='utf-8')
            gcms_paths.append(str(p))
        gcms.load_paths(gcms_paths)
        pump()
        gcms.show_peak_labels.set(True)
        meta_on = gcms.update_plot()
        gcms.show_peak_labels.set(False)
        meta_off = gcms.update_plot()
        check('GC-MS plot and peak RT toggle', meta_on and meta_off and meta_on['rendered_traces'] == 2)
        gcms_fig = Figure(figsize=(8, 4.5), layout='constrained')
        gcms.draw_on(gcms_fig, 'export')
        gcms_fig.savefig(work / 'gcms.svg')
        check('GC-MS export', (work / 'gcms.svg').stat().st_size > 1000)

        # CSV: multi-column table, style rendering, SVG export
        app.show('csvplot')
        pump(0.6)
        csv_view = app.views['csvplot']
        csv_file = work / 'multi.csv'
        csv_file.write_text('Time (s),Signal A,Signal B\n' +
                            '\n'.join(f'{i},{i * 1.5:.2f},{i * i * 0.2:.2f}' for i in range(1, 25)), encoding='utf-8')
        csv_view.load_paths([str(csv_file)])
        pump()
        csv_meta = csv_view.update_plot()
        check('CSV multi-column plot', csv_meta and csv_meta['rendered_series'] == 2)
        csv_fig = Figure(figsize=(7, 4.5), layout='constrained')
        csv_view.draw_on(csv_fig, 'export')
        csv_fig.savefig(work / 'csvplot.svg')
        check('CSV export', (work / 'csvplot.svg').stat().st_size > 1000)

        # Refine the measured PbSO4 tutorial pattern and export its fit and crystal.
        from .rietveld import core as rietveld, structure3d
        app.show('rietveld')
        pump(0.5)
        check('Rietveld window', app.current == 'rietveld' and 'rietveld' in app.views)
        project, fit = rietveld.run_refinement(rietveld.demo_project())
        phase = project['phases'][0]
        check('Rietveld PbSO4 refinement', fit['metrics']['rwp'] < 7.65 and all(
            phase['cell_sigma'].get(key, 0) > 0 for key in ('a', 'b', 'c')), f"Rwp {fit['metrics']['rwp']:.2f}%")
        rietveld.make_rietveld_figure(project, fit).savefig(work / 'rietveld.svg')
        files = rietveld.export_results_bundle(project, fit, work)
        check('Rietveld plot and data exports', (work / 'rietveld.svg').stat().st_size > 1000 and
              len(files) == 5 and all(Path(file).stat().st_size > 0 for file in files) and
              (work / 'rietveld_manifest.json').is_file() and rietveld.is_last_result_fresh(project))
        round_trip = rietveld.load_cif_phase(files[-1])
        scene = structure3d.build_crystal_scene(round_trip)
        preview = structure3d.render_crystal_pil(scene, angles=structure3d.preset_angles('111', scene=scene))
        check('Rietveld CIF and 3D crystal', round_trip['cell'] == phase['cell'] and scene['geometry_table'] and
              preview.size == (640, 520))

        # Interface: language and theme switching
        app.change_language('zh')
        pump(0.5)
        check('Chinese interface', app.title().startswith(APP_NAME))
        app.change_language('en')
        app.set_theme('dark')
        pump(0.5)
        check('English interface, dark theme', app.title().startswith('Lab Plot Toolbox') and app.theme.mode == 'dark')
        # Updater: the packaged app holds the public key and can verify a signed manifest.
        import base64
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from .update import updater
        config = updater.bundled_config()
        check('update feed and public key bundled', config.get('public_key') and config.get('manifest_url', '').startswith('https://'))
        key = Ed25519PrivateKey.generate()
        public = base64.b64encode(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
        payload = {'schema': 1, 'version': '99.0.0', 'notes': '', 'assets': {updater.platform_key(): {
            'url': 'https://example.invalid/update', 'size': 1, 'sha256': '0' * 64,
            'format': 'app-zip' if sys.platform == 'darwin' else 'exe'}}}
        envelope = {'payload': payload, 'signature': base64.b64encode(key.sign(updater.canonical(payload))).decode()}
        check('signed update verification', updater.verify_manifest(envelope, public, APP_VERSION) is not None)
        report['success'] = True
    except Exception as error:
        report['error'] = str(error)
        report['traceback'] = traceback.format_exc()
    finally:
        if app is not None:
            try:
                app.close()
            except Exception:
                pass
        Path(report_path).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    return 0 if report['success'] else 1

"""Drive every tool through its main actions and exports, with file dialogs stubbed.

Run:  .venv\\Scripts\\python.exe tests\\test_gui.py
"""
import json
import sys
import tempfile
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import numpy as np  # noqa: E402

from labstudio.app import LabStudio  # noqa: E402
from labstudio import widgets  # noqa: E402
import scenarios  # noqa: E402

results, errors = [], []


def check(name, condition, detail=''):
    results.append((name, bool(condition)))
    print(('PASS ' if condition else 'FAIL ') + name + (f'  ({detail})' if detail else ''))


def pump(app, n=15):
    for _ in range(n):
        app.update()


def wait_until(app, condition, timeout=15.0):
    import time
    deadline = time.monotonic() + timeout
    while not condition():
        app.update()
        if condition():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f'Timed out after {timeout}s waiting for GUI state')
        time.sleep(0.01)


def main(out):
    messages = []
    messagebox.showinfo = lambda *a, **k: messages.append(('info', a))
    messagebox.showerror = lambda *a, **k: messages.append(('error', a))
    messagebox.showwarning = lambda *a, **k: messages.append(('warning', a))
    messagebox.askyesno = lambda *a, **k: True
    save_as = {}
    filedialog.asksaveasfilename = lambda **k: save_as.pop('next', '')
    filedialog.askdirectory = lambda **k: str(out)
    widgets.Dialog.show = lambda self: (self.apply(), self.destroy(), self.result)[2]  # accept dialogs as filled in

    app = LabStudio('uvvis')
    app.report_callback_exception = lambda *exc: errors.append(''.join(traceback.format_exception(*exc)))
    wait_until(app, lambda: 'uvvis' in app.views)
    pump(app)

    # ---- UV-Vis ----
    uv = app.views['uvvis']
    uv.load_paths(scenarios.uvvis_files())
    pump(app)
    check('UV-Vis: three spectra listed', len(uv.tree.get_children()) == 3)
    uv.tree.selection_set('1')
    uv.spectra[1]['export'] = False
    save_as['next'] = str(out / 'uv.svg')
    uv.export_figure()
    check('UV-Vis: SVG figure exported', (out / 'uv.svg').stat().st_size > 1000)
    save_as['next'] = str(out / 'uv.csv')
    uv.export_data()
    rows = (out / 'uv.csv').read_text(encoding='utf-8-sig').splitlines()
    names = {r.split(',')[0] for r in rows[1:]}
    check('UV-Vis: data export skips unticked spectra', len(names) == 2, ', '.join(sorted(names)))
    uv.mode.set('Raw absorbance')
    uv.update_plot()
    check('UV-Vis: raw mode labels axis', 'Absorbance' in uv.figure.axes[0].get_ylabel())

    # ---- XRD ----
    app.show('xrd')
    pump(app, 30)
    xrd = app.views['xrd']
    xrd.layers = []
    xrd.load_defaults(ROOT / 'demo-data' / 'xrd', shorten_labels=False)
    pump(app)
    check('XRD: demo layers loaded', len(xrd.layers) == 5, f'{len(xrd.layers)} layers')
    first = xrd.layers[0]['id']
    xrd.tree.selection_set(first)
    xrd.move(1)
    check('XRD: move down changes plot order', xrd.layers[1]['id'] == first and xrd.rendered['settings']['display_order'][1] == first)
    xrd.layers[-1]['visible'] = False
    xrd.apply_palette()
    colors = [l['color'] for l in xrd.layers if l['kind'] == 'sample']
    check('XRD: palette applied to samples', colors == xrd.palette[:len(colors)], ', '.join(colors))
    check('XRD: hidden layer excluded', len(xrd.rendered['cards']) == 2)
    xrd.vars['width_cm'].set('18')
    xrd.draw()
    check('XRD: width setting reaches figure', abs(xrd.rendered['inches'][0] * 2.54 - 18) < 1e-6)
    save_as['next'] = str(out / 'xrd.pdf')
    xrd.export_image()
    check('XRD: PDF exported', (out / 'xrd.pdf').read_bytes()[:5] == b'%PDF-')
    xrd.export_processed()
    data = out / 'xrd_processed_data'
    check('XRD: processed data exported', (data / 'processing.json').is_file() and len(list(data.glob('*.csv'))) == 4)
    xrd.layers[0]['style'] = {'font_size': 14, 'x_percent': 50, 'y_offset': 1, 'alignment': 'center'}
    check('XRD: label style draws', xrd.draw())
    xrd.pages.select(1)
    xrd.layers[-1]['visible'] = True
    xrd.run_match()
    check('XRD: phase matching ranks every visible card', xrd.match is not None and len(xrd.match['results']) == 3,
          xrd.match_summary.get()[:80] if xrd.match else '')
    check('XRD: peak table filled', len(xrd.peak_tree.get_children()) == len(xrd.match['assignments']) > 0)
    xrd.phase_vars['size'].set('8')
    xrd.broaden_on.set(True)
    check('XRD: Scherrer-broadened cards draw', xrd.draw() and all(c['kind'] == 'profile' for c in xrd.rendered['cards']))
    save_as['next'] = str(out / 'match.csv')
    xrd.export_match()
    check('XRD: match results exported', 'two_theta_deg' in (out / 'match.csv').read_text(encoding='utf-8-sig'))
    xrd.broaden_on.set(False)

    # ---- TEM ----
    app.show('tem')
    pump(app, 20)
    tem = app.views['tem']
    tem.sample()
    pump(app)
    check('TEM: sample calibrated', tem.report is not None and tem.report['bar_pixels'] == 251, tem.info.get())
    tem.vars['bar_nm'].set('100')
    tem.refresh_tem()
    r = tem.report
    check('TEM: new bar length recalculates pixels', r['bar_nm'] == 100 and abs(r['bar_pixels'] - 100 / r['nm_per_pixel']) <= 1,
          f"{r['bar_pixels']} px for 100 nm")
    tem.vars['inset_roi'].set('100,100,300,250')
    tem.vars['inset_enabled'].set('Yes')
    tem.vars['overlay_enabled'].set('Yes')
    tem.refresh_tem()
    check('TEM: inset and histogram overlay rendered', bool(tem.report.get('inset')) and bool(tem.report.get('distribution_overlay')))
    tem.refresh_distribution()
    check('TEM: distribution preview', tem.view == 'distribution' and 'N = 103' in tem.info.get())
    tem.zoom_preview(1.5)
    tem.fit_preview()
    original_choose = tem.choose_export
    tem.choose_export = lambda kind, batch=False: dict(directory=out, name='', formats=['png', 'svg'] if kind == 'tem' else ['png', 'pdf'],
                                                      report=True, files=list(tem.files) if batch else None)
    tem.export_tem()
    check('TEM: export PNG + SVG + report', (out / 'synthetic_demo_scalebar.png').is_file() and (out / 'synthetic_demo_scalebar.svg').is_file()
          and (out / 'synthetic_demo_scalebar_report.json').is_file())
    tem.export_distribution()
    check('TEM: distribution PNG + PDF', (out / 'size_distribution.png').is_file() and (out / 'size_distribution.pdf').is_file())
    tem.choose_export = original_choose
    options = tem.choose_export('tem', batch=True)  # real dialog object, auto-accepted
    check('TEM: export dialog builds and validates', options is not None and options['files'] == tem.files)
    save_as['next'] = str(out / 'project.json')
    tem.save_project()
    project = json.loads((out / 'project.json').read_text(encoding='utf-8'))
    check('TEM: project saved in original format', project['version'] == 1 and len(project['images']) == 1)

    # ---- GC-MS ----
    app.show('gcms')
    pump(app, 20)
    gcms = app.views['gcms']
    rt = np.linspace(5.0, 15.0, 300)
    gcms_csvs = []
    for name, centre in (('Demo-RT', 7.6), ('Demo-130C', 8.3)):
        fp = out / f'{name}.csv'
        sig = 80.0 + 3500.0 * np.exp(-((rt - centre) / 0.12) ** 2)
        fp.write_text('C:\\MSDCHEM\\DEMO.D\nStart of data points\n' +
                      '\n'.join(f'{t:.5f},{v:.1f}' for t, v in zip(rt, sig)), encoding='utf-8')
        gcms_csvs.append(str(fp))
    gcms.load_paths(gcms_csvs)
    pump(app)
    check('GC-MS: two chromatograms listed', len(gcms.tree.get_children()) == 2)
    gcms.show_peak_labels.set(True)
    meta_rt_on = gcms.update_plot()
    rt_texts_on = [t.get_text() for ax in gcms.figure.axes for t in ax.texts]
    gcms._set_show_rt(False)
    meta_rt_off = gcms.update_plot()
    rt_texts_off = [t.get_text() for ax in gcms.figure.axes for t in ax.texts]
    check('GC-MS: peak RT toggle shows and hides peak labels',
          meta_rt_on is not None and meta_rt_off is not None and len(rt_texts_on) > len(rt_texts_off),
          f'on={len(rt_texts_on)} off={len(rt_texts_off)}')
    gcms.layout_mode.set('grid')
    gcms.update_plot()
    check('GC-MS: grid layout draws two panels', len(gcms.figure.axes) == 2)
    save_as['next'] = str(out / 'gcms.svg')
    gcms.export_figure()
    check('GC-MS: SVG figure exported', (out / 'gcms.svg').stat().st_size > 1000)
    save_as['next'] = str(out / 'gcms_data.csv')
    gcms.export_data()
    check('GC-MS: processed CSV exported', (out / 'gcms_data.csv').stat().st_size > 100)
    save_as['next'] = str(out / 'gcms_peaks.csv')
    gcms.export_peaks()
    check('GC-MS: peak table CSV exported', 'area_pct' in (out / 'gcms_peaks.csv').read_text(encoding='utf-8-sig'))

    # ---- CSV ----
    app.show('csvplot')
    pump(app, 20)
    csv_view = app.views['csvplot']
    multi_csv = out / 'demo_multi.csv'
    multi_csv.write_text('Time (s),Channel A,Channel B\n' +
                         '\n'.join(f'{i},{i * 2.0:.2f},{i * i * 0.5:.2f}' for i in range(1, 20)), encoding='utf-8')
    csv_view.load_paths([str(multi_csv)])
    pump(app)
    check('CSV: two series loaded from multi-column table', len(csv_view.tree.get_children()) == 2)
    csv_view.plot_style.set('line_marker')
    csv_view.update_plot()
    save_as['next'] = str(out / 'csvplot.svg')
    csv_view.export_figure()
    check('CSV: SVG figure exported', (out / 'csvplot.svg').stat().st_size > 1000)
    save_as['next'] = str(out / 'csvplot_out.csv')
    csv_view.export_data()
    check('CSV: processed CSV exported', (out / 'csvplot_out.csv').stat().st_size > 100)

    # ---- language ----
    check('Default language is English', app.title().startswith('Lab Plot Toolbox') and tem.pages.titles[0] == 'Calibrate')
    check('English interface text', app.nav_buttons['tem'].cget('text').strip() == 'TEM'
          and app.settings_button.cget('text').strip() == 'Settings')
    app.change_language('zh')
    pump(app, 30)
    check('Switch to Chinese rebuilds the window', app.title().startswith('科研绘图工具箱')
          and app.settings_button.cget('text').strip() == '设置')
    csv_zh = app.views['csvplot']
    check('CSV state survives language rebuild', len(csv_zh.series) == 2 and csv_zh.plot_style.get() == 'line_marker')
    app.show('gcms')
    pump(app, 15)
    gcms_zh = app.views['gcms']
    check('GC-MS state survives language rebuild', len(gcms_zh.traces) == 2 and not gcms_zh.show_peak_labels.get()
          and gcms_zh.layout_mode.get() == 'grid')
    app.show('tem')
    pump(app, 15)
    tem_zh = app.views['tem']
    tem_zh.sample()
    pump(app)
    check('Chinese interface works after rebuild', tem_zh.report is not None and tem_zh.info.get().startswith('新标尺'))
    app.views['uvvis'] if 'uvvis' in app.views else None
    import time
    started = time.time()
    app.show('xrd')
    pump(app, 10)
    check('XRD page appears quickly after a rebuild', time.time() - started < 10, f'{time.time() - started:.1f} s')
    app.views['xrd'].vars['spacing'].set('1.4')  # schedules a redraw 0.6 s later...
    app.change_language('en')  # ...but the view is rebuilt immediately
    import time
    end = time.time() + 1.2
    while time.time() < end:
        app.update()
    check('Language switch with a pending redraw raises no errors', not errors, errors[0][-200:] if errors else '')
    leftover = app.views['xrd'].after(60000, lambda: None)  # a timer a page forgot to cancel
    app.rebuild()
    check('Rebuild cancels timers left by destroyed pages',
          leftover not in app.tk.splitlist(app.tk.call('after', 'info')))
    pump(app, 10)
    pump(app, 30)
    check('Switch back to English', app.title().startswith('Lab Plot Toolbox') and app.prefs.get('language') == 'en')

    # ---- sidebar and settings ----
    check('XRD is the first tool in the sidebar', list(app.nav_buttons)[0] == 'xrd')
    app.show('uvvis')
    end = time.time() + 0.5
    while time.time() < end:
        app.update()
    target = app.nav_buttons['uvvis']
    check('Active pill highlights the selected tool',
          target.cget('style') == 'NavActive.TButton' and app.nav_buttons['xrd'].cget('style') == 'Nav.TButton')
    app.theme_toggle_button.invoke()
    pump(app, 5)
    check('Sidebar quick theme toggle switches to dark', app.theme.mode == 'dark')
    app.theme_toggle_button.invoke()
    pump(app, 5)
    check('Sidebar quick theme toggle switches back to light', app.theme.mode == 'light')
    app.toggle_sidebar()
    wait_until(app, lambda: app._sidebar_job is None)
    pump(app, 5)
    check('Sidebar collapses to icons', not app.sidebar_expanded and all(not b.cget('text') for b in app.nav_buttons.values())
          and app.sidebar.winfo_width() < 120 * app.dpi, f'{app.sidebar.winfo_width()} px')
    check('Active tool still highlighted when collapsed', app.nav_buttons[app.current].cget('style') == 'NavIconActive.TButton')
    app.nav_buttons['tem'].invoke()
    pump(app, 5)
    check('Collapsed icons navigate', app.current == 'tem')
    app.toggle_sidebar()
    wait_until(app, lambda: app._sidebar_job is None)
    pump(app, 5)
    check('Sidebar expands again', app.sidebar_expanded and app.prefs.get('sidebar_expanded') is True)
    app.open_settings()
    pump(app, 5)
    settings = app.settings_window
    settings.set_mode('dark')
    pump(app, 5)
    check('Settings window switches theme', app.theme.mode == 'dark' and app.prefs.get('theme') == 'dark'
          and settings.mode_buttons['dark'].cget('style') == 'SegActive.TButton')
    settings.set_mode('light')
    settings.destroy()

    # ---- appearance ----
    for mode, scale in (('dark', '125%'), ('light', '90%'), ('light', '100%')):
        app.theme.set(mode, scale)
        pump(app, 5)
    check('Theme and scale switching', app.theme.mode == 'light' and not errors)
    app.close()
    unexpected = [m for m in messages if m[0] in ('error', 'warning')]
    check('No error dialogs', not unexpected, str(unexpected[:2]))
    check('No callback exceptions', not errors, errors[0][-300:] if errors else '')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder:
        import os
        resolved = Path(folder).resolve()
        os.environ['LOCALAPPDATA'] = str(resolved)  # keep the user's real preferences untouched
        os.environ['LABSTUDIO_DATA_DIR'] = str(resolved)  # (macOS uses ~/Library otherwise)
        os.environ['LABSTUDIO_NO_UPDATE_CHECK'] = '1'  # no network during tests
        try:
            main(resolved)
        except Exception:
            traceback.print_exc()
            results.append(('test run', False))
    failed = [n for n, ok in results if not ok]
    print(f'\n{len(results) - len(failed)}/{len(results)} passed')
    sys.exit(1 if failed else 0)

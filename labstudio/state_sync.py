"""Capture open work as plain data so views can be rebuilt in another language."""
import json
import tkinter as tk
from copy import deepcopy
from pathlib import Path

_FIELDS = {
    'xrd': ('layers', 'palette', 'palette_index', 'match', 'startup_ids', '_initial_state_sig'),
    'tem': ('files', 'settings', 'current', 'csv_path', 'view'),
    'uvvis': ('spectra', '_color_seq'),
    'nmr': ('doc', 'items', 'history', 'future', '_saved', 'mode', 'peak_list', 'selected_label'),
    'gcms': ('traces', '_color_seq'),
    'csvplot': ('tables', 'series', '_color_seq'),
}
_VARIABLES = {
    'xrd': ('broaden_on', 'mark_peaks', 'match_sample'),
    'tem': ('pdf',),
    'uvvis': ('legend', 'grid_lines'),
    'nmr': ('folder', 'search'),
    'gcms': ('show_peak_labels', 'show_ms_panel', 'panel_labels', 'open_axes',
             'outward_ticks', 'minor_ticks', 'show_y_ticklabels', 'grid_lines', 'legend'),
    'csvplot': ('invert_x', 'invert_y', 'open_axes', 'outward_ticks', 'minor_ticks', 'grid_lines', 'legend'),
}


def _nmr_has_work(doc):
    return (any(doc.get(key) for key in ('traces', 'assignments', 'peaks', 'structures'))
            or bool((doc.get('integration') or {}).get('ranges')))


def has_unsaved_work(views: dict[str, tk.Widget], pending_snapshots=None) -> bool:
    pending = pending_snapshots or {}
    tem, uvvis, nmr = (views.get(key) for key in ('tem', 'uvvis', 'nmr'))
    tem_snapshot = pending.get('tem', {})
    if (tem is not None and (tem.files or tem.csv_path)) or tem_snapshot.get('files') or tem_snapshot.get('csv_path'):
        return True
    if (uvvis is not None and uvvis.spectra) or pending.get('uvvis', {}).get('spectra'):
        return True
    gcms = views.get('gcms')
    if (gcms is not None and gcms.traces) or pending.get('gcms', {}).get('traces'):
        return True
    csvplot = views.get('csvplot')
    if (csvplot is not None and csvplot.series) or pending.get('csvplot', {}).get('series'):
        return True
    if (nmr is not None and _nmr_has_work(nmr.doc)) or _nmr_has_work(pending.get('nmr', {}).get('doc', {})):
        return True
    rietveld = views.get('rietveld')
    if (rietveld is not None and rietveld.has_edits()) or pending.get('rietveld', {}).get('edited'):
        return True
    xrd = views.get('xrd')
    return bool((xrd is not None and xrd.has_edits()) or pending.get('xrd', {}).get('edited'))


def _values(variables):
    return {key: variable.get() for key, variable in variables.items()}


def _set_values(variables, values):
    for key, value in values.items():
        if key in variables and variables[key].get() != value:
            variables[key].set(value)


def prepare_views_for_rebuild(views: dict[str, tk.Widget]) -> None:
    """Allow active views (e.g. a running Rietveld fit) to flush accepted work before snapshot capture."""
    for view in tuple(views.values()):
        hook = getattr(view, 'prepare_for_rebuild', None)
        if callable(hook):
            hook()


def capture_all_views(views: dict[str, tk.Widget]) -> dict[str, dict]:
    snapshots = {}
    for key, view in views.items():
        if key == 'rietveld':
            # Rietveld manages its own snapshot so read-only pattern arrays stay zero-copy and writeable=False.
            snapshots[key] = view.capture_state()
            continue
        if key not in _FIELDS:
            continue
        if key == 'tem' and view.current:
            view.store()
        state = {name: getattr(view, name) for name in _FIELDS[key]}
        state.update({name: getattr(view, name).get() for name in _VARIABLES[key]})
        if key != 'nmr':
            state['vars'] = _values(view.vars)
        if key == 'xrd':
            state['phase_vars'] = _values(view.phase_vars)
            state['loaded_defaults'] = view.loaded_defaults
            state['edited'] = view.has_edits()
        elif key == 'tem':
            state['csv_columns'] = view.column_widget.cget('values')
            temp = Path(view.temp.name).resolve()
            sources = [*view.files, view.csv_path] if view.csv_path else view.files
            state['temp_sources'] = {
                path: (path.resolve().relative_to(temp), path.read_bytes())
                for path in sources if path.resolve().is_relative_to(temp) and path.is_file()
            }
        elif key == 'nmr':
            state['dpi'] = view.fv['dpi'].get()
            state['pick'] = _values(view.pick)
            state['kind'] = view.kind_key()
            int_trace = view.int_trace.get()
            if not int_trace and view.doc.get('traces'):
                int_trace = f"1. {view.doc['traces'][0]['label']}"
            state['int_trace'] = int_trace
        pages = getattr(view, 'pages', None)
        if pages is not None:
            state['page'] = pages.current
        snapshots[key] = deepcopy(state)
    return snapshots


def restore_view_state(key: str, view: tk.Widget, snapshot: dict) -> None:
    if key == 'rietveld':
        view.restore_state(snapshot)
        return
    state = deepcopy(snapshot)
    if key == 'tem' and state['temp_sources']:
        _restore_tem_sources(view, state)
    for name in _FIELDS[key]:
        if name in state:
            setattr(view, name, state[name])
    if key in ('xrd', 'gcms', 'csvplot'):
        if key == 'xrd':
            view._restoring = True
        else:
            view._suppress_schedule = True
    try:
        for name in _VARIABLES[key]:
            if name in state:
                getattr(view, name).set(state[name])
        if key in ('xrd', 'uvvis', 'gcms', 'csvplot'):
            _set_values(view.vars, state['vars'])
        if key == 'xrd':
            _set_values(view.phase_vars, state['phase_vars'])
    finally:
        if key == 'xrd':
            view._restoring = False
        elif key in ('gcms', 'csvplot'):
            view._suppress_schedule = False

    if key in ('xrd', 'uvvis', 'gcms', 'csvplot'):
        if key == 'xrd':
            view.loaded_defaults = state['loaded_defaults']
            view.draw_palette()
            view.refresh_tree()
            if view.match is not None:
                view.show_match()
        elif key == 'uvvis':
            view.sync_range()
            view.refresh_list()
        else:
            view.sync_controls()
            view.refresh_list()
        if view._pending is not None:
            view.after_cancel(view._pending)
            view._pending = None
        if key == 'xrd':
            view.draw(quiet=True)
        else:
            view.update_plot(quiet=True)
    elif key == 'tem':
        _restore_tem(view, state)
    elif key == 'nmr':
        view.refresh_kind_choices()
        view.set_kind_key(state.get('kind'))
        view.fill_items()
        view._loading = True
        try:
            if 'dpi' in state:
                view.fv['dpi'].set(state['dpi'])
            if 'pick' in state:
                _set_values(view.pick, state['pick'])
            if 'int_trace' in state:
                view.int_trace.set(state['int_trace'])
        finally:
            view._loading = False
        view.restore(json.dumps(state['doc']))
        view._saved = state['_saved']
        if 'int_trace' in state and state['int_trace']:
            view.int_trace.set(state['int_trace'])
            view.refresh_integration()
        view.populate_peaks()
        view.set_mode(state['mode'])

    if state.get('page') is not None:
        view.pages.select(state['page'], animate=False)


def _restore_tem_sources(view, state):
    # Closing a TEM view removes its temporary directory, including any demo inputs.
    relocated = {}
    for original, (relative, contents) in state['temp_sources'].items():
        path = Path(view.temp.name) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        path = path.resolve()
        relocated[original] = path
        if str(original) in state['settings']:
            state['settings'][str(path)] = state['settings'].pop(str(original))
    state['files'] = [relocated.get(path, path) for path in state['files']]
    for key in ('current', 'csv_path'):
        state[key] = relocated.get(state[key], state[key])


def _restore_tem(view, state):
    view.listbox.delete(0, 'end')
    for path in view.files:
        view.listbox.insert('end', path.name)
    if view.current in view.files:
        view.listbox.selection_set(view.files.index(view.current))
    if view.csv_path:
        view.csv_label.configure(text=view.csv_path.name)
    view.column_widget.configure(values=state['csv_columns'])

    view.loading = True
    view.settings = dict(state['settings'])
    try:
        _set_values(view.vars, state['vars'])
        if view.view == 'original' and view.current:
            try:
                view.show_original()
            except OSError as error:
                view.fail(error, quiet=True)
                view.draw_preview()
        elif view.view == 'tem' and view.current:
            view.refresh_tem(quiet=True)
        elif view.view == 'distribution' and view.csv_path:
            view.refresh_distribution(quiet=True)
        else:
            view.draw_preview()
    finally:
        # Rendering can update calibration fields and save them back into the image state.
        view.loading = True
        _set_values(view.vars, state['vars'])
        view.loading = False
        view.settings = state['settings']
    if view.view != state['view']:
        view.view = state['view']
        view.draw_preview()

"""File drops through TkDND or the native Windows and macOS APIs."""
from __future__ import annotations

import ctypes as ct
import os
import sys
import tkinter as tk
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from ctypes import wintypes as win
from inspect import signature
from pathlib import Path
from uuid import UUID

from .async_tasks import _bind_tcl


_WM_DROPFILES = 0x0233
_WM_NCDESTROY = 0x0082
_LIVE_WNDPROCS = {}
_LIVE_DROP_TARGETS = {}
_OPEN_DOCUMENT = '::tk::mac::OpenDocument'
_OPEN_DOCUMENTS = {}
_LIVE_COCOA_TARGETS = {}
_COCOA_METHODS = ()
_COCOA_ACTIVE = False
_SUPPORTED_IIDS = {
    UUID('00000000-0000-0000-C000-000000000046').bytes_le,  # IUnknown
    UUID('00000122-0000-0000-C000-000000000046').bytes_le,  # IDropTarget
}


def parse_tkdnd_files(tk_root_or_none, raw: str) -> list[Path]:
    """Decode a Tcl list, including the braces around names with spaces."""
    root = tk.Tcl() if tk_root_or_none is None else tk_root_or_none
    return [Path(name) for name in root.tk.splitlist(raw) if name]


def enable_file_drop(
    window: tk.Misc,
    on_drop: Callable[..., None],
    *,
    on_drag_state: Callable[[bool, int | None, int | None], None] | None = None,
) -> Callable[[], None]:
    """Register file drops, optionally reporting hover state and screen coordinates."""
    try:
        signature(on_drop).bind([], None, None)
    except (TypeError, ValueError):
        def deliver(paths, x, y):
            on_drop(paths)
    else:
        deliver = on_drop

    previous = getattr(window, '_file_drop_cleanup', None)
    if previous is not None:
        previous()
    if sys.platform == 'darwin':
        teardown = _enable_macos(window, deliver, on_drag_state)
    else:
        teardown = _enable_tkdnd(window, deliver, on_drag_state)
        if teardown is None and sys.platform == 'win32':
            teardown = _enable_win32(window, deliver, on_drag_state)
    if teardown is None:
        return lambda: None

    def cleanup():
        if getattr(window, '_file_drop_cleanup', None) is cleanup:
            del window._file_drop_cleanup
            teardown()
            unbind_destroy()

    def destroyed(path):
        if path == str(window):
            cleanup()

    unbind_destroy = _bind_tcl(window, '<Destroy>', destroyed, '%W')
    window._file_drop_cleanup = cleanup
    return cleanup


def _enable_tkdnd(window, on_drop, on_drag_state):
    target = 'tkdnd::drop_target'
    try:
        if not window.tk.call('info', 'commands', target):
            window.tk.call('package', 'require', 'tkdnd')
        window.tk.call(target, 'register', str(window), 'DND_Files')
    except tk.TclError:
        return None

    def coordinates(x, y):
        try:
            return int(x), int(y)
        except (TypeError, ValueError):
            return None, None

    def leave(_path=None):
        if on_drag_state is not None:
            on_drag_state(False, None, None)

    def hover(x, y):
        on_drag_state(True, *coordinates(x, y))
        return 'copy'

    def dropped(raw, x=None, y=None):
        leave()
        try:
            paths = parse_tkdnd_files(window, raw)
        except tk.TclError:
            return 'refuse_drop'
        if not paths:
            return 'refuse_drop'
        on_drop(paths, *coordinates(x, y))
        return 'copy'

    bindings = [_bind_tcl(window, '<<Drop>>', dropped, '%D %X %Y')]
    if on_drag_state is not None:
        bindings += [_bind_tcl(window, event, hover, '%X %Y')
                     for event in ('<<DropEnter>>', '<<DropPosition>>')]
        bindings.append(_bind_tcl(window, '<<DropLeave>>', leave, '%W'))

    def cleanup():
        for unbind in bindings:
            unbind()
        with suppress(tk.TclError):
            window.tk.call(target, 'unregister', str(window))

    return cleanup


def _queued_file_drop(window, on_drop, on_drag_state=None):
    events, job = deque(), None
    enabled = True

    def schedule():
        nonlocal job
        if enabled and events and job is None:
            with suppress(tk.TclError):
                job = window.after_idle(deliver)

    def deliver():
        nonlocal job
        try:
            while enabled and events:
                callback, args = events.popleft()
                callback(*args)
        finally:
            job = None
            schedule()

    def schedule_drag(active, x, y):
        if not enabled or on_drag_state is None:
            return
        event = (on_drag_state, (active, x, y))
        if active and events and events[-1][0] is on_drag_state and events[-1][1][0] is True:
            events[-1] = event
        else:
            events.append(event)
        schedule()

    def schedule_drop(paths, x, y):
        if not enabled:
            return
        schedule_drag(False, None, None)
        if paths:
            events.append((on_drop, (paths, x, y)))
            schedule()

    def cleanup():
        nonlocal enabled, job
        enabled = False
        events.clear()
        if job is not None:
            with suppress(tk.TclError):
                window.after_cancel(job)
            job = None

    return schedule_drag, schedule_drop, cleanup


def _enable_macos_open_document(window, on_drop):
    """Route Aqua's Dock and Open With events through the newest live binding."""
    interpreter = window.tk
    _, schedule_drop, stop = _queued_file_drop(window, on_drop)
    token = object()
    if interpreter not in _OPEN_DOCUMENTS:
        routes = {}
        handler = f'{_OPEN_DOCUMENT}LabStudio{id(routes):x}'
        backup = handler + 'Previous'

        def receive(*args):
            if routes:
                next(reversed(routes.values()))([Path(path) for path in args if path], None, None)
            return ''

        interpreter.call('namespace', 'eval', '::tk::mac', '')
        if interpreter.call('info', 'commands', _OPEN_DOCUMENT):
            interpreter.call('rename', _OPEN_DOCUMENT, backup)
        interpreter.createcommand(handler, receive)
        interpreter.call('interp', 'alias', '', _OPEN_DOCUMENT, '', handler)

        def restore():
            with suppress(tk.TclError):
                alias = interpreter.splitlist(interpreter.call('interp', 'alias', '', _OPEN_DOCUMENT))
                if tuple(map(str, alias)) == (handler,):
                    interpreter.call('rename', _OPEN_DOCUMENT, '')
                if (interpreter.call('info', 'commands', backup) and
                        not interpreter.call('info', 'commands', _OPEN_DOCUMENT)):
                    interpreter.call('rename', backup, _OPEN_DOCUMENT)
            with suppress(tk.TclError):
                interpreter.deletecommand(handler)

        _OPEN_DOCUMENTS[interpreter] = routes, restore

    routes, restore = _OPEN_DOCUMENTS[interpreter]
    routes[token] = schedule_drop

    def cleanup():
        stop()
        if routes.pop(token, None) is not None and not routes:
            _OPEN_DOCUMENTS.pop(interpreter)
            restore()

    return cleanup


_COCOA_FILE_TYPES = (b'public.file-url', b'NSFilenamesPboardType')


class _NSPoint(ct.Structure):
    _fields_ = [('x', ct.c_double), ('y', ct.c_double)]


class _ObjC:
    def __init__(self):
        self.lib = lib = ct.CDLL('/usr/lib/libobjc.A.dylib')
        ptr = ct.c_void_p
        self.cls = lib.objc_getClass
        self.cls.argtypes, self.cls.restype = (ct.c_char_p,), ptr
        lib.sel_registerName.argtypes, lib.sel_registerName.restype = (ct.c_char_p,), ptr
        self.add_method = lib.class_addMethod
        self.add_method.argtypes, self.add_method.restype = (ptr, ptr, ptr, ct.c_char_p), ct.c_bool
        self.instance_method = lib.class_getInstanceMethod
        self.instance_method.argtypes, self.instance_method.restype = (ptr, ptr), ptr
        self.superclass = lib.class_getSuperclass
        self.superclass.argtypes, self.superclass.restype = (ptr,), ptr
        self.implementation = lib.class_getMethodImplementation
        self.implementation.argtypes, self.implementation.restype = (ptr, ptr), ptr
        self.address = ct.cast(lib.objc_msgSend, ptr).value
        self.selectors, self.functions = {}, {}

    def selector(self, name):
        if name not in self.selectors:
            self.selectors[name] = self.lib.sel_registerName(name)
        return self.selectors[name]

    def send(self, receiver, name, result=ct.c_void_p, *args):
        # Explicit signatures are required for nonvariadic objc_msgSend on arm64.
        types = tuple(type(arg) for arg in args)
        key = (result, types)
        if key not in self.functions:
            self.functions[key] = ct.CFUNCTYPE(result, ct.c_void_p, ct.c_void_p, *types)(self.address)
        return self.functions[key](receiver, self.selector(name), *args)

    def string(self, text):
        return self.send(self.cls(b'NSString'), b'stringWithUTF8String:', ct.c_void_p, ct.c_char_p(text))

    def text(self, string):
        value = self.send(string, b'UTF8String', ct.c_char_p) if string else None
        return os.fsdecode(value) if value else ''

    def elements(self, array):
        if array:
            count = self.send(array, b'count', ct.c_ulong)
            for i in range(count):
                yield self.send(array, b'objectAtIndex:', ct.c_void_p, ct.c_ulong(i))

    def is_kind(self, instance, cls):
        return bool(instance and cls and self.send(instance, b'isKindOfClass:', ct.c_bool, ct.c_void_p(cls)))


def _cocoa_drag_types(objc):
    strings = (ct.c_void_p * len(_COCOA_FILE_TYPES))(*(objc.string(kind) for kind in _COCOA_FILE_TYPES))
    return objc.send(objc.cls(b'NSArray'), b'arrayWithObjects:count:', ct.c_void_p,
                     ct.cast(strings, ct.c_void_p), ct.c_ulong(len(strings)))


def _cocoa_drop_paths(objc, pasteboard):
    paths = []
    file_urls = ct.c_void_p(objc.string(_COCOA_FILE_TYPES[0]))
    url_class = objc.cls(b'NSURL')
    for item in objc.elements(objc.send(pasteboard, b'pasteboardItems')):
        string = objc.send(item, b'stringForType:', ct.c_void_p, file_urls)
        if not string:
            continue
        url = objc.send(url_class, b'URLWithString:', ct.c_void_p, ct.c_void_p(string))
        file_url = objc.send(url, b'filePathURL')
        path = objc.text(objc.send(file_url, b'path'))
        if path:
            paths.append(Path(path))
    if paths:
        return paths

    filenames = ct.c_void_p(objc.string(_COCOA_FILE_TYPES[1]))
    names = objc.send(pasteboard, b'propertyListForType:', ct.c_void_p, filenames)
    if objc.is_kind(names, objc.cls(b'NSArray')):
        string_class = objc.cls(b'NSString')
        for name in objc.elements(names):
            if objc.is_kind(name, string_class):
                path = objc.text(name)
                if path:
                    paths.append(Path(path))
    return paths


def _cocoa_screen_point(window, point):
    top = window.winfo_toplevel()
    return round(top.winfo_rootx() + point.x), round(top.winfo_rooty() + top.winfo_height() - point.y)


def _cocoa_content_view(objc, top, current):
    app = objc.send(objc.cls(b'NSApplication'), b'sharedApplication')
    tk_view = objc.cls(b'TKContentView')
    if not app or not tk_view:
        return None
    title, main = top.title(), objc.send(app, b'mainWindow')
    matches, ordinary = {}, {}
    for ns_window in objc.elements(objc.send(app, b'windows')):
        if not objc.send(ns_window, b'isVisible', ct.c_bool):
            continue
        view = objc.send(ns_window, b'contentView')
        if view != current and view in _LIVE_COCOA_TARGETS:
            continue
        if not objc.is_kind(view, tk_view):
            continue
        if objc.text(objc.send(ns_window, b'title')) == title:
            matches[ns_window] = view
        if objc.send(ns_window, b'level', ct.c_long) == 0:
            ordinary[ns_window] = view
    if matches:
        if current in matches.values():
            return current
        return matches.get(main) or next(iter(matches.values()))
    if current in ordinary.values():
        return current
    if main in ordinary:
        return ordinary[main]
    return next(iter(ordinary.values())) if len(ordinary) == 1 else None


def _install_cocoa_methods(objc, cls):
    global _COCOA_ACTIVE, _COCOA_METHODS

    def route(method, result, default):
        @ct.CFUNCTYPE(result, ct.c_void_p, ct.c_void_p, ct.c_void_p)
        def callback(view, selector, sender):
            if not _COCOA_ACTIVE:
                return default
            target = _LIVE_COCOA_TARGETS.get(view)
            if target is not None:
                try:
                    return getattr(target, method)(sender)
                except Exception:
                    pass  # A Python error must never leave an undefined native return value.
            return default

        return callback

    if not _COCOA_METHODS:
        _COCOA_METHODS = (
            (b'draggingEntered:', b'Q@:@', route('entered', ct.c_ulong, 0)),
            (b'draggingUpdated:', b'Q@:@', route('updated', ct.c_ulong, 0)),
            (b'draggingExited:', b'v@:@', route('exited', None, None)),
            (b'prepareForDragOperation:', b'B@:@', route('prepare', ct.c_bool, False)),
            (b'performDragOperation:', b'B@:@', route('perform', ct.c_bool, False)),
        )
    missing = []
    superclass = objc.superclass(cls)
    for name, signature, callback in _COCOA_METHODS:
        selector = objc.selector(name)
        address = ct.cast(callback, ct.c_void_p).value
        method = objc.instance_method(cls, selector)
        if method:
            if objc.implementation(cls, selector) == address:
                continue
            if not superclass or method != objc.instance_method(superclass, selector):
                return False
        missing.append((selector, address, signature))
    for selector, address, signature in missing:
        objc.add_method(cls, selector, address, signature)
        if objc.implementation(cls, selector) != address:
            return False
    _COCOA_ACTIVE = True
    return True


class _CocoaDropTarget:
    def __init__(self, top, objc, schedule_drag, schedule_drop):
        self.top, self.objc = top, objc
        self.schedule_drag, self.schedule_drop = schedule_drag, schedule_drop
        self.view, self.has_files = None, False

    def attach(self):
        objc = self.objc
        view = _cocoa_content_view(objc, self.top, self.view)
        if not view or view == self.view or not _install_cocoa_methods(objc, objc.send(view, b'class')):
            return
        self.detach()
        objc.send(view, b'retain')  # Keep the view valid through Tk's destroy event and unregister.
        try:
            objc.send(view, b'registerForDraggedTypes:', None, ct.c_void_p(_cocoa_drag_types(objc)))
        except Exception:
            objc.send(view, b'release', None)
            raise
        self.view = view
        _LIVE_COCOA_TARGETS[view] = self

    def detach(self):
        view, self.view = self.view, None
        if view:
            if _LIVE_COCOA_TARGETS.get(view) is self:
                _LIVE_COCOA_TARGETS.pop(view)
                with suppress(OSError, ValueError, ct.ArgumentError):
                    self.objc.send(view, b'unregisterDraggedTypes', None)
            self.objc.send(view, b'release', None)
        self.has_files = False

    def entered(self, sender):
        objc = self.objc
        pasteboard = objc.send(sender, b'draggingPasteboard')
        self.has_files = bool(objc.send(pasteboard, b'availableTypeFromArray:', ct.c_void_p,
                                        ct.c_void_p(_cocoa_drag_types(objc))))
        return self.updated(sender)

    def updated(self, sender):
        if not self.has_files:
            return 0
        point = self.objc.send(sender, b'draggingLocation', _NSPoint)
        self.schedule_drag(True, *_cocoa_screen_point(self.top, point))
        return 1

    def exited(self, sender):
        self.has_files = False
        self.schedule_drag(False, None, None)

    def prepare(self, sender):
        return True

    def perform(self, sender):
        self.has_files = False
        pasteboard = self.objc.send(sender, b'draggingPasteboard')
        paths = _cocoa_drop_paths(self.objc, pasteboard)
        point = self.objc.send(sender, b'draggingLocation', _NSPoint)
        self.schedule_drop(paths, *_cocoa_screen_point(self.top, point))
        return bool(paths)


def _enable_macos_cocoa(window, on_drop, on_drag_state):
    if window.tk.call('tk', 'windowingsystem') != 'aqua':
        return None
    try:
        objc = _ObjC()
    except (AttributeError, OSError):
        return None
    top = window.winfo_toplevel()
    schedule_drag, schedule_drop, stop = _queued_file_drop(top, on_drop, on_drag_state)
    target = _CocoaDropTarget(top, objc, schedule_drag, schedule_drop)
    job = None

    def attach():
        nonlocal job
        job = None
        with suppress(tk.TclError, OSError, ValueError, ct.ArgumentError):
            if top.winfo_ismapped():
                target.attach()

    def mapped(path):
        nonlocal job
        if path == str(top) and job is None:
            job = top.after_idle(attach)

    unbind_map = _bind_tcl(top, '<Map>', mapped, '%W')
    if top.winfo_ismapped():
        mapped(str(top))

    def cleanup():
        unbind_map()
        if job is not None:
            with suppress(tk.TclError):
                top.after_cancel(job)
        stop()
        target.detach()

    return cleanup


def _enable_macos(window, on_drop, on_drag_state):
    close_documents = _enable_macos_open_document(window, on_drop)
    close_window = _enable_tkdnd(window, on_drop, on_drag_state)
    if close_window is None:
        close_window = _enable_macos_cocoa(window, on_drop, on_drag_state)

    def cleanup():
        try:
            if close_window is not None:
                close_window()
        finally:
            close_documents()

    return cleanup


class _FormatEtc(ct.Structure):
    _fields_ = [('cfFormat', win.WORD), ('ptd', ct.c_void_p), ('dwAspect', win.DWORD),
                ('lindex', win.LONG), ('tymed', win.DWORD)]


class _StgMedium(ct.Structure):
    _fields_ = [('tymed', win.DWORD), ('hGlobal', win.HGLOBAL), ('pUnkForRelease', ct.c_void_p)]


def _screen_point(point):
    # Windows passes the eight-byte POINTL by value in the IDropTarget ABI.
    return ct.c_int32(point & 0xFFFFFFFF).value, ct.c_int32(point >> 32).value


class _OleDropTarget:
    def __init__(self, handle, ole32, read_paths, schedule_drag, schedule_drop):
        self.handle, self.ole32 = handle, ole32
        self.read_paths, self.schedule_drag, self.schedule_drop = read_paths, schedule_drag, schedule_drop
        self.active, self.has_files = True, False
        self.format = _FormatEtc(15, None, 1, -1, 1)  # CF_HDROP, DVASPECT_CONTENT, TYMED_HGLOBAL
        self.references = 1

        function = ct.WINFUNCTYPE
        hresult, ptr, dword = ct.c_long, ct.c_void_p, win.DWORD
        effect = ct.POINTER(dword)
        query = function(hresult, ptr, ptr, ct.POINTER(ptr))
        ref = function(win.ULONG, ptr)
        enter_drop = function(hresult, ptr, ptr, dword, ct.c_uint64, effect)
        over = function(hresult, ptr, dword, ct.c_uint64, effect)
        leave = function(hresult, ptr)
        self.query_data = function(hresult, ptr, ct.POINTER(_FormatEtc))
        self.get_data = function(hresult, ptr, ct.POINTER(_FormatEtc), ct.POINTER(_StgMedium))

        class VTable(ct.Structure):
            _fields_ = [('QueryInterface', query), ('AddRef', ref), ('Release', ref),
                        ('DragEnter', enter_drop), ('DragOver', over), ('DragLeave', leave), ('Drop', enter_drop)]

        class Interface(ct.Structure):
            _fields_ = [('lpVtbl', ct.POINTER(VTable))]

        self._callbacks = (query(self.query_interface), ref(self.add_ref), ref(self.release), enter_drop(self.drag_enter),
                           over(self.drag_over), leave(self.drag_leave), enter_drop(self.drop))
        self._table = VTable(*self._callbacks)
        self.interface = Interface(ct.pointer(self._table))
        self.address = ct.addressof(self.interface)
        _LIVE_DROP_TARGETS[self.address] = self  # COM can retain the interface past RevokeDragDrop.

    def query_interface(self, this, iid, out):
        if not out:
            return -2147467261  # E_POINTER
        out[0] = None
        if not iid or ct.string_at(iid, 16) not in _SUPPORTED_IIDS:
            return -2147467262  # E_NOINTERFACE
        out[0] = this
        self.add_ref(this)
        return 0

    def add_ref(self, this):
        self.references += 1
        return self.references

    def release(self, this):
        self.references -= 1
        if not self.references:
            _LIVE_DROP_TARGETS.pop(self.address, None)
        return self.references

    @staticmethod
    def data_method(data, slot, prototype):
        table = ct.cast(data, ct.POINTER(ct.POINTER(ct.c_void_p)))[0]
        return prototype(table[slot])

    def drag_enter(self, this, data, keys, point, effect):
        self.has_files = False
        if self.active and data:
            with suppress(Exception):
                self.has_files = self.data_method(data, 5, self.query_data)(data, ct.byref(self.format)) == 0
        return self.drag_over(this, keys, point, effect)

    def drag_over(self, this, keys, point, effect):
        try:
            if effect:
                effect[0] = 0  # DROPEFFECT_NONE
            if self.active and self.has_files:
                self.schedule_drag(True, *_screen_point(point))
                if effect:
                    effect[0] = 1  # DROPEFFECT_COPY
        except Exception:
            return -2147467259  # E_FAIL
        return 0

    def drag_leave(self, this):
        self.has_files = False
        if self.active:
            with suppress(Exception):
                self.schedule_drag(False, None, None)
        return 0

    def drop(self, this, data, keys, point, effect):
        try:
            self.has_files = False
            if effect:
                effect[0] = 0
            if not self.active:
                return 0
            paths = []
            if data:
                with suppress(OSError, ValueError, ct.ArgumentError):
                    stg = _StgMedium()
                    get = self.data_method(data, 3, self.get_data)
                    if get(data, ct.byref(self.format), ct.byref(stg)) == 0:
                        try:
                            if stg.tymed == 1 and stg.hGlobal:
                                paths = self.read_paths(stg.hGlobal)
                        finally:
                            self.ole32.ReleaseStgMedium(ct.byref(stg))
            self.schedule_drop(paths, *_screen_point(point))
            if effect:
                effect[0] = int(bool(paths))
        except Exception:
            return -2147467259  # E_FAIL
        return 0

    def close(self):
        self.active = False
        self.ole32.RevokeDragDrop(self.handle)
        self.ole32.OleUninitialize()
        self.release(None)


def _register_ole_target(handle, read_paths, schedule_drag, schedule_drop):
    try:
        ole32 = ct.WinDLL('ole32')
        ole32.OleInitialize.argtypes, ole32.OleInitialize.restype = (ct.c_void_p,), ct.c_long
        ole32.OleUninitialize.argtypes, ole32.OleUninitialize.restype = (), None
        ole32.RegisterDragDrop.argtypes, ole32.RegisterDragDrop.restype = (win.HWND, ct.c_void_p), ct.c_long
        ole32.RevokeDragDrop.argtypes, ole32.RevokeDragDrop.restype = (win.HWND,), ct.c_long
        ole32.ReleaseStgMedium.argtypes, ole32.ReleaseStgMedium.restype = (ct.POINTER(_StgMedium),), None
        if ole32.OleInitialize(None) < 0:
            return None
    except (AttributeError, OSError):
        return None

    target, registered = None, False
    try:
        target = _OleDropTarget(handle, ole32, read_paths, schedule_drag, schedule_drop)
        registered = ole32.RegisterDragDrop(handle, ct.byref(target.interface)) == 0
        if registered:
            return target
    except OSError:
        pass
    finally:
        if not registered:
            if target is not None:
                target.release(None)
            ole32.OleUninitialize()
    return None


def _enable_win32(window, on_drop, on_drag_state):
    user32 = ct.WinDLL('user32', use_last_error=True)
    shell32 = ct.WinDLL('shell32')
    pointer = ct.c_ssize_t
    hwnd, uint, wparam, lparam = win.HWND, win.UINT, win.WPARAM, win.LPARAM
    wndproc = ct.WINFUNCTYPE(pointer, hwnd, uint, wparam, lparam)
    suffix = 'LongPtrW' if ct.sizeof(pointer) == 8 else 'LongW'
    get_proc = getattr(user32, 'GetWindow' + suffix)
    set_proc = getattr(user32, 'SetWindow' + suffix)
    get_proc.argtypes, get_proc.restype = (hwnd, ct.c_int), pointer
    set_proc.argtypes, set_proc.restype = (hwnd, ct.c_int, pointer), pointer
    user32.GetParent.argtypes, user32.GetParent.restype = (hwnd,), hwnd
    user32.IsWindow.argtypes, user32.IsWindow.restype = (hwnd,), win.BOOL
    user32.CallWindowProcW.argtypes = (ct.c_void_p, hwnd, uint, wparam, lparam)
    user32.CallWindowProcW.restype = pointer
    user32.ClientToScreen.argtypes, user32.ClientToScreen.restype = (hwnd, ct.POINTER(win.POINT)), win.BOOL
    shell32.DragAcceptFiles.argtypes, shell32.DragAcceptFiles.restype = (hwnd, win.BOOL), None
    shell32.DragQueryFileW.argtypes = (win.HANDLE, uint, win.LPWSTR, uint)
    shell32.DragQueryFileW.restype = uint
    shell32.DragQueryPoint.argtypes, shell32.DragQueryPoint.restype = (win.HANDLE, ct.POINTER(win.POINT)), win.BOOL
    shell32.DragFinish.argtypes, shell32.DragFinish.restype = (win.HANDLE,), None
    gwlp_wndproc = -4
    schedule_drag, schedule_drop, stop = _queued_file_drop(window, on_drop, on_drag_state)
    enabled = True
    current_handle, detach = None, None

    def read_paths(hdrop):
        paths = []
        for i in range(shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)):
            length = shell32.DragQueryFileW(hdrop, i, None, 0)
            name = ct.create_unicode_buffer(length + 1)
            if shell32.DragQueryFileW(hdrop, i, name, len(name)):
                paths.append(Path(name.value))
        return paths

    def subclass(handle):
        if handle in _LIVE_WNDPROCS:
            return None  # An outer subclass can still be forwarding to a retired callback.
        accepting = True

        @wndproc
        def procedure(window_handle, message, wp, lp):
            if message != _WM_DROPFILES:
                try:
                    return user32.CallWindowProcW(original, window_handle, message, wp, lp)
                finally:
                    if message == _WM_NCDESTROY:
                        _LIVE_WNDPROCS.pop(handle, None)
            try:
                if accepting and enabled:
                    paths = read_paths(wp)
                    point = win.POINT()
                    coords = (None, None)
                    if shell32.DragQueryPoint(wp, ct.byref(point)) and user32.ClientToScreen(handle, ct.byref(point)):
                        coords = point.x, point.y
                    schedule_drop(paths, *coords)
            finally:
                shell32.DragFinish(wp)
            return 0

        address = ct.cast(procedure, ct.c_void_p).value
        original = set_proc(handle, gwlp_wndproc, address)
        if not original:
            return None
        _LIVE_WNDPROCS[handle] = window._file_drop_wndproc = procedure
        shell32.DragAcceptFiles(handle, True)

        def restore():
            nonlocal accepting
            accepting = False
            if user32.IsWindow(handle):
                shell32.DragAcceptFiles(handle, False)
                if get_proc(handle, gwlp_wndproc) != pointer(address).value or not set_proc(handle, gwlp_wndproc, original):
                    return  # Keep the callback alive in the subclass chain until WM_NCDESTROY.
            _LIVE_WNDPROCS.pop(handle, None)
            if getattr(window, '_file_drop_wndproc', None) is procedure:
                del window._file_drop_wndproc

        return restore

    def attach(handle):
        with suppress(AttributeError, OSError):
            allow = user32.ChangeWindowMessageFilterEx
            allow.argtypes, allow.restype = (hwnd, uint, win.DWORD, ct.c_void_p), win.BOOL
            for message in (_WM_DROPFILES, 0x004A, 0x0049):  # WM_COPYDATA, WM_COPYGLOBALDATA
                allow(handle, message, 1, None)
        restore = subclass(handle)
        target = _register_ole_target(handle, read_paths, schedule_drag, schedule_drop)
        if target is not None:
            window._file_drop_ole_target = target

        def teardown():
            if target is not None:
                target.close()
                del window._file_drop_ole_target
            if restore is not None:
                restore()

        return teardown

    def mapped(path):
        nonlocal current_handle, detach
        if not enabled or path != str(window):
            return
        inner = window.winfo_id()
        handle = user32.GetParent(inner) or inner
        if current_handle != handle:
            if detach is not None:
                detach()
            current_handle, detach = handle, attach(handle)

    window.update_idletasks()
    mapped(str(window))
    unbind_map = _bind_tcl(window, '<Map>', mapped, '%W')

    def cleanup():
        nonlocal enabled
        enabled = False
        stop()
        unbind_map()
        if detach is not None:
            detach()

    return cleanup

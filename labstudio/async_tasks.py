"""Run cancellable background work and deliver its callbacks on the Tk thread."""
import tkinter as tk
from contextlib import suppress
from queue import Empty, Queue
from threading import Event, Thread


def _bind_tcl(widget, sequence, callback, substitution):
    command = widget.register(callback)
    script = f'{command} {substitution}'
    widget.bind(sequence, '+' + script)

    def unbind():
        # Older Tkinter versions can remove every handler when unbinding a single callback.
        with suppress(tk.TclError):
            lines = widget.bind(sequence).splitlines()
            widget.bind(sequence, '\n'.join(line for line in lines if line != script))
        with suppress(tk.TclError):
            widget.deletecommand(command)

    return unbind


class CancelToken:
    def __init__(self, report=None):
        self._event = Event()
        self._report = report

    @property
    def cancelled(self):
        return self._event.is_set()

    def cancel(self):
        self._event.set()

    def progress(self, value, message=''):
        if self._report is not None and not self.cancelled:
            self._report(value, message)


class TaskRunner:
    """Create, submit and close on the Tk thread. Workers take a CancelToken first."""

    def __init__(self, root: tk.Misc):
        self._root = root
        self._tasks = {}
        self._after_id = None
        self._polling = self._closed = False
        self._unbind_destroy = _bind_tcl(root, '<Destroy>', self._on_destroy, '%W')

    def run(self, fn, *args, on_result=None, on_error=None, on_progress=None, key='default') -> CancelToken:
        """Call fn(token, *args). Progress receives (value, message) and errors receive the exception."""
        if self._closed:
            raise RuntimeError('TaskRunner is closed')
        previous = self._tasks.get(key)
        events = Queue()

        def progress(value, message):
            events.put(('progress', (value, message)))

        token = CancelToken(progress if on_progress is not None else None)

        def work():
            try:
                outcome = ('result', (fn(token, *args),))
            except BaseException as error:
                outcome = ('error', (error,))
            if not token.cancelled:
                events.put(outcome)

        Thread(target=work, name='labstudio-task', daemon=True).start()
        if previous is not None:
            previous[0].cancel()
        self._tasks[key] = token, events, {'progress': on_progress, 'result': on_result, 'error': on_error}
        self._schedule()
        return token

    def _schedule(self):
        if self._tasks and self._after_id is None and not self._polling:
            self._after_id = self._root.after(40, self._poll)

    def _poll(self):
        self._after_id = None
        self._polling = True
        try:
            for key, task in tuple(self._tasks.items()):
                token, events, callbacks = task
                # Limit progress deliveries so other tasks and Tk events get time to run.
                for _ in range(min(events.qsize(), 128)):
                    if self._tasks.get(key) is not task or token.cancelled:
                        break
                    try:
                        kind, values = events.get_nowait()
                    except Empty:
                        break
                    if kind != 'progress':
                        self._tasks.pop(key)
                    callback = callbacks[kind]
                    if callback is not None:
                        callback(*values)
                if token.cancelled and self._tasks.get(key) is task:
                    self._tasks.pop(key)
        finally:
            self._polling = False
            self._schedule()

    def cancel(self, key=None):
        """Suppress callbacks and signal the worker. With no key, cancel all tasks."""
        if key is None:
            for token, _, _ in self._tasks.values():
                token.cancel()
            self._tasks.clear()
        else:
            task = self._tasks.pop(key, None)
            if task is not None:
                task[0].cancel()
        if not self._tasks and self._after_id is not None:
            try:
                self._root.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.cancel()
        self._unbind_destroy()

    def _on_destroy(self, path):
        if path == str(self._root):
            self.close()

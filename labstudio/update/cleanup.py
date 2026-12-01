"""Remove successful update transactions and abandoned staging files (adapted from XRD Plotter)."""
import json
import re
import shutil
import sys
import time
from pathlib import Path
from threading import Thread

from . import updater


def remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def cleanup(directory, target, base=None):
    """Keep recovery files unless the ready signal, the success result and every path agree."""
    directory, target = Path(directory), Path(target).resolve()
    base = Path(base or updater.data_directory() / 'updates').resolve()
    if directory.is_symlink() or directory.resolve().parent != base or not re.fullmatch(r'[0-9a-f]{32}', directory.name):
        return False
    directory = directory.resolve()
    try:
        job = json.loads((directory / 'job.json').read_text(encoding='utf-8'))
        result_file = directory / 'result.json'
        result = json.loads(result_file.read_text(encoding='utf-8'))
        if result.get('success') is not True or not target.exists() or Path(job['target']).resolve() != target:
            return False
        health = directory / 'new-app-ready'
        if Path(job['health']).resolve() != health or health.read_text() != 'ready':
            return False
        if time.time() - result_file.stat().st_mtime < 2:
            return False
        helper_pid = result.get('helper_pid')
        if helper_pid:
            from .installer import process_alive
            if process_alive(int(helper_pid)):
                return False
        backup = Path(result['backup'])
        expected = re.escape(target.stem) + r'\.previous-[0-9a-f]{8}' + re.escape(target.suffix)
        if backup.is_symlink() or backup.resolve().parent != target.parent or not re.fullmatch(expected, backup.name):
            return False
        remove(backup)
        metadata = {'job.json', 'result.json', 'new-app-ready'}  # removed last, after the bulky files
        for child in directory.iterdir():
            if child.name not in metadata:
                if not child.is_symlink() and child.resolve().parent != directory:
                    return False
                remove(child)
        for name in metadata:
            (directory / name).unlink(missing_ok=True)
        directory.rmdir()
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _is_ours(directory, target):
    """Only keep retrying for transactions that installed this app; other leftovers are not our business."""
    try:
        job = json.loads((Path(directory) / 'job.json').read_text(encoding='utf-8'))
        return Path(job['target']).resolve() == Path(target).resolve()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _cleanup_staged(target):
    pattern = re.compile(r'\.labstudio-update-[0-9a-f]{32}' + re.escape(target.suffix))
    cutoff = time.time() - 24 * 60 * 60
    for stage in target.parent.glob(f'.labstudio-update-*{target.suffix}'):
        try:
            if pattern.fullmatch(stage.name):
                info = stage.lstat()
                # The copy may preserve a release timestamp older than this transaction.
                if max(info.st_mtime, info.st_ctime) < cutoff:
                    remove(stage)
        except OSError:
            pass


def schedule():
    """Retry while the helper exits; later launches also finish interrupted cleanups."""
    if not getattr(sys, 'frozen', False):
        return

    def worker():
        try:
            target = updater.installed_target()
            _cleanup_staged(target)
            # Our own transactions, and those of XRD Plotter's installer after it migrated to this app.
            bases = [updater.data_directory() / 'updates', updater.legacy_xrd_directory() / 'updates']
            for _ in range(15):
                pending = False
                for base in bases:
                    if not base.is_dir():
                        continue
                    for directory in list(base.iterdir()):
                        if directory.is_dir() and re.fullmatch(r'[0-9a-f]{32}', directory.name) and \
                                not cleanup(directory, target, base):
                            pending = pending or _is_ours(directory, target)
                if not pending:
                    return
                time.sleep(2)
        except (OSError, ValueError):
            pass
    Thread(target=worker, daemon=True, name='labstudio-update-cleanup').start()

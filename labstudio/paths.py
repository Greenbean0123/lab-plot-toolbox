"""Where the toolbox keeps preferences and startup data (never inside the program folder)."""
import codecs
import hashlib
import json
import os
import sys
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

APP_NAME = '科研绘图工具箱'
APP_VERSION = '0.1.8'
PROJECT_DIR = Path(__file__).resolve().parent.parent
ASSETS = Path(__file__).resolve().parent / 'assets'
DEMO_DATA = PROJECT_DIR / 'demo-data'


def local_root():
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support'
    return Path(os.environ.get('LOCALAPPDATA', Path.home()))


def data_directory():
    override = os.environ.get('LABSTUDIO_DATA_DIR')  # used by the self-test
    return Path(override) if override else local_root() / 'LabPlotStudio'


def legacy_xrd_directory():
    """Data folder of the standalone XRD Plotter, reused so existing startup data keeps loading."""
    return local_root() / 'XRD Plotter'


def decode_text(raw, *, complete=True):
    """Decode exported tabular text, including an incomplete prefix for format detection."""
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return codecs.getincrementaldecoder('utf-16')().decode(raw, final=complete)
    for encoding in ('utf-8-sig', 'gb18030', 'cp1252'):
        try:
            return codecs.getincrementaldecoder(encoding)().decode(raw, final=complete)
        except UnicodeError:
            continue
    return raw.decode('latin-1')


def file_digest(path):
    digest = hashlib.blake2b(digest_size=16)
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(256 * 1024), b''):
            digest.update(block)
    return digest.digest()


def _open_private(path, _flags):
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)


def _unique_output(directory, prefix):
    # tempfile can retry an ACL denial on Windows. Exclusive open only retries a name collision.
    for attempt in range(3):
        temporary = directory / f'{prefix}{uuid.uuid4().hex}'
        try:
            return temporary, open(temporary, 'xb', opener=_open_private)
        except FileExistsError:
            if attempt == 2:
                raise


def probe_writable_dir(directory: Path) -> None:
    temporary, stream = _unique_output(Path(directory), '.labstudio-probe-')
    try:
        stream.close()
    finally:
        temporary.unlink()


@contextmanager
def atomic_output(path):
    """Give a writer a binary stream and replace its destination after a successful write."""
    path = Path(path)
    temporary, stream = _unique_output(path.parent, '.labstudio-write-')
    try:
        with stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        with suppress(OSError):
            temporary.unlink()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    with atomic_output(path) as stream:
        stream.write(data)


def atomic_write_text(path: Path, text: str, encoding: str = 'utf-8', *, newline='') -> None:
    if newline and newline != '\n':
        text = text.replace('\n', newline)
    atomic_write_bytes(path, text.encode(encoding))


def write_json_atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2))


class Preferences:
    """Small JSON settings file; failures to save never interrupt work."""

    def __init__(self):
        self.path = data_directory() / 'preferences.json'
        try:
            self.values = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(self.values, dict):
                self.values = {}
        except (OSError, ValueError):
            self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value
        try:
            write_json_atomic(self.path, self.values)
        except OSError:
            pass

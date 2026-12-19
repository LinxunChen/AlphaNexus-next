"""Content-bound projections of immutable evidence; page requests never write.

Only an explicit deployment builder may populate this cache. Missing, changed,
or damaged entries fall back to the original calculation. Live decisions and
time-dependent observations must never be stored here.
"""
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = (ROOT / 'data/runtime.sqlite').resolve().parent / 'local-artifacts/web-read-projections'
_BUILD = ContextVar('artifact_projection_builder', default=False)


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def key(kind, inputs, files):
    bindings = {name: _sha((Path(__file__).parent / name).read_bytes())
                for name in set(files) | {'artifact_read_cache.py'}}
    libraries: dict[str, str | None] = {}
    for name in ('numpy', 'pandas', 'scipy', 'scikit-learn'):
        try:
            libraries[name] = version(name)
        except PackageNotFoundError:
            libraries[name] = None
    return _sha(_encoded(dict(kind=kind, inputs=inputs, code=bindings,
                             python=sys.version, libraries=libraries)))


def read(identity):
    from .web_read_cache import _ACTIVE
    if _ACTIVE.get() is None or _BUILD.get():
        return None
    try:
        saved = json.loads((DIRECTORY / (identity + '.json')).read_text())
        if saved['key'] == identity and saved['sha256'] == _sha(_encoded(saved['result'])):
            return saved['result']
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def record(identity, result):
    if not _BUILD.get():
        return
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    target = DIRECTORY / (identity + '.json')
    encoded = _encoded(dict(key=identity, sha256=_sha(_encoded(result)), result=result))
    temporary = target.with_suffix('.' + str(os.getpid()) + '.tmp')
    try:
        temporary.write_bytes(encoded)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def build_projections():
    """Explicit release maintenance only; force real verification before saving."""
    token = _BUILD.set(True)
    try:
        yield
    finally:
        _BUILD.reset(token)

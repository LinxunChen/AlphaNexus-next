"""Fail closed when research tries to access the legacy checkout."""

import os
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
LEGACY = ROOT.parent / "AlphaNexus"
_DENIED = Path(str(LEGACY).casefold())
_installed = False


def _denied(path):
    # Compare entire components on case-insensitive volumes. Never resolve
    # the forbidden directory just to open an unrelated file.
    return Path(os.path.normpath(path).casefold()).is_relative_to(_DENIED)


def check_path(value, *, cwd=None, sqlite=False):
    if not isinstance(value, (str, bytes, os.PathLike)):
        return
    raw = os.fsdecode(value)
    if sqlite and raw.startswith("file:"):
        raw = unquote(urlsplit(raw).path)
    path = Path(raw)
    if cwd is not None and not path.is_absolute():
        path = Path(os.fsdecode(cwd)) / path
    path = path.absolute()
    if _denied(path) or _denied(path.resolve()):
        raise PermissionError("legacy project access forbidden by research boundary")


def install():
    global _installed
    if _installed:
        return

    def audit(event, args):
        if event in {"open", "os.listdir", "os.scandir", "sqlite3.connect", "os.chdir"} and args:
            check_path(args[0], sqlite=event == "sqlite3.connect")
        elif event == "subprocess.Popen":
            executable, argv, cwd, _ = args
            check_path(cwd)
            check_path(executable, cwd=cwd)
            for value in argv if isinstance(argv, (tuple, list)) else [argv]:
                raw = os.fsdecode(value)
                check_path(raw.split("=", 1)[-1] if raw.startswith("--") else raw, cwd=cwd)

    sys.addaudithook(audit)
    _installed = True

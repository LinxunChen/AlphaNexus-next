"""Resolve retained data evidence for both checkouts and isolated service releases."""
from pathlib import Path


def project_relative(path, root):
    """Code/config remain inside the checkout; only retained production data may live separately."""
    path, root = Path(path).resolve(), Path(root).resolve()
    if path.is_relative_to(root):
        return path.relative_to(root)
    data = root / 'data'
    anchor = data / 'model-bundles'
    primary = data / 'runtime.sqlite'
    if anchor.is_symlink() and primary.is_symlink():
        storage = anchor.resolve().parent
        if primary.resolve() == storage / 'runtime.sqlite' and path.is_relative_to(storage):
            return Path('data') / path.relative_to(storage)
    raise ValueError('evidence outside the release and its data directory')


def in_project(path, root):
    try:
        project_relative(path, root)
        return True
    except ValueError:
        return False

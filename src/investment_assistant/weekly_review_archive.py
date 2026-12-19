"""Store weekly review evidence and retain three directly readable reports."""
import fcntl
import hashlib
import json
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

from .artifact_store import ObjectStore, sha, write_json

KEEP = 3
SCHEMA = 'artifact-file-archive-v1'


def review_folder(root, name):
    folder = root / name
    if folder.is_symlink():
        raise ValueError(f'review directory cannot be a symbolic link: {name}')
    return folder


def receipt_path(root, week):
    current = review_folder(root, 'receipts') / (week + '.json')
    legacy = root / current.name
    if current.is_symlink() or legacy.is_symlink() or (current.exists() and legacy.exists()):
        raise ValueError(f'ambiguous weekly receipt: {week}')
    return legacy if legacy.exists() else current


def review_path(root, value):
    path = Path(value)
    reports = review_folder(root, 'reports')
    if path.parent not in (root, reports) or path.suffix != '.md' or path.is_symlink():
        raise ValueError('review body must belong to the reports directory')
    # Existing receipts retain their original absolute path and content hash.
    if path.parent == root and not path.exists():
        path = reports / path.name
    if path.is_symlink():
        raise ValueError('review body cannot be a symbolic link')
    return path


def archive_marker(root, path):
    marker = review_folder(review_folder(root, 'archive'), 'markers') / (path.name + '.archived.json')
    if marker.is_symlink():
        raise ValueError('archive marker cannot be a symbolic link')
    return marker


def read_body(root, path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        value = json.loads(archive_marker(root, path).read_text())
        if (value['schema'] != SCHEMA or value['store'] != '..'
                or value['path'] not in (path.name, f'reports/{path.name}')):
            raise ValueError('review archive marker mismatch') from None
        return ObjectStore(review_folder(root, 'archive')).read(value['object'])


def _closed(path):
    opened = subprocess.run(['lsof', '-nP', '-t', str(path)], capture_output=True, text=True, timeout=15)
    if opened.returncode != 1 or opened.stdout or opened.stderr:
        raise ValueError(f'file open or unavailable for archiving: {path.name}')


def _weekly_reports(root):
    receipts = review_folder(root, 'receipts')
    weeks = {path.stem for folder in (receipts, root) for path in folder.glob('????-??-??.json')}
    rows = []
    anchors = {}
    for week in sorted(weeks, reverse=True):
        receipt = receipt_path(root, week)
        raw = receipt.read_bytes()
        saved = json.loads(raw)
        if date.fromisoformat(week).isoformat() != week or saved['mode'] != 'report-review-only' or saved['week'] != week:
            raise ValueError(f'invalid weekly receipt: {receipt.name}')
        rows.append((week, review_path(root, saved['review_path']), saved['review_sha256']))
        anchors[receipt] = hashlib.sha256(raw).hexdigest()
    return rows, anchors


def verify_retention(directory):
    """Read back the report directory and verify archived bytes against the original receipts."""
    root = directory.resolve()
    rows, _ = _weekly_reports(root)
    reports, archived = {}, {}
    keep, older = rows[:KEEP], rows[KEEP:]
    # Only receipts own weekly bodies. Other reports may have permanent links here.
    if len({path for _, path, _ in rows}) != len(rows):
        raise ValueError('weekly receipts share a report body')
    for week, body, expected in keep:
        if not body.is_file() or sha(body) != expected:
            raise ValueError(f'review body fingerprint changed: {body.name}')
        reports[week] = str(body)
    for week, body, expected in older:
        if body.exists() or hashlib.sha256(read_body(root, body)).hexdigest() != expected:
            raise ValueError(f'old report still present or archive fingerprint changed: {body.name}')
        archived[week] = str(archive_marker(root, body))
    return {'reports': reports, 'archived': archived}


def archive_old_reviews(directory):
    root = directory.resolve()
    if not root.exists():
        return {'kept_weeks': [], 'archived': []}
    operations = review_folder(root, 'operations')
    operations.mkdir(exist_ok=True)
    with (operations / '.archive.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows, anchors = _weekly_reports(root)
        keep, older = rows[:KEEP], rows[KEEP:]
        result: dict = {'kept_weeks': [week for week, _, _ in keep], 'archived': []}
        kept_bodies = {body for _, body, _ in keep}
        targets = {body: expected for _, body, expected in older if body.is_file() and body not in kept_bodies}
        if not targets:
            return result
        # Bind the whole rotation before releasing any of the full-size bodies.
        for _, body, expected in rows:
            if hashlib.sha256(read_body(root, body)).hexdigest() != expected or (body in kept_bodies and not body.is_file()):
                raise ValueError(f'review body fingerprint changed: {body.name}')
        for body in targets:
            _closed(body)
        archive = review_folder(root, 'archive')
        store = ObjectStore(archive)
        stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')
        ledger = review_folder(archive, 'rotations') / f'rotation-{stamp}.json'
        result.update(ledger=str(ledger),
                      receipt_sha256={str(path.relative_to(root)): digest for path, digest in anchors.items()},
                      planned=[{'body': str(body.relative_to(root)), 'sha256': expected} for body, expected in targets.items()])
        write_json(ledger, result)
        for body, expected in targets.items():
            marker = archive_marker(root, body)
            item = store.put(body)
            if item['sha256'] != expected:
                raise ValueError(f'review body changed during archive: {body.name}')
            value = {'schema': SCHEMA, 'store': '..', 'path': str(body.relative_to(root)), 'object': item}
            if marker.exists():
                if json.loads(marker.read_text()) != value:
                    raise ValueError(f'archive marker changed: {marker.name}')
            else:
                write_json(marker, value)
            if (sha(body) != expected or any(sha(path) != digest for path, digest in anchors.items())
                    or any(sha(path) != digest for _, path, digest in keep)):
                raise ValueError('retained evidence changed during archive')
            _closed(body)
            body.unlink()
            result['archived'].append(str(marker.relative_to(root)))
            write_json(ledger, result)
        return result

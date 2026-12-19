"""Prepare a production release recovery receipt. Code releases reuse a checkpoint.
Database migrations take an exclusive, consistent snapshot and keep two managed
generations. Existing external archives never enter managed rotation.
"""
import argparse
import fcntl
import json
import shutil
import sqlite3
import sys
import uuid
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from investment_assistant.score_promotion_report import ledger_path, verify_ledger
from investment_assistant.ai_observation_store import state_path as ai_state_path
from investment_assistant.artifact_jobs import job
from investment_assistant.artifact_store import ObjectStore, store_root, write_json
from investment_assistant.notification_store import model_routes, state_path as notification_state_path


def sources(db):
    paths = set(model_routes(db).values())
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_factor_registrations'").fetchone():
            paths.update(Path(r[0]) for r in conn.execute("SELECT DISTINCT json_extract(payload,'$.path') FROM score_factor_registrations"))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_model_history'").fetchone():
            paths.update(Path(r[0]) for r in conn.execute("SELECT DISTINCT path FROM observation_model_history"))
    paths.update(p for p in (notification_state_path(db), ai_state_path(db), ledger_path(db)) if p.exists())
    paths = sorted({path.resolve(strict=True) for path in paths})
    if len({path.name for path in paths}) != len(paths):
        raise ValueError('ambiguous ledger filenames')
    return paths


def adopted(directory):
    records = []
    for receipt in json.loads((directory / 'snapshot-receipts.json').read_text()):
        snapshot = Path(receipt['snapshot']['path'])
        marker = json.loads((directory / (snapshot.name + '.archived.json')).read_text())
        if (snapshot.parent != directory or receipt['status'] != 'passed'
                or marker['schema'] != 'artifact-file-archive-v1'
                or marker['object']['sha256'] != receipt['snapshot']['sha256']
                or (ROOT / marker['path']).resolve() != snapshot):
            raise ValueError('checkpoint identity mismatch')
        records.append(dict(source=receipt['source'], object=marker['object'],
                            store=str((directory / marker['store']).resolve())))
    return records


def check_set(records, paths, exercise):
    if sorted(row['source'] for row in records) != [str(p) for p in paths]:
        raise ValueError('checkpoint does not cover current routes')
    for row in records:
        store = ObjectStore(row['store'])
        item = row['object']
        if exercise:
            with job(store_root(paths[0]), 'release-restore-check', item['bytes'], failure_policy='summary') as work:
                restored = work.directory / Path(row['source']).name
                store.restore(item, restored)
                if restored.name == 'score-promotions.sqlite':
                    verify_ledger(restored)
                with closing(sqlite3.connect(restored.as_uri() + '?mode=ro', uri=True)) as c:
                    if c.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                        raise ValueError('recovered SQLite integrity failure')
        else:
            store.verify(item)


def capture(db, paths, folder):
    """All source ledgers are write-locked before any single database is copied."""
    records = []
    with ExitStack() as stack:
        lock = stack.enter_context(Path(str(db) + '.worker.lock').open('a'))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path in paths:
            conn = stack.enter_context(closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)))
            conn.execute('BEGIN IMMEDIATE')
        if sources(db) != paths:
            raise ValueError('route set changed while acquiring writers')
        for path in paths:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as src:
                size = src.execute('pragma page_size').fetchone()[0] * src.execute('pragma page_count').fetchone()[0]
                # One SQLite image plus worst-case compressed bytes and format overhead.
                with job(store_root(db), 'release-db-checkpoint', 2 * size + 2**20, failure_policy='summary') as work:
                    image = work.directory / path.name
                    with closing(sqlite3.connect(image)) as target:
                        src.backup(target)
                        if target.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                            raise ValueError('database checkpoint integrity failure')
                    obj = ObjectStore(folder).put(image)
                    records.append(dict(source=str(path), object=obj))
    write_json(folder / 'checkpoint.json', records)


def capture_online(db, paths, folder):
    """Pin a common committed view before letting any writer proceed."""
    sizes = {}
    for path in paths:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as c:
            sizes[path] = c.execute('pragma page_size').fetchone()[0] * c.execute('pragma page_count').fetchone()[0]
    budget = 2 * sum(sizes.values()) + (1 << 20) * len(paths)
    with job(store_root(db), 'release-db-checkpoint', budget, failure_policy='summary') as work:
        with ExitStack() as readers:
            views, wal = {}, {}
            with ExitStack() as writers:
                for path in paths:
                    writer = writers.enter_context(closing(sqlite3.connect(
                        path.as_uri() + '?mode=rw', uri=True, timeout=0)))
                    writer.execute('BEGIN IMMEDIATE')
                if sources(db) != paths:
                    raise ValueError('route set changed before online checkpoint')
                for path in paths:
                    view = readers.enter_context(closing(sqlite3.connect(
                        path.as_uri() + '?mode=ro', uri=True, timeout=0)))
                    view.execute('BEGIN')
                    # BEGIN alone does not acquire a read snapshot.
                    view.execute('SELECT count(*) FROM sqlite_schema').fetchone()
                    wal[path] = view.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
                    size = view.execute('pragma page_size').fetchone()[0] * view.execute('pragma page_count').fetchone()[0]
                    if size > sizes[path] + (1 << 18):
                        raise ValueError('ledger grew beyond the online checkpoint budget')
                    views[path] = view
                taken = datetime.now(UTC).isoformat()
            # Release rollback-journal readers first so they do not stall commits.
            for path in sorted(paths, key=lambda p: (wal[p], sizes[p])):
                with closing(sqlite3.connect(work.directory / path.name)) as target:
                    views[path].backup(target)
                views[path].close()
        store = ObjectStore(folder)
        records = []
        for path in paths:
            image = work.directory / path.name
            with closing(sqlite3.connect(image.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
                if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError('online checkpoint integrity failure')
            records.append(dict(source=str(path), object=store.put(image)))
            image.unlink()
        write_json(folder / 'checkpoint.json', records)
        return taken


def managed_records(base, identity):
    if uuid.UUID(hex=identity).hex != identity:
        raise ValueError('invalid managed checkpoint id')
    directory = base / identity
    if directory.is_symlink():
        raise ValueError('invalid managed checkpoint directory')
    return [dict(**r, store=str(directory)) for r in json.loads((directory / 'checkpoint.json').read_text())]


def release(db, kind, receipt, archive=None, exercise=False):
    details = {}
    if kind == 'refresh':
        exercise = True
    db = db.resolve(strict=True)
    base = store_root(db) / 'release-checkpoints'
    base.mkdir(parents=True, exist_ok=True)
    catalog = base / 'generations.json'
    with (base / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.exists():
            raise FileExistsError(receipt)
        state = json.loads(catalog.read_text()) if catalog.exists() else {'keep': [], 'retire': []}
        def retire():
            for identity in state['retire']:
                if identity in state['keep'] or uuid.UUID(hex=identity).hex != identity:
                    raise ValueError('invalid retirement list')
                folder = base / identity
                if folder.exists():
                    if folder.is_symlink() or not folder.is_dir():
                        raise ValueError('unrecognized retired generation')
                    shutil.rmtree(folder)
            if state['retire']:
                state['retire'] = []
                write_json(catalog, state)
        pending = state.get('pending')
        if pending:
            if uuid.UUID(hex=pending).hex != pending or pending in state['keep'] or pending in state['retire']:
                raise ValueError('invalid incomplete checkpoint')
            unfinished = base / pending
            if unfinished.exists():
                if unfinished.is_symlink():
                    raise ValueError('unexpected pending checkpoint link')
                shutil.rmtree(unfinished)
            del state['pending']
            write_json(catalog, state)
        retire()
        paths = sources(db)
        if kind == 'code':
            if state['keep']:
                if archive:
                    raise ValueError('a managed migration checkpoint exists; omit the earlier external archive')
                origin = state['keep'][-1]
                rows = managed_records(base, origin)
            elif archive:
                origin = str(archive.resolve(strict=True))
                rows = adopted(Path(origin))
            elif state.get('adopted'):
                origin = state['adopted']
                rows = adopted(Path(origin))
            else:
                raise ValueError('code release requires an existing verified checkpoint')
            check_set(rows, paths, exercise)
            if archive:
                state['adopted'] = origin
                write_json(catalog, state)
        elif kind in ('migration', 'refresh') and archive is None:
            origin = uuid.uuid4().hex
            folder = base / origin
            state['pending'] = origin
            write_json(catalog, state)
            folder.mkdir()
            try:
                if kind == 'refresh':
                    details['taken'] = capture_online(db, paths, folder)
                else:
                    capture(db, paths, folder)
                prepared = json.loads((folder / 'checkpoint.json').read_text())
                check_set([dict(**r, store=str(folder)) for r in prepared], paths, exercise)
                if sources(db) != paths:
                    raise ValueError('route set changed during checkpoint verification')
            except Exception:
                # The mutex and catalog grant exclusive ownership of this new UUID.
                # A process crash leaves pending for the same recovery on next start.
                shutil.rmtree(folder)
                del state['pending']
                write_json(catalog, state)
                raise
            ids = [*state['keep'], origin]
            state = {'keep': ids[-2:], 'retire': ids[:-2]}
            write_json(catalog, state)
            retire()
            rows = managed_records(base, origin)
        else:
            raise ValueError('database migration requires a fresh checkpoint')
        write_json(receipt, dict(kind=kind, checkpoint=origin, ledgers=rows, primary=str(db),
                                 database_files_created=0 if kind == 'code' else len(rows),
                                 restore_exercised=exercise, checked_at=datetime.now(UTC).isoformat(), **details))


def _isolate(destination, records, primary):
    """Only change the disposable, verified copy. Archived SQLite objects stay byte-identical."""
    mapping = {r['source']: str(destination / Path(r['source']).name) for r in records}
    if primary not in mapping or len(mapping) != len(records):
        raise ValueError("missing or duplicate recovery source")
    for original, image in mapping.items():
        if Path(original).name == 'score-promotions.sqlite':
            verify_ledger(Path(image))
        with closing(sqlite3.connect(Path(image).as_uri() + '?mode=rw', uri=True)) as conn, conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, column in (('observation_models','path'), ('observation_model_history','path'),
                                  ('quality_origin','path'), ('market_notification_policy','primary_path')):
                if table not in tables:
                    continue
                for rowid, old in conn.execute(f"SELECT rowid,{column} FROM {table}").fetchall():
                    if old not in mapping or (table in ('quality_origin','market_notification_policy') and old != primary):
                        raise ValueError("unmapped recovery route: " + table)
                    conn.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (mapping[old], rowid))
            if 'judgments' in tables and 'comparison_route' in {r[1] for r in conn.execute('PRAGMA table_info(judgments)')}:
                for rowid, raw in conn.execute('SELECT rowid,comparison_route FROM judgments WHERE comparison_route IS NOT NULL').fetchall():
                    route = json.loads(raw)
                    if route['path'] not in mapping:
                        raise ValueError("unmapped AI comparison route")
                    route['path'] = mapping[route['path']]
                    conn.execute('UPDATE judgments SET comparison_route=? WHERE rowid=?', (json.dumps(route), rowid))
            if 'endpoint_cursor' in tables:
                for (old,) in conn.execute('SELECT path FROM endpoint_cursor').fetchall():
                    if old in mapping:
                        conn.execute('UPDATE endpoint_cursor SET path=? WHERE path=?', (mapping[old], old))
    return mapping[primary], mapping


def restore_group(db, receipt, destination, *, runnable=False):
    manifest = json.loads(receipt.read_text())
    records = manifest['ledgers']
    destination = destination.resolve()
    names = [Path(r['source']).name for r in records]
    if not names or any(name in ('', '..', '.restore.json') for name in names) or len(names) != len(set(names)):
        raise ValueError('invalid recovery manifest')
    store = store_root(db.resolve())
    (store / 'release-checkpoints').mkdir(parents=True, exist_ok=True)
    with (store / 'release-checkpoints/lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        with job(store_root(destination), 'release-group-restore', sum(r['object']['bytes'] for r in records),
                 failure_policy='summary'):
            destination.mkdir(parents=True, exist_ok=False)
            marker = destination / '.restore.json'
            try:
                write_json(marker, {'mode': 'archive'})
                for name, row in zip(names, records, strict=True):
                    image = destination / name
                    ObjectStore(row['store']).restore(row['object'], image)
                    with closing(sqlite3.connect(image.resolve().as_uri()+'?mode=ro&immutable=1', uri=True)) as conn:
                        if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                            raise ValueError('restored ledger integrity failure')
                if runnable:
                    primary, routes = _isolate(destination, records, manifest.get('primary', str(db.resolve())))
                    write_json(marker, {'mode': 'isolated', 'primary': primary, 'ledgers': names, 'routes': routes})
            except BaseException:
                # This invocation exclusively created the destination.
                shutil.rmtree(destination)
                raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind', choices=['code', 'migration', 'refresh', 'restore'],
                        help='refresh takes an online consistent checkpoint and always exercises recovery')
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--archive', type=Path, help='adopt an existing archived snapshot-receipts directory for code rollback')
    parser.add_argument('--exercise', action='store_true', help='actually restore each ledger and run integrity_check')
    parser.add_argument('--to', type=Path, help='new directory for restore')
    parser.add_argument('--runnable', action='store_true', help='restore a separate copy with local ledger routes')
    opt = parser.parse_args()
    if opt.kind == 'restore':
        if opt.to is None:
            parser.error('restore requires --to')
        restore_group(opt.db, opt.receipt, opt.to, runnable=opt.runnable)
    else:
        release(opt.db, opt.kind, opt.receipt, opt.archive, opt.exercise)

"""Read only frozen inputs. Run outside the writer, checkpoint each independent object."""
import gzip
import json
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from .artifact_store import ObjectStore, read_tree, sha, write_json
from .pipeline import digest


def _json(path):
    return json.loads(path.read_bytes())


def inventory(root):
    local = root / 'data/local-artifacts'
    # A first installation has no imported archive. Never exempt a registered object.
    from . import personal_services
    personal = root.resolve() == personal_services.ROOT and personal_services.installed(root / "data/runtime.sqlite")
    migration = 'research/static-allocation/migration-inventory.json.gz'
    plan = {} if personal and not (root / migration).exists() else {migration: 'migration'}
    for home in sorted(local.glob('static*')):
        if not home.is_dir():
            continue
        # Include broken snapshot directories, not just surviving manifests.
        for path in home.rglob('snapshot'):
            if path.is_dir() and (path.parent.joinpath('report.json').is_file()
                                  or (path / 'input-snapshot.json.gz').exists()):
                plan[str(path.relative_to(root))] = 'static'
        if (home / 'state.json').is_file() or home.name == 'static-data-independent':
            plan[str((home / 'state.json').relative_to(root))] = 'pointer'
    for folder in (root / 'data').glob('research-snapshots*'):
        for path in folder.glob('*/*'):
            if path.is_dir():
                plan[str(path.relative_to(root))] = 'research_prices'
    index = root / 'research/assets/index.json'
    plan[str(index.relative_to(root))] = 'index'
    try:
        registry = _json(index)
        for asset in [*registry['assets'], *registry.get('auxiliary', [])]:
            for name in ('profile', 'current'):
                plan[asset[name]] = 'research_' + name
            if asset.get('active_profile'):
                plan[asset['active_profile']] = 'research_profile'
    except (OSError, KeyError, TypeError, ValueError):
        plan['missing/research_registry'] = 'missing'
    for path in (root / 'research/assets').glob('*/current.json'):
        plan.setdefault(str(path.relative_to(root)), 'unregistered')
    catalog = root / 'data/artifact-store/catalog.sqlite'
    try:
        with sqlite3.connect(catalog.as_uri() + '?mode=ro', uri=True) as conn:
            pins = conn.execute('SELECT DISTINCT manifest FROM pins').fetchall()
    except sqlite3.Error:
        pins = []
        if not personal or catalog.exists():
            plan['missing/archive_catalog'] = 'missing'
    for (name,) in pins:
        path = Path(name)
        if not path.is_relative_to(local) or path.relative_to(local).parts[0].startswith('tmp-'):
            continue
        if path.name.endswith(('.tree.json', '.archived.json')):
            parts = path.relative_to(local).parts
            fixture = any(a.startswith(('test-', 'tests-')) and b.startswith('test_')
                          for a, b in zip(parts, parts[1:], strict=False))
            plan[str(path.relative_to(root))] = 'test_fixture' if fixture else 'archive'
    for kind in ('static', 'research_prices', 'pointer', 'archive'):
        if kind not in plan.values() and not personal:
            plan['missing/' + kind] = 'missing'
    return dict(sorted(plan.items(), key=lambda pair: (pair[1] == 'archive', pair[0])))


def _static(path):
    from .static_data import _verify_run, contract, fingerprint, semantic, validate_macro, validate_prices
    from .static_snapshot import load_snapshot_input

    manifest = _json(path / 'manifest.json')
    spec = contract()
    snap = load_snapshot_input(path, spec['config'])
    result = dict(as_of=manifest['as_of'], cutoffs=manifest['market_cutoffs'],
                  bars=len(snap['bars']), macro=len(snap['macro']), historical_pit=manifest['historical_pit'])
    if not result['bars'] or not result['macro']:
        raise ValueError('empty static snapshot')
    if 'independent_governance' not in manifest:
        return {**result, 'status': 'insufficient', 'reason': '仅有冻结快照，缺少独立原始取数证据'}
    report = _verify_run(path.parent)
    # Prior US captures predate the Tiingo switch. Accept the old contract only
    # when its *entire* fingerprint, revision and original capture agree.
    if report['contract_sha256'] != fingerprint(spec):
        for asset in spec['assets']:
            if asset['market'] == 'US':
                asset['source'] = 'yfinance'
    if (report['status'] != 'passed' or report['contract_sha256'] != fingerprint(spec)
            or report['market_cutoffs'] != result['cutoffs'] or report['as_of'] != result['as_of']
            or report['revision'] != manifest['independent_governance']['revision']):
        raise ValueError('static source or cutoff mismatch')
    content = json.loads(gzip.decompress((path.parent / 'accepted-inputs.json.gz').read_bytes()))
    if fingerprint({'contract': spec, 'content': content}) != report['revision']:
        raise ValueError('research revision mismatch')
    counts = {}
    for item in [*spec['assets'], *spec['series']]:
        key = item.get('symbol') or item['key']
        end = result['cutoffs'][item['market']]
        payload = json.loads(gzip.decompress((path.parent / '2' / (key + '.json.gz')).read_bytes()))
        if semantic(payload) != content[key]:
            raise ValueError('accepted inputs differ')
        rows = (validate_prices(payload, item, end) if 'symbol' in item
                else validate_macro(payload, item, spec['macro_start'], end))
        counts[key] = len(rows)
    if set(content) != counts.keys():
        raise ValueError('unregistered research input')
    return {**result, 'revision': report['revision'], 'history_rows': counts}


def _archive(root, path):
    data = _json(path)
    if data['schema'] == 'artifact-tree-v1':
        store, tree = read_tree(path)
        items = list(tree['files'].values())
    elif data['schema'] == 'artifact-file-archive-v1':
        store, items = ObjectStore(path.parent / data['store']), [data['object']]
    else:
        raise ValueError('unknown recovery contract')
    if store.root != (root / 'data/artifact-store').resolve():
        raise ValueError('archive outside project')
    return store, items


def _inputs(root, path, kind):
    if kind == 'migration':
        entries = json.loads(gzip.decompress(path.read_bytes()))
        if not entries:
            raise ValueError('empty migration')
        paths = [path, path.parent / 'manifest.json']
        for item in entries:
            destination = root / item['destination']
            if (not destination.resolve().is_relative_to(root) or destination.stat().st_size != item['destination_bytes']
                    or sha(destination) != item['destination_sha256']):
                raise ValueError('migration material changed')
    elif kind == 'static':
        paths = [path / 'manifest.json', path / 'input-snapshot.json.gz']
        if 'independent_governance' in _json(paths[0]):
            run = path.parent
            paths.extend([run / 'report.json', run / 'canonical.sqlite3', run / 'accepted-inputs.json.gz'])
            paths.extend(run / name for name in _json(run / 'report.json')['captures'])
    elif kind == 'research_prices':
        paths = [path / 'manifest.json', path / 'prices.json']
    elif kind == 'archive':
        store, items = _archive(root, path)
        paths = [path, *(store._path(item) for item in items)]
    else:
        paths = [path]
    fingerprints = {}
    for p in paths:
        if p.is_symlink() or not p.resolve().is_relative_to(root):
            raise ValueError('research input outside project')
        fingerprints[str(p.relative_to(root))] = sha(p)
    return digest(fingerprints)


def inspect(root, path, kind):
    if kind == 'migration':
        from .static_research import validate_static
        manifest = validate_static(path.parent)
        return dict(entries=len(json.loads(gzip.decompress(path.read_bytes()))), versions=sorted(manifest['experiments']))
    if kind == 'static':
        return _static(path)
    if kind == 'pointer':
        state = _json(path)
        if not state.get('accepted') and state.get('status') == 'blocked' and path.parent.name != 'static-data-independent':
            return dict(status='not_applicable', reason='该次试取未被采用，保留原始阻断记录', run_id=state['run_id'])
        run = path.parent / 'runs' / state['accepted']
        if not run.resolve().is_relative_to(path.parent.resolve()):
            raise ValueError('invalid accepted run')
        report = _json(run / 'report.json')
        if state['status'] != 'passed' or not (run / 'snapshot/manifest.json').is_file() or any(
                state[k] != report[k] for k in ('run_id', 'as_of', 'revision', 'market_cutoffs', 'snapshot_manifest_sha256')):
            raise ValueError('accepted revision unavailable')
        return {'revision': state['revision'], 'as_of': state['as_of']}
    if kind == 'research_prices':
        from .research_prices import load_snapshot
        data = load_snapshot(path)
        if data['snapshot_id'] != path.name:
            raise ValueError('snapshot identity mismatch')
        return dict(cutoff=data['manifest']['end'], source=data['manifest']['source'],
                    rows=len(data['publication']['rows']), historical_pit=data['manifest']['historical_pit'])
    if kind == 'archive':
        store, items = _archive(root, path)
        for item in items:
            store.verify(item)
        return dict(objects=len(items), restored_bytes=sum(x['bytes'] for x in items))
    if kind == 'index':
        from .asset_catalog import ASSETS
        rows = _json(path)['assets']
        if sorted(a['product_asset'] for a in rows) != sorted(a['symbol'] for a in ASSETS):
            raise ValueError('research/product roster mismatch')
        return {'entries': len(rows)}
    data = _json(path)
    if (kind not in ('research_profile', 'research_current') or not data
            or data.get('asset') != path.parent.name):
        raise ValueError('unregistered or mismatched research consumer')
    return {'asset': data['asset'], 'declared_model': data.get('live_model')}


def run(root, folder, release, at, *, seconds=180):
    """Resume the frozen list. Only a previous, unchanged, verified result can skip recomputation."""
    deadline = time.monotonic() + seconds
    plan_file = folder / 'research-plan.json'
    current = inventory(root)
    if not plan_file.exists():
        write_json(plan_file, {'release': release, 'items': current, 'frozen_at': at.isoformat(),
                               'sha256': digest([release, current])})
    plan = _json(plan_file)
    if plan['release'] != release or plan['sha256'] != digest([release, plan['items']]):
        raise ValueError('research manifest changed')
    cache = folder.parent.parent / 'verified'
    rows = []
    for key, kind in plan['items'].items():
        path = root / key
        row = dict(id=key, kind=kind, status='unchecked', reason='待分段检查')
        if kind == 'test_fixture':
            rows.append({**row, 'status':'not_applicable', 'reason':'隔离测试夹具，不是研究输入'})
            continue
        checkpoint = folder / 'parts' / (digest(key) + '.json')
        if checkpoint.exists() and kind not in {'research_current','research_profile','index','pointer'}:
            try:
                old = _json(checkpoint)
                if (old['plan'] == plan['sha256'] and old['sha256'] == digest(old['row'])
                        and old['row']['id'] == key and old['row']['status'] == 'passed'
                        and path.exists() and current.get(key) == kind):
                    rows.append(old['row'])
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                pass  # Never trust a truncated checkpoint. Recompute it below.
        if time.monotonic() >= deadline:
            rows.append(row)
            continue
        try:
            if kind == 'missing' or not path.resolve().is_relative_to(root):
                raise FileNotFoundError(key)
            signature = digest([key, kind, release, _inputs(root, path, kind)])
            prior = cache / (signature + '.json')
            saved = _json(prior) if prior.exists() else {}
            if (saved and saved['sha256'] == digest(saved['result']) and saved['result']['signature'] == signature
                    and timedelta(0) <= at - datetime.fromisoformat(saved['result']['verified_at']) < timedelta(days=28)):
                row = {**saved['result'], 'reused': True}
            else:
                row.update(status='passed', reason='冻结输入及版本检查通过', signature=signature,
                           verified_at=at.isoformat())
                row.update(inspect(root, path, kind))
                if row['status'] == 'passed':
                    write_json(prior, {'sha256': digest(row), 'result': row})
        except (OSError, EOFError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            row.update(status='unchecked' if kind == 'missing' else 'insufficient' if isinstance(exc, FileNotFoundError) else 'failed',
                       reason=f'无法核验 {kind}（{type(exc).__name__}）')
        rows.append(row)
        write_json(checkpoint, {'plan': plan['sha256'], 'row': row, 'sha256': digest(row)})
    for key in current.keys() - plan['items'].keys():
        rows.append(dict(id=key, kind=current[key], status='failed', reason='冻结后新增依赖，待核对', unexpected=True))
    result = dict(manifest=plan['sha256'], rows=rows, complete=not any(r['status'] == 'unchecked' for r in rows))
    write_json(folder / 'research.json', {**result, 'sha256': digest(result)})
    return result

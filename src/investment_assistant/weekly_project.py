"""Project-level evidence, tied to a deployment, a deep run and its original cutoff."""
import gzip
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from . import weekly_runtime
from .artifact_store import sha, write_json
from .asset_catalog import ASSETS, DATASETS
from .factor_weekly import coverage_for, reconcile
from .notification_store import model_routes, state
from .pipeline import digest
from .runtime import weekly_due
from .storage import connection
from .weekly_review_archive import review_folder, verify_retention

FIRST_WEEK = '2026-12-15'


def first_week(db):
    from .personal_services import activation
    active = activation(db)
    return active["first_review"] if active else FIRST_WEEK


def required(db, week):
    if weekly_runtime.managed(db):
        return week >= FIRST_WEEK
    from .personal_services import activation
    active = activation(db)
    return bool(active and week >= active["first_review"])


def directory(root):
    return review_folder(review_folder(root.resolve(), 'operations'), 'project')


def work(root, week, release):
    return directory(root) / week / release


def _catalog(tree):
    home = tree / 'config/factor-library'
    latest = json.loads((home / 'versions.json').read_bytes())['versions'][-1]
    ref = latest['files']['origins']
    path = (home / ref['path']).resolve()
    if path.parent != home.resolve() or sha(path) != ref['sha256']:
        raise ValueError('因子来源清单不符')
    data = gzip.decompress(path.read_bytes()) if path.suffix == '.gz' else path.read_bytes()
    return latest['id'], set(json.loads(data)['registrations'])


def scope(db, active):
    routes = model_routes(db)
    models = {}
    for symbol, path in routes.items():
        with connection(path, readonly=True) as conn:
            if symbol == 'QQQM':
                from .qqqm_models import active_activation
                activation = active_activation(conn)
            else:
                row = conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()
                activation = json.loads(row[0]) if row else None
            models[symbol] = dict(db=str(path.resolve()), version=(activation or {}).get('model_version'))
    deployed, registered = _catalog(Path(active['root']))
    workspace = Path(db).resolve().parents[1]
    try:
        development, draft = _catalog(workspace)
        changes = dict(version=development, added=sorted(draft-registered), removed=sorted(registered-draft))
    except (OSError, ValueError, KeyError, EOFError):
        changes = {'state': 'unverified'}
    return dict(runtime=active, assets=sorted(a['symbol'] for a in ASSETS), models=models,
                sources=sorted({'price:QQQM', 'model', *(k for k, v in DATASETS.items() if v.get('assets'))}),
                catalog=deployed, development_only=changes,
                code_sha256=digest({p.name: sha(p) for p in Path(__file__).parent.glob('*.py')}))


def freeze(db, folder, active, now):
    path = folder / 'scope.json'
    if not path.exists():
        value = dict(as_of=now.isoformat(), scope=scope(db, active))
        write_json(path, {**value, 'sha256': digest(value)})
    value = json.loads(path.read_bytes())
    if value.pop('sha256') != digest(value) or value['scope']['runtime'] != active:
        raise ValueError('项目核验范围或版本变化')
    return value


def product_evidence(product):
    evidence = {}
    for asset in product['assets']:
        symbol = asset['symbol']
        if symbol in evidence:
            raise ValueError('duplicate asset on product API')
        target = asset['market_timing']['expected_session']
        score = asset.get('score') or {}
        scenarios = (asset.get('tracking') or {}).get('scenarios', [])
        complete = (len({(s['strategy'], s['friction']) for s in scenarios}) == len(scenarios) == 9
                    and all(s['points'] and s['points'][-1]['date'] == target
                            and not s['points'][-1].get('gap') for s in scenarios))
        evidence[symbol] = dict(target=target, status=score.get('status'), date=score.get('date'),
                                version=score.get('model_version'), value=score.get('value'),
                                record_id=(score.get('explanation') or {}).get('record_id') or score.get('record_id'),
                                accounts=complete)
    return evidence


def web(now, db):
    from .personal_services import installed
    port = weekly_runtime.binding(db)["port"] if installed(db) else 8767
    opener = build_opener(ProxyHandler({}))
    result = {}
    for route in ('/api/data?view=summary', '/api/product', '/?tab=data'):
        try:
            with opener.open(f'http://127.0.0.1:{port}' + route, timeout=90) as response:
                body = response.read()
            if route.startswith('/api/'):
                obj = json.loads(body)
                overview = obj if route.startswith('/api/data') else obj['data_overview']
                if not overview or 'issue_groups' not in overview:
                    raise ValueError('网页缺总览')
                result[route] = dict(status='passed', groups=sorted(g['id'] for g in overview['issue_groups']))
                if route == '/api/product':
                    result[route]['assets'] = product_evidence(obj)
            else:
                result[route] = {'status': 'passed' if '数据' in body.decode('utf8') else 'failed'}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            result[route] = dict(status='unchecked', reason=type(exc).__name__)
    a, b = (result[r].get('groups') for r in ('/api/product', '/api/data?view=summary'))
    if a is not None and b is not None and a != b:
        result['/api/product'].update(status='failed', reason='接口告警集合不一致，核查读取间是否有新发布')
    try:
        beat = json.loads(Path(str(db.resolve()) + '.worker-heartbeat.json').read_bytes())
        with state(db, readonly=True) as conn:
            service = conn.execute('SELECT checked_at,error FROM service_state WHERE id=1').fetchone()
        for name, stamp in [('worker', beat['checked_at']), ('notifications', service[0])]:
            fresh = abs(now - datetime.fromisoformat(stamp)) <= timedelta(minutes=10)
            result[name] = dict(status='passed' if fresh and (name == 'worker' or not service[1]) else 'failed',
                                checked_at=stamp)
    except (OSError, KeyError, ValueError, TypeError, sqlite3.Error):
        result['worker'] = dict(status='unchecked', reason='心跳不可核验')
    return result


def reconcile_scope(scope, report, research, audit, surfaces, live):
    planned, results = [], []

    def check(key, status, reason, **details):
        planned.append(key)
        results.append(dict(id=key, status=status, reason=reason, **details))

    checked = {c['dataset'] for c in report.get('checks', []) if c.get('evaluated_in_run', True) and c.get('dataset')}
    sources = report.get('source_scope', {}).get('planned', [])
    check('release', 'passed' if report.get('code_sha256') == scope['code_sha256'] and
          all(live[k] == scope[k] for k in ('runtime', 'models', 'assets', 'sources', 'catalog')) else 'unchecked',
          '正式代码、深检与冻结部署范围')
    check('sources', 'passed' if sorted(sources) == scope['sources'] and sources else 'unchecked', '来源双向对账')
    check('models', 'passed' if sorted(scope['models']) == scope['assets'] and
          all(v['version'] for v in scope['models'].values()) else 'unchecked', '在用评分路由与模型版本')
    expected = set(scope['sources']) | {'runtime', 'product', 'account'}
    for symbol in scope['assets']:
        expected.update([f'technical:{symbol}', f'tracking-metrics:{symbol}', f'score-effect:{symbol}',
                         'model' if symbol == 'QQQM' else f'{symbol}:model'])
    for key in sorted(expected):
        check('consumer/' + key, 'passed' if key in checked else 'unchecked', '已执行对应程序检查' if key in checked else '缺实查')
    for layer in ('L1', 'L2', 'L3'):
        counts = (report.get('factor_library') or {}).get('coverage', {}).get(layer) or {}
        check(layer, 'passed' if counts.get('planned') and counts.get('checked') == counts['planned']
              and not counts.get('unexpected') else 'unchecked', '三层分母与实际执行对账')
    for key in ('worker', 'notifications', '/api/product', '/api/data?view=summary', '/?tab=data', 'archive'):
        item = surfaces.get(key, {})
        check(key, item.get('status', 'unchecked'), item.get('reason', '页面、接口或服务核验'))
    public = surfaces.get('/api/product', {}).get('assets', {})
    originals = {r['symbol']:r for r in audit.get('current_web_scores', [])}
    for symbol in scope['assets']:
        item = public.get(symbol)
        original = originals.get(symbol)
        model = scope['models'].get(symbol, {})
        same_version = item and item['version'] == model.get('version')
        status = ('unchecked' if not item else 'passed' if same_version and item['status']=='current'
                  and item['date']==item['target'] else 'insufficient' if item['status']!='current' else 'failed')
        if status == 'passed':
            if not original:
                status = 'unchecked'
            elif (original['target'] != item['target'] or original['record_status'] != 'current'
                  or item['value'] != original['score'] or item.get('record_id') and item['record_id'] != original['record_id']):
                status = 'failed'
        check('page/' + symbol, status, '正式页面当前量化评分与模型及目标日')
        check('account/' + symbol, 'unchecked' if not item else 'passed' if item['accounts'] else 'failed',
              '模拟账户各策略和费用情景是否更新')
    verdict = {'checked': 'passed', 'review_required': 'failed'}.get(audit.get('state'), 'unchecked')
    check('notification-audit', verdict if audit.get('market_policy_since') else 'unchecked',
          '批次、正文和渠道回执')
    check('research', 'passed' if research.get('complete') and research.get('rows') else 'unchecked', '研究清单')
    for row in research.get('rows', []):
        if not row.get('unexpected'):
            planned.append('research/' + row['id'])
        results.append({**row, 'id': 'research/' + row['id']})
    rows = reconcile(planned, results, 'project')
    counts = coverage_for(planned, rows)
    return dict(coverage=counts, rows=rows, planned=planned, complete=not (counts['unchecked'] or counts['unexpected']))


def _reference(value):
    return {k: value[k] for k in ('week', 'run_id', 'snapshot_sha256', 'complete', 'coverage')} | {'sha256': digest(value)}


def verify(root, ref, report, at):
    path = directory(root) / 'evidence' / (ref['sha256'] + '.json')
    if path.is_symlink() or path.name != ref['sha256'] + '.json':
        raise ValueError('无效项目证据路径')
    value = json.loads(path.read_bytes())
    if (ref['complete'] != (not ref['coverage']['unchecked'] and not ref['coverage']['unexpected'])
            or not ref['coverage']['planned'] or _reference(value) != ref or ref['week'] != weekly_due(at).date().isoformat()
            or any(ref[k] != report.get(k) for k in ('run_id', 'snapshot_sha256'))
            or datetime.fromisoformat(value['checked_at']) > at
            or coverage_for(value['planned'], value['rows']) != ref['coverage']):
        raise ValueError('全项目清单或核验结果不符')
    return value


def research_evidence(folder, release):
    try:
        research = json.loads((folder / 'research.json').read_bytes())
        if research.pop('sha256') != digest(research):
            raise ValueError('研究检查点已变更')
        plan = json.loads((folder / 'research-plan.json').read_bytes())
        if (plan['release'] != release or plan['sha256'] != research['manifest']
                or digest([release, plan['items']]) != research['manifest']
                or set(plan['items']) != {r['id'] for r in research['rows'] if not r.get('unexpected')}):
            raise ValueError('研究检查点与冻结范围不符')
        return research
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def prepare(db, root, now, report, audit):
    from .weekly_cases import observe_report
    active = weekly_runtime.binding(db)
    week = weekly_due(now).date().isoformat()
    folder = work(root, week, active['release'])
    frozen = freeze(db, folder, active, now)
    research = research_evidence(folder, active['release'])
    surfaces = web(now, db)
    try:
        verify_retention(root)
        surfaces['archive'] = {'status': 'passed'}
    except (OSError, ValueError, KeyError, EOFError):
        surfaces['archive'] = {'status': 'failed', 'reason': '归档回读不符'}
    result = reconcile_scope(frozen['scope'], report, research, audit, surfaces, scope(db, active))
    value = dict(**result, week=week, checked_at=now.isoformat(), run_id=report.get('run_id'),
                 snapshot_sha256=report.get('snapshot_sha256'), frozen=frozen, surfaces=surfaces,
                 notification=audit, research_manifest=research.get('manifest'))
    ref = _reference(value)
    path = directory(root) / 'evidence' / (ref['sha256'] + '.json')
    write_json(path, value)
    verify(root, ref, report, now)
    if surfaces:
        with state(db) as conn:
            conn.execute('BEGIN IMMEDIATE')
            observe_report(conn, dict(report, weekly_models={k:v['version'] for k,v in frozen['scope']['models'].items()}), now, audit)
            from .weekly_cases import observe_project
            observe_project(conn, value, now)
    write_json(folder / 'prepared.json', ref)
    return ref


def prepared(db, root, report, now):
    week = weekly_due(now).date().isoformat()
    if not required(db, week):
        return None
    release = (json.loads((weekly_runtime.ROOT / 'release-id.json').read_bytes())['id']
               if weekly_runtime.managed(db) else weekly_runtime.binding(db)["release"])
    path = work(root, week, release) / 'prepared.json'
    if not path.is_file():
        return None
    ref = json.loads(path.read_bytes())
    if ref['run_id'] != report.get('run_id'):
        return None
    verify(root, ref, report, now)
    return ref

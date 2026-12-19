"""Exact historical facts are dispositions, never passing checks or recovery events."""
import hashlib
import json
import sqlite3
from collections import Counter
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from .web_read_cache import frozen_projection

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / 'config/history-dispositions.json'
IDENTITY = ('symbol', 'model_version', 'model_definition_id', 'tracking_id')
BASELINE_FIELDS = ('key', 'dataset', 'field', 'rule', 'actual', 'expected', 'target',
                   'impact', 'evidence', 'assets', 'source', 'last_evaluated_run_id', 'last_snapshot_sha256')


def _signature(path):
    s = path.stat()
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


@lru_cache(maxsize=8)
def _read(path, signature):
    return json.loads(Path(path).read_text())


@lru_cache(maxsize=64)
def _verified(path, signature, expected):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() == expected


def score_block_review(admission, at, *, registry=REGISTRY, evidence_only=False, section="score_blocks"):
    """Resolve an exact stopped score to the investigation available at the read time."""
    from .pipeline import digest
    if not admission or admission.get('status') != 'blocked' or not admission.get('id') or not at:
        return None
    try:
        saved = _read(str(registry), _signature(registry))
        matches = [entry for entry in saved.get(section, ()) if entry['admission_id'] == admission['id']]
        if saved['version'] != 1 or len(matches) != 1:
            return None
        entry, = matches
        if (admission.get('event_id') != entry['event_id'] or admission['target'] != entry['day']
                or admission['model_version'] != entry['model_version'] or admission.get('record_id') is not None
                or not datetime.fromisoformat(admission['checked_at']) <= datetime.fromisoformat(
                    entry['evidence_at'] if evidence_only else entry['reviewed_at']) <= at
                or digest({key:value for key,value in admission.items() if key != 'id'}) != entry['admission_id']
                or not entry['evidence']):
            return None
        for evidence in entry['evidence']:
            path = ROOT / evidence['path']
            if not _verified(str(path), _signature(path), evidence['sha256']):
                return None
        return entry
    except (OSError, KeyError, ValueError, TypeError):
        return None


def _gap_entries(registry):
    try:
        return _read(str(registry), _signature(registry)).get('reviewed_score_gaps', ())
    except (OSError, ValueError):
        return ()


@frozen_projection
def _snapshot_digest(payload):
    """Reproduce the canonical score digest from the actual stored bytes."""
    from .pipeline import digest
    return digest(json.loads(payload))


def reviewed_score_gap(conn, symbol, admission, at, *, registry=REGISTRY):
    """A dated omission can be archived once the exact cause has been reviewed and removed."""
    from .factor_catalog import eligible_fields
    from .pipeline import digest
    from .score_admission import read_admission

    review = score_block_review(admission, at, registry=registry, section='reviewed_score_gaps')
    if not review or review['symbol'] != symbol:
        return None
    day, model = review['day'], review['model_version']
    try:
        if read_admission(conn, day, model, now=at) != admission or conn.execute(
                "SELECT 1 FROM score_records WHERE symbol=? AND date=? AND model_version=? AND record_kind='original'"
                " AND julianday(observed_at)<=julianday(?)", (symbol, day, model, at.isoformat())).fetchone():
            return None
        snapshots = {admission['snapshot_id']} if admission.get('snapshot_id') else set()
        if deadline := review.get('deadline_id'):
            row = conn.execute('SELECT evidence,sha256 FROM verified_score_deadlines WHERE id=?', (deadline,)).fetchone()
            if not row:
                return None
            receipt = json.loads(row[0])
            if not (digest(receipt) == row[1] == review['deadline_sha256']):
                return None
            snapshots.update(r['snapshot'] for r in receipt['arrivals'])
        for snapshot in snapshots:
            row = conn.execute('SELECT payload FROM score_qualification_snapshots WHERE id=?', (snapshot,)).fetchone()
            if not row or _snapshot_digest(row[0]) != snapshot:
                return None
        if required := review.get('current_qualifications'):
            allowed = {(q['field'], q['key']) for q in eligible_fields(at, symbol, '量化评分')
                       if q.get('model') in (None, model)}
            if not required.items() <= allowed:
                return None
        return review
    except (KeyError, OSError, ValueError, TypeError, sqlite3.Error):
        return None


def reviewed_group_gap(primary, group, at, *, registry=REGISTRY):
    """Match only inspected members of one stopped score. Independent findings stay actionable."""
    from .notification_store import model_routes
    from .pipeline import digest
    from .score_admission import read_admission
    from .storage import connection

    assets, checks = group.get('assets', []), group.get('checks', [])
    if not primary or len(assets) != 1 or not checks or group.get('status') != 'active':
        return None
    symbol = assets[0]
    days = {c.get('target') for c in checks}
    if (len(days) != 1 or None in days
            or any(group.get(k) for k in (
            'attempts','source_notice','user_action_id','history_pending','history_open_revision','new_evidence',
            'current_impact','program_review_pending','inspection_pending_assets','open_dashboard_fields'))
            or group.get('kind') in {'compatibility','protection','history'}
            or any(set(m.get('repair_keys', ())) - {'model:' + symbol} for m in group.get('members', ()))):
        return None
    from .score_gap_evidence import automatic_review, gap_member
    day = next(iter(days))
    registered = any(r['symbol'] == symbol and r['day'] == day for r in _gap_entries(registry))
    if not registered and not any(c.get('rule') in ('current_score','research_observation_integrity','publication_admission','score_quality_v2') for c in checks):
        return None
    try:
        with connection(model_routes(Path(primary))[symbol], readonly=True) as conn:
            admission = group.get('admission') or read_admission(conn, day, now=at)
            review = reviewed_score_gap(conn, symbol, admission, at, registry=registry) if registered else None
            if (not review and admission and admission.get('reasons')
                    and all(gap_member(c,symbol,admission) for c in checks)):
                return automatic_review(primary,conn,symbol,admission,at)
        if not review or not all(c['target'] == review['day'] and c.get('evaluated_in_run') is True
                and review['check_hashes'].get(c['key']) == digest({k:v for k,v in c.items() if k != 'checked_at'})
                for c in checks):
            return None
        return {k:review[k] for k in ('id','symbol','day','model_version','admission_id','summary','next_review')}
    except (KeyError, OSError, ValueError, TypeError, sqlite3.Error):
        return None


def attach_dated_score_gaps(primary, calendar, at, *, registry=REGISTRY):
    """Keep the reviewed explanation on its trading date after the active group disappears."""
    from .notification_store import model_routes
    from .score_admission import read_admission
    from .storage import connection

    days = {row['date']:row for row in calendar}
    for entry in _gap_entries(registry):
        day, symbol = entry['day'], entry['symbol']
        reviewed = datetime.fromisoformat(entry['reviewed_at'])
        if day not in days or reviewed > at:
            continue
        try:
            with connection(model_routes(Path(primary))[symbol], readonly=True) as conn:
                original = read_admission(conn, day, entry['model_version'], now=reviewed)
                proof = reviewed_score_gap(conn, symbol, original, reviewed, registry=registry)
            if proof and proof['id'] == entry['id']:
                fact = {key:proof[key] for key in ('id','symbol','day','model_version','admission_id','summary')}
                notes = days[day].setdefault('dated_score_gaps', [])
                if fact not in notes:
                    notes.append(fact)
        except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
            continue

    # Look up real missed decisions by the dates on the page. This also works after
    # the live group has disappeared and on databases created before this rule.
    if not days:
        return
    from .score_gap_evidence import dated_review
    slots = ','.join('?' for _ in days)
    if not primary:
        return
    try:
        routes = model_routes(Path(primary))
    except (OSError, ValueError, sqlite3.Error):
        return
    for symbol, path in routes.items():
        try:
            with connection(path, readonly=True) as conn:
                gaps = conn.execute(f"""SELECT DISTINCT target,model_version FROM score_admissions WHERE target IN ({slots})
                    AND record_id IS NULL AND julianday(checked_at)<=julianday(?)""",
                    (*days,at.isoformat())).fetchall()
                for day, version in gaps:
                    notes = days[day].get('dated_score_gaps', [])
                    if any((r['symbol'],r['model_version']) == (symbol,version) for r in notes):
                        continue
                    decision = read_admission(conn,day,version,now=at)
                    if fact := dated_review(primary,conn,symbol,decision,at):
                        days[day].setdefault('dated_score_gaps', []).append(fact)
        except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
            continue


def score_block_scope(group):
    from .pipeline import digest
    return digest({key:group.get(key) for key in ('id','kind','role','status','score_symbol','assets','datasets','blocking',
        'admission','checks','members','attempts','verified_scores','user_action_id','source_notice','history_pending',
        'history_open_revision','new_evidence','current_impact','inspection_pending_assets','open_dashboard_fields',
        'program_review_pending')})


@lru_cache(maxsize=8)
def _index(path, signature):
    registry = _read(path, signature)
    if registry['version'] != 1:
        raise ValueError('unsupported historical disposition')
    index = {}
    for entry in registry['entries']:
        identity = tuple(entry[k] for k in ('dataset', 'field', 'rule', *IDENTITY))
        if identity in index:
            raise ValueError('duplicate historical disposition identity')
        for day in entry['dates']:
            date.fromisoformat(day)
        if not entry['evidence'] or not entry['responsibility']:
            raise ValueError('historical disposition missing evidence')
        index[identity] = entry
    return index


def disposition(check, *, registry=REGISTRY):
    """Fail open to investigation, closed to suppression; dates are never normalized."""
    if (check.get('status') != 'action' or check.get('rule') != 'effect_evidence'
            or check.get('field') not in {'daily_originals', 'month_end_signals'}):
        return None
    actual = check.get('actual') or {}
    try:
        entry = _index(str(registry), _signature(registry)).get(tuple(
            [check[k] for k in ('dataset', 'field', 'rule')] + [actual[k] for k in IDENTITY]))
        if not entry or check.get('impact') != entry['impact'] or check.get('expected') != entry['expected']:
            return None
        if check.get('evidence') != entry.get('check_evidence') or actual.get('excluded', []) != entry.get('excluded', []):
            return None
        allowed = {*IDENTITY, 'missing_dates', 'expected_n', 'monthly_cases', 'excluded'}
        if set(actual) - allowed or check.get('current_impact') or check.get('new_evidence'):
            return None
        for evidence in entry['evidence']:
            path = ROOT / evidence['path']
            if not _verified(str(path), _signature(path), evidence['sha256']):
                return None
        missing = actual['missing_dates']
        if not missing or not isinstance(missing, list):
            return None
        registered = sorted(set(missing) & set(entry['dates']))
        if not registered:
            return None
        return {'id': entry['id'], 'reviewed_at': entry['reviewed_at'], 'registered_dates': registered,
                'pending_dates': sorted(set(missing) - set(registered)), 'responsibility': entry['responsibility'],
                'meaning': '历史原始记录未恢复；按已核实日期登记，不构成数据恢复或资格通过'}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _retired_support(entry, check, current, registry):
    """Verify the archived gap when a successor now owns the same daily check key."""
    ref = entry['retired_support']
    path = ROOT / ref['path']
    signature = _signature(path)
    if not _verified(str(path), signature, ref['sha256']):
        return None
    proof = _read(str(path), signature)
    old, successor, score = proof['original'], proof['successor'], proof['verified_score']
    if (proof['run'] != check['last_evaluated_run_id'] or proof['snapshot'] != check['last_snapshot_sha256']
            or old['field'] != 'daily_originals' or successor['symbol'] != old['actual']['symbol']
            or successor['model_version'] == old['actual']['model_version']
            or successor['tracking_id'] == old['actual']['tracking_id']
            or score['version'] != successor['model_version'] or score['accounts'] != 9
            or date.fromisoformat(score['day']) <= date.fromisoformat(entry['date'])
            or len(bytes.fromhex(score['record'])) != 32):
        return None
    live = current[old['key']]
    if (live['status'] != 'pass' or live.get('evaluated_in_run') is not True
            or live.get('current_impact') or live.get('new_evidence')
            or any(live[k] != old[k] for k in ('dataset', 'field', 'rule', 'impact', 'expected'))
            or live['target'] != successor['tracking_id'] or live['actual']['missing_dates'] != []
            or {k: live['actual'][k] for k in IDENTITY} != successor):
        return None
    support = disposition(old, registry=registry)
    if (support and support['id'] == entry['original_disposition_id'] and not support['pending_dates']
            and entry['date'] in support['registered_dates']):
        return support
    return None


def _baseline_disposition(check, recognized, registry, current):
    # Only a carried, individually reviewed old missing-baseline fact may be
    # linked to an already verified original-score disposition. A fresh audit,
    # changed date/model/evidence or a missing supporting check reopens it.
    if (check.get('field') != 'comparison_baseline' or check.get('rule') != 'evaluation'
            or check.get('status') != 'unknown' or check.get('evaluated_in_run') is not False
            or check.get('current_impact') or check.get('new_evidence')):
        return None
    try:
        saved = _read(str(registry), _signature(registry))
        for entry in saved.get('baseline_checks', []):
            if (set(entry['check_signature']) != set(BASELINE_FIELDS) or not entry['evidence']
                    or entry['date'] != check.get('target')):
                continue
            linked = next((e for e in saved['entries'] if e['id'] == entry['original_disposition_id']), None)
            if not linked or any((check.get('actual') or {}).get(k) != linked[k]
                                 for k in ('symbol', 'model_version')):
                continue
            if any(check.get(k) != v for k, v in entry['check_signature'].items()):
                continue
            support = next((r for r in recognized.values() if r and r['id'] == entry['original_disposition_id']
                            and entry['date'] in r['registered_dates']), None)
            if not support and 'retired_support' in entry:
                support = _retired_support(entry, check, current, registry)
            if not support:
                continue
            for proof in entry['evidence']:
                path = ROOT / proof['path']
                if not _verified(str(path), _signature(path), proof['sha256']):
                    return None
            return {'id': entry['id'], 'reviewed_at': entry['reviewed_at'],
                    'registered_dates': [entry['date']], 'pending_dates': [],
                    'responsibility': [r for r in support['responsibility'] if r['date'] == entry['date']],
                    'meaning': '历史原始评分缺失造成比较基准不可恢复；保留原检查，不视为核验通过'}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _display_window(check, registry, model_definition_id):
    """Return the affected display dates and any reviewed *absent rows* within them."""
    if check.get('rule') != 'observation_window' or check.get('status') not in {'limit', 'unknown'}:
        return [], None
    actual = check.get('actual')
    if (not isinstance(actual, dict) or actual.get('status') not in {'incomplete_history', 'unknown_calendar'}
            or actual.get('value') is not None):
        return [], None
    missing = actual.get('missing_dates')
    if not isinstance(missing, list) or not missing or not all(isinstance(day, str) for day in missing):
        return [], None
    tracked = False
    try:
        saved = _read(str(registry), _signature(registry))
        entries = [entry for entry in saved.get('display_window_gaps', [])
                   if (entry['source'], entry['dataset']) == (check.get('source'), check.get('dataset'))]
        if len(entries) != 1 or saved['version'] != 1:
            return [], None
        entry = entries[0]
        periods = actual['periods']
        if (check.get('impact') != '展示/统计' or check.get('assets') != entry['assets']
                or type(periods) is not int or periods not in entry['periods']
                or check.get('field') != f'change:{periods}' or actual['unit'] != entry['unit']):
            return [], None
        tracked = True
        # Report changed/mixed gaps even when their exception evidence is absent.
        grid = actual['calendar_evidence']
        if (check['status'] != 'limit' or actual['status'] != 'incomplete_history'
                or not model_definition_id or model_definition_id != entry['reviewed_model_definition_id']
                or check.get('current_impact') or check.get('new_evidence') or check.get('evidence') is not None
                or 'value' not in actual or actual['observations'] != periods + 1
                or check.get('expected') != f'{periods + 1}个有效来源观察'
                or grid['calendar'] != 'FRED:' + entry['dataset'] or grid['contract_version'] != entry['calendar_contract']
                or grid['complete'] is not False or grid['status'] != 'incomplete_history'
                or grid['unexpected_dates'] or grid['start'] != actual['start_date'] or grid['end'] != actual['end_date']
                or not all(grid['start'] <= day <= grid['end'] <= check['target'] for day in missing)
                or set(grid['missing_dates']) != set(missing)
                or (set(grid['missing_rows']) | set(grid['unknown_missing_dates'])) != set(missing)
                or set(grid['source_missing_dates']) != (set(grid['unknown_missing_dates']) | set(grid['scheduled_non_observation_dates']))
                or grid['expected_rows'] != grid['rows'] + len(grid['missing_rows'])):
            return missing, None
        registered = sorted((set(entry['dates']) & set(grid['missing_rows'])) - set(grid['source_missing_dates']))
        if not registered or not entry['evidence'] or not entry['responsibility']:
            return missing, None
        for proof in entry['evidence']:
            path = ROOT / proof['path']
            if not _verified(str(path), _signature(path), proof['sha256']):
                return missing, None
        pending = sorted(set(missing) - set(registered))
        return pending, {'id': entry['id'], 'reviewed_at': entry['reviewed_at'], 'dataset': check['dataset'],
            'field': check['field'], 'target': check['target'], 'registered_dates': registered, 'pending_dates': pending,
            'responsibility': entry['responsibility'], 'evidence': entry['evidence'],
            'meaning': '已确认来源缺行，跨过该日的展示变化留空。'}
    except (OSError, ValueError, KeyError, TypeError):
        return (missing if tracked else []), None


def project_report(report):
    return project(report['checks'], model_definition_id=report.get('model_definition_id'))


def project(checks, *, registry=REGISTRY, model_definition_id=None):
    pending, registered, inactive = [], [], []
    counts = Counter(check['key'] for check in checks)
    current = {check['key']: check for check in checks if counts[check['key']] == 1}
    recognized = {check['key']: disposition(check, registry=registry) if counts[check['key']] == 1 else None
                  for check in checks}
    for check in checks:
        result = (recognized[check['key']] or _baseline_disposition(check, recognized, registry, current)
                  if counts[check['key']] == 1 else None)
        if check.get('rule') == 'observation_window' and counts[check['key']] == 1:
            window_dates, result = _display_window(check, registry, model_definition_id)
            if window_dates:
                check = {**check, 'window_missing_dates': window_dates}
        if result:
            registered.append({'key': check['key'], **result})
            if not result['pending_dates']:
                inactive.append(check['key'])
                continue
            check = {**check, 'actual': {**check['actual'], 'missing_dates': result['pending_dates']},
                     'historical_disposition': result}
        pending.append(check)
    return {'checks': pending, 'registered': registered, 'inactive_keys': inactive,
            'action': sum(c['status'] == 'action' for c in pending)}

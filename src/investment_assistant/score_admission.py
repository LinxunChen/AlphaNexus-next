"""Persistent, input-bound publication decisions shared by every live consumer."""
import json
import sqlite3
from bisect import bisect_right
from datetime import datetime
from pathlib import Path

from .pipeline import digest
from .quality_dimensions import DIMENSIONS
from .storage import connection
from .web_read_cache import snapshot_projection

VERSION = 'score-quality-admission-v1'
SCHEMA = '''CREATE TABLE IF NOT EXISTS score_admissions(
 id TEXT PRIMARY KEY, target TEXT NOT NULL, model_version TEXT,
 checked_at TEXT NOT NULL, snapshot_id TEXT, record_id TEXT, payload TEXT NOT NULL)'''


def make_admission(target, model_version, now, *, snapshot=None, reasons=None, record_id=None, price_assessment=None):
    decision = {'version': VERSION, 'target': target, 'model_version': model_version,
                'checked_at': now.isoformat(), 'snapshot_id': digest(snapshot) if snapshot else None,
                'record_id': record_id, 'status': 'blocked' if reasons else 'passed',
                'reasons': reasons or [], 'dimensions': DIMENSIONS, 'price_assessment': price_assessment}
    decision['id'] = digest(decision)
    return decision


def persist_admission(conn, decision, writer_id=None):
    if writer_id:
        active = conn.execute('SELECT status FROM runs WHERE id=?', (writer_id,)).fetchone()
        if active is None or active[0] != 'running':
            raise ValueError('score admission writer lease no longer active')
    conn.execute(SCHEMA)
    conn.execute('INSERT OR IGNORE INTO score_admissions VALUES (?,?,?,?,?,?,?)',
                 (decision['id'], decision['target'], decision['model_version'], decision['checked_at'],
                  decision['snapshot_id'], decision['record_id'], json.dumps(decision, ensure_ascii=False)))
    from .score_outcomes import quant
    quant(conn,decision)


def save_admission(path, target, model_version, now, *, snapshot=None, reasons=None, record_id=None, writer_id=None, price_assessment=None, event_id=None, input_qualification=None):
    decision = make_admission(target, model_version, now, snapshot=snapshot, reasons=reasons, record_id=record_id,
                              price_assessment=price_assessment)
    if snapshot and record_id and not reasons:
        from .scoring_input_guard import active, require_quant
        if active(now):
            with connection(path, readonly=True) as source:
                row = source.execute('SELECT payload FROM score_records WHERE id=?', (record_id,)).fetchone()
                if row is None:
                    raise ValueError('缺少资格证明对应的评分记录')
                input_qualification = require_quant(json.loads(row[0]), snapshot, now)
    if input_qualification is not None:
        decision['input_qualification'] = input_qualification
        decision['id'] = digest({k: v for k, v in decision.items() if k != 'id'})
    if event_id is not None:
        decision['event_id'] = event_id
        decision['id'] = digest({k:v for k,v in decision.items() if k != 'id'})
    with connection(path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if snapshot and input_qualification and input_qualification['status'] == 'blocked':
            if input_qualification.get('snapshot_sha256') != digest(snapshot):
                raise ValueError('输入资格阻断与冻结快照不符')
            conn.execute('''CREATE TABLE IF NOT EXISTS score_qualification_snapshots(
                id TEXT PRIMARY KEY, collected_at TEXT NOT NULL, payload TEXT NOT NULL)''')
            conn.execute('INSERT OR IGNORE INTO score_qualification_snapshots VALUES(?,?,?)',
                         (digest(snapshot), now.isoformat(), json.dumps(snapshot, ensure_ascii=False, allow_nan=False)))
        persist_admission(conn, decision, writer_id)
        from .source_vintages import snapshot_receipts
        snapshot_receipts(conn,snapshot,decision)
    return decision


def _late_refresh(decision):
    """Only a complete identical reread after the window can be diagnostic."""
    proof = decision.get('input_qualification') or {}
    candidate = proof.get('candidate') or {}
    if (decision.get('status') != 'blocked' or decision.get('record_id')
            or candidate.get('symbol') != 'QQQM' or candidate.get('record_kind') != 'original'
            or proof.get('status') != 'blocked' or proof.get('unverified') != []
            or len(decision.get('reasons', [])) != 1 or decision['reasons'][0].get('rule') != 'required_inputs'
            or not proof.get('fields') or not proof.get('invalid')
            or proof.get('snapshot_sha256') != decision.get('snapshot_id')):
        return False
    from .market_notifications import score_deadline
    try:
        names = {f["field"] for f in proof["fields"] if f["qualified"]}
        return (all(f['qualified'] for f in proof['fields'])
                and set(proof['invalid']) - {'frozen_at'} == names
                and datetime.fromisoformat(proof['decision_at']) > score_deadline('US', decision['target'])
                and digest({k:v for k,v in decision.items() if k != 'id'}) == decision['id'])
    except (KeyError, TypeError, ValueError):
        return False


def _same_frozen_use(decision, original):
    from .market_notifications import score_deadline

    def fields(p):
        return [{k:v for k,v in f.items() if k != "collected_at"} for f in p["fields"]]

    def factors(c):
        return [{k:v for k,v in f.items() if k != "contribution"} for f in c["factors"]]

    try:
        prior = original["input_qualification"]
        later = decision["input_qualification"]
        x, y = prior["candidate"], later["candidate"]
        return (original["status"] == prior["status"] == "passed" and not original["reasons"]
                and original["record_id"] and prior["snapshot_sha256"] == original["snapshot_id"]
                and x["record_id"] == original["record_id"] and x["record_kind"] == "original"
                and x["date"] == y["date"] == decision["target"] == original["target"]
                and x["model_version"] == y["model_version"] == decision["model_version"] == original["model_version"]
                and x["model_definition_id"] == y["model_definition_id"]
                and datetime.fromisoformat(prior["decision_at"]) <= score_deadline('US', x["date"])
                and digest({k:v for k,v in original.items() if k != 'id'}) == original['id']
                and all(x.get(k) == v for k, v in y.items() if k != 'factors')
                and fields(later) == fields(prior) and factors(x) == factors(y))
    except (KeyError, TypeError, ValueError):
        return False


def effective_entries(entries, admission):
    """Newest first. Fold only an uninterrupted group of verified, identical late rereads."""
    refreshes = []
    for entry in entries:
        decision = admission(entry)
        if decision and _late_refresh(decision):
            refreshes.append(entry)
            continue
        if refreshes and (not decision or not all(
                _same_frozen_use(admission(item), decision) for item in refreshes)):
            yield from refreshes
        refreshes.clear()
        yield entry
    yield from refreshes


def _decisions(conn, target, version=None, *, now=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_admissions'").fetchone():
        return
    rows = conn.execute('SELECT payload FROM score_admissions WHERE target=? ORDER BY rowid DESC', (target,))
    decoded = (json.loads(row[0]) for row in rows)
    visible = (d for d in decoded if (version is None or d['model_version'] in (None, version))
               and (now is None or datetime.fromisoformat(d['checked_at']) <= now))
    yield from effective_entries(visible, lambda d: d)


def read_admission(conn, target, version=None, *, now=None):
    return next(_decisions(conn, target, version, now=now), None)


def admitted_original(conn, symbol, target, model_version, now):
    """Revalidate the stored score and its own immutable receipt before reuse."""
    decision = read_admission(conn, target, model_version, now=now)
    if not decision or decision.get('status') != 'passed' or not decision.get('record_id'):
        return None
    row = conn.execute("""SELECT payload FROM score_records WHERE id=? AND date=? AND symbol=?
        AND model_version=? AND record_kind='original'""",
        (decision['record_id'],target,symbol,model_version)).fetchone()
    if not row:
        return None
    record = json.loads(row[0])
    return record if score_eligible(conn, record, now=now) else None


def refresh_transport(decision):
    reasons = (decision or {}).get('reasons') or []
    return (bool(reasons) and decision.get('status') == 'blocked'
            and not decision.get('snapshot_id') and not decision.get('record_id')
            and all(r.get('rule') == 'required_inputs'
                    and (r.get('source_failure') or {}).get('classification') == 'transport'
                    and (r.get('source_failure') or {}).get('stage') == 'fetch' for r in reasons))


def record_admission(record, decisions, lookup):
    """A later acquisition failure has no observations. A revision must agree on all score content."""
    decisions = iter(decisions)
    first = next(decisions, None)
    decision = first
    while refresh_transport(decision):
        decision = next(decisions, None)
    if not decision or decision['status'] != 'passed':
        return decision or first
    if decision.get('record_id') == record['record_id']:
        return decision
    revision = lookup(decision.get('record_id'))
    metadata = {'record_kind', 'record_id', 'input_snapshot_id'}
    if revision and revision.get('reason') == 'same-date input revision; original preserved' and 'reason' not in record:
        metadata.add('reason')
    if (not revision or revision.get('record_kind') != 'recomputed'
            or revision.get('input_snapshot_id') != decision.get('snapshot_id')
            or not record.get('model_definition_id') or not record.get('factors')
            or {k:v for k,v in record.items() if k not in metadata}
            != {k:v for k,v in revision.items() if k not in metadata}):
        return decision
    return next((d for d in decisions if d.get('record_id') == record['record_id']
                 and d.get('snapshot_id') == record['input_snapshot_id']), decision)


def bind_quality_origin(path, primary, symbol):
    """Bind all consumers in an isolated model DB to its shared audit ledger."""
    if Path(path).resolve() == Path(primary).resolve():
        return
    with connection(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS quality_origin(symbol TEXT PRIMARY KEY,path TEXT NOT NULL)")
        old = conn.execute("SELECT path FROM quality_origin WHERE symbol=?", (symbol,)).fetchone()
        target = str(Path(primary).resolve())
        if old and old[0] != target:
            raise ValueError("quality origin binding differs")
        conn.execute("INSERT OR IGNORE INTO quality_origin VALUES (?,?)", (symbol, target))


def score_only_dividend(symbol, snapshot):
    return (symbol == '159209' and (snapshot or {}).get('symbol') == symbol
            and snapshot.get('kind') == 'current_capture' and snapshot.get('input_scope') == 'score_only')


def required_datasets(symbol, snapshot=None):
    if score_only_dividend(symbol, snapshot):
        return {'159209:model'}
    if symbol=='QQQM' and (snapshot or {}).get('model_version')in {'QQQM-RD-SIMPLE-NEUTRAL-v1', 'QQQM-RD-CAL-v2', 'QQQM-RD-CAL-v3'}:
        return {'price:QQQM','model','DGS2'}
    if symbol == 'QQQM' and (snapshot or {}).get('model_version') == 'QQQM-EWPRICE-MACRO4-v1':
        return {'price:QQQM', 'model', 'DGS1MO', 'DGS2', 'DGS5', 'T10YIE'}
    return {'price:QQQM', 'model', 'ndx_pe', 'ndx_pb', 'T10YIE'} if symbol == 'QQQM' else {f'price:{symbol}', f'{symbol}:model'}


def confirmed_input_issues(conn, *, snapshot=None, publication=None, now=None, price_proof_at=None,
                           symbol='QQQM', factors=None):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_origin'").fetchone():
        origin = conn.execute("SELECT path FROM quality_origin WHERE symbol=?", (symbol,)).fetchone()
        if origin:
            try:
                with connection(Path(origin[0]), readonly=True) as shared:
                    return _confirmed_local(shared, snapshot=snapshot, publication=publication, now=now,
                                            price_proof_at=price_proof_at, symbol=symbol, factors=factors)
            except (OSError, ValueError, sqlite3.Error):
                return [{'rule': 'quality_origin', 'reason': '共同质量台账不可读，暂停采用新评分'}]
    return _confirmed_local(conn, snapshot=snapshot, publication=publication, now=now,
                            price_proof_at=price_proof_at, symbol=symbol, factors=factors)


def admission_candidate(item, symbol):
    """The existing positive-evidence rule, shared by native and indexed reads."""
    if item['rule'].startswith('append_only') and symbol not in item.get('assets', [symbol]):
        return False
    actual = item.get('actual')
    verified_limit = (item['rule'] == 'source_reread' and item['status'] == 'limit' and isinstance(actual, dict)
                      and actual.get('checked_rows', 0) > 0 and not actual.get('changed_dates')
                      and not actual.get('missing_dates') and (actual.get('precision_drift_count') or actual.get('rolled_out_dates')))
    return bool((item['status'] in {'action', 'pass'} or verified_limit) and item.get('evaluated_in_run', True))


@snapshot_projection
def _quality_dates(conn, *, include_inputs=False):
    return sorted({datetime.fromisoformat(r[0]) for r in conn.execute('SELECT finished_at FROM quality_reports')})


def _confirmed_local(conn, *, snapshot=None, publication=None, now=None, price_proof_at=None, symbol="QQQM", factors=None):
    """Unknown history limits don't block; confirmed current dependency faults do.

    A changed input hash or a successful HTTP request does not clear a fault.
    It remains until the exact check is positively reverified by the inspector.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        return []
    checks = {}
    # Keep the original decision logic below; project only rules/dependencies
    # that it can consume, not every field/raw history in every audit report.
    datasets = sorted(required_datasets(symbol, snapshot))
    placeholders = ','.join('?' for _ in datasets)
    cutoff = now
    if now:
        dates = _quality_dates(conn, include_inputs=False)
        position = bisect_right(dates, now)
        if position:
            cutoff = dates[position-1]
    sql = f"""SELECT run_id,finished_at,payload FROM (
        SELECT r.run_id,r.finished_at,j.value payload,r.rowid report_rowid,CAST(j.key AS INTEGER) check_index,
          row_number() OVER (PARTITION BY json_extract(j.value,'$.key') ORDER BY r.rowid DESC,CAST(j.key AS INTEGER)) position
        FROM quality_reports r, json_each(diagnostic_checks(r.payload)) j
        WHERE substr(json_extract(j.value,'$.rule'),1,instr(json_extract(j.value,'$.rule')||':',':')-1)
        IN ('source_reread','source_revision','snapshot_recompute','append_only')
        AND (json_extract(j.value,'$.dataset') IN ({placeholders})
             OR json_extract(j.value,'$.rule') LIKE 'append_only%')
        AND audit_visible(r.finished_at,?)
        AND audit_candidate(j.value,?)
        ) WHERE position=1 ORDER BY report_rowid DESC,check_index"""
    # Verify and read the derived rows in the same SQLite snapshot. Web
    # projections already apply this rewrite through their own execute method.
    if isinstance(conn, sqlite3.Connection) and conn.in_transaction:
        from . import read_index
        if read_index.valid(conn):
            sql = read_index.rewrite(conn, sql)
    rows = conn.execute(sql, [*datasets, cutoff.isoformat() if cutoff else None, symbol])
    for row in rows:
        report = {'run_id': row['run_id'], 'finished_at': row['finished_at']}
        if now and datetime.fromisoformat(report['finished_at']) > now:
            continue
        item = json.loads(row['payload'])
        if item['key'] not in checks and admission_candidate(item, symbol):
            checks[item['key']] = {**item, 'report_id': report['run_id'], 'report_finished_at': report['finished_at']}
    reasons = []
    for check in checks.values():
        dependent = check['dataset'] in required_datasets(symbol, snapshot)
        if (score_only_dividend(symbol, snapshot) and check['dataset'] == '159209:model'
                and check['field'] in {'price', 'cash', 'accounts'}):
            dependent = False
        if check['dataset']=='model' and (snapshot or {}).get('model_version')in {'QQQM-RD-SIMPLE-NEUTRAL-v1', 'QQQM-RD-CAL-v2', 'QQQM-RD-CAL-v3'}:
            from .qqqm_rd_model import COEFFICIENTS, REQUIRED_SERIES
            if check['field'] not in REQUIRED_SERIES|set(COEFFICIENTS)|{'mapping','score','factors','publication'}:
                dependent=False
        if check['dataset'] == 'model' and (snapshot or {}).get('model_version') == 'QQQM-EWPRICE-MACRO4-v1':
            from .qqqm_synthesis_model import COEFFICIENTS, MACRO, REQUIRED_SERIES
            if check['field'] not in REQUIRED_SERIES | set(COEFFICIENTS) | set(MACRO) | {'mapping', 'score', 'factors'}:
                dependent = False
        rule = check['rule'].split(':')[0]
        # Routine freshness is checked directly on the newly captured inputs.
        confirmed = rule in {'source_reread', 'source_revision', 'snapshot_recompute', 'append_only'}
        protected = rule == 'append_only'
        affected = (check.get('evidence') or {}).get('current_calculation_affected', True)
        if rule == 'source_revision' and publication and check['dataset'] == 'price:QQQM':
            assessment = publication.get('revision_assessment', {})
            reference_hash = (check.get('actual') or {}).get('reference_rows_hash')
            if (assessment.get('classification') in ('restored','precision','unchanged','latest_valid') and assessment.get('blocked') is False
                    and reference_hash and assessment.get('resolved_reference_hash') == reference_hash
                    and price_proof_at and datetime.fromisoformat(check['report_finished_at']) <= price_proof_at):
                continue
        reference = (check.get('actual') or {}).get('reference_factors')
        if (factors and reference and rule == 'source_reread' and check['status'] == 'action'
                and snapshot and check.get('target') == snapshot.get('requested_target')
                and len(factors) == len(reference)
                and all(a['id'] == b['id'] and a['coefficient'] == b['coefficient']
                        and abs(a['subscore'] - b['subscore']) < 1e-10
                        for a, b in zip(factors, reference, strict=True))):
            continue
        if snapshot and rule == 'source_reread' and check['status'] == 'action':
            reference = (check.get('actual') or {}).get('reference_values')
            series_key = {'ndx_pe': 'pe_ratio', 'ndx_pb': 'pb_ratio'}.get(check['dataset'], check['dataset'])
            if check['dataset'] == 'model':
                series_key = check['field']
            rows = (publication or {}).get('rows', []) if check['dataset'] == 'price:QQQM' else snapshot['series'].get(series_key, {}).get('observations', [])
            current = {r['date']: r for r in rows}
            if reference and not (check.get('actual') or {}).get('missing_dates') and all(
                    day in current and all(current[day].get(f) == v for f, v in values.items())
                    for day, values in reference.items()):
                continue
        if check['status'] == 'action' and confirmed and (dependent or protected) and affected:
            reasons.append({'key': check['key'], 'dataset': check['dataset'], 'rule': rule,
                            'reason': '已确认相关数据质量问题尚未正向核验恢复', 'report_id': check['report_id']})
    return reasons


def protection_issues(conn):
    """Recheck the retained first hashes locally before publishing new results."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        return []
    row = conn.execute('SELECT payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
    if row is None:
        return []
    baseline = json.loads(row[0]).get('protected', {})
    reasons = []
    for table, hashes in baseline.items():
        # Only use known append-only business tables, never an arbitrary report identifier.
        if table not in {'observations', 'publications', 'raw_batches', 'dashboard_publications', 'score_records',
                         'score_snapshots', 'tracking_versions', 'tracking_inputs', 'tracking_accounts',
                         'tracking_decisions', 'tracking_executions', 'tracking_events'}:
            continue
        current = {str(r[0]): digest(tuple(r)[1:]) for r in conn.execute(f'SELECT rowid,* FROM {table}')}
        changed = [k for k, value in hashes.items() if current.get(k) != value]
        if changed:
            reasons.append({'rule': 'append_only', 'dataset': table, 'reason': '原始记录保护核验失败', 'changed_rows': changed})
    return reasons


@snapshot_projection
def _eligibility_snapshot(conn, snapshot_id, *, include_inputs=False):
    row = conn.execute('SELECT payload FROM score_snapshots WHERE id=?', (snapshot_id,)).fetchone()
    if not row:
        return None
    snapshot = json.loads(row[0])
    return snapshot if digest(snapshot) == snapshot_id else None


def _verified_record(conn, record, decision, now):
    from .scoring_input_guard import VERSION as qualification_version
    from .scoring_input_guard import active

    saved = conn.execute("""SELECT symbol,date,model_version,record_kind,observed_at,snapshot_id,payload
                            FROM score_records WHERE id=?""", (record["record_id"],)).fetchone()
    if (not saved or tuple(saved[:4]) != tuple(record[k] for k in ("symbol", "date", "model_version", "record_kind"))
            or saved["snapshot_id"] != record["input_snapshot_id"] or json.loads(saved["payload"]) != record
            or digest({k: v for k, v in record.items() if k != "record_id"}) != record["record_id"]):
        return False
    observed = datetime.fromisoformat(saved["observed_at"])
    source = conn.execute("SELECT collected_at FROM score_snapshots WHERE id=?", (saved["snapshot_id"],)).fetchone()
    if (not source or observed.utcoffset() is None or datetime.fromisoformat(source[0]) > observed
            or (now is not None and observed > now)):
        return False
    if decision is None:
        return not active(observed)
    if (decision.get("status") != "passed" or decision.get("reasons")
            or decision.get("record_id") != record["record_id"]
            or decision.get("snapshot_id") != record["input_snapshot_id"]
            or decision.get("target") != record["date"] or decision.get("model_version") != record["model_version"]
            or digest({k: v for k, v in decision.items() if k != "id"}) != decision.get("id")):
        return False
    receipt = conn.execute("""SELECT target,model_version,checked_at,snapshot_id,record_id,payload
                              FROM score_admissions WHERE id=?""", (decision["id"],)).fetchone()
    if (not receipt or any(receipt[k] != decision.get(k) for k in receipt.keys() if k != "payload")
            or json.loads(receipt["payload"]) != decision):
        return False
    if not active(observed):
        return True
    proof = decision.get("input_qualification")
    return (isinstance(proof, dict) and proof.get("status") == "passed"
            and proof.get("version") == qualification_version and proof.get("consumer") == "量化评分"
            and proof.get("snapshot_sha256") == record["input_snapshot_id"] and proof.get("candidate") == record
            and all(proof.get(k) == decision[k] for k in ("checked_at", "target", "model_version"))
            and bool(proof.get("catalog_version")) and isinstance(proof.get("fields"), list) and bool(proof["fields"])
            and all((proof.get("recomputed") or {}).get(k) is True
                    for k in ("inputs_match", "score_matches", "factors_match"))
            and proof.get("invalid") == [] and proof.get("unverified") == [])


def score_eligible(conn, record, *, now=None):
    try:
        return _eligible(conn, record, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        # A malformed stored record cannot authorize an account decision.
        return False


def _eligible(conn, record, now):
    """Legacy records remain visible; newly protected records require matching proof."""
    snapshot = _eligibility_snapshot(conn, record['input_snapshot_id'], include_inputs=False)
    if not snapshot:
        return False

    def lookup(key):
        row = conn.execute('SELECT observed_at,payload FROM score_records WHERE id=?', (key,)).fetchone()
        if row and (now is None or datetime.fromisoformat(row[0]) <= now):
            return json.loads(row[1])
        return None

    decision = record_admission(record, _decisions(conn, record['date'], record['model_version'], now=now), lookup)
    current = None
    for row in conn.execute("SELECT published_at,CASE WHEN json_type(payload,'$.revision_assessment') IS NULL THEN '{}' ELSE json_object('revision_assessment',json_extract(payload,'$.revision_assessment')) END payload FROM publications ORDER BY id DESC"):
        if now is None or datetime.fromisoformat(row['published_at']) <= now:
            current = json.loads(row['payload'])
            break
    if current and current.get('revision_assessment', {}).get('blocked') and not score_only_dividend(record.get('symbol'), snapshot):
        return False
    publication = {'rows': snapshot.get('prices', []),
                   'revision_assessment': (decision or {}).get('price_assessment') or {}} if snapshot else None
    proof_at = datetime.fromisoformat(decision['checked_at']) if decision else None
    if confirmed_input_issues(conn, snapshot=snapshot, publication=publication, now=now, price_proof_at=proof_at,
                              symbol=record.get('symbol', 'QQQM'), factors=record.get('factors')):
        return False
    return _verified_record(conn, record, decision, now)

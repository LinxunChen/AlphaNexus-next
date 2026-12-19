"""Associate a later confirmed point conflict with the original scores that used it."""
import json

from .pipeline import digest
from .score_admission import make_admission, persist_admission, read_admission


def unresolved(conn, target):
    """Only a still-current, bound conflict can be closed by later agreement."""
    rows = conn.execute("""SELECT a.payload FROM score_admissions a
        WHERE a.target<=? AND a.model_version IN ('159209-PCDD-RESEARCH-OBS-v1','159209-PCDD-RESEARCH-OBS-v3')
        AND json_extract(a.payload,'$.reasons[0].index_conflict_dates') IS NOT NULL
        AND a.rowid=(SELECT max(b.rowid) FROM score_admissions b
                     WHERE b.target=a.target AND b.model_version=a.model_version AND b.record_id IS NOT NULL)""", (target,))
    return [json.loads(r[0]) for r in rows]


def disputed_dates(conn, target):
    pending = {day for decision in unresolved(conn, target)
               for day in decision['reasons'][0]['index_conflict_dates']}
    # There may not yet be an original for the first disputed date.
    unscored = set()
    attempts = conn.execute("""SELECT json_extract(payload,'$.source_failure.conflicts'),
        json_extract(payload,'$.reconciled_index_dates') FROM score_attempts
        WHERE target<=? AND (json_extract(payload,'$.source_failure.classification')='source_value_conflict'
        OR json_type(payload,'$.reconciled_index_dates')='array') ORDER BY id""", (target,))
    for conflicts, matched in attempts:
        if conflicts:
            unscored.update(json.loads(conflicts))
        if matched:
            unscored.difference_update(json.loads(matched))
    return sorted(pending | unscored)


def preserve_independent_block(path, target, version, failure):
    from .storage import connection
    if failure.get('classification') not in {'source_value_conflict', 'index_conflict_pending'}:
        return None
    with connection(path, readonly=True) as conn:
        current = read_admission(conn, target, version)
    if not current or current.get('status') != 'blocked':
        return None
    for reason in current['reasons']:
        detail = reason.get('source_failure') or {}
        same_input_gap = (detail.get('classification')=='missing_required_values'
                          and detail.get('missing') and all(x.get('series')=='index_total' for x in detail['missing']))
        if not same_input_gap and detail.get('classification') not in {'source_value_conflict', 'index_conflict_pending'}:
            return current
    return None


def reconcile_scores(conn, result, snapshot, stamp, writer_id):
    failure = result.get('source_failure') or {}
    conflicts = failure.get('conflicts') if failure.get('classification') == 'source_value_conflict' else None
    target = result['target']
    version = result['model_version']
    if conflicts:
        # A disputed historical point affects later scores only when the recorded
        # running peak or the candidate replacement peak can change their drawdown.
        records = conn.execute("""SELECT r.id,r.date,r.payload,r.snapshot_id,s.payload FROM score_records r
            JOIN score_snapshots s ON s.id=r.snapshot_id
            WHERE r.symbol='159209' AND r.model_version=? AND r.record_kind='original'
            AND r.date BETWEEN ? AND ?""", (version, min(conflicts), target))
        for record_id, day, payload, snapshot_id, raw in records:
            original = json.loads(payload)
            bound = json.loads(raw)
            if original['input_snapshot_id'] != snapshot_id or digest(bound) != snapshot_id:
                raise ValueError('红利质量原评分的输入证据绑定失效')
            points = {r['date']: r['value'] for r in bound['series']['index_total']['observations']}
            peak = max(points.values())
            suspect = {d: row for d, row in conflicts.items() if d in points}
            used = sorted(d for d, row in suspect.items() if d == day or
                          (points[d] == peak and not any(v == peak for k, v in points.items() if k not in suspect))
                          or any(v is not None and v > peak for v in row.values()))
            if not used:
                continue
            current = read_admission(conn, day, version)
            own_failure = (current or {}).get('reasons', [])
            if (len(own_failure)==1 and own_failure[0].get('source_failure')==failure
                    and own_failure[0].get('rule')=='required_inputs' and current.get('record_id') is None):
                earlier = conn.execute("""SELECT payload FROM score_admissions WHERE target=? AND model_version=?
                    AND id!=? ORDER BY rowid DESC LIMIT 1""", (day, version, current['id'])).fetchone()
                current = json.loads(earlier[0]) if earlier else None
            if (current and current.get('status')=='blocked' and
                    not any(r.get('index_conflict_dates') for r in current.get('reasons', []))):
                continue
            if current and current.get('reasons'):
                prior = current['reasons'][0].get('index_conflict_dates', [])
                if prior and set(used) <= set(prior):
                    continue
                used = sorted(set(used).union(prior))
            reason = dict(rule='source_revision', index_conflict_dates=used, source_failure=failure)
            decision = make_admission(day, version, stamp, snapshot=bound, record_id=record_id, reasons=[reason])
            persist_admission(conn, decision, writer_id)
    elif result.get('status') == 'complete' and snapshot:
        delivery = snapshot.get('index_delivery') or {}
        verified = delivery.get('matched_values', {})
        if delivery.get('reconciled_index_dates'):
            result['reconciled_index_dates'] = delivery['reconciled_index_dates']
        for decision in unresolved(conn, target):
            latest = read_admission(conn, decision['target'], version)
            if latest and latest['id'] != decision['id']:
                reasons = latest.get('reasons', [])
                if not (reasons and all((r.get('source_failure') or {}).get('classification') == 'index_conflict_pending' for r in reasons)):
                    continue
            if len(decision['reasons']) != 1 or decision['reasons'][0].get('rule') != 'source_revision':
                continue
            row = conn.execute('SELECT payload FROM score_snapshots WHERE id=?', (decision['snapshot_id'],)).fetchone()
            bound = json.loads(row[0]) if row else {}
            if digest(bound) != decision['snapshot_id']:
                raise ValueError('红利质量待复核评分的输入证据绑定失效')
            values = {r['date']: r['value'] for r in bound['series']['index_total']['observations']}
            dates = decision['reasons'][0]['index_conflict_dates']
            if not all(day in verified and verified[day] == values.get(day) for day in dates):
                continue
            # Restore only our own review, for an original that had really passed.
            earlier = conn.execute("""SELECT payload FROM score_admissions WHERE record_id=?
                AND snapshot_id=? AND json_extract(payload,'$.reasons[0].index_conflict_dates') IS NULL
                ORDER BY rowid DESC LIMIT 1""",
                (decision['record_id'], decision['snapshot_id'])).fetchone()
            if earlier and json.loads(earlier[0])['status'] == 'passed':
                recovered = make_admission(decision['target'], version, stamp, snapshot=bound, record_id=decision['record_id'])
                recovered['index_recheck'] = dict(dates=dates, capture=delivery['capture'])
                recovered['id'] = digest({k:v for k,v in recovered.items() if k != 'id'})
                persist_admission(conn, recovered, writer_id)

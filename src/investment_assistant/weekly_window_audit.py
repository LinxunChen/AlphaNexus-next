"""Compare a daily brief to the dated display-window checks in its original inspection."""
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .asset_catalog import ASSETS
from .data_reminder_content import _window_context
from .history_dispositions import project
from .incident_facts import NAMES, display_name
from .quality_dimensions import inactive_check, window_endpoint_roles, window_gap_dates

MARKETS = {asset['symbol']: asset['market'] for asset in ASSETS}


def _read_windows(db, run_id):
    row = db.execute("""SELECT q.finished_at, r.status, json_extract(q.payload,'$.model_definition_id') AS model
        FROM quality_reports q JOIN runs r ON r.id=q.run_id AND r.revision=q.snapshot_sha256
        AND r.finished_at=q.finished_at AND r.mode='quality_'||q.mode
        WHERE q.run_id=? AND json_extract(q.payload,'$.run_id')=q.run_id
        AND json_extract(q.payload,'$.finished_at')=q.finished_at
        AND json_extract(q.payload,'$.snapshot_sha256')=q.snapshot_sha256""", (run_id,)).fetchone()
    if not row:
        return None
    checks = []
    if row['status'] == 'complete':
        records = db.execute("""SELECT j.value FROM quality_reports q,json_each(diagnostic_checks(q.payload)) j
            WHERE q.run_id=? AND json_extract(j.value,'$.rule')='observation_window'
            AND json_extract(j.value,'$.status') IN ('limit','unknown')""", (run_id,))
        for (encoded,) in records:
            check = json.loads(encoded)
            if check.get('evaluated_in_run', True) and not inactive_check(check) and window_gap_dates(check):
                checks.append(check)
    evaluated = project(checks, model_definition_id=row['model'])
    return row['finished_at'], checks, {c['key']: c for c in evaluated['checks']}, {
        c['key']: c['reviewed_at'] for c in evaluated['registered']
    }


def _reviewed_by(stamp, cutoff):
    if len(stamp) == 10:  # Without a time, only the following local day establishes prior knowledge.
        return stamp < cutoff.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
    reviewed = datetime.fromisoformat(stamp)
    return reviewed.tzinfo is not None and reviewed <= cutoff


def obligations(db, messages):
    rows, cache = [], {}
    for msg in messages:
        if msg['payload'].get('kind', 'daily') != 'daily':
            continue
        cut = datetime.fromisoformat(msg['payload'].get('score_brief_as_of') or msg['at'].isoformat())
        for batch in msg['payload'].get('batches', ()):
            packet = batch.get('evidence') or {}
            run_id, market = packet.get('report_id'), batch.get('market')
            if not run_id or market not in {'CN', 'US'}:
                continue
            common = dict(message_id=msg['id'], report_id=run_id, market=market, session=batch.get('session'))
            if run_id not in cache:
                cache[run_id] = _read_windows(db, run_id)
            report = cache[run_id]
            if not report or report[0] != packet.get('checked_at') or datetime.fromisoformat(report[0]) > cut:
                rows.append({**common, 'state': 'evidence_gap'})
                continue
            _, raw, projected, reviewed = report
            for original in raw:
                key = original['key']
                # A disposition established later cannot extinguish the earlier duty to report.
                check = projected.get(key) if key not in reviewed or _reviewed_by(reviewed[key], cut) else original
                if not check:
                    continue
                roles = window_endpoint_roles(check)
                for day in window_gap_dates(check):
                    for asset in (s for s in check.get('assets', ()) if MARKETS.get(s) == market):
                        # Project only this date so two missing endpoints have distinct notice obligations.
                        cell = {**check, 'window_missing_dates': [day]}
                        if day in roles:
                            cell['actual'] = {**check['actual'], 'missing_endpoint_dates': [day]}
                        group = {'source': check['source'], 'assets': [asset], 'checks': [cell]}
                        ids, _ = _window_context(group, market, '')
                        for identity in ids:
                            rows.append({**common, 'notice_id': identity, 'dataset': check['dataset'],
                                         'field': check['field'], 'source': check['source'], 'asset': asset,
                                         'missing_date': day, 'checked_at': report[0],
                                         **({'endpoint_role': roles[day]} if day in roles else {})})
    return rows


def _describes(text, fact, *, bound=False):
    """Require the actual asset, measure, absent observation and unavailable period in the same notice."""
    field = fact['field']
    if not field.startswith('change:') or not field[7:].isdecimal():
        return False
    label = display_name(fact['dataset'])
    clauses = re.split('[。！？]', text)
    for index, clause in enumerate(clauses):
        if not (NAMES.get(fact['asset'], fact['asset']) in clause or fact['asset'] in clause):
            continue
        if not (fact['dataset'] in clause or label != '展示数据' and label in clause):
            continue
        if role := fact.get('endpoint_role'):
            label_role = '期初' if role == 'start' else '期末'
            if not re.search(re.escape(fact['missing_date']) + r'\s*的' + label_role + '点位', clause):
                continue
        periods = re.findall(r'(\d+(?:\s*[、和与，,]\s*\d+)*)\s*期变化暂不可用', clause)
        extra = any(re.fullmatch(r'\s*另有缺值日期 (?:\d{4}-\d{2}-\d{2}[、]?)+\s*', tail)
                    and fact['missing_date'] in tail for tail in clauses[index + 1:]) if bound else False
        if ((fact['missing_date'] in clause or extra) and '缺少' in clause
                and any(field[7:] in re.findall(r'\d+', span) for span in periods)):
            return True
    return False


def compare(rows, messages, body_verified, occupied):
    by_id = {m['id']: m for m in messages}
    marks: dict[str, list[tuple]] = {}
    for msg in messages:
        for item in msg['payload'].get('rendered_notices', ()):
            if body_verified(item, msg):
                marks.setdefault(item['id'], []).append((msg, item))
    earlier: dict
    results, earlier = [], {}
    for row in sorted(rows, key=lambda r: by_id[r['message_id']]['at']):
        identity = row.get('notice_id')
        if not identity:
            results.append(row)
            continue
        msg = by_id[row['message_id']]
        proofs = [(m, n) for m, n in marks.get(identity, ())
                  if m['at'] <= msg['at'] and n.get('kind') == 'context'
                  and n.get('market') == row['market'] and row['asset'] in n.get('assets', ())
                  and row['dataset'] in n.get('datasets', ()) and _describes(n['body_excerpt'], row, bound=True)]
        prior = next((m for m, _ in proofs if m['id'] != msg['id'] and occupied(m)), earlier.get(identity))
        own = any(m['id'] == msg['id'] for m, _ in proofs)
        if prior:
            verdict, proof = 'previously_disclosed', prior
        elif own or _describes(msg['text'], row):
            verdict, proof = ('rendered' if occupied(msg) else 'rendered_without_channel_acceptance'), msg
        else:
            verdict, proof = 'no_bound_body', None
        if verdict == 'rendered':
            earlier[identity] = msg
        results.append({**row, 'state': verdict, 'proof_message_id': proof['id'] if proof else None})
    return results

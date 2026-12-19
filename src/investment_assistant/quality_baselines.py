"""Verify late comparison inputs without rewriting their original absence."""

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .observation_models import model_for_version
from .pipeline import digest
from .storage import assert_symbol, connection


def _recovered_baseline(check, saved, now, version, definition_id):
    """Recheck the old presence gate against this audit's captured records."""
    if (check.get('field') != 'comparison_baseline' or check.get('rule') != 'evaluation'
            or check.get('status') != 'unknown'):
        return None
    missing = check.get('actual') or {}
    if (missing.get('model_version') != version or missing.get('error_type') is not None
            or check.get('target') != missing.get('target')
            or check.get('dataset') != str(missing.get('symbol')) + ':model'):
        return None
    snapshots = {s['id']: s for s in saved['snapshots']}
    for row in reversed(saved['records']):
        value = row['payload']
        snapshot = snapshots.get(row['snapshot_id'])
        if (row.get('symbol') != missing.get('symbol') or row['date'] != missing.get('target')
                or row['model_version'] != version or row['record_kind'] not in ('original', 'recomputed')
                or value.get('model_definition_id') != definition_id or not snapshot):
            continue
        if (datetime.fromisoformat(row['observed_at']) > now
                or datetime.fromisoformat(snapshot['collected_at']) > now
                or digest(snapshot['payload']) != row['snapshot_id']):
            continue
        return dict(symbol=missing['symbol'], target=missing['target'], model_version=version,
                    model_definition_id=definition_id, record_id=row['id'], snapshot_id=row['snapshot_id'],
                    observed_at=row['observed_at'], collected_at=snapshot['collected_at'],
                    record_kind=row['record_kind'], checked_at=now.isoformat())
    return None


def observation_baseline_recoveries(primary, checks, now):
    """Pin each registered store while checking the scores cited by its old gaps."""
    pending: dict[str, list[dict]] = {}
    for check in checks:
        if (check.get('field'), check.get('rule'), check.get('status')) != ('comparison_baseline', 'evaluation', 'unknown'):
            continue
        symbol = (check.get('actual') or {}).get('symbol')
        if symbol and symbol != 'QQQM':
            pending.setdefault(symbol, []).append(check)
    if not pending or not primary.execute("SELECT 1 FROM sqlite_schema WHERE name='observation_models'").fetchone():
        return {}

    recovered = {}
    for symbol, path in primary.execute('SELECT symbol,path FROM observation_models'):
        if symbol not in pending:
            continue
        try:
            with connection(Path(path), readonly=True) as conn:
                assert_symbol(conn, symbol)
                activation = conn.execute("""SELECT id,payload,activated_at FROM model_activation
                    WHERE julianday(activated_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1""", (now.isoformat(),)).fetchone()
                if not activation or datetime.fromisoformat(activation['activated_at']) > now:
                    continue
                admission = json.loads(activation['payload'])
                model = model_for_version(admission['model_version'])
                definition_id = digest(model.definition())
                if (model.SYMBOL != symbol or admission.get('symbol') != symbol or admission.get('status') != 'passed'
                        or activation['id'] != digest(admission) or admission.get('model_definition_id') != definition_id):
                    continue
                for check in pending[symbol]:
                    if check['actual'].get('model_version') != model.VERSION:
                        continue
                    rows = conn.execute("""SELECT r.*,s.collected_at,s.payload AS input_payload
                        FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id
                        WHERE r.symbol=? AND r.date=? AND r.model_version=?
                        AND r.record_kind IN ('original','recomputed') ORDER BY r.rowid DESC""",
                        (symbol, check['target'], model.VERSION))
                    for row in rows:
                        record = dict(row)
                        snapshot = dict(id=record['snapshot_id'], collected_at=record.pop('collected_at'),
                                        payload=json.loads(record.pop('input_payload')))
                        inputs = snapshot['payload']
                        if (not isinstance(inputs, dict) or inputs.get('symbol') != symbol
                                or inputs.get('requested_target') != check['target']):
                            continue
                        record['payload'] = json.loads(record['payload'])
                        payload = record['payload']
                        if (payload.get('record_id') != record['id'] or payload.get('input_snapshot_id') != snapshot['id']
                                or any(payload.get(k) != record[k] for k in ('symbol', 'date', 'model_version', 'record_kind'))
                                or digest({k: v for k, v in payload.items() if k != 'record_id'}) != record['id']):
                            continue
                        result = _recovered_baseline(check, {'records': [record], 'snapshots': [snapshot]},
                                                     now, model.VERSION, definition_id)
                        if result:
                            recovered[check['key']] = {**result, 'activation_id': activation['id']}
                            break
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            # Keep the observed gap if its registered store or identity cannot be verified.
            continue
    return recovered

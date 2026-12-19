"""Read the account version used by a page without decoding retired ledgers."""
import hashlib
import json
from functools import lru_cache
from math import isfinite

from .web_read_cache import snapshot_projection


@snapshot_projection
def active_tracking(conn, tracking_id, *, friction=None, include_inputs=False):
    # The caller has already resolved the activation as of its request time.
    # Keep the original row ordering and public_tracking's time guards.
    result: dict = {'inputs': []}
    for name in ('versions', 'accounts', 'decisions', 'executions', 'events'):
        key = 'id' if name == 'versions' else 'version'
        where, args = f'{key}=?', [tracking_id]
        if name == 'accounts' and friction is not None:
            where += ' AND friction=?'
            args.append(friction)
        result[name] = []
        for row in conn.execute(f'SELECT * FROM tracking_{name} WHERE {where} ORDER BY rowid', args):
            value = dict(row)
            value['payload'] = json.loads(value['payload'])
            result[name].append(value)
    return result


def later_valuations(conn, activation, now, friction):
    """Bind approved later marks to the original account and verify their NAV arithmetic."""
    from datetime import datetime
    from hashlib import sha256
    from pathlib import Path

    registry = json.loads((Path(__file__).resolve().parents[2] / 'config/account-later-valuations.json').read_text())
    reports = registry if isinstance(registry, list) else [registry]
    version = activation['tracking_id']
    result = []
    for report in reports:
        if (report['tracking_id'] != version or report['model_version'] != activation['model_version']
                or datetime.fromisoformat(report['observed_at']) > now):
            continue
        for row in report['rows']:
            if friction is not None and row['friction'] != friction:
                continue
            original = conn.execute(
                'SELECT payload FROM tracking_accounts WHERE version=? AND friction=? AND strategy=? AND date=?',
                (version, row['friction'], row['strategy'], row['date']),
            ).fetchone()
            if not original or sha256(original[0].encode()).hexdigest() != row['original_payload_sha256']:
                continue
            account = json.loads(original[0])
            price = report.get('anchored_close')
            values = (price, account.get('cash'), account.get('shares'), row['valuation'])
            usable = (report['kind'] == 'later_valuation' and bool(report.get('price_revision'))
                      and bool(report.get('price_run_id')) and bool(report.get('price_anchor'))
                      and report['price_anchor'] == activation.get('price_anchor')
                      and account.get('nav') is None and account.get('gap') == 'closing price missing'
                      and account.get('cash_valid') is True
                      and all(type(v) in (float, int) and isfinite(v) for v in values)
                      and price > 0 and row['valuation'] >= 0
                      and row['valuation'] == account['cash'] + account['shares'] * price)
            result.append({**row, 'kind': report['kind'], 'observed_at': report['observed_at'],
                           'price_revision': report['price_revision'], 'statistics_eligible': usable})
    return result

def tiingo_proxy_view(directory):
    """Publish only the independently calculated QQQ model's long-history view."""
    path = directory / "QQQ-R006-tracking.json"
    try:
        fingerprint = path.with_suffix(".json.sha256").read_text().strip()
        return [_proxy_file(path, fingerprint, path.stat().st_mtime_ns)]
    except (OSError, ValueError, KeyError, TypeError):
        return []


@lru_cache(maxsize=2)
def _proxy_file(path, fingerprint, modified):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != fingerprint:
        raise ValueError("QQQ research view fingerprint mismatch")
    value = json.loads(raw)
    receipt = value["price_capture"]["source_receipt"]
    if (value["symbol"] != "QQQ" or value["price_source"] != "tiingo"
            or value["model_version"] != "QQQ-R006-v1" or receipt["provider"] != "tiingo"
            or receipt["symbol"] != "QQQ" or len(value["scenarios"]) != 9):
        raise ValueError("QQQ research identity or accounts differ")
    from .tracking import FRICTIONS, STRATEGIES
    if {(s["strategy"], s["friction"]) for s in value["scenarios"]} != {
            (strategy, cost) for strategy in STRATEGIES for cost in FRICTIONS}:
        raise ValueError("QQQ research account set differs")
    return value

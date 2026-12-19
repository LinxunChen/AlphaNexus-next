"""Read-only idle checks for the primary worker before it claims the account writer."""

import json
import sqlite3
from datetime import datetime, timedelta

from . import tracking
from .market_clock import calendar, timing
from .pipeline import digest
from .score_admission import confirmed_input_issues, protection_issues
from .storage import assert_symbol, connection, latest


def _idle_status(path, now, model_version, definition):
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, 'QQQM')
        active = conn.execute("SELECT started_at FROM runs WHERE status='running' ORDER BY started_at DESC LIMIT 1").fetchone()
        if active:
            if datetime.fromisoformat(active[0]) >= now - timedelta(minutes=10):
                return {'status': 'busy'}
            return None  # The account writer owns expired-lease handling.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone():
            return None
        version = tracking._tracking_version(conn, 'QQQM', now)
        if version is None:
            return None
        metadata = json.loads(version['payload'])
        market = metadata.get('market', 'US')
        exchange = calendar(market)
        session = exchange.date_to_session(now.astimezone(exchange.tz).date().isoformat(), direction='previous')
        if exchange.session_open(session).to_pydatetime() <= now < exchange.session_close(session).to_pydatetime():
            return None  # All intraday settlements keep the original entry point.
        if (tracking._state(conn, version['id'], 0.0, 'model')['date'] < timing(now, market)['expected_session']
                or digest(metadata['execution']) != digest(tracking.execution_contract(metadata))
                or model_version is not None and metadata['model_version'] != model_version
                or definition is not None and metadata['model_definition_id'] != definition):
            return None
        prices = latest(conn)
        faults = confirmed_input_issues(conn, symbol='QQQM', now=now)
        if any(i.get('dataset') == 'price:QQQM' or i.get('rule') in {'append_only', 'quality_origin'} for i in faults):
            return {'status': 'quality_blocked', 'reason': '价格或保护核验尚未恢复；所有账户保留'}
        from .revision_review import account_revision_issue
        if (prices and (prices.get('revision_assessment', {}).get('blocked') or account_revision_issue(conn, prices))) or protection_issues(conn):
            return {'status': 'quality_blocked', 'reason': '行情修订或原始记录保护未通过；账户保留，不推进受影响步骤'}
        return {'status': 'already_recorded', 'tracking_id': version['id']}


def advance_primary(path, source, now, *, model_version, model_definition_id, scheduled):
    if scheduled and now.tzinfo is not None:
        try:
            idle = _idle_status(path, now, model_version, model_definition_id)
        except (ValueError, TypeError, KeyError, IndexError, sqlite3.Error):
            idle = None  # Older or incomplete schemas keep the canonical account checks and error ordering.
        if idle is not None:
            return idle
    return tracking.advance_tracking(path, source, now, model_version=model_version,
                                     model_definition_id=model_definition_id, scheduled=scheduled)

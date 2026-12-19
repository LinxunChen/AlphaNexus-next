"""Explain a new session's score after a proven outage. Never reconcile or fill the old gap."""

import json
import sqlite3
from collections import defaultdict
from datetime import datetime

from .ai_observation_store import _db, _stamp
from .asset_catalog import ASSETS
from .market_clock import calendar
from .pipeline import digest
from .score_brief import SHORT_NAMES

SIDES = {'ai_scores': 'AI评分', 'scores': '量化评分'}


def _prior(conn, market, session, now):
    from .market_notifications import session_brief_time

    day = session_brief_time(market, session).date().isoformat()
    rows = conn.execute("""SELECT id,payload FROM messages WHERE day=? AND status IN ('accepted','ambiguous')
        AND coalesce(json_extract(payload,'$.kind'),'daily')='daily' ORDER BY rowid DESC""", (day,))
    for message, raw in rows:
        payload = json.loads(raw)
        for batch in payload.get('batches', ()):
            if (batch['market'], batch['session']) == (market, session) and datetime.fromisoformat(
                    payload['score_brief_as_of']) <= now:
                return message, batch['evidence']
    return None, {}


def _ai_block(primary, market, session, old, now):
    """A missing AI row may still produce a late score. Require a terminal judgment."""
    from .market_notifications import score_deadline

    symbol = old['symbol']
    with _db(primary) as conn:
        if conn is None:
            return None
        row = conn.execute("""SELECT * FROM judgments WHERE symbol=? AND session=? AND state='failed'
            AND generated_at IS NULL AND result IS NULL AND enqueued_at<=? AND ready_at<=?""",
            (symbol, session, _stamp(now), now.timestamp())).fetchone()
        if not row:
            return None
        snapshot = json.loads(row['snapshot'])
        if (snapshot['symbol'], snapshot['market'], snapshot['session']) != (symbol, market, session):
            return None
        meta = json.loads(row['metadata'])
        from .ai_evidence import judgment_version

        model = judgment_version(meta, snapshot.get('currency'), snapshot.get('index'))
        if old.get('expected_model_version') and old['expected_model_version'] != model:
            return None
        if row['attempts'] > 0:
            return dict(cause='failed', snapshot=digest(snapshot), model=model)
        proof = meta['input_qualification']
        check = dict(symbol=symbol, session=session, checked_at=row['enqueued_at'], proof=proof)
        receipt = conn.execute('SELECT payload FROM input_qualification_checks WHERE id=?', (digest(check),)).fetchone()
        if (not receipt or json.loads(receipt[0]) != check or proof['snapshot_sha256'] != digest(snapshot)
                or proof['status'] != 'blocked' or not proof['missing_required']):
            return None
        quote = snapshot.get('quote') or {}
        late = ('quote.close' in proof['missing_required'] and quote.get('date') == session
                and quote.get('collected_at') and score_deadline(market, session)
                < datetime.fromisoformat(quote['collected_at']) <= datetime.fromisoformat(row['enqueued_at']))
        return dict(cause='late_close' if late else 'blocked', receipt=digest(check), model=model)


def _quant_block(conn, market, session, old, message):
    version = old.get('expected_model_version')
    if not version or not conn.execute("""SELECT 1 FROM score_brief_gaps WHERE market=? AND session=?
            AND symbol=? AND model=? AND original_message=? AND original_status=?""",
            (market, session, old['symbol'], version, message, old['status'])).fetchone():
        return None
    failure = old.get('failure_evidence') or {}
    if (failure.get('id') and failure.get('model_version') == version and failure.get('target') == session
            and failure.get('kind') in {'score_attempt', 'score_admission'}):
        return dict(cause='blocked', failure=failure, model=version)
    deadline = old.get('business_outcome', {}).get('deadline_fact') or {}
    if deadline.get('status') == 'blocked' and deadline.get('admission'):
        return dict(cause='blocked', admission=deadline['admission'], model=version)
    return None


def _summary(market, side, cause, count, symbols):
    roster = {a['symbol'] for a in ASSETS if a['market'] == market}
    all_assets = set(symbols) == roster
    subject = ('四只 ETF' if all_assets and market == 'CN' and len(symbols) == 4
               else '、'.join(SHORT_NAMES.get(s, s) for s in symbols))
    label = SIDES[side]
    if count > 1:
        return f'{subject} {label}在连续缺失 {count} 个交易日后恢复。'
    if cause == 'late_close':
        return f'上个交易日收盘行情晚到，{subject} 的 {label}本期已恢复。'
    return f'{subject} {label}上个交易日暂停，本期已恢复。'


def recoveries(primary, conn, batch, late_scores, now):
    """Follow adjacent delivered trading days only. Substituting a new version never repairs the past."""
    market, session = batch['market'], batch['session']
    current = {(side, s['symbol']): s for side in SIDES for s in batch['evidence'].get(side, ())
               if s['status'] == 'current' and s.get('record_id') and s.get('score') is not None
               and s.get('date') == session == s.get('target') and s.get('model_version')}
    late = {('ai_scores' if s.get('score_kind') == 'ai' else 'scores', s['symbol'], s['session'])
            for s in late_scores if s.get('market') == market}
    history: dict[tuple[str, str], list[dict]] = {key: [] for key in current}
    pending = set(current)
    cal = calendar(market)
    while pending and session > cal.first_session.date().isoformat():
        try:
            session = cal.previous_session(session).date().isoformat()
            message, prior = _prior(conn, market, session, now)
            rows = {(side, s['symbol']): s for side in SIDES for s in prior.get(side, ())}
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
            break
        again = set()
        for side, symbol in pending:
            old = rows.get((side, symbol))
            if (not old or old.get('target') != session or old.get('status') not in ('missing', 'blocked', 'failed', 'unverified')
                    or (side != 'ai_scores' and old['status'] == 'unverified')
                    or (side, symbol, session) in late):
                continue
            try:
                fact = (_ai_block(primary, market, session, old, now) if side == 'ai_scores'
                        else _quant_block(conn, market, session, old, message))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, sqlite3.Error):
                continue
            if fact:
                history[side, symbol].append(dict(session=session, message=message, **fact))
                again.add((side, symbol))
        pending = again

    groups: dict[tuple[str, str, int], dict] = defaultdict(dict)
    for (side, symbol), score in current.items():
        gaps = history[side, symbol]
        if gaps:
            groups[side, gaps[0]['cause'], len(gaps)][symbol] = dict(
                record=score['record_id'], model=score['model_version'], gaps=gaps)
    notices = []
    for (side, cause, count), evidence in groups.items():
        summary = _summary(market, side, cause, count, evidence)
        identity = digest(['score-resumed-v1', market, batch['session'], side, sorted(evidence)])
        notices.append(dict(id=identity, kind='score_recovery', market=market, summary=summary,
                            body_excerpt=summary, side=side, evidence=evidence))
    return notices

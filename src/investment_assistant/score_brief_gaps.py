"""Carry the exact missing score rows from a delivered brief into the next regular one."""
import json
import sqlite3
from datetime import datetime
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from zoneinfo import ZoneInfo

READ_ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error)


def _open_gaps(conn, message_id, sent_at, batches):
    for batch in batches:
        if not all(batch.get(k) for k in ('market', 'session', 'due_at', 'evidence')):
            continue
        for score in batch['evidence'].get('scores', ()):
            if score['status'] == 'current':
                continue
            conn.execute('INSERT OR IGNORE INTO score_brief_gaps VALUES (?,?,?,?,?,?,?,?)',
                         (batch['market'], batch['session'], score['symbol'], score.get('expected_model_version'),
                          message_id, sent_at, batch['due_at'], score['status']))
        for score in batch['evidence'].get('ai_scores', ()):
            if score['status'] in {'missing', 'unverified'}:
                conn.execute('INSERT OR IGNORE INTO ai_score_brief_gaps VALUES (?,?,?,?,?,?,?)',
                             (batch['market'], batch['session'], score['symbol'],
                              score.get('expected_model_version'), message_id, sent_at, score['status']))


def _ensure_gap_tables(conn):
    # Keep the original gap for dated reviews and recovery messages. Only retire the polling obligation.
    conn.execute('''CREATE TABLE IF NOT EXISTS score_brief_gap_closures(
        kind TEXT, market TEXT, session TEXT, symbol TEXT, model TEXT, original_message TEXT,
        closed_at TEXT, proof TEXT, PRIMARY KEY(kind,market,session,symbol,original_message,model))''')
    # Old briefs promised only research scores. Keep their outstanding rows,
    # and start tracking AI gaps only when a delivered brief shows an AI row.
    conn.execute('''CREATE TABLE IF NOT EXISTS ai_score_brief_gaps(
        market TEXT, session TEXT, symbol TEXT, model TEXT, original_message TEXT,
        sent_at TEXT, original_status TEXT, PRIMARY KEY(market,session,symbol))''')
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_brief_gaps'").fetchone():
        return
    conn.execute('''CREATE TABLE score_brief_gaps(
        market TEXT, session TEXT, symbol TEXT, model TEXT, original_message TEXT,
        sent_at TEXT, due_at TEXT, original_status TEXT, PRIMARY KEY(market,session,symbol))''')
    # On upgrade honor the most recent delivered brief per market. Older legacy
    # messages had no promise to re-issue past scores and must not flood this brief.
    markets: set[str] = set()
    for row in conn.execute("""SELECT id, payload, receipt, next_at FROM messages
            WHERE status='accepted' AND coalesce(json_extract(payload,'$.kind'),'daily')='daily'
            ORDER BY rowid DESC"""):
        payload = json.loads(row['payload'])
        accepted_at = (json.loads(row['receipt'] or '{}')).get('checked_at', row['next_at'])
        batches = [b for b in payload.get('batches', ()) if b.get('market') and b['market'] not in markets]
        _open_gaps(conn, row['id'], accepted_at, batches)
        markets.update(b['market'] for b in batches)
        if markets == {'CN', 'US'}:
            break


def _included_supplements(payload):
    return (s for b in payload.get('batches', ()) for s in b.get('late_scores', ()))


def _settle_supplements(conn, scores):
    for score in scores:
        table = 'ai_score_brief_gaps' if score.get('score_kind') == 'ai' else 'score_brief_gaps'
        conn.execute(f'DELETE FROM {table} WHERE original_message=? AND symbol=? AND session=?',
                     (score['original_message_id'], score['symbol'], score['session']))


def ensure_gaps(conn, *, active_message=None):
    # Install the marker and replay existing receipts in one transaction. A
    # crash rolls both back; concurrent senders see either the old or new ledger.
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    _ensure_gap_tables(conn)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_brief_gap_receipts'").fetchone():
        return
    conn.execute('CREATE TABLE score_brief_gap_receipts(message_id TEXT PRIMARY KEY)')
    settled = []
    for row in conn.execute("""SELECT id,status,payload FROM messages WHERE id IS NOT ?
            AND status IN ('accepted','ambiguous') AND json_type(payload,'$.score_brief_as_of')='text'
            ORDER BY rowid""", (active_message,)):
        payload = json.loads(row['payload'])
        if row['status'] == 'ambiguous' and payload.get('kind', 'daily') == 'daily':
            _open_gaps(conn, row['id'], payload['score_brief_as_of'], payload['batches'])
        settled.extend(_included_supplements(payload))
        conn.execute('INSERT INTO score_brief_gap_receipts VALUES (?)', (row['id'],))
    # Close anything previously supplemented, including messages whose receipt
    # was lost. Replaying missing rows must never schedule a second copy.
    _settle_supplements(conn, settled)


def _supplement(gap, score, earlier=None):
    return {**score, 'market': gap['market'], 'session': gap['session'],
            'original_message_id': gap['original_message'],
            'misreported': bool(earlier and earlier['status'] == 'current'
                                and earlier.get('record_id') == score.get('record_id'))}


def _open_rows(conn, kind):
    table = 'ai_score_brief_gaps' if kind == 'ai' else 'score_brief_gaps'
    return conn.execute(f'''SELECT g.* FROM {table} g WHERE NOT EXISTS (
        SELECT 1 FROM score_brief_gap_closures c WHERE c.kind=? AND c.market=g.market AND c.session=g.session
        AND c.symbol=g.symbol AND c.original_message=g.original_message AND c.model IS g.model)
        ORDER BY g.session,g.market,g.symbol''', (kind,)).fetchall()


def _retire(conn, kind, gap, now, proof):
    conn.execute('INSERT INTO score_brief_gap_closures VALUES (?,?,?,?,?,?,?,?)',
                 (kind, gap['market'], gap['session'], gap['symbol'], gap['model'], gap['original_message'],
                  now.isoformat(), json.dumps(proof, ensure_ascii=False, allow_nan=False)))


def _replacement_review(primary, gap, decision, now):
    """A dated, reviewed retirement of the exact brief after a replacement has scored."""
    from .history_dispositions import score_block_review
    from .notification_store import model_routes
    from .pipeline import digest
    from .score_admission import admitted_original
    from .storage import connection

    review = score_block_review(decision, now, section='retired_brief_gaps')
    if (not review or gap['original_status'] != 'missing'
            or any(review[k] != gap[k] for k in ('market', 'symbol', 'original_message'))
            or review['id'] != digest({k: v for k, v in review.items() if k != 'id'})):
        return None
    version, day = review['successor_version'], review['successor_day']
    symbol = gap['symbol']
    path = model_routes(primary).get(symbol)
    if not path or version == gap['model'] or day <= gap['session']:
        return None
    with connection(path, readonly=True) as conn:
        active = conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()
        if not active or json.loads(active[0])['model_version'] != version:
            return None
        record = admitted_original(conn, symbol, day, version, now)
        if record and record['record_id'] == review['successor_record']:
            return review
    return None


def _reviewed_retirement(primary, gap, now):
    """A changed route alone is insufficient. Recheck the original version in its own store."""
    from .score_admission import read_admission
    from .score_gap_evidence import dated_review
    from .storage import connection

    symbol, day, model = gap['symbol'], gap['session'], gap['model']
    with connection(primary, readonly=True) as registry:
        paths = [Path(r[0]) for r in registry.execute(
            'SELECT DISTINCT path FROM observation_model_history WHERE symbol=?', (symbol,))]
    found = None
    for path in paths:
        with connection(path, readonly=True) as archive:
            decision = read_admission(archive, day, model, now=now)
            if archive.execute("""SELECT 1 FROM score_records WHERE symbol=? AND date=? AND model_version=?
                    AND record_kind='original' LIMIT 1""", (symbol, day, model)).fetchone():
                return None
            if not decision:
                continue
            if found or decision.get('record_id') or decision['status'] != 'blocked':
                return None
            fact = dated_review(primary, archive, symbol, decision, now)
            if not fact:
                fact = _replacement_review(primary, gap, decision, now)
            if not fact or (fact['symbol'], fact['day'], fact['model_version'], fact['admission_id']) != (
                    symbol, day, model, decision['id']):
                return None
            found = fact
    return found


def _late_ai_scores(conn, ai_reader, now, *, primary=None):
    supplements = []
    rows = _open_rows(conn, 'ai')
    for (session, market), grouped in groupby(rows, itemgetter('session', 'market')):
        gaps = list(grouped)
        try:
            current = ai_reader(market, session, [g['symbol'] for g in gaps], now)
        except READ_ERRORS:
            continue
        for gap in gaps:
            symbol = gap['symbol']
            score = current.get(symbol)
            if not score:
                continue
            version = score.get('model_version') or score.get('expected_model_version')
            if gap['model'] and (score['status'] == 'not_captured' or gap['model'] != version):
                # A job seen in the original brief belongs to its pinned judgment version.
                continue
            if score['status'] == 'blocked' and primary:
                from .score_recoveries import _ai_block
                try:
                    proof = _ai_block(primary, market, session, dict(symbol=symbol, expected_model_version=gap['model']), now)
                except READ_ERRORS:
                    continue
                if proof and proof.get('receipt') and proof['model'] == version:
                    _retire(conn, 'ai', gap, now, proof)
                continue
            if score['status'] in {'insufficient', 'failed', 'not_captured'}:
                # No grade can arrive from this finished judgment or expired capture window.
                conn.execute('DELETE FROM ai_score_brief_gaps WHERE market=? AND session=? AND symbol=?',
                             (market, session, symbol))
                continue
            if score['status'] != 'current':
                continue
            earlier = None
            try:
                sent = datetime.fromisoformat(gap['sent_at'])
                if (gap['original_status'] == 'missing' and score.get('observed_at')
                        and datetime.fromisoformat(score['observed_at']) <= sent):
                    earlier = ai_reader(market, session, [symbol], sent).get(symbol)
            except READ_ERRORS:
                continue
            supplements.append({**_supplement(gap, score, earlier), 'score_kind': 'ai'})
    return supplements


def _reserved_supplements(conn, now):
    day = now.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
    rows = conn.execute("""SELECT payload FROM messages WHERE status='sending' OR
            (day=? AND attempts BETWEEN 1 AND 2 AND status IN ('pending','failed')
             AND coalesce(json_extract(payload,'$.kind'),'daily')='daily')""", (day,))
    return {_supplement_key(score) for row in rows for score in _included_supplements(json.loads(row['payload']))}


def _supplement_key(score):
    return score['original_message_id'], score['session'], score['symbol'], score.get('score_kind', 'research')


def late_scores(conn, reader, now, *, ai_reader=None):
    ensure_gaps(conn)
    supplements = []
    primary = getattr(reader, 'primary', None)
    for gap in _open_rows(conn, 'quant'):
        def read(at, *, gap=gap):
            args = (gap['market'], gap['session'])
            if hasattr(reader, 'late_score'):
                return reader.late_score(*args, gap['symbol'], at)
            evidence = reader(*args, at, datetime.fromisoformat(gap['due_at']))
            return next((s for s in evidence.get('scores', ()) if s['symbol'] == gap['symbol']), None)

        try:
            score = read(now)
            version = (score or {}).get('expected_model_version')
            matched = score and score['status'] == 'current' and score.get('model_version') == gap['model']
            if not matched and primary and gap['model'] and version and version != gap['model']:
                if proof := _reviewed_retirement(primary, gap, now):
                    _retire(conn, 'quant', gap, now, proof)
                continue
            if not score or score['status'] != 'current' or gap['model'] and score.get('model_version') != gap['model']:
                continue
            # An original recorded after the first brief is a true late score.
            # Re-read the original cutoff only when earlier availability is possible.
            sent = datetime.fromisoformat(gap['sent_at'])
            earlier = None
            if (gap['original_status'] in {'missing', 'blocked'} and score.get('observed_at')
                    and datetime.fromisoformat(score['observed_at']) <= sent):
                earlier = read(sent)
        except READ_ERRORS:
            continue
        supplements.append(_supplement(gap, score, earlier))
    if ai_reader is not None:
        supplements.extend(_late_ai_scores(conn, ai_reader, now, primary=primary))
    reserved = _reserved_supplements(conn, now)
    return [s for s in supplements if _supplement_key(s) not in reserved]


def record_delivery(conn, message_id, payload, status):
    if not payload.get('score_brief_as_of') or status not in {'accepted', 'ambiguous'}:
        return
    ensure_gaps(conn, active_message=message_id)
    if not conn.execute('INSERT OR IGNORE INTO score_brief_gap_receipts VALUES (?)', (message_id,)).rowcount:
        return
    _settle_supplements(conn, _included_supplements(payload))
    if payload.get('kind', 'daily') == 'daily':
        _open_gaps(conn, message_id, payload['score_brief_as_of'], payload['batches'])

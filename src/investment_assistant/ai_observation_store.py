"""Original daily AI judgments and their separately sealed same-session comparisons."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

APP_ID = 0x41494F42
LEASE_SECONDS = 600
RETRY_DELAYS = (60, 300)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1

_JOBS = """CREATE TABLE judgments(
    symbol TEXT NOT NULL, session TEXT NOT NULL,
    snapshot TEXT NOT NULL, metadata TEXT NOT NULL, enqueued_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','running','retry','failed','saved')),
    attempts INTEGER NOT NULL DEFAULT 0, ready_at REAL NOT NULL,
    lease_token TEXT, lease_until REAL, last_error TEXT,
    result TEXT, generated_at TEXT, comparison_checked_at REAL, comparison_route TEXT,
    PRIMARY KEY(symbol,session))"""

_COMPARISONS = """CREATE TABLE comparisons(
    symbol TEXT NOT NULL, session TEXT NOT NULL, comparison TEXT NOT NULL, compared_at TEXT NOT NULL,
    PRIMARY KEY(symbol,session), FOREIGN KEY(symbol,session) REFERENCES judgments(symbol,session))"""


def state_path(primary):
    return Path(str(Path(primary).resolve()) + '.ai-observations.sqlite')


def _stamp(now):
    if now.utcoffset() is None:
        raise ValueError('AI observation time requires a timezone')
    return now.astimezone(UTC).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


@contextmanager
def _db(primary, *, write=False, create=False):
    """Readers never initialize a store. A single short transaction owns each mutation."""
    from .storage import restore_scope
    restore_scope(primary, writing=write or create)
    path = state_path(primary)
    restore_scope(path, writing=write or create)
    if not create and not path.exists():
        yield None
        return
    mode = 'rwc' if create else 'rw' if write else 'ro'
    with closing(sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        if not write:
            conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        identity = conn.execute('PRAGMA application_id').fetchone()[0]
        if identity != APP_ID:
            if identity != 0 or conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
                raise ValueError('AI observation database identity mismatch')
            if not create:
                yield None
                return
            conn.execute(_JOBS)
            conn.execute(_COMPARISONS)
            conn.execute('CREATE INDEX work_queue ON judgments(state,ready_at)')
            conn.execute(f'PRAGMA application_id={APP_ID}')
            conn.execute('PRAGMA user_version=1')
        elif write and conn.execute('PRAGMA user_version').fetchone()[0] == 0:
            conn.execute('ALTER TABLE judgments ADD COLUMN comparison_route TEXT')
            conn.execute('PRAGMA user_version=1')
        yield conn
        if write:
            conn.commit()


def has_session(db_path, symbol, session):
    """A pending or exhausted session already owns its frozen input too."""
    with _db(db_path) as conn:
        return conn is not None and bool(conn.execute(
            'SELECT 1 FROM judgments WHERE symbol=? AND session=?', (symbol, session)
        ).fetchone())


def enqueue(db_path, symbol, session, snapshot, metadata, now, *, blocked_reason=None):
    if date.fromisoformat(session).isoformat() != session:
        raise ValueError('Expected an ISO trading date')
    stamp = _stamp(now)
    with _db(db_path, write=True, create=True) as conn:
        inserted = conn.execute(
            """INSERT INTO judgments(symbol,session,snapshot,metadata,enqueued_at,state,ready_at,last_error)
               VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(symbol,session) DO NOTHING""",
            (symbol, session, _json(snapshot), _json(metadata), stamp, 'failed' if blocked_reason else 'pending',
             now.timestamp(), blocked_reason),
        )
        if inserted.rowcount:
            from .score_outcomes import ai
            ai(conn,symbol,session,snapshot,metadata,stamp,'blocked' if blocked_reason else 'received',
               reason=blocked_reason)
        return inserted.rowcount == 1


def record_input_qualification(db_path, symbol, session, proof, now):
    """Retain pre-call checks, including a required input still waiting before its deadline."""
    from .pipeline import digest
    stamp = _stamp(now)
    payload = dict(symbol=symbol, session=session, checked_at=stamp, proof=proof)
    with _db(db_path, write=True, create=True) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS input_qualification_checks(
            id TEXT PRIMARY KEY, symbol TEXT NOT NULL, session TEXT NOT NULL,
            checked_at TEXT NOT NULL, payload TEXT NOT NULL)""")
        conn.execute('INSERT OR IGNORE INTO input_qualification_checks VALUES(?,?,?,?,?)',
                     (digest(payload), symbol, session, stamp, _json(payload)))


def pending_gold_rate_check(primary, session, cutoff, now):
    """Identify an open session whose latest actual pre-cutoff check only lacked Treasury use."""
    from .factor_ai_shadow import _policy_at
    from .factor_catalog import fingerprint
    from .pipeline import digest
    from .scoring_input_guard import VERSION
    try:
        with _db(primary) as conn:
            if conn is None or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='input_qualification_checks'").fetchone():
                return None
            row = conn.execute("""SELECT id, checked_at, payload FROM input_qualification_checks
                WHERE symbol='518850' AND session=? AND checked_at<=? AND NOT EXISTS
                (SELECT 1 FROM judgments WHERE symbol='518850' AND session=? AND enqueued_at<=?)
                ORDER BY checked_at DESC, rowid DESC LIMIT 1""",
                (session, _stamp(now), session, _stamp(now))).fetchone()
        if not row:
            return None
        record = json.loads(row['payload'])
        proof = record['proof']
        checked = datetime.fromisoformat(row['checked_at'])
        policy = _policy_at(cutoff)
        from .gold_ai_treasury import is_rate_only_wait
        spec = policy.get('minimum_evidence', {}).get('518850')
        if spec and set(spec['fallback']) <= set(proof['used']):
            return None
        required = [r for r in policy['assets']['518850']
                    if (r['field'] in spec['primary'] if spec else r['role'] == 'required')]
        rate, = [r for r in required if r['field'] == 'DFII10.value']
        field = rate['field']
        if (digest(record) != row['id'] or record['symbol'] != '518850' or record['session'] != session
                or record['checked_at'] != row['checked_at'] or datetime.fromisoformat(proof['checked_at']) != checked
                or checked >= cutoff or checked.astimezone(cutoff.tzinfo).date().isoformat() != session
                or proof['version'] != VERSION or proof['consumer'] != 'AI评分' or proof['status'] != 'waiting'
                or proof['input_contract'] != policy['version'] or proof['rules_sha256'] != fingerprint(policy)
                or not is_rate_only_wait(proof)
                or {r['field'] for r in required} - set(proof['used']) != {field}
                or (rate['source'],rate['source_version']) != ('us-treasury','daily-par-real-yield-10y-v1')
                or not proof['snapshot_sha256'] or not proof['packet_sha256']):
            return None
        return {'id':row['id'], 'checked_at':row['checked_at'], 'required_contract':fingerprint(required)}
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        return None


def claim_next(db_path, now):
    """Allow one live model invocation per archive, including across worker restarts."""
    _stamp(now)
    ts = now.timestamp()
    with _db(db_path, write=True) as conn:
        if conn is None:
            return None
        if conn.execute("SELECT 1 FROM judgments WHERE state='running' AND lease_until>? LIMIT 1", (ts,)).fetchone():
            return None
        conn.execute(
            """UPDATE judgments SET state=CASE WHEN attempts>=? THEN 'failed' ELSE 'retry' END,
                      lease_token=NULL,lease_until=NULL,ready_at=?,last_error='上次调用未在租约内完成'
               WHERE state='running' AND lease_until<=?""", (MAX_ATTEMPTS, ts, ts),
        )
        row = conn.execute(
            """SELECT * FROM judgments WHERE state IN ('pending','retry') AND ready_at<=?
               ORDER BY ready_at,enqueued_at,symbol LIMIT 1""", (ts,),
        ).fetchone()
        if row is None:
            return None
        token = uuid4().hex
        conn.execute(
            """UPDATE judgments SET state='running',attempts=attempts+1,lease_token=?,lease_until=?
               WHERE symbol=? AND session=?""", (token, ts + LEASE_SECONDS, row['symbol'], row['session']),
        )
        return dict(symbol=row['symbol'], session=row['session'], snapshot=json.loads(row['snapshot']),
                    metadata=json.loads(row['metadata']), enqueued_at=row['enqueued_at'],
                    token=token, attempt=row['attempts'] + 1)


_OWNED = " WHERE symbol=? AND session=? AND state='running' AND lease_token=? AND lease_until>?"


def bind_model_input(db_path, job, packet, now):
    """Seal the wire evidence under the current lease before invoking the model, including on retry."""
    from .ai_model_packet import receipt

    bound = receipt(packet)
    metadata = {**job['metadata'], 'model_input': bound}
    if job['metadata'].get('model_input_version', bound['version']) != bound['version']:
        raise ValueError('冻结任务登记的发送包版本不符')
    if 'model_input' in job['metadata'] and job['metadata']['model_input'] != bound:
        raise ValueError('重试的模型输入与首次发送登记不同')
    with _db(db_path, write=True) as conn:
        if conn is None:
            return False
        changed = conn.execute(
            "UPDATE judgments SET metadata=?" + _OWNED
            + " AND (json_type(metadata,'$.model_input') IS NULL OR json_extract(metadata,'$.model_input.sha256')=?)",
            (_json(metadata), job['symbol'], job['session'], job['token'], now.timestamp(), bound['sha256']),
        )
    if changed.rowcount:
        job['metadata'] = metadata
    return changed.rowcount == 1


def finish(db_path, job, result, now):
    """Save an original only while the author still owns this exact attempt."""
    from . import scoring_input_guard
    packet_check = ""
    hashes: tuple[str, ...] = ()
    if scoring_input_guard.active(now):
        from .ai_model_packet import verify
        from .ai_observation_model import validate_judgment
        proof = scoring_input_guard.require_ai(db_path, job['snapshot'], job['metadata'])
        bound = job['metadata'].get('model_input')
        packet = verify(job['snapshot'], proof, bound)
        validate_judgment(result, packet)
        packet_check = " AND json_extract(metadata,'$.model_input.sha256')=?"
        hashes = (bound['sha256'],)
    score = result['score']
    if score is not None and (type(score) is not int or score not in (3, 5, 7)):
        raise ValueError('Unexpected AI score')
    stamp = _stamp(now)
    with _db(db_path, write=True) as conn:
        if conn is None:
            return False
        updated = conn.execute(
            """UPDATE judgments SET state='saved',result=?,generated_at=?,lease_token=NULL,lease_until=NULL,
                      last_error=NULL""" + _OWNED + packet_check,
            (_json(result), stamp, job['symbol'], job['session'], job['token'], now.timestamp(), *hashes),
        )
        if updated.rowcount:
            from .score_outcomes import ai
            ai(conn,job['symbol'],job['session'],job['snapshot'],job['metadata'],stamp,'saved',result=result)
        return updated.rowcount == 1


def fail(db_path, job, error, now, *, terminal=False):
    """Keep the frozen inputs and retry budget after a recoverable failure or restart."""
    _stamp(now)
    ts = now.timestamp()
    with _db(db_path, write=True) as conn:
        if conn is None:
            return False
        key = (job['symbol'], job['session'], job['token'], ts)
        row = conn.execute('SELECT attempts FROM judgments' + _OWNED, key).fetchone()
        if row is None:
            return False
        attempts = row['attempts']
        retry = attempts < MAX_ATTEMPTS and not terminal
        ready = ts + RETRY_DELAYS[attempts - 1] if retry else ts
        conn.execute(
            """UPDATE judgments SET state=?,ready_at=?,last_error=?,lease_token=NULL,lease_until=NULL""" + _OWNED,
            ('retry' if retry else 'failed', ready, str(error)[:300], *key),
        )
        return True


_JOIN = """SELECT j.*,c.comparison,c.compared_at FROM judgments j
           LEFT JOIN comparisons c ON c.symbol=j.symbol AND c.session=j.session """


def _record(row):
    if row is None:
        return None
    route = row['comparison_route'] if 'comparison_route' in row.keys() else None
    return dict(symbol=row['symbol'], session=row['session'], snapshot=json.loads(row['snapshot']),
                metadata=json.loads(row['metadata']), enqueued_at=row['enqueued_at'], generated_at=row['generated_at'],
                result=json.loads(row['result']), comparison=json.loads(row['comparison']) if row['comparison'] else None,
                compared_at=row['compared_at'], comparison_route=json.loads(route) if route else None)


def bind_comparison_route(db_path, symbol, session, route):
    """Pin the first online route seen after saving a score, even while the online score is pending."""
    path = route.get('path')
    version = route.get('model_version')
    if not isinstance(path, (str, Path)) or not str(path).strip() or not isinstance(version, str) or not version.strip():
        raise ValueError('Expected an online database path and model version')
    binding = {'path': str(path), 'model_version': version}
    definition = route.get('model_definition_id')
    if definition is not None:
        if not isinstance(definition, str) or not definition.strip():
            raise ValueError('Expected an online model definition ID')
        binding['model_definition_id'] = definition
    with _db(db_path, write=True) as conn:
        if conn is None:
            return None
        conn.execute(
            """UPDATE judgments SET comparison_route=? WHERE symbol=? AND session=? AND comparison_route IS NULL
               AND state='saved' AND json_extract(result,'$.score') IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM comparisons c WHERE c.symbol=judgments.symbol
                               AND c.session=judgments.session)""", (_json(binding), symbol, session),
        )
        row = conn.execute('SELECT comparison_route FROM judgments WHERE symbol=? AND session=?',
                           (symbol, session)).fetchone()
        return json.loads(row[0]) if row and row[0] else None


def _paused(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='comparison_pauses'").fetchone())


def pause_comparison(db_path, symbol, session, now):
    """Freeze queue state separately from both immutable artifacts."""
    with _db(db_path, write=True) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS comparison_pauses(
            symbol TEXT NOT NULL, session TEXT NOT NULL, paused_at TEXT NOT NULL, PRIMARY KEY(symbol,session))""")
        conn.execute("""INSERT OR IGNORE INTO comparison_pauses
            SELECT symbol,session,? FROM judgments j WHERE symbol=? AND session=? AND state='saved'
            AND comparison_route IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM comparisons c WHERE c.symbol=j.symbol AND c.session=j.session)""",
            (_stamp(now), symbol, session))


def paused_routes(db_path):
    """Load only route keys on a score refresh. Never rotate or rewrite a parked job."""
    with _db(db_path) as conn:
        if conn is None or not _paused(conn):
            return []
        return [(r[0], r[1], json.loads(r[2])) for r in conn.execute("""
            SELECT symbol,session,comparison_route FROM comparison_pauses JOIN judgments USING(symbol,session)
            WHERE NOT EXISTS (SELECT 1 FROM comparisons c WHERE c.symbol=judgments.symbol
                              AND c.session=judgments.session)""")]


def pending_comparisons(db_path, limit=32, now=None):
    """Worker-only fair rotation: permanently missing online scores cannot block newer dates."""
    checked = now if now is not None else datetime.now(UTC)
    _stamp(checked)
    if limit < 1:
        return []
    with _db(db_path, write=True) as conn:
        if conn is None:
            return []
        excluded = (" AND NOT EXISTS (SELECT 1 FROM comparison_pauses p WHERE p.symbol=j.symbol AND p.session=j.session)"
                    if _paused(conn) else "")
        rows = conn.execute(
            _JOIN + """WHERE j.state='saved' AND c.symbol IS NULL AND json_extract(j.result,'$.score') IS NOT NULL"""
            + excluded + " ORDER BY j.comparison_checked_at,j.session DESC,j.symbol LIMIT ?", (limit,),
        ).fetchall()
        conn.executemany('UPDATE judgments SET comparison_checked_at=? WHERE symbol=? AND session=?',
                         ((checked.timestamp(), row['symbol'], row['session']) for row in rows))
        return [_record(row) for row in rows]


def attach_comparison(db_path, symbol, session, comparison, now):
    """Link the first available same-day comparison; the AI original stays sealed."""
    stamp = _stamp(now)
    for key, expected in [('symbol', symbol), ('session', session)]:
        if key in comparison and comparison[key] != expected:
            raise ValueError('Comparison identity differs from the AI judgment')
    with _db(db_path, write=True) as conn:
        if conn is None:
            return False
        bound = conn.execute('SELECT comparison_route FROM judgments WHERE symbol=? AND session=?',
                             (symbol, session)).fetchone()
        if bound and bound[0] and comparison.get('online_model') != json.loads(bound[0])['model_version']:
            raise ValueError('Comparison model differs from the pinned online route')
        inserted = conn.execute(
            """INSERT INTO comparisons(symbol,session,comparison,compared_at)
               SELECT symbol,session,?,? FROM judgments WHERE symbol=? AND session=? AND state='saved'
                 AND json_extract(result,'$.score') IS NOT NULL ON CONFLICT(symbol,session) DO NOTHING""",
            (_json(comparison), stamp, symbol, session),
        )
        return inserted.rowcount == 1


def input_detail(fact):
    from .brk_ai_inputs import LABELS
    return f'富途{LABELS.get(fact.get("field"), "市净率输入")} · {fact["reason"]}'


def blocked_input_fact(db_path, row):
    """A pre-model block has no attempt and no output; a failed call is a separate outcome."""
    if (row['symbol'] != 'BRK-B' or row['state'] != 'failed' or row['attempts'] != 0
            or row['generated_at'] is not None or row['result'] is not None):
        return None
    from .brk_ai_inputs import active
    if not active(row['symbol'], row['session']):
        return None
    from .brk_pb_input_monitor import inspect_blocked
    try:
        snapshot = json.loads(row['snapshot'])
        if (snapshot['symbol'], snapshot['session']) != (row['symbol'], row['session']):
            raise ValueError('Blocked snapshot does not match its judgment')
        return inspect_blocked(db_path, snapshot, json.loads(row['metadata']), row['enqueued_at'])
    except (AttributeError, ValueError, TypeError, KeyError):
        return {'field': 'brkb_pb.value', 'status': 'unverified', 'reason': '缺少可核验的原始市净率输入回执'}


def web_input_review(db_path, symbol, session, snapshot, metadata, enqueued_at):
    """Public fields shared by an archived AI score and its navigation card."""
    from .brk_pb_input_monitor import inspect_judgment

    fact = inspect_judgment(db_path, symbol, session, snapshot, metadata, enqueued_at)
    if not fact or fact['status'] in {'used', 'omitted'}:
        return {}
    return {'input_status': fact['status'], 'score': None, 'reason': input_detail(fact)}


def _web_input_block(db_path, row, now, *, include_source=False):
    if row['state'] != 'failed' or row['ready_at'] > now.timestamp():
        return {}
    if row['symbol'] != '518850':
        fact = blocked_input_fact(db_path, row)
        return {'status': fact['status'], 'input_limitation': input_detail(fact)} if fact else {}
    if row['attempts'] != 0 or row['generated_at'] is not None or row['result'] is not None:
        return {}
    from .factor_ai_shadow import _policy_at
    from .factor_catalog import fingerprint
    from .incident_history import _visible_treasury_rate, append_ai_input_issues
    from .scoring_input_guard import VERSION
    from .treasury_real_yield import real_yield_target

    issues: list[dict] = []
    try:
        append_ai_input_issues(db_path, 'CN', row['session'], now, issues)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return {}
    matches = [issue for issue in issues if issue['assets'] == ['518850']]
    if len(matches) != 1:
        return {}
    check = matches[0]['checks'][0]
    actual = check['actual']
    if (check['target'] != row['session'] or not actual.get('closed_at')
            or actual.get('unqualified') != ['DFII10.value'] or actual['missing_required'] != ['DFII10.value']):
        return {}
    cutoff = datetime.fromisoformat(actual['closed_at'])
    frozen = actual.get('treasury_original')
    if not frozen:
        # A missing source receipt can still accompany a verified eligibility refusal.
        try:
            proof = json.loads(row['metadata'])['input_qualification']
            policy = _policy_at(cutoff)
            required = [rule for rule in policy['assets']['518850'] if rule['role'] == 'required']
            rate, = [rule for rule in required if rule['field'] == 'DFII10.value']
            if (proof['consumer'] != 'AI评分' or proof['version'] != VERSION or proof['input_contract'] != policy['version']
                    or proof['rules_sha256'] != fingerprint(policy)
                    or {rule['field'] for rule in required} - set(proof['used']) != {'DFII10.value'}
                    or (rate['source'], rate['source_version']) != ('us-treasury', 'daily-par-real-yield-10y-v1')):
                return {}
        except (KeyError, OSError, TypeError, ValueError):
            return {}
    reason = '美国10年期实际利率当时尚未获准用于评分。'
    if include_source and frozen:
        source = _visible_treasury_rate(db_path, cutoff)
        if (source and source['date'] == real_yield_target(cutoff)
                and all(source[k] == frozen[k] for k in ('date', 'revision', 'official', 'received'))):
            reason = '美国10年期实际利率已收到，当时尚未获准用于评分。'
    return {'status': 'blocked', 'input_limitation': reason,
            'qualification_receipt': actual['receipt']}


def read_navigation_observations(db_path, targets, now):
    """Fetch exact-session grades in one indexed read, independent of the research ledgers."""
    views = {symbol: dict(target=day, status='missing', record=None) for symbol, day in targets.items()}
    pairs = [(symbol, day) for symbol, day in targets.items() if day]
    if not pairs:
        return views
    cutoff = _stamp(now)
    placeholders = ','.join('(?,?)' for _ in pairs)
    parameters = [v for pair in pairs for v in pair]
    try:
        with _db(db_path) as conn:
            if conn is None:
                return views
            rows = conn.execute(
                f"""WITH wanted(symbol,session) AS (VALUES {placeholders})
                    SELECT j.symbol,j.session,j.state,j.attempts,j.ready_at,j.generated_at,j.result,j.enqueued_at,
                           CASE WHEN j.symbol='BRK-B' THEN j.snapshot END snapshot,
                           CASE WHEN j.symbol='BRK-B' OR (j.symbol='518850' AND j.state='failed' AND j.attempts=0)
                                THEN j.metadata END metadata FROM wanted
                    JOIN judgments j USING(symbol,session) WHERE j.enqueued_at<=?""",
                (*parameters, cutoff))
            for row in rows:
                view = views[row['symbol']]
                view['status'] = row['state']
                if row['state'] != 'saved':
                    view.update(_web_input_block(db_path, row, now))
                    continue
                try:
                    if datetime.fromisoformat(row['generated_at']) > now:
                        view['status'] = 'pending'
                        continue
                    result = json.loads(row['result'])
                    value, reason = result['score'], result['reason']
                    if (value is not None and (type(value) is not int or value not in (3, 5, 7))
                            or not isinstance(reason, str) or not isinstance(result['watch'], str)):
                        raise ValueError('Invalid archived judgment')
                    view['record'] = dict(session=row['session'], score=value, reason=reason)
                    if row['symbol'] == 'BRK-B':
                        review = web_input_review(db_path, row['symbol'], row['session'], json.loads(row['snapshot']),
                                                  json.loads(row['metadata']), row['enqueued_at'])
                        view['record'].update(review)
                except (ValueError, KeyError, TypeError):
                    view['status'] = 'unavailable'
                    view['record'] = None
    except (OSError, sqlite3.DatabaseError, ValueError):
        for symbol, _ in pairs:
            views[symbol].update(status='unavailable', record=None)
    return views


def read_observation(db_path, symbol, target=None, selected_date=None, *, as_of=None):
    """Read a date or the newest original at/before target. GETs never schedule work."""
    view = dict(status='missing', record=None, dates=[], target=target, selected_date=selected_date)
    cutoff = _stamp(as_of) if as_of is not None else None
    try:
        with _db(db_path) as conn:
            if conn is None:
                return view
            view['dates'] = [r[0] for r in conn.execute(
                """SELECT session FROM judgments WHERE symbol=? AND state='saved'
                   AND (? IS NULL OR generated_at<=?) ORDER BY session DESC""", (symbol, cutoff, cutoff),
            )]
            day = selected_date or target
            if day is None:
                day = conn.execute('SELECT MAX(session) FROM judgments WHERE symbol=? AND (? IS NULL OR enqueued_at<=?)',
                                   (symbol, cutoff, cutoff)).fetchone()[0]
                view['target'] = day
            row = conn.execute(_JOIN + 'WHERE j.symbol=? AND j.session=? AND (? IS NULL OR j.enqueued_at<=?)',
                               (symbol, day, cutoff, cutoff)).fetchone()
            if row is not None:
                view['status'] = row['state']
                if block := _web_input_block(db_path, row, as_of or datetime.now(UTC), include_source=True):
                    view.update(block)
                    return view
                if row['state'] == 'saved':
                    if cutoff is None or datetime.fromisoformat(row['generated_at']) <= as_of:
                        view['record'] = _record(row)
                    else:
                        view['status'] = 'pending'
            if view['record'] is None and selected_date is None:
                last = conn.execute(
                    _JOIN + """WHERE j.symbol=? AND j.session<? AND j.state='saved'
                               AND (? IS NULL OR j.generated_at<=?) ORDER BY j.session DESC LIMIT 1""",
                    (symbol, day, cutoff, cutoff),
                ).fetchone()
                view['record'] = _record(last)
            record = view['record']
            if cutoff and record and record['compared_at'] and record['compared_at'] > cutoff:
                record.update(comparison=None, compared_at=None)
            if record and record['comparison'] is None and _paused(conn):
                paused = conn.execute('SELECT paused_at FROM comparison_pauses WHERE symbol=? AND session=?',
                                      (symbol, record['session'])).fetchone()
                if paused and (cutoff is None or paused[0] <= cutoff):
                    record['comparison'] = {'status': 'unavailable', 'summary': '当日量化评分缺失，暂不可对比。'}
    except (sqlite3.DatabaseError, ValueError, TypeError):
        view.update(status='unavailable', record=None, dates=[])
    return view

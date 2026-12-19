"""Formal US EOD acquisition relative to the actual exchange close."""

import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from threading import Event, Lock, Thread

from .market_clock import calendar, timing
from .refresh_policy import CHECK_HOURS, check_due, due_at, us_price_slot
from .storage import connection

FIRST = timedelta(minutes=90)
SECOND = timedelta(minutes=150)


def core_target(now):
    market = timing(now, 'US')
    close = datetime.fromisoformat(market['actual_close'])
    return market['closed_session'] if now >= close + FIRST else market['expected_session']


def priority_session(now):
    """Catch a missed morning on wake. Ordinary scheduling continues at the next NY open."""
    market = timing(now, 'US')
    close = datetime.fromisoformat(market['actual_close'])
    if now < close + FIRST:
        return None
    cal = calendar('US')
    session = market['closed_session']
    if session == cal.last_session.date().isoformat():
        return None
    if now >= cal.session_open(cal.next_session(session)).to_pydatetime():
        return None
    return session


def early_slot(now, target, starts, *, late_price):
    """At most one first look and one retry for a genuinely unpublished target bar."""
    from .market_clock import session_close_at
    close = session_close_at(target, 'US')
    if close is None or now < close + FIRST:
        return None
    if not starts:
        return -1 if now >= close + SECOND else -2
    if late_price and len(starts) == 1 and starts[0] < close + SECOND <= now:
        return -1
    return None


def final_check_at(target):
    due = due_at(target)
    if due is None:
        raise ValueError('无法核实目标日的美股收盘时间')
    ordinary = due + timedelta(hours=CHECK_HOURS[-1])
    cal = calendar('US')
    if target == cal.last_session.date().isoformat():
        return ordinary
    next_close = cal.session_close(cal.next_session(target)).to_pydatetime()
    # If tomorrow's early run would supersede this day before its ordinary
    # final check, reconcile at tomorrow's close while the old target is active.
    return next_close if next_close + FIRST <= ordinary else ordinary


def tiingo_price_slot(target, now, runs, *, pending):
    due = due_at(target)
    if due is None:
        return None
    if now < due:
        if not pending:
            return None
        starts = [datetime.fromisoformat(r['started_at']) for r in runs]
        slot = early_slot(now, target, starts, late_price=bool(runs and runs[-1]['failure'] == 'missing_daily_close'))
        return None if slot is None else (slot, None)
    early = [r for r in runs if datetime.fromisoformat(r['started_at']) < due]
    final = final_check_at(target)
    if runs and final <= now and len(runs) < 1 + len(CHECK_HOURS):
        if max(datetime.fromisoformat(r['started_at']) for r in runs) < final:
            return (len(CHECK_HOURS), None)
    if not early:
        return us_price_slot(target, now, runs, pending=pending)
    # The regular due check remains available after a bounded early miss. A
    # successful early capture still gets the normal independent final recheck.
    if len(runs) >= 1 + len(CHECK_HOURS):
        return None
    if len(runs) == len(CHECK_HOURS) and now < final:
        return None
    normal = runs[len(early):]
    if not normal and not pending:
        return (len(CHECK_HOURS), None) if now >= final else None
    return us_price_slot(target, now, normal, pending=pending)


def tiingo_score_due(target, now, runs, *, pending):
    due = due_at(target)
    if due is None:
        return False
    if not runs:
        return True
    if len(runs) >= 1 + len(CHECK_HOURS):
        return False
    final = final_check_at(target)
    if now >= final:
        return max(datetime.fromisoformat(r['started_at']) for r in runs) < final
    if len(runs) == len(CHECK_HOURS):
        return False
    if pending and now >= due and all(datetime.fromisoformat(r['started_at']) < due for r in runs):
        return True
    return check_due(due, now, runs, pending=pending)


def early_berkshire_due(conn, target, now, last):
    """Use actual starts so an acquisition crossing a slot cannot repeat it."""
    starts = [datetime.fromisoformat(r[0]) for r in conn.execute(
        "SELECT started_at FROM runs WHERE target=? AND mode LIKE '%-scheduled' ORDER BY started_at", (target,))]
    failure = last.get('source_failure') or {}
    return early_slot(now, target, starts, late_price=(
        failure.get('source') == 'tiingo' and failure.get('classification') == 'target_not_published')) is not None


def current_original(conn, symbol, target):
    # An original is usable while a later macro refresh is pending. A blocked
    # newer admission remains authoritative over an earlier passing decision.
    from .score_admission import read_admission

    decision = read_admission(conn, target)
    if not decision or decision.get("status") != "passed":
        return False
    version = decision.get("model_version")
    activation = 'qqqm_model_activation' if symbol == 'QQQM' else 'model_activation'
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (activation,)).fetchone():
        live = conn.execute(f"SELECT json_extract(payload,'$.model_version') FROM {activation} ORDER BY rowid DESC LIMIT 1").fetchone()
        if not live or live[0] != version:
            return False
    return bool(conn.execute("""SELECT 1 FROM score_records latest WHERE latest.id=? AND latest.snapshot_id=?
            AND latest.symbol=? AND latest.date=? AND latest.model_version=?
            AND latest.record_kind IN ('original','recomputed') AND EXISTS (
                SELECT 1 FROM score_records orig WHERE orig.symbol=latest.symbol AND orig.date=latest.date
                AND orig.model_version=latest.model_version AND orig.record_kind='original')""",
            (decision.get("record_id"), decision.get("snapshot_id"), symbol, target, version)).fetchone())


def price_published(conn, target):
    row = conn.execute("""SELECT r.target FROM publications p JOIN runs r ON r.id=p.run_id
                          WHERE p.id=(SELECT max(id) FROM publications)""").fetchone()
    return bool(row and row[0] == target)


def priority_needed(path, symbol, target, now, *, worker_started=None):
    """Cheap read before running acquisition or integrity checks. Writers recheck under their leases."""
    if not path.exists():
        return False
    with connection(path, readonly=True) as conn:
        if worker_started and conn.execute("""SELECT 1 FROM runs WHERE status='running'
                AND started_at>=? LIMIT 1""", (worker_started.isoformat(),)).fetchone():
            return False
        if current_original(conn, symbol, target):
            return False
        if symbol == 'QQQM':
            if price_published(conn, target):
                from .refresh_policy import MISSING_PRICE_BATCH
                rows = conn.execute("""SELECT started_at FROM runs WHERE target=? AND mode='score-scheduled'
                                       AND reason IS NOT ?""", (target, MISSING_PRICE_BATCH))
                return tiingo_score_due(target, now, list(rows), pending=True)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='us_price_rechecks'").fetchone():
                return True
            from .pipeline import _price_schedule_history
            runs, _ = _price_schedule_history(conn, target, now, None)
            return tiingo_price_slot(target, now, runs, pending=True) is not None
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone():
            return False
        import json

        from .x0599_runtime import _regular_attempts, _regular_retry_delay
        row = conn.execute('SELECT payload FROM score_attempts WHERE target=? ORDER BY id DESC LIMIT 1',
                           (target,)).fetchone()
        if not row:
            return True
        last = json.loads(row[0])
        regular = _regular_attempts(conn, target, symbol)
        if regular and regular[0] >= 6:
            return False
        due = due_at(target)
        if due is None:
            return False
        if now < due:
            return early_berkshire_due(conn, target, now, last)
        failure = last.get('source_failure') or {}
        if failure.get('retry_at') and datetime.fromisoformat(failure['retry_at']) > now:
            return False
        if not regular or datetime.fromisoformat(regular[1]) < due:
            return True
        return now >= datetime.fromisoformat(regular[1]) + _regular_retry_delay(regular[0], symbol, failure)


class USCoreService:
    """A blocked main cycle or a slow symbol cannot prevent the other first observation."""

    def __init__(self, settings, after_price):
        self.settings = settings
        self.started_at = datetime.now(UTC)
        self.after_price = after_price
        self.stop = Event()
        self.locks = {symbol: Lock() for symbol in ('QQQM', 'BRK-B')}
        self.threads = [Thread(target=self._run, args=(s,), name='us-core-' + s, daemon=True)
                        for s in self.locks]
        self.threads.append(Thread(target=self._display_loop, name='us-core-dashboard', daemon=True))
        for thread in self.threads:
            thread.start()

    def guarded(self, symbol, call, *, acknowledge_current=False):
        # In particular, do not expire the regular worker's 10-minute database
        # lease when both threads resume after a long system sleep.
        lock = self.locks[symbol]
        if not lock.acquire(blocking=False):
            if acknowledge_current:
                from .x0599_runtime import model_path
                primary = self.settings.db
                path = primary if symbol == 'QQQM' else model_path(primary, symbol)
                target = core_target(datetime.now(UTC))
                if path.is_file():
                    with connection(path, readonly=True) as conn:
                        if current_original(conn, symbol, target):
                            return {'status': 'already_attempted', 'target': target}
            return {'status': 'busy'}
        try:
            return call()
        finally:
            lock.release()

    def _capture(self, symbol, target):
        from .daily_scoring import update_score
        from .model_sources import NasdaqInputs
        from .observation_models import inputs_for, registered_symbols
        from .pipeline import collect
        from .tiingo_prices import TiingoPrices
        from .x0599_runtime import update_observation
        args = self.settings
        now = datetime.now(UTC)
        if priority_session(now) != target:
            return {'status': 'expired'}
        if symbol == 'BRK-B':
            if symbol not in registered_symbols(args.db):
                return {'status': 'not_started'}
            source = inputs_for(args.db, secrets_file=args.secrets_file, symbol=symbol)
            return update_observation(args.db, source, now, symbol=symbol, advance=False)
        admission = args.bundle / 'admission.json'
        if not admission.is_file():
            return {'status': 'not_started'}
        price = collect(args.db, TiingoPrices(), now, scheduled=True)
        if price['status'] not in {'complete', 'already_attempted'}:
            return price
        # A finite slot can return already_attempted while the price is still
        # missing. Leave the score budget untouched until this exact day exists.
        with connection(args.db, readonly=True) as conn:
            published = price_published(conn, target)
        now = datetime.now(UTC)
        if not published or priority_session(now) != target:
            return {'status': 'waiting_price'}
        return update_score(args.db, NasdaqInputs(args.bundle, args.db.parent / 'score-inputs',
                            secrets_file=args.secrets_file), now, admission)

    def _run(self, symbol):
        from .x0599_runtime import model_path
        primary = self.settings.db
        while not self.stop.is_set():
            delay = 10
            try:
                now = datetime.now(UTC)
                target = priority_session(now)
                if target:
                    path = primary if symbol == 'QQQM' else model_path(primary, symbol)
                    if priority_needed(path, symbol, target, now, worker_started=self.started_at):
                        result = self.guarded(symbol, lambda target=target: self._capture(symbol, target))
                        if result['status'] not in {'busy', 'expired', 'complete'}:
                            delay = 30
                    else:
                        delay = 30
            except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning('US core %s: %s', symbol, type(exc).__name__)
                delay = 30
            self.stop.wait(delay)

    def _display_once(self, now, finished):
        from .tiingo_prices import CACHE
        target = priority_session(now)
        if not target:
            return
        for symbol in self.locks:
            if finished.get(symbol) == target:
                continue
            # A dated receipt is persisted only after Tiingo has normalized the
            # whole target bar. The dashboard independently checks raw bytes,
            # target and vintage before publishing. No score lock is held.
            if (CACHE / 'sessions' / symbol / (target + '.json')).is_file():
                try:
                    if self.after_price(symbol, target, datetime.now(UTC)):
                        finished[symbol] = target
                except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
                    logging.getLogger(__name__).warning('US dashboard %s: %s', symbol, type(exc).__name__)

    def _display_loop(self):
        finished: dict[str, bool] = {}
        while not self.stop.is_set():
            self._display_once(datetime.now(UTC), finished)
            self.stop.wait(10)

    def close(self):
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=2)

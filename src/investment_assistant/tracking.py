"""Append-only continuous accounts; one leased writer shared with prices and scores."""

import json
import math
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import offline_settlement
from .market_clock import calendar, session_on_or_before, timing
from .pipeline import digest
from .replay import execute_target
from .storage import assert_symbol, connection

STRATEGIES = ("model", "fixed75", "hold100")
FRICTIONS = (0.0, 0.0005, 0.001)
EXECUTION: dict = {
    "version": "monthly-next-open-dff-v1",
    "weight": "0.5+0.05*score",
    "budget": "previous month-end close NAV",
    "cash": "DFF; lag2 sessions; carry<=5; ACT/365; simple interval factor",
    "price": "own adjusted open/close; frozen vintage share units",
    "frictions": FRICTIONS,
    "late": "skip; never backfill executions",
    "hold100": "initial purchase only",
    "open_poll_seconds": 60,
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS tracking_versions(id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tracking_inputs(id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tracking_accounts(version TEXT NOT NULL, friction REAL NOT NULL, strategy TEXT NOT NULL,
 date TEXT NOT NULL, phase TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(version,friction,strategy,date));
CREATE TABLE IF NOT EXISTS tracking_decisions(version TEXT NOT NULL, friction REAL NOT NULL, strategy TEXT NOT NULL,
 execution_date TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(version,friction,strategy,execution_date));
CREATE TABLE IF NOT EXISTS tracking_executions(version TEXT NOT NULL, friction REAL NOT NULL, strategy TEXT NOT NULL,
 execution_date TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(version,friction,strategy,execution_date));
CREATE TABLE IF NOT EXISTS tracking_events(id TEXT PRIMARY KEY, version TEXT NOT NULL, observed_at TEXT NOT NULL, payload TEXT NOT NULL);
"""


def execution_contract(metadata):
    if offline_settlement.enabled(metadata):
        return offline_settlement.contract(EXECUTION)
    if metadata.get('symbol') in {'563020','518850','159361','159209'}:
        return {**EXECUTION, 'version': 'monthly-next-open-cn-shibor3m-v1',
                'cash': 'cn_shibor_3m; lag2 sessions; carry<=5; ACT/365; simple interval factor'}
    return EXECUTION


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def read_tracking(conn, *, include_inputs=True, friction=None) -> dict:
    names = ("versions", "inputs", "accounts", "decisions", "executions", "events")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone():
        return {name: [] for name in names}
    result: dict = {}
    for name in names:
        if name == "inputs" and not include_inputs:
            result[name] = []
            continue
        where = ' WHERE friction=?' if name == 'accounts' and friction is not None else ''
        rows = [dict(row) for row in conn.execute(f"SELECT * FROM tracking_{name}{where} ORDER BY rowid", (friction,) if where else ())]
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        result[name] = rows
    return result


def public_tracking(saved: dict, now: datetime) -> dict:
    versions = [r for r in saved["versions"] if datetime.fromisoformat(r["created_at"]) <= now]
    if not versions:
        return {"status": "not_started", "scenarios": [], "research_views": []}
    version = versions[-1]
    metadata = version["payload"]
    scenarios = []
    for cost in FRICTIONS:
        for strategy in STRATEGIES:
            rows = [
                r["payload"]
                for r in saved["accounts"]
                if r["version"] == version["id"]
                and r["friction"] == cost
                and r["strategy"] == strategy
                and datetime.fromisoformat(r["payload"]["observed_at"]) <= now
            ]
            scenarios.append({"friction": cost, "strategy": strategy, "points": sorted(rows, key=lambda r: r["date"])})
    events = [r["payload"] for r in saved["events"] if r["version"] == version["id"]]
    # A from-capital reconstruction has its own complete history. Its parent
    # is retained for audit and never supplies an active product curve.
    previous = None if metadata.get("history_source") == "tiingo" else next(
        (r for r in versions if r["id"] == metadata.get("parent_tracking_id")), None)
    old_view = public_tracking({**saved, "versions": [previous]}, now) if previous else None
    return {
        **metadata,
        **({"previous_strategy": old_view} if old_view else {}),
        "tracking_id": version["id"],
        "status": "active",
        "scenarios": scenarios,
        "research_views": metadata.get("research_views", []),
        "first_real_month_end": "observed_execution_pending_review"
        if any(
            r["version"] == version["id"]
            and r["strategy"] == "model"
            and r["payload"].get("record_kind") == "actual_execution"
            and r["payload"]["status"] == "executed"
            for r in saved["executions"]
        )
        else "unverified",
        "events": events[-10:],
        "version_count": len(versions),
        "limitations": [
            "历史 PIT 未验证",
            "独立样本未验证",
            metadata["symbol"] + " 原生长期评价未验证",
            "研究观察模型，未正式晋升",
            "首次真实月末待验证；两日完整运行由任务06验收",
        ],
    }


def initialize_tracking(path: Path, seed: dict, now: datetime, *, tracking_version="v1") -> dict:
    """Explicit history reconstruction and immutable handoff; no live opening trade."""
    if now.tzinfo is None or calendar(seed.get("market", "US")).session_close(seed["boundary"]).to_pydatetime() >= now:
        raise ValueError("historical boundary must precede initialization local day")
    if seed["symbol"] not in {"QQQM", "563020", "518850", "BRK-B", "159361", "159209"} or {(s["friction"], s["strategy"]) for s in seed["scenarios"]} != {
        (f, s) for f in FRICTIONS for s in STRATEGIES
    }:
        raise ValueError("native QQQM and all nine accounts required")
    if seed["symbol"] in offline_settlement.SYMBOLS and calendar("US").next_session(seed["boundary"]).date().isoformat() >= offline_settlement.FIRST_SESSION:
        seed = {**seed, "settlement_policy": offline_settlement.VERSION}
    identity = {**seed, "execution": execution_contract(seed), "tracking_version": tracking_version}
    version_id = digest(identity)
    metadata = {k: v for k, v in identity.items() if k not in ("scenarios", "history_inputs")}
    metadata["initialized_at"] = now.isoformat()
    metadata["seed_identity"] = digest(seed)
    with connection(path) as conn:
        assert_symbol(conn, seed["symbol"])
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            return {"status": "busy"}
        if conn.execute("SELECT 1 FROM tracking_versions WHERE id=?", (version_id,)).fetchone():
            return {"status": "already_initialized", "tracking_id": version_id}
        if seed.get("history_inputs"):
            conn.execute(
                "INSERT OR IGNORE INTO tracking_inputs VALUES (?,?,?)",
                (digest(seed["history_inputs"]), now.isoformat(), _json(seed["history_inputs"])),
            )
        conn.execute("INSERT INTO tracking_versions VALUES (?,?,?)", (version_id, now.isoformat(), _json(metadata)))
        for scenario in seed["scenarios"]:
            points = scenario["points"]
            if not points or points[-1]["date"] != seed["boundary"]:
                raise ValueError("every account must reach frozen boundary")
            for point in points:
                payload = {
                    **point,
                    "phase": "historical",
                    "record_kind": seed["record_kind"],
                    "observed_at": now.isoformat(),
                    "tracking_id": version_id,
                    "model_version": seed["model_version"],
                    "execution_version": identity["execution"]["version"],
                    "cash_valid": True,
                }
                conn.execute(
                    "INSERT INTO tracking_accounts VALUES (?,?,?,?,?,?)",
                    (
                        version_id,
                        scenario["friction"],
                        scenario["strategy"],
                        point["date"],
                        "historical",
                        _json(payload),
                    ),
                )
    return {"status": "initialized", "tracking_id": version_id, "boundary": seed["boundary"]}


def _event(conn, version, now, payload):
    conn.execute(
        "INSERT OR IGNORE INTO tracking_events VALUES (?,?,?,?)",
        (digest({"version": version, **payload}), version, now.isoformat(), _json(payload)),
    )


def _state(conn, version, cost, strategy):
    row = conn.execute(
        "SELECT payload FROM tracking_accounts WHERE version=? AND friction=? AND strategy=? ORDER BY date DESC LIMIT 1",
        (version, cost, strategy),
    ).fetchone()
    return json.loads(row["payload"])


def _input(conn, snapshot, now):
    observed = datetime.fromisoformat(snapshot["collected_at"])
    if observed.tzinfo is None or observed > now:
        raise ValueError("actual input acquisition time required")
    dff = snapshot["dff"]
    cash_time = datetime.fromisoformat(dff["collected_at"])
    if cash_time.tzinfo is None or cash_time > now:
        raise ValueError("cash acquisition time is unknown or future")
    dates = [r["date"] for r in snapshot["rows"]]
    if len(set(dates)) != len(dates) or dates != sorted(dates):
        raise ValueError("duplicate or unordered tracking prices")
    for r in dff["observations"]:
        if (
            r["date"] > now.astimezone(calendar(snapshot.get("market", "US")).tz).date().isoformat()
            or isinstance(r["value"], bool)
            or not isinstance(r["value"], (int, float))
            or not math.isfinite(r["value"])
        ):
            raise ValueError("invalid or future cash observation")
    input_id = digest(snapshot)
    conn.execute(
        "INSERT OR IGNORE INTO tracking_inputs VALUES (?,?,?)", (input_id, observed.isoformat(), _json(snapshot))
    )
    return input_id


def _score(conn, date, metadata, deadline):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_records'").fetchone():
        return None
    rows = conn.execute(
        "SELECT * FROM score_records WHERE symbol=? AND date=? AND model_version=? AND record_kind IN ('original','controlled') ORDER BY rowid",
        (metadata["symbol"], date, metadata["model_version"]),
    ).fetchall()
    for row in rows:
        value = json.loads(row["payload"])
        if (value.get("record_id") != row["id"] or value.get("input_snapshot_id") != row["snapshot_id"]
                or any(value.get(key) != row[key] for key in ("symbol", "date", "model_version", "record_kind"))):
            continue
        if metadata.get("history_source") == "tiingo":
            from .score_history import original_price_source
            if original_price_source(conn, value["input_snapshot_id"]) != "tiingo":
                continue
        from .score_admission import score_eligible
        if not score_eligible(conn, value, now=deadline - timedelta(microseconds=1)):
            continue
        if row["record_kind"] == "controlled" and not metadata["record_kind"].startswith("controlled"):
            continue
        if (
            value["model_definition_id"] == metadata["model_definition_id"]
            and datetime.fromisoformat(row["observed_at"]) < deadline
        ):
            return {**value, "observed_at": row["observed_at"]}
    return None


def _decisions(conn, version, metadata, execution_day, now):
    cal = calendar(metadata.get("market", "US"))
    previous = cal.previous_session(execution_day)
    if previous.month == execution_day.month:
        return
    signal_date = previous.date().isoformat()
    deadline = cal.session_open(execution_day).to_pydatetime()
    score = _score(conn, signal_date, metadata, deadline)
    for cost in FRICTIONS:
        for strategy in ("model", "fixed75"):
            state = _state(conn, version, cost, strategy)
            # The decision budget must be the actual month-end closing account.
            good_budget = (
                state["date"] == signal_date
                and state["nav"] is not None
                and (offline_settlement.enabled(metadata)
                     or datetime.fromisoformat(state["observed_at"]) < deadline)
            )
            available = good_budget and (strategy != "model" or score is not None)
            if offline_settlement.enabled(metadata) and now < deadline and not available:
                continue
            payload = {
                "signal_date": signal_date,
                "execution_date": execution_day.date().isoformat(),
                "deadline": deadline.isoformat(),
                "observed_at": now.isoformat(),
                "score_record": score["record_id"] if score and strategy == "model" else None,
                "score_observed_at": score["observed_at"] if score and strategy == "model" else None,
                "target_weight": 0.75 if strategy == "fixed75" else 0.5 + 0.05 * score["score"] if score else None,
                "budget": state["nav"] if good_budget else None,
                **({"policy_version": offline_settlement.VERSION, "budget_as_of": state["date"],
                    "budget_observed_at": (state["parent_observed_at"] if state.get("record_kind") == "account_handoff"
                                           else state["observed_at"]),
                    "decision_basis": "fixed month-end rule using inputs as of scheduled open"}
                   if offline_settlement.enabled(metadata) else {}),
                "status": "pending" if available else "skipped",
                "reason": None if available else "late/missing month-end score or valuation; hold existing position",
            }
            conn.execute(
                "INSERT OR IGNORE INTO tracking_decisions VALUES (?,?,?,?,?)",
                (version, cost, strategy, payload["execution_date"], _json(payload)),
            )


def _execute(conn, version, metadata, day, snapshot, now):
    cal = calendar(metadata.get("market", "US"))
    date = day.date().isoformat()
    opening = cal.session_open(day).to_pydatetime()
    rows = conn.execute(
        "SELECT * FROM tracking_decisions WHERE version=? AND execution_date=?", (version, date)
    ).fetchall()
    bar: dict = next((r for r in snapshot["rows"] if r["date"] == date), {})
    open_price = account_price(metadata, snapshot, bar, "adj_open")
    for row in rows:
        if conn.execute(
            "SELECT 1 FROM tracking_executions WHERE version=? AND friction=? AND strategy=? AND execution_date=?",
            (version, row["friction"], row["strategy"], date),
        ).fetchone():
            continue
        decision = json.loads(row["payload"])
        state = _state(conn, version, row["friction"], row["strategy"])
        reason = decision["reason"]
        offline = offline_settlement.enabled(metadata)
        if reason is None and row['strategy'] == 'model' and decision.get('score_record'):
            from .score_admission import score_eligible
            original = conn.execute('SELECT payload FROM score_records WHERE id=?', (decision['score_record'],)).fetchone()
            eligibility_time = opening - timedelta(microseconds=1) if offline else None
            saved_score = json.loads(original[0]) if original else {}
            if (saved_score.get("record_id") != decision["score_record"]
                    or not score_eligible(conn, saved_score, now=eligibility_time)):
                reason = 'score quality no longer eligible; hold existing position'
        started = datetime.fromisoformat(snapshot.get("attempt_started_at", snapshot["collected_at"]))
        if reason is None and not offline and (
            started > opening + timedelta(seconds=EXECUTION["open_poll_seconds"])
            or now >= cal.session_close(day).to_pydatetime()
        ):
            reason = "missed opening session; no retrospective fill"
        if reason is None and (
            not isinstance(open_price, (int, float)) or not math.isfinite(open_price) or open_price <= 0
        ):
            if offline:
                continue
            reason = "opening price missing; skip and hold"
        if reason is None and not state.get("cash_valid", True):
            reason = "cash accrual gap; execution paused"
        cash, shares = state["cash"], state["shares"]
        charge = change = 0.0
        if reason is None:
            # Cash accrues at the daily close, matching the frozen replay which
            # accrues before the next open; reserve the same interval here.
            factor, rate = cash_factor(snapshot["dff"], state["date"], date, market=metadata.get("market", "US"))
            if factor is None:
                if offline:
                    continue
                reason = "DFF missing; execution paused"
            else:
                cash *= factor
                assert open_price is not None
                cash, shares, charge, change = execute_target(
                    cash, shares, float(open_price), decision["target_weight"], decision["budget"], row["friction"]
                )
        payload = {
            "date": date,
            "record_kind": "controlled"
            if metadata["record_kind"].startswith("controlled") or snapshot.get("source", "").startswith("controlled")
            else "offline_simulated_execution" if offline else "actual_execution",
            "status": "executed" if reason is None else "skipped",
            "reason": reason,
            "observed_at": now.isoformat(),
            "attempt_started_at": started.isoformat(),
            "effective_at": opening.isoformat(),
            **({"settled_at": now.isoformat(), "price_received_at":
                (snapshot.get("price_receipt") or {}).get("prices", {}).get("received_at", snapshot["collected_at"]),
                "execution_version": offline_settlement.VERSION} if offline else {}),
            "input_id": digest(snapshot),
            "price": open_price,
            "shares_before": state["shares"],
            "cash_before": state["cash"],
            "shares": shares,
            "cash": cash,
            "cost": charge,
            "change": change,
            "decision": decision,
            "cash_accrued_through": date if reason is None else state["date"],
        }
        conn.execute(
            "INSERT INTO tracking_executions VALUES (?,?,?,?,?)",
            (version, row["friction"], row["strategy"], date, _json(payload)),
        )


def cash_factor(dff: dict, previous: str, date: str, *, market="US"):

    """Same two-session DFF alignment as research, with explicit adopted date."""
    import pandas as pd

    from .r006_model import _aligned

    if dff.get("object") != ("cn_shibor_3m" if market == "CN" else "DFF") or dff.get("unit") != "percent":
        raise ValueError("cash input identity mismatch")
    cal = calendar(market)
    day = cal.date_to_session(date)
    # Look back enough sessions for lag and bounded continuation.
    start = cal.sessions[max(0, cal.sessions.get_loc(day) - 12)]
    dates = cal.sessions_in_range(start, day)
    values = pd.Series({r["date"]: r["value"] for r in dff["observations"]}, dtype=float)
    values.index = pd.DatetimeIndex(values.index)
    if market == "CN":
        from .native_score_research import align_observations
        rate = align_observations(values.sort_index(), dates, lag=2, carry=5).value.iloc[-1]
    else:
        rate = _aligned(values.sort_index(), dates).iloc[-1]
    if not math.isfinite(rate):
        return None, None
    elapsed = (datetime.fromisoformat(date) - datetime.fromisoformat(previous)).days
    return 1 + float(rate) / 100 * elapsed / 365, float(rate)


def _close_accounts(conn, version, metadata, day, snapshot, now):
    cal = calendar(metadata.get("market", "US"))
    date = day.date().isoformat()
    bars = {r["date"]: r for r in snapshot["rows"]}
    close = account_price(metadata, snapshot, bars.get(date, {}), "adj_close")
    valid_price = isinstance(close, (int, float)) and math.isfinite(close) and close > 0
    next_open = cal.session_open(cal.next_session(day)).to_pydatetime()
    kind = (
        ("controlled_observation" if metadata["record_kind"].startswith("controlled") else "actual_observation")
        if now < next_open
        else ("controlled_late_observation" if metadata["record_kind"].startswith("controlled") else "late_observation")
    )
    for cost in FRICTIONS:
        for strategy in STRATEGIES:
            state = _state(conn, version, cost, strategy)
            if state["date"] >= date:
                continue
            executions = conn.execute(
                "SELECT payload FROM tracking_executions WHERE version=? AND friction=? AND strategy=? AND execution_date>? AND execution_date<=? ORDER BY execution_date",
                (version, cost, strategy, state["date"], date),
            ).fetchall()
            trade = next(
                (
                    json.loads(r["payload"])
                    for r in reversed(executions)
                    if json.loads(r["payload"])["status"] == "executed"
                ),
                None,
            )
            cash = trade["cash"] if trade else state["cash"]
            shares = trade["shares"] if trade else state["shares"]
            previous = trade["cash_accrued_through"] if trade else state["date"]
            factor, rate = cash_factor(snapshot["dff"], previous, date, market=metadata.get("market", "US"))
            cash_valid = state.get("cash_valid", True) and factor is not None
            if factor is not None:
                cash *= factor
            nav = cash + shares * close if valid_price and cash_valid else None
            peak = max(state["peak"], nav) if nav is not None else state["peak"]
            score = _score(conn, date, metadata, now + timedelta(microseconds=1))
            payload = {
                **state,
                "date": date,
                "phase": "simulated",
                "record_kind": "offline_valuation" if offline_settlement.enabled(metadata) else kind,
                "observed_at": now.isoformat(),
                "shares": shares,
                "cash": cash,
                "nav": nav,
                "peak": peak,
                "drawdown": nav / peak - 1 if nav is not None else None,
                "cash_valid": cash_valid,
                "cash_rate_percent": rate,
                "cash_factor": factor,
                "price": close if valid_price else None,
                "gap": None
                if nav is not None
                else "closing price missing"
                if not valid_price
                else "cash input gap; explicit rebuild needed",
                "decision_nav": nav if cal.next_session(day).month != day.month else state["decision_nav"],
                "cost_paid": state["cost_paid"] + sum(json.loads(r["payload"])["cost"] for r in executions),
                "trades": [json.loads(r["payload"]) for r in executions],
                "input_id": digest(snapshot),
                "score_record": score["record_id"] if score else None,
            }
            conn.execute(
                "INSERT INTO tracking_accounts VALUES (?,?,?,?,?,?)",
                (version, cost, strategy, date, "simulated", _json(payload)),
            )


def _tracking_version(conn, symbol, now):
    row = conn.execute("SELECT * FROM tracking_versions ORDER BY rowid DESC LIMIT 1").fetchone()
    if symbol == 'QQQM':
        from .qqqm_models import active_activation
        activation = active_activation(conn, now)
        if activation and activation.get('tracking_id'):
            row = conn.execute("SELECT * FROM tracking_versions WHERE id=?", (activation['tracking_id'],)).fetchone()
    if row and symbol in offline_settlement.SYMBOLS:
        return offline_settlement.existing(conn, row["id"], now) or row
    return row


CASH_RATE_WAIT = "等待可采用的现金利率"


CN_CLOSE_GAPS = {
    "Tushare price/factor history differs",
    "Tushare fund daily/factor dates do not match full native trading calendar",
    "等待 ETF 当日收盘行情和复权因子",
}


def close_publication_after(conn, symbol, target, after, now):
    """A new publication can wake a reader. It never substitutes for its own price checks."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_origin'").fetchone():
        return False
    origin = conn.execute("SELECT path FROM quality_origin WHERE symbol=?", (symbol,)).fetchone()
    if not origin:
        return False
    key = "price:" + symbol
    try:
        with connection(Path(origin[0]), readonly=True) as primary:
            row = primary.execute("""SELECT published_at,payload FROM dashboard_publications
                WHERE key=? ORDER BY id DESC LIMIT 1""", (key,)).fetchone()
            if not row or not after < datetime.fromisoformat(row[0]) <= now:
                return False
            pub = json.loads(row[1])
            return (pub['target'] == target and pub['symbol'] == symbol and pub['source'] == 'tushare'
                    and pub['rows'][-1]['date'] == target and pub['coverage']['complete'] is True
                    and pub['source_admission']['binding'] == 'dashboard/' + key
                    and pub['revision_assessment']['blocked'] is False)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
        return False


def _tracking_wait(conn, symbol, target, mode, pending_open, now):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_source_waits'").fetchone():
        latest_wait = conn.execute("""SELECT w.retry_at,r.reason FROM runs r
            LEFT JOIN tracking_source_waits w ON w.run_id=r.id
            WHERE r.target=? AND r.mode=? ORDER BY r.rowid DESC LIMIT 1""", (target, mode)).fetchone()
        if latest_wait and latest_wait['reason'] == CASH_RATE_WAIT:
            attempts = conn.execute("""SELECT count(*) FROM runs WHERE target=? AND mode=?
                AND status='deferred' AND reason=?""", (target, mode, latest_wait['reason'])).fetchone()[0]
            if attempts >= 3:
                return {'status': 'pending_settlement', 'reason': latest_wait['reason'], 'attempts': attempts}
        if latest_wait and latest_wait['retry_at'] and now < datetime.fromisoformat(latest_wait['retry_at']):
            status = 'pending_settlement' if latest_wait['reason'] in {
                '等待 Tiingo 完整交易日日线', CASH_RATE_WAIT} else 'deferred'
            return {'status': status, 'reason': latest_wait['reason'],
                    'retry_at': latest_wait['retry_at'], 'attempts': 0}
    failures = conn.execute("""SELECT id,started_at,finished_at,reason FROM runs WHERE target=? AND mode=?
        AND status IN ('failed','interrupted') ORDER BY rowid""", (target, mode)).fetchall()
    if symbol in {'QQQM', 'BRK-B'}:
        # Old tracking writers recorded these locally deferred runs as failed/1.
        failures = [f for f in failures if f['reason'] not in {
            'Yahoo 来源冷却中，现有数据保留。', 'Yahoo 已有请求进行中，稍后再试。',
            'Yahoo 冷却状态暂不可读取，暂停请求，等待检查。'}]
    from .revision_review import unresolved_tracking_failures
    failures = unresolved_tracking_failures(conn, target, failures)
    if failures:
        last_failure = failures[-1]
        structural = any(w in (last_failure['reason'] or '') for w in ('修订', '保护', '定义', '实现', '授权', 'permission', 'credential'))
        failed_at = datetime.fromisoformat(last_failure['finished_at'] or last_failure['started_at'])
        if (mode == 'tracking-close' and not pending_open and symbol not in {'QQQM', 'BRK-B'}
                and len(failures) <= 3 and all(f['reason'] in CN_CLOSE_GAPS for f in failures)):
            # One recovery even for a pre-upgrade exhausted ledger. Replaying the same
            # publication cannot rearm the gate after the new attempt is persisted.
            if close_publication_after(conn, symbol, target, failed_at, now):
                return None
            from .market_notifications import score_deadline
            deadline = score_deadline('CN', target)
            if now < deadline:
                return {'status': 'pending_settlement', 'reason': '等待 ETF 当日收盘行情和复权因子',
                        'date': target, 'attempts': len(failures)}
        if structural or len(failures) >= 3 or now - failed_at < timedelta(seconds=10 if pending_open else 600):
            return {'status': 'failed', 'reason': 'tracking retry waiting or bounded recovery exhausted', 'attempts': len(failures)}
    return None


def pending_close_history_start(conn, symbol, target, now):
    """Read the existing account's close demand without claiming a writer or starting a task."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone():
        return None
    row = _tracking_version(conn, symbol, now)
    if not row:
        return None
    metadata = json.loads(row["payload"])
    if metadata.get("symbol") != symbol or digest(metadata["execution"]) != digest(execution_contract(metadata)):
        return None
    if _state(conn, row["id"], 0.0, "model")["date"] >= target or _tracking_wait(
            conn, symbol, target, "tracking-close", False, now):
        return None
    # Plan only the bar range. The account writer performs its full independent
    # quality and immutable-record checks before consuming any shared input.
    revision = conn.execute("""SELECT json_extract(payload,'$.revision_assessment.blocked')
                               FROM publications ORDER BY id DESC LIMIT 1""").fetchone()
    if revision and revision[0]:
        return None
    return metadata["boundary"]


def _publish_dividend_closes(conn, snapshot, closed, run_id, received_at, proofs):
    """Publish verified ETF daily bars only from the independent account capture."""
    from . import dividend_quality_model
    from .storage import latest
    from .x0599_runtime import check_revisions

    rows = [row for row in snapshot['rows'] if row['date'] <= closed]
    dividend_quality_model.validate_account_prices(rows, closed)
    previous = latest(conn)
    from .revision_review import check_account_opens
    current = {**snapshot, 'prices':rows, 'requested_target':closed}
    baselines = check_revisions(previous, current, conn, review_open_precision=True)
    check_account_opens(conn, baselines)
    # Under the old combined score path an account could have settled on a
    # newer real close than the last price publication. Preserve that evidence
    # across the handover, excluding a separate intraday opening-only quote.
    retained = conn.execute(
        "SELECT payload FROM tracking_inputs WHERE json_type(payload,'$.rows')='array' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if retained:
        frozen = json.loads(retained[0])
        held = [bar for bar in frozen['rows'] if bar.get('close') is not None]
        used = check_revisions({**frozen, 'rows':held}, current, conn, review_open_precision=True)
        check_account_opens(conn, used)
    revision = digest(rows)
    if previous and previous.get('revision') == revision:
        return
    publication = {
        'symbol': dividend_quality_model.SYMBOL, 'history_start': dividend_quality_model.HISTORY_START,
        'rows': rows, 'source': snapshot['source'], 'source_version': snapshot['source_version'],
        'revision': revision, 'source_admission': [proof for proof, _ in proofs],
    }
    if baselines:
        publication['scoring_open_baseline'] = baselines
    conn.execute('INSERT INTO publications(run_id,revision,published_at,payload) VALUES (?,?,?,?)',
                 (run_id, revision, received_at.isoformat(), json.dumps(publication)))


def advance_tracking(
    path: Path, source, now: datetime, *, model_version=None, model_definition_id=None, scheduled=False, clock=None, symbol="QQQM"
) -> dict:
    """Called by the daily worker, also checks pending opens; never from a read."""
    if now.tzinfo is None:
        raise ValueError("aware tracking time required")
    run_id = str(uuid.uuid4())
    with connection(path) as conn:
        assert_symbol(conn, symbol)
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        row = _tracking_version(conn, symbol, now)
        if not row:
            return {"status": "not_started", "reason": "explicit historical initialization required"}
        from .score_admission import confirmed_input_issues, protection_issues
        from .storage import latest
        prices = latest(conn)
        faults = confirmed_input_issues(conn, symbol=symbol, now=now)
        if any(i.get('dataset') == f'price:{symbol}' or i.get('rule') in {'append_only', 'quality_origin'} for i in faults):
            return {'status': 'quality_blocked', 'reason': '价格或保护核验尚未恢复；所有账户保留'}
        from .revision_review import account_revision_issue
        if (prices and (prices.get('revision_assessment', {}).get('blocked') or account_revision_issue(conn, prices))) or protection_issues(conn):
            return {'status': 'quality_blocked', 'reason': '行情修订或原始记录保护未通过；账户保留，不推进受影响步骤'}
        version, metadata = row["id"], json.loads(row["payload"])
        conn.execute(
            "UPDATE runs SET status='interrupted',reason='writer lease expired' WHERE status='running' AND started_at<?",
            ((now - timedelta(minutes=10)).isoformat(),),
        )
        if conn.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            return {"status": "busy"}
        if (
            digest(metadata["execution"]) != digest(execution_contract(metadata))
            or (model_version is not None and model_version != metadata["model_version"])
            or (model_definition_id is not None and model_definition_id != metadata["model_definition_id"])
        ):
            _event(
                conn,
                version,
                now,
                {
                    "kind": "version_change",
                    "model_version": model_version,
                    "reason": "new explicit tracking initialization required; old accounts preserved",
                },
            )
            return {"status": "version_mismatch"}
        cal = calendar(metadata.get("market", "US"))
        local_day = now.astimezone(cal.tz).date()
        if local_day.year > cal.last_session.year:
            return {"status": "pending_settlement", "tracking_id": version, "reason": "等待下一年度交易日历"}
        closed = cal.date_to_session(timing(now, metadata.get("market", "US"))["expected_session"])
        last = _state(conn, version, 0.0, "model")["date"]
        today = session_on_or_before(cal, local_day.isoformat())
        pending_open = (
            cal.session_open(today).to_pydatetime() <= now < cal.session_close(today).to_pydatetime()
            and not offline_settlement.applies(symbol, today.date().isoformat())
            and today.month != cal.previous_session(today).month
            and today.date().isoformat() > metadata["boundary"]
        )
        open_done = conn.execute(
            "SELECT count(*) FROM tracking_executions WHERE version=? AND execution_date=?",
            (version, today.date().isoformat()),
        ).fetchone()[0]
        if last >= closed.date().isoformat() and (not pending_open or open_done == 6):
            return {"status": "already_recorded", "tracking_id": version}
        mode = "tracking-open" if pending_open and open_done < 6 else "tracking-close"
        target = today.date().isoformat() if mode == "tracking-open" else closed.date().isoformat()
        if scheduled:
            wait = _tracking_wait(conn, symbol, target, mode, pending_open, now)
            if wait:
                return wait
        try:
            conn.execute(
                "INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running',?)",
                (run_id, target, now.isoformat(), mode),
            )
        except sqlite3.IntegrityError:
            return {"status": "busy"}
    try:
        snapshot = source.fetch(
            min(metadata["boundary"], (metadata.get("price_anchor") or {}).get("date", metadata["boundary"])),
            max(closed.date().isoformat(), today.date().isoformat()) if pending_open else closed.date().isoformat(),
        )
        snapshot["attempt_started_at"] = now.isoformat()
        observed_now = (clock or (lambda: datetime.now(UTC)))()
        from .source_admission import admit_tracking, recheck_all
        if metadata.get("history_source") == "tiingo" and snapshot.get("source") != "tiingo":
            raise ValueError("Tiingo-only account requires its verified Tiingo price source")
        source_proofs = admit_tracking(snapshot)
        with connection(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            recheck_all(source_proofs)
            active = conn.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
            if active["status"] != "running":
                raise ValueError("tracking writer lease expired")
            if snapshot.get("source", "").startswith("controlled") and not metadata["record_kind"].startswith(
                "controlled"
            ):
                raise ValueError("real tracking version rejects controlled inputs")
            if snapshot["symbol"] != metadata["symbol"]:
                raise ValueError("tracking price symbol mismatch")
            dividend = symbol == '159209' and metadata.get('model_version') in ('159209-PCDD-RESEARCH-OBS-v1', '159209-PCDD-RESEARCH-OBS-v3')
            if dividend:
                _publish_dividend_closes(conn, snapshot, closed.date().isoformat(), run_id, observed_now, source_proofs)
            _input(conn, snapshot, observed_now)
            # Capture revisions separately. Immutable original account rows stay.
            last_input = conn.execute(
                "SELECT payload FROM tracking_inputs WHERE id<>? ORDER BY rowid DESC LIMIT 1", (digest(snapshot),)
            ).fetchone()
            if last_input:
                old = {r["date"]: r for r in json.loads(last_input["payload"]).get("rows", [])}
                revised = [
                    r["date"]
                    for r in snapshot["rows"]
                    if r["date"] in old and any(r.get(k) != old[r["date"]].get(k) for k in ("adj_close", "adj_open"))
                ]
                if any(d <= last for d in revised):
                    _event(
                        conn,
                        version,
                        observed_now,
                        {
                            "kind": "data_revision",
                            "dates": [d for d in revised if d <= last],
                            "input_id": digest(snapshot),
                            "reason": "original accounts preserved; rebuild must use a new tracking version",
                        },
                    )
            days = cal.sessions_in_range(cal.next_session(last), closed) if last < closed.date().isoformat() else []
            awaiting = None
            wait_reason = None
            for day in days:
                if day == cal.last_session:
                    awaiting = day.date().isoformat()
                    wait_reason = "等待下一交易日开盘日历"
                    break
                if offline_settlement.applies(symbol, day.date().isoformat()) and not offline_settlement.enabled(metadata):
                    version, metadata = offline_settlement.handoff(conn, version, metadata, day, observed_now)
                offline = offline_settlement.enabled(metadata)
                date = day.date().isoformat()
                previous_day = cal.previous_session(day).date().isoformat()
                factor, _ = cash_factor(snapshot["dff"], previous_day, date, market=metadata.get("market", "US"))
                if factor is None:
                    if dividend:
                        raise ValueError('Shibor3M缺少可采用利率；等待真实数据后补结算')
                    awaiting = date
                    wait_reason = CASH_RATE_WAIT
                    break
                _decisions(conn, version, metadata, day, observed_now)
                _execute(conn, version, metadata, day, snapshot, observed_now)
                if offline:
                    pending = conn.execute("""SELECT 1 FROM tracking_decisions d LEFT JOIN tracking_executions e
                        USING(version,friction,strategy,execution_date) WHERE d.version=? AND d.execution_date=?
                        AND e.version IS NULL LIMIT 1""", (version, date)).fetchone()
                    bar: dict = next((r for r in snapshot["rows"] if r["date"] == date), {})
                    if pending or not account_price(metadata, snapshot, bar, "adj_close"):
                        awaiting = date
                        break
                _close_accounts(conn, version, metadata, day, snapshot, observed_now)
                following = cal.next_session(day)
                if (following.month != day.month and offline_settlement.applies(symbol, following.date().isoformat())):
                    if not offline:
                        version, metadata = offline_settlement.handoff(conn, version, metadata, following, observed_now)
                    # As-of eligibility is finalized at the open. A later eligible
                    # original score can still arrive between close and open.
                    _decisions(conn, version, metadata, following, observed_now)
            if pending_open and not awaiting:
                _decisions(conn, version, metadata, today, observed_now)
                _execute(conn, version, metadata, today, snapshot, observed_now)
            conn.execute(
                "UPDATE runs SET status=?,finished_at=?,attempts=1,reason=? WHERE id=?",
                ("deferred" if awaiting else "complete", observed_now.isoformat(), wait_reason, run_id),
            )
            if wait_reason:
                retry_at = (observed_now + timedelta(minutes=10)).isoformat()
                conn.execute("CREATE TABLE IF NOT EXISTS tracking_source_waits(run_id TEXT PRIMARY KEY, retry_at TEXT)")
                conn.execute("INSERT INTO tracking_source_waits VALUES (?,?)", (run_id, retry_at))
            recheck_all(source_proofs)
        if awaiting:
            return {"status": "pending_settlement", "date": awaiting, "tracking_id": version, "run_id": run_id,
                    **({"reason": wait_reason, "retry_at": retry_at} if wait_reason else {})}
        return {"status": "complete", "tracking_id": version, "run_id": run_id}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as exc:
        from .source_errors import failure_detail
        from .yahoo_cooldown import YahooDeferred
        evidence = failure_detail(exc)
        deferred = symbol in {'QQQM', 'BRK-B'} and (
            (isinstance(exc, YahooDeferred) and not exc.network_attempted) or
            (evidence.get('classification') == 'source_cooldown' and evidence.get('network_attempted') is False))
        if (symbol in offline_settlement.SYMBOLS and offline_settlement.applies(symbol, target)
                and evidence.get("source") == "tiingo" and evidence.get("classification") in {"target_not_published", "opening_not_published"}):
            retry_at = now + timedelta(minutes=30)
            with connection(path) as conn:
                conn.execute("UPDATE runs SET status='deferred',finished_at=?,attempts=1,reason=? WHERE id=?",
                             (now.isoformat(), "等待 Tiingo 完整交易日日线", run_id))
                conn.execute("CREATE TABLE IF NOT EXISTS tracking_source_waits(run_id TEXT PRIMARY KEY, retry_at TEXT)")
                conn.execute("INSERT INTO tracking_source_waits VALUES (?,?)", (run_id, retry_at.isoformat()))
            return {"status": "pending_settlement", "date": target, "retry_at": retry_at.isoformat(), "run_id": run_id}
        status = 'deferred' if deferred else 'failed'
        with connection(path) as conn:
            if deferred and evidence.get('retry_at'):
                conn.execute("CREATE TABLE IF NOT EXISTS tracking_source_waits(run_id TEXT PRIMARY KEY, retry_at TEXT)")
                conn.execute("INSERT INTO tracking_source_waits VALUES (?,?)", (run_id, evidence['retry_at']))
            conn.execute(
                "UPDATE runs SET status=?,finished_at=?,attempts=?,reason=? WHERE id=?",
                (status, now.isoformat(), 0 if deferred else 1, str(exc)[:500], run_id),
            )
        return {"status": status, "reason": str(exc)[:500], "run_id": run_id,
                **({'attempts': 0, 'retry_at': evidence.get('retry_at')} if deferred else {})}


def account_price(metadata, snapshot, bar, field):
    """Rebase the latest adjusted bars to the frozen seed's share unit.

    Yahoo revises old adjusted levels after distributions/splits. This scale
    keeps synthetic total-return shares in the original anchor's units.
    Both raw input and the anchor remain saved; no historical account is edited.
    """
    price = bar.get(field)
    anchor = metadata.get("price_anchor")
    if price is None or anchor is None:
        return price
    latest_anchor = next((r for r in snapshot["rows"] if r["date"] == anchor["date"]), None)
    if not latest_anchor or not latest_anchor.get("adj_close") or latest_anchor["adj_close"] <= 0:
        return None
    return price * anchor["adj_close"] / latest_anchor["adj_close"]

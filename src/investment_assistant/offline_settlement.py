"""Prospective US paper accounts, settled from the official session's daily bar."""
import json

from .pipeline import digest

FIRST_SESSION = "2026-12-01"
SYMBOLS = {"QQQM", "BRK-B"}
VERSION = "monthly-next-open-dff-eod-v2"


def applies(symbol, day):
    return symbol in SYMBOLS and day >= FIRST_SESSION


def enabled(metadata):
    return metadata.get("settlement_policy") == VERSION and metadata.get("symbol") in SYMBOLS


def contract(previous):
    rules = {k: v for k, v in previous.items() if k != "open_poll_seconds"}
    return {**rules, "version": VERSION, "late": "settle on validated session open when available",
            "signal": "original eligible month-end score known before the next session opens"}


def child_id(parent, effective_from=None):
    return digest({"parent_tracking_id": parent, "execution_version": VERSION,
                   "effective_from": effective_from or FIRST_SESSION})


def existing(conn, parent, now):
    row = conn.execute("""SELECT * FROM tracking_versions
        WHERE rowid > (SELECT rowid FROM tracking_versions WHERE id=?) AND created_at<=?
          AND json_extract(payload,'$.parent_tracking_id')=?
          AND json_extract(payload,'$.settlement_policy')=?
        ORDER BY rowid DESC LIMIT 1""", (parent, now.isoformat(), parent, VERSION)).fetchone()
    if row and row["id"] != child_id(parent, json.loads(row["payload"])["effective_from"]):
        raise ValueError("offline settlement identity differs from its effective date")
    return row


def handoff(conn, parent, metadata, next_day, now, *, effective_from=None):
    """Start a separate ledger from nine dated balances, within the writer's transaction."""
    from .market_clock import calendar
    from .tracking import FRICTIONS, STRATEGIES, _json

    first = effective_from or FIRST_SESSION
    version = child_id(parent, first)
    row = existing(conn, parent, now)
    if row:
        if row["id"] != version:
            raise ValueError("another settlement period already uses this parent")
        return version, json.loads(row["payload"])
    boundary = calendar("US").previous_session(next_day).date().isoformat()
    if (next_day.date().isoformat() != first or first[:7] == boundary[:7]
            or first > FIRST_SESSION or metadata["symbol"] not in SYMBOLS):
        raise ValueError("offline settlement requires its original month-end boundary")
    policy = contract(metadata["execution"])
    meta = {**metadata, "parent_tracking_id": parent, "tracking_version": VERSION, "settlement_policy": VERSION,
            "execution": policy, "boundary": boundary, "start": boundary, "initialized_at": now.isoformat(),
            "research_views": [], "effective_from": first}
    conn.execute("INSERT INTO tracking_versions VALUES (?,?,?)", (version, now.isoformat(), _json(meta)))
    for cost in FRICTIONS:
        for strategy in STRATEGIES:
            prior = conn.execute("""SELECT payload FROM tracking_accounts
                WHERE version=? AND friction=? AND strategy=? AND date=?""",
                (parent, cost, strategy, boundary)).fetchone()
            if not prior:
                raise ValueError("offline settlement requires all nine month-end balances")
            state = json.loads(prior["payload"])
            point = {**state, "tracking_id": version, "execution_version": VERSION, "trades": [],
                     "record_kind": "account_handoff", "parent_observed_at": state["observed_at"],
                     "observed_at": now.isoformat(), "phase": "simulated"}
            conn.execute("INSERT INTO tracking_accounts VALUES (?,?,?,?,?,?)",
                         (version, cost, strategy, boundary, "simulated", _json(point)))
    return version, meta

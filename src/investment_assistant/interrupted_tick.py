"""Verify the committed business records around an interrupted scheduled run."""

import json
from datetime import datetime

from .asset_catalog import ASSETS
from .notification_store import model_routes
from .pipeline import digest
from .score_admission import read_admission
from .storage import connection
from .tracking import FRICTIONS, STRATEGIES


def _ledger(conn, symbol, day, version, before, after, paused_admission):
    expected = {(fee, strategy) for fee in FRICTIONS for strategy in STRATEGIES}
    accounts = {
        (row["friction"], row["strategy"]): json.loads(row["payload"])
        for row in conn.execute(
            "SELECT friction,strategy,payload FROM tracking_accounts WHERE version=? AND date=?", (version, day)
        )
    }
    if set(accounts) != expected or any(
        a["date"] != day
        or a["tracking_id"] != version
        or a["phase"] != "simulated"
        or a.get("gap") is not None
        or datetime.fromisoformat(a["observed_at"]) > before
        for a in accounts.values()
    ):
        return None
    definition = conn.execute("SELECT payload FROM tracking_versions WHERE id=?", (version,)).fetchone()
    if not definition:
        return None
    definition = json.loads(definition[0])
    model = definition["model_version"]
    if definition["symbol"] != symbol or any(a["model_version"] != model for a in accounts.values()):
        return None
    admission = read_admission(conn, day, model, now=before)
    if (
        not admission
        or (admission["target"], admission["model_version"]) != (day, model)
        or admission != read_admission(conn, day, model, now=after)
        or admission["id"] != digest({k: v for k, v in admission.items() if k != "id"})
    ):
        return None
    rows = conn.execute(
        """SELECT id,record_kind,observed_at,payload FROM score_records WHERE symbol=? AND date=?
        AND model_version=? AND julianday(observed_at)<=julianday(?) ORDER BY rowid""",
        (symbol, day, model, after.isoformat()),
    ).fetchall()
    if paused_admission:
        if rows or admission["status"] != "blocked" or admission["id"] != paused_admission:
            return None
    else:
        if (
            admission["status"] != "passed"
            or admission["record_id"] not in {r["id"] for r in rows}
            or not any(r["record_kind"] == "original" for r in rows)
        ):
            return None
        for row in rows:
            score = json.loads(row["payload"])
            if (
                datetime.fromisoformat(row["observed_at"]) > before
                or score["record_id"] != row["id"]
                or (score["symbol"], score["date"], score["model_version"], score["record_kind"])
                != (symbol, day, model, row["record_kind"])
                or digest({k: v for k, v in score.items() if k != "record_id"}) != row["id"]
            ):
                return None
    return dict(
        tracking_id=version,
        account_closes=len(accounts),
        accounts_sha256=digest([accounts[k] for k in sorted(accounts)]),
        admission_id=admission["id"],
        score_record_ids=[r["id"] for r in rows],
    )


def business_receipts(primary, previous, resumed, targets, paused):
    """Both completed ticks must name the same accounts, with all dated rows already present before the gap."""
    routes = model_routes(primary)
    before, after = (datetime.fromisoformat(r["finished_at"]) for r in (previous, resumed))
    old, new = (json.loads(r["payload"]) for r in (previous, resumed))
    results = {}
    for asset in ASSETS:
        symbol = asset["symbol"]
        left, right = (d if symbol == "QQQM" else d[symbol] for d in (old, new))
        version = left["tracking"]["tracking_id"]
        if right["tracking"]["tracking_id"] != version:
            return None
        with connection(routes[symbol], readonly=True) as conn:
            proof = _ledger(conn, symbol, targets[asset["market"]], version, before, after, paused.get(symbol))
        if not proof:
            return None
        results[symbol] = proof
    return results

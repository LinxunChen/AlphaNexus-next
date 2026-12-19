"""Reconstruct US tracking accounts from their original capital using verified Tiingo bars."""

import json

import numpy as np
import pandas as pd

from . import brkb_calibrated_model, offline_settlement, qqqm_calibrated_model, tiingo_account_evidence, tracking
from .frozen_inputs import ResearchInputs
from .market_clock import calendar
from .pipeline import digest
from .r006_model import _aligned
from .score_admission import protection_issues
from .source_admission import admit, admit_tracking
from .tiingo_prices import CACHE, LISTINGS, identity, normalize, raw_response, verify
from .tiingo_prices import VERSION as PRICE_VERSION
from .tracking_research import history_accounts


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def series(item):
    return pd.Series({pd.Timestamp(r["date"]): r["value"] for r in item["observations"]}, dtype=float)


def read_legacy_nonprice(conn, symbol, meta):
    if symbol == "BRK-B":
        record = conn.execute(
            "SELECT payload FROM tracking_inputs WHERE id=?", (meta["history_snapshot_id"],)
        ).fetchone()
        original = json.loads(record[0])
        require(digest(original) == meta["history_snapshot_id"], "historical model input changed")
        return original["series"]["financials"], original["series"]["cash"]
    for row in conn.execute("SELECT payload FROM tracking_inputs WHERE json_type(payload,'$.current_model')='object'"):
        source = json.loads(row[0])
        if digest({"native": source["native"], "model": source["current_model"]}) == meta["input_identity"]:
            return source["current_model"]["series"]["DGS2"], source["native"]["dff"]
    raise ValueError("original research signal inputs unavailable")


def recorded_model_signal(conn, symbol, meta, day, bars):
    cal = calendar("US")
    prior = cal.previous_session(day).date().isoformat()
    deadline = cal.session_open(day).to_pydatetime()
    original = tracking._score(conn, prior, meta, deadline)
    if not original:
        return {"score": None, "original": None, "date": prior}
    snap = json.loads(
        conn.execute("SELECT payload FROM score_snapshots WHERE id=?", (original["input_snapshot_id"],)).fetchone()[0]
    )
    nonprice = snap["series"]["DGS2" if symbol == "QQQM" else "financials"]
    # Only the original's timeliness and its non-price inputs carry forward. The
    # recomputed score is an explicitly retrospective result with its own provenance.
    score = tiingo_account_evidence.mapped(symbol, [r for r in bars if r["date"] <= prior], nonprice).score.at[
        pd.Timestamp(prior)
    ]
    require(np.isfinite(score) and 0 <= score <= 10, "reconstructed score outside model contract")
    return dict(
        score=float(score),
        date=prior,
        original=original["record_id"],
        original_observed_at=original["observed_at"],
        nonprice_input=nonprice,
    )


def scenarios(days, opens, closes, factors, score_values):
    """A missing timely model signal suppresses only that month's model rebalance."""
    month_start = np.flatnonzero(np.r_[True, days.month[1:] != days.month[:-1]])
    month_end = np.r_[month_start[1:] - 1, len(days) - 1]
    prior = np.array([calendar("US").previous_session(days[i]).date().isoformat() for i in month_start])
    values = np.asarray(score_values, dtype=float)

    def replay(eligible):
        first = month_start[eligible]
        require(len(first) and first[0] == 0, "initial historical signal missing")
        inputs = ResearchInputs(
            days.strftime("%Y-%m-%d").to_numpy(),
            opens,
            closes,
            factors,
            prior[eligible],
            first,
            np.r_[first[1:] - 1, len(days) - 1],
            np.empty((0, 0, 0)),
            values[eligible],
        )
        return history_accounts(inputs, np.nan_to_num(values[eligible], nan=5.0))

    all_groups, errors = replay(np.ones(len(values), dtype=bool))
    eligible = np.isfinite(values)
    if not eligible.all():
        only_known, reference = replay(eligible)
        for i, group in enumerate(only_known):
            if group["strategy"] == "model":
                all_groups[i] = group
                key = f"model:{group['friction']}"
                errors[key] = reference[key]
    # The next real month uses the last close, including months without an order.
    is_month_end = np.zeros(len(days), dtype=bool)
    is_month_end[month_end[:-1]] = True
    is_month_end[-1] = calendar("US").next_session(days[-1]).month != days[-1].month
    for group in all_groups:
        budget = 100.0
        for point, closes_month in zip(group["points"], is_month_end, strict=True):
            if closes_month:
                budget = point["nav"]
            point["decision_nav"] = budget
    return all_groups, errors


def retained_prices(symbol, target):
    identity_receipt = json.loads((CACHE / (symbol + "-identity.json")).read_bytes())
    identity(symbol, raw_response(CACHE, identity_receipt))
    price_receipt = json.loads((CACHE / "sessions" / symbol / (target + ".json")).read_bytes())
    bars = normalize(symbol, target, raw_response(CACHE, price_receipt))
    receipt = dict(
        provider="tiingo",
        symbol=symbol,
        start=LISTINGS[symbol][1],
        target=target,
        prices=price_receipt,
        identity=identity_receipt,
        currency="USD",
        exchange=LISTINGS[symbol][0],
    )
    verify(dict(symbol=symbol, source="tiingo", rows=bars, source_receipt=receipt))
    return bars, receipt


def prepare(conn, symbol, target, now):
    require(
        symbol in offline_settlement.SYMBOLS and not protection_issues(conn), "unsupported asset or protection fault"
    )
    current = tracking._tracking_version(conn, symbol, now)
    require(current is not None, "no initialized account")
    old = json.loads(current["payload"])
    root = old.get("parent_tracking_id", current["id"])
    base = json.loads(conn.execute("SELECT payload FROM tracking_versions WHERE id=?", (root,)).fetchone()[0])
    expected_model = qqqm_calibrated_model if symbol == "QQQM" else brkb_calibrated_model
    definition = expected_model.algorithm_definition() if symbol == "QQQM" else expected_model.definition()
    require(
        base["model_version"] == expected_model.VERSION
        and base["model_definition_id"] == digest(definition)
        and base["initial_capital"] == 100.0,
        "active model differs from reviewed definition",
    )
    start, boundary = base["start"], base["boundary"]
    require(target >= boundary, "target precedes account boundary")
    version = offline_settlement.child_id(root, start)
    bars, price_receipt = retained_prices(symbol, target)
    base_nonprice, old_cash = read_legacy_nonprice(conn, symbol, base)
    prior = conn.execute("""SELECT payload FROM tracking_inputs
        WHERE json_extract(payload,'$.dff.object')='DFF' ORDER BY rowid DESC LIMIT 1""").fetchone()
    late_cash = json.loads(prior[0])["dff"]
    fields = "DGS2" if symbol == "QQQM" else "financials"
    require(
        base_nonprice.get("source") and old_cash["object"] == late_cash["object"] == "DFF",
        "unidentified non-price inputs",
    )
    admit("cash/DFF" if symbol == "QQQM" else "model/BRK-B/cash", late_cash)
    full = pd.DataFrame(bars).set_index("date")
    full.index = pd.DatetimeIndex(full.index)
    grid = full.index
    days = grid[grid >= pd.Timestamp(start)]
    require(str(days[0].date()) == start and str(days[-1].date()) == target, "incomplete account range")
    old_rates = _aligned(series(old_cash), grid)
    new_rates = _aligned(series(late_cash), grid)
    rates = old_rates.where(grid <= pd.Timestamp(boundary), new_rates).reindex(days).to_numpy()
    gaps = np.r_[0, np.diff(days.values.astype("datetime64[D]")).astype(int)]
    factors = 1 + rates / 100 * gaps / 365
    require(np.isfinite(factors).all(), "cash history gap")
    history = tiingo_account_evidence.mapped(symbol, [r for r in bars if r["date"] <= boundary], base_nonprice)
    month_start = np.flatnonzero(np.r_[True, days.month[1:] != days.month[:-1]])
    signals, late = [], {}
    for i in month_start:
        day = days[i]
        if day > pd.Timestamp(boundary):
            result = recorded_model_signal(conn, symbol, base, day, bars)
            late[str(day.date())] = result
            signals.append(result["score"])
        else:
            number = history.score.at[calendar("US").previous_session(day)]
            require(np.isfinite(number), "historical month-end score gap")
            signals.append(float(number))
    groups, errors = scenarios(
        days, full.adj_open.reindex(days).to_numpy(), full.adj_close.reindex(days).to_numpy(), factors, signals
    )
    snapshot = dict(
        symbol=symbol,
        market="US",
        source="tiingo",
        source_version=PRICE_VERSION,
        price_receipt=price_receipt,
        rows=bars,
        dff=late_cash,
        collected_at=max(price_receipt["prices"]["received_at"], late_cash["collected_at"]),
    )
    admit_tracking(snapshot)
    anchor = next(r for r in bars if r["date"] == boundary)
    meta = {
        k: base[k]
        for k in (
            "symbol",
            "market",
            "currency",
            "model_version",
            "model_definition_id",
            "start",
            "boundary",
            "initial_capital",
            "record_kind",
            "formal_promotion",
            "historical_pit",
            "independent_evidence",
            "quality_standard",
            "effect_evaluation_support",
        )
        if k in base
    }
    meta.update(
        parent_tracking_id=root,
        effective_from=start,
        tracking_version=offline_settlement.VERSION,
        settlement_policy=offline_settlement.VERSION,
        execution=offline_settlement.contract(tracking.EXECUTION),
        price_anchor={k: anchor[k] for k in ("date", "adj_close", "close")},
        research_views=[],
        history_price_basis="Tiingo EOD from initial cash",
        history_source="tiingo",
        history_account_parity=errors,
        historical_pit="unverified",
        formal_promotion=False,
    )
    nonprice = dict(
        historical_model={fields: base_nonprice},
        historical_cash=old_cash,
        ontime_model_inputs={d: r["nonprice_input"] for d, r in late.items() if r["original"]},
    )
    evidence = tiingo_account_evidence.reconstruct(conn, root, meta, days, full, history, factors, nonprice)
    for r in late.values():
        r.pop("nonprice_input", None)
    return dict(
        symbol=symbol,
        supersedes=current["id"],
        root=root,
        version=version,
        target=target,
        meta=meta,
        snapshot=snapshot,
        nonprice=nonprice,
        signals=late,
        scenarios=groups,
        evidence=evidence,
    )


def publish(conn, plan, now):
    """Append the verified replacement in one transaction, with a stable id across retries."""
    symbol, target = plan["symbol"], plan["target"]
    meta, version = dict(plan["meta"]), plan["version"]
    root = plan["root"]
    require(
        offline_settlement.child_id(root, meta["start"]) == version and meta["parent_tracking_id"] == root,
        "inconsistent account identity",
    )
    require(not conn.execute("SELECT 1 FROM runs WHERE status='running' LIMIT 1").fetchone(), "active writer")
    current = tracking._tracking_version(conn, symbol, now)
    if current and version == current["id"]:
        stored = json.loads(current["payload"])
        require(
            stored.get("history_source") == "tiingo" and stored.get("rebuild_proof") == digest(plan),
            "different replay already occupies this version",
        )
        return "already_published"
    require(current and current["id"] == plan["supersedes"] and not protection_issues(conn), "active account changed")
    previous = tracking._state(conn, current["id"], 0, "model")
    require(previous["date"] <= target, "existing account advanced beyond replay")
    snapshot = plan["snapshot"]
    admit_tracking(snapshot)
    nonprice_id = digest(plan["nonprice"])
    stamp = now.isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO tracking_inputs VALUES (?,?,?)", (nonprice_id, stamp, tracking._json(plan["nonprice"]))
    )
    input_id = tracking._input(conn, snapshot, now)
    meta.update(
        seed_identity=digest({"version": version, "snapshot": input_id, "nonprice": nonprice_id}),
        rebuild_proof=digest(plan),
        supersedes=plan["supersedes"],
        initialized_at=stamp,
        history_snapshot_id=input_id,
        nonprice_inputs_id=nonprice_id,
    )
    conn.execute("INSERT INTO tracking_versions VALUES (?,?,?)", (version, stamp, tracking._json(meta)))
    tiingo_account_evidence.install(conn, plan, meta, now)
    cal = calendar("US")
    by_day = {r["date"]: r for r in snapshot["rows"]}
    for group in plan["scenarios"]:
        cost, strategy = group["friction"], group["strategy"]
        previous = None
        for point in group["points"]:
            day = point["date"]
            historical = day <= meta["boundary"]
            phase = "historical" if historical else "simulated"
            events = point["trades"]
            if day in plan["signals"] and strategy != "hold100":
                sig = plan["signals"][day]
                require(previous is not None and previous["date"] == sig["date"], "invalid monthly budget")
                assert previous is not None
                weight = (
                    0.75 if strategy == "fixed75" else (0.5 + 0.05 * sig["score"] if sig["score"] is not None else None)
                )
                require(bool(events) == (weight is not None), "inconsistent eligible trade")
                opening = cal.session_open(day).isoformat()
                reason = None if events else "no original month-end score available before scheduled open"
                decision = dict(
                    signal_date=sig["date"],
                    execution_date=day,
                    deadline=opening,
                    observed_at=stamp,
                    budget=previous["nav"],
                    budget_as_of=previous["date"],
                    target_weight=weight,
                    score_record=sig["original"] if strategy == "model" else None,
                    score_observed_at=sig.get("original_observed_at") if strategy == "model" else None,
                    reconstructed_score=sig["score"] if strategy == "model" else None,
                    price_source="tiingo",
                    policy_version=offline_settlement.VERSION,
                    status="pending" if events else "skipped",
                    reason=reason,
                )
                trade = events[0] if events else {}
                price = by_day[day]["adj_open"]
                charge = trade.get("cost", 0.0)
                execution = dict(
                    decision=decision,
                    date=day,
                    status="executed" if events else "skipped",
                    reason=reason,
                    record_kind="offline_simulated_execution",
                    observed_at=stamp,
                    effective_at=opening,
                    settled_at=stamp,
                    price_received_at=snapshot["price_receipt"]["prices"]["received_at"],
                    attempt_started_at=snapshot["price_receipt"]["prices"]["started_at"],
                    input_id=input_id,
                    price=price,
                    cost=charge,
                    change=trade.get("change", 0.0),
                    shares_before=previous["shares"],
                    cash_before=previous["cash"],
                    shares=point["shares"],
                    cash=point["cash"] if events else previous["cash"],
                    cash_accrued_through=day if events else previous["date"],
                    execution_version=offline_settlement.VERSION,
                )
                for table, payload in (("decisions", decision), ("executions", execution)):
                    conn.execute(
                        "INSERT INTO tracking_" + table + " VALUES (?,?,?,?,?)",
                        (version, cost, strategy, day, tracking._json(payload)),
                    )
                events = [execution]
            row = dict(
                point,
                phase=phase,
                record_kind="historical_rebuild" if historical else "offline_valuation",
                observed_at=stamp,
                tracking_id=version,
                model_version=meta["model_version"],
                execution_version=offline_settlement.VERSION,
                cash_valid=True,
                input_id=input_id,
                trades=events,
            )
            conn.execute(
                "INSERT INTO tracking_accounts VALUES (?,?,?,?,?,?)",
                (version, cost, strategy, day, phase, tracking._json(row)),
            )
            previous = point
    tracking._event(
        conn,
        version,
        now,
        dict(
            kind="full_tiingo_reconstruction",
            source="tiingo",
            through=target,
            from_initial_capital=100.0,
            replaces=plan["supersedes"],
            history_snapshot=input_id,
        ),
    )
    require(tracking._tracking_version(conn, symbol, now)["id"] == version, "worker did not select published account")
    return "published"

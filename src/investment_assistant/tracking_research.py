"""Native historical accounts checked against task02's independent daily replay."""

import json
from pathlib import Path

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs
from .pipeline import digest
from .r006_model import _aligned, algorithm_definition, map_r006_inputs
from .replay import execute_target, replay_daily


def history_accounts(inputs, scores, initial=100.0):
    """Retain each daily cash/share/peak state; numerical reference stays independent."""
    scenarios, errors = [], {}
    for friction in (0.0, 0.0005, 0.001):
        for strategy in ("model", "fixed75", "hold100"):
            values = scores if strategy == "model" else np.full(len(scores), 5.0 if strategy == "fixed75" else 10.0)
            reference = replay_daily(inputs, values, friction=friction, buy_and_hold=strategy == "hold100")
            cash, shares, budget, peak, paid = initial, 0.0, initial, initial, 0.0
            pending = {int(i): j for j, i in enumerate(inputs.execution_indices)}
            endings = set(inputs.month_end_indices)
            points = []
            for day, date in enumerate(inputs.dates):
                cash *= float(inputs.cash_daily_factor[day])
                trades = []
                month = pending.get(day)
                if month is not None and (month == 0 or strategy != "hold100"):
                    cash, shares, charge, change = execute_target(
                        cash, shares, float(inputs.opens[day]), 0.5 + 0.05 * float(values[month]), budget, friction
                    )
                    paid += charge
                    trades = [
                        {
                            "signal_date": str(inputs.decision_dates[month])[:10],
                            "execution_date": str(date),
                            "price": float(inputs.opens[day]),
                            "cost": charge,
                            "change": change,
                            "record_kind": "historical_rebuild",
                        }
                    ]
                nav = cash + shares * float(inputs.closes[day])
                peak = max(peak, nav)
                if day in endings:
                    budget = nav
                points.append(
                    {
                        "date": str(date),
                        "shares": shares,
                        "cash": cash,
                        "nav": nav,
                        "peak": peak,
                        "decision_nav": budget,
                        "cost_paid": paid,
                        "drawdown": nav / peak - 1,
                        "price": float(inputs.closes[day]),
                        "trades": trades,
                    }
                )
            error = float(np.max(np.abs(np.array([p["nav"] for p in points]) / initial / reference.daily_nav - 1)))
            if error > 1e-9:
                raise ValueError("historical account differs from verified task02 reference")
            errors[f"{strategy}:{friction}"] = error
            scenarios.append({"friction": friction, "strategy": strategy, "points": points})
    return scenarios, errors


def _price_accounts(native, shared, dff, calendar, boundary, *, first=None):
    bars = pd.DataFrame([r for r in native["rows"] if r["date"] <= boundary])
    bars.index = pd.DatetimeIndex(bars.date)
    bars = bars.loc[calendar[0]:calendar[-1]]
    if not bars.index.equals(calendar[calendar >= bars.index[0]]):
        raise ValueError("native price history gap or boundary unavailable")
    for name in ("adj_open", "adj_close"):
        if not np.isfinite(bars[name]).all() or (bars[name] <= 0).any():
            raise ValueError("valid historical opening/closing prices required")
    mapped = map_r006_inputs({**shared, "adj_close": bars.adj_close}, calendar)
    valid = mapped.dropna().index
    if len(valid) < 2 or valid[-1] != pd.Timestamp(boundary):
        raise ValueError("native seed boundary score unavailable")
    first = valid[0] if first is None else pd.Timestamp(first)
    if first not in valid:
        raise ValueError("historical initial signal missing")
    interval = calendar[calendar > first]
    pairs = [(first, 0)]
    for i, day in enumerate(interval[:-1]):
        if interval[i + 1].month != day.month and day > first:
            if not np.isfinite(mapped.loc[day, "score"]):
                raise ValueError("historical month-end score missing; seed cannot invent it")
            pairs.append((day, i + 1))
    scores = mapped.loc[[p[0] for p in pairs], "score"].to_numpy()
    ends = [i for i, day in enumerate(interval) if i == len(interval) - 1 or interval[i + 1].month != day.month]
    rates = _aligned(dff, calendar).reindex(interval)
    gaps = (
        np.diff(np.r_[first.to_datetime64().astype("datetime64[D]"), interval.to_numpy(dtype="datetime64[D]")])
        .astype("timedelta64[D]")
        .astype(int)
    )
    factors = 1 + rates.to_numpy() / 100 * gaps / 365
    factors[0] = 1.0
    if not np.isfinite(factors).all():
        raise ValueError("seed cash input missing")
    own = bars.loc[interval]
    inputs = ResearchInputs(
        np.asarray(interval.strftime("%Y-%m-%d"), dtype=object),
        own.adj_open.to_numpy(),
        own.adj_close.to_numpy(),
        factors,
        np.asarray([str(p[0].date()) for p in pairs]),
        np.asarray([p[1] for p in pairs]),
        np.asarray(ends),
        np.empty((0, 0, 0)),
        scores,
    )
    scenarios, errors = history_accounts(inputs, scores)
    return scenarios, errors, interval, mapped, first


def tracking_seed(root: Path, captures: Path, boundary: str) -> dict:
    from .research import shared_inputs, verify_bundle
    from .research_captures import read_price

    nonprice = ("valuations.csv", "valuation-prefix.json", "valuation-gap.json", "input-contract.json")
    verify_bundle(root, files=nonprice)
    manifest = json.loads((root / "manifest.json").read_text())
    definitions = {k: manifest[k] for k in nonprice}
    native = read_price(captures, "QQQM")
    proxy = read_price(captures, "QQQ")
    shared = shared_inputs(root, captures)
    dff = shared.pop("DFF")
    calendar = xcals.get_calendar("XNYS", start="2006-05-04", end=boundary).sessions_in_range("2006-05-04", boundary)
    scenarios, errors, interval, mapped, first = _price_accounts(native, shared, dff, calendar, boundary)
    contract = json.loads((root / "frozen/input-contract.json").read_bytes())["input_metadata"]
    research_scenarios, research_errors, proxy_interval, _, _ = _price_accounts(
        proxy, shared, dff, calendar, boundary, first=contract["first_signal"])
    observed_series = {
        key: [(str(d), None if pd.isna(v) else float(v)) for d, v in series.items()]
        for key, series in {**shared, "DFF": dff}.items()
    }
    proxy_identity = {"prices_sha256": proxy["source_receipt"]["prices"]["raw_sha256"],
                      "shared_manifest": definitions, "observations_sha256": digest(observed_series),
                      "model_definition_id": digest(algorithm_definition()),
                      "first_signal": contract["first_signal"], "boundary": boundary}
    for scenario in research_scenarios:
        for p in scenario["points"]:
            p.update(phase="historical", record_kind="historical_rebuild")
        scenario["points"] = [
            {k: p[k] for k in ("date", "nav", "peak", "drawdown", "phase", "record_kind")} for p in scenario["points"]
        ]
    return {
        "symbol": "QQQM",
        "model_version": "QQQM-R006-v1",
        "model_definition_id": digest(algorithm_definition()),
        "boundary": boundary,
        "start": str(interval[0].date()),
        "initial_capital": 100.0,
        "input_identity": digest(
            {
                "native": native,
                "proxy": proxy_identity,
                "shared": observed_series,
            }
        ),
        "price_anchor": {
            k: native["rows"][next(i for i, r in enumerate(native["rows"]) if r["date"] == boundary)][k]
            for k in ("date", "adj_close", "close")
        },
        "history_inputs": {
            "symbol": "QQQM",
            "collected_at": native["collected_at"],
            "native": native,
            "input_manifest": definitions,
            "series": observed_series,
        },
        "price_capture": {k: v for k, v in native.items() if k != "rows"},
        "daily_scores": [
            {
                "date": str(day.date()),
                "score": None if pd.isna(row.score) else float(row.score),
                "record_kind": "historical_rebuild",
            }
            for day, row in mapped.loc[(mapped.index >= first) & (mapped.index <= pd.Timestamp(boundary))].iterrows()
        ],
        "record_kind": "historical_rebuild",
        "reference_errors": errors,
        "scenarios": scenarios,
        "research_views": [
            {
                "symbol": "QQQ",
                "title": "QQQ 长历史研究",
                "start": str(proxy_interval[0].date()),
                "end": str(proxy_interval[-1].date()),
                "initial_capital": 100.0,
                "model_version": "QQQ-R006-v1",
                "price_source": "tiingo",
                "price_capture": {k: v for k, v in proxy.items() if k != "rows"},
                "input_identity": digest(proxy_identity),
                "scenarios": research_scenarios,
                "reference_errors": research_errors,
                "limitations": "QQQ 自身日线重算；历史可见时间及独立样本未验证",
            }
        ],
    }

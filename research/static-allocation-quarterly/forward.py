"""Append only new observations, keeping frozen cash, open orders and reference NAVs."""

import copy
from datetime import date, datetime, timedelta
from functools import lru_cache

import numpy as np
import policy as cfg
from engine import SET, allocation_from_cells, calendar, screen, src  # isort: split

from alphanexus.backtest.core.execution import (
    Position,
    execute_target,
    rebalance_cash_currencies,
    target_weights_with_held_exits,
)
from alphanexus.backtest.static_allocation_research import _drift_trigger_score


def state(weights, nav):
    return {
        "value": {k: v * nav for k, v in weights.items()},
        "nav": nav,
        "pending": {},
        "switch": False,
        "start_nav": nav,
        "high": nav,
        "dd": 0.0,
        "cost": 0.0,
        "first_open": None,
    }


@lru_cache(maxsize=4096)
def month_end(d):
    # Use only announced exchange sessions, never a future price.
    m = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    days = [{z.date() for z in calendar(k).sessions_in_range(str(d), str(m - timedelta(days=1)))} for k in ("CN", "US")]
    common = days[0] & days[1]
    return bool(common) and d == max(common)


def schedule(s, weights, positions, reason, day):
    if s["pending"]:
        raise ValueError("pending fills must settle before next decision")
    active = {k: v for k, v in weights.items() if k in positions}
    orders = target_weights_with_held_exits(target_weights=active, positions=positions)
    s["pending"] = {k: dict(target=w, budget=s["nav"], reason=reason, decision=str(day)) for k, w in orders.items()}


def metrics(values, start, fees, changes):
    v = np.asarray([start, *values])
    return dict(
        net=float(v[-1] / v[0] - 1),
        dd=float((v / np.maximum.accumulate(v) - 1).min()),
        fees=fees,
        rebalances=changes,
        n=len(values),
    )


def step(x, k, s, w, allow_switch=False):
    # State is held as currency-normalized market values. Rebase units to the new
    # snapshot's previous adjusted close, so a historical split is never a gain.
    day = x.dates[k]
    last = x.dates[k - 1]
    p = x.prepared
    fx = float(x.fx[k])
    current = s["value"]
    cash = {"CNY": current["cash_cny"], "USD": current["cash_usd"] / float(x.fx[k - 1])}
    pos = {}
    for sym in x.logical:
        j = x.symbols.index(sym)
        price = float(x.close[k - 1, j]) * (float(x.fx[k - 1]) if p["currency_by_symbol"][sym] == "USD" else 1)
        if price <= 0:
            raise ValueError(f"no prior valuation for {sym} {last}")
        pos[sym] = Position(current[sym] / price)
    if allow_switch and s["switch"] and not s["pending"]:
        schedule(s, w, pos, "switch", last)
        s["switch"] = False
    for c, curve in p["rate_curves"].items():
        cash[c] *= 1 + float(curve[day]) * (day - last).days / 36500
    orders = s["pending"]
    fills = []
    for sym, order in list(orders.items()):
        m = p["market_by_symbol"][sym]
        if day not in p["calendars_by_market"][m]:
            continue
        cur = p["currency_by_symbol"][sym]
        trade = execute_target(
            symbol=sym,
            target_weight=order["target"],
            nav_before=order["budget"],
            price=p["open_prices"][sym][day],
            fx=fx if cur == "USD" else 1.0,
            current_date=day,
            market=m,
            currency=cur,
            positions=pos,
            cash=cash,
            cost_model=p["cost_model"],
            funding_fx=fx,
        )
        fills.append(
            dict(symbol=sym, fee=trade["cost_reporting_currency"], amount=trade["notional_reporting_currency"], **order)
        )
        if order["reason"] == "switch" and not s["first_open"]:
            s["first_open"] = str(day)
        del orders[sym]
    if fills and not orders:
        rebalance_cash_currencies(
            cash=cash, ratio={"CNY": w["cash_cny"] / (w["cash_cny"] + w["cash_usd"])}, fx=fx, reporting_currency="CNY"
        )
    vals = {
        sym: pos[sym].shares
        * float(x.close[k, x.symbols.index(sym)])
        * (fx if p["currency_by_symbol"][sym] == "USD" else 1)
        for sym in x.logical
    }
    vals.update(cash_cny=cash["CNY"], cash_usd=cash["USD"] * fx)
    nav = sum(vals.values())
    if not np.isfinite(nav) or nav <= 0 or min(vals.values()) < -1e-6:
        raise ValueError("invalid portfolio values")
    cost = sum(trade["fee"] for trade in fills)
    s.update(nav=nav, value=vals, high=max(nav, s["high"]), cost=s["cost"] + cost)
    s["dd"] = min(s["dd"], nav / s["high"] - 1)
    rebalanced = False
    if not orders and not s["switch"] and month_end(day):
        gap = _drift_trigger_score(
            {k: v / nav for k, v in vals.items()}, {k: w[k] for k in x.logical}, w, policy=src.POLICY
        )[0]
        if gap >= 1:
            schedule(s, w, pos, "drift", day)
            rebalanced = True
    return dict(day=str(day), nav=nav, cost=cost, fills=fills, rebalance=rebalanced)


def freeze(tracks, origin, stamp, cells):
    if cells is None:
        return None
    key = screen.identity(cells)
    if key not in tracks:
        tracks[key] = dict(origin=origin, frozen=stamp, cells=cells, state=None, result={})
    return key


def start(base, adopted, choice, stamp, end):
    n = SET["initial_capital_cny"]
    tracks = {}
    key = freeze(tracks, cfg.SEED, stamp, choice)
    return dict(
        as_of=end,
        baseline=state(allocation_from_cells(base), n),
        active=state(allocation_from_cells(adopted), n),
        adopted=adopted,
        base=base,
        tracks=tracks,
        latest=key,
    )


def all_open_after(day, frozen):
    at = datetime.fromisoformat(frozen)
    return all(
        calendar(m).session_open(str(day)).to_pydatetime() > at
        for m in ("CN", "US")
        if calendar(m).is_session(str(day))
    )


def advance(x, prior, q):
    book = copy.deepcopy(prior)
    first = x.dates.index(date.fromisoformat(prior["as_of"])) + 1
    full_end = x.dates[-1] == max(
        calendar(m).date_to_session(str(cfg.bounds(q)[1]), direction="previous").date() for m in ("CN", "US")
    )
    if not full_end and not prior.get("test_only"):
        raise ValueError("partial validation quarter")
    if first == len(x.dates):
        raise ValueError("验证证据不足，缺少新增行情")
    if x.dates[first] < cfg.bounds(q)[0] or x.dates[-1] > cfg.bounds(q)[1]:
        raise ValueError("inconsistent quarter")
    series = {"active": [], "baseline": []}
    w = {k: allocation_from_cells(book[col]) for k, col in (("active", "adopted"), ("baseline", "base"))}
    starts = {k: book[k]["nav"] for k in series}
    for key, t in book["tracks"].items():
        w[key] = allocation_from_cells(t["cells"])
        series[key] = []
        if t["state"]:
            starts[key] = t["state"]["nav"]
    for i in range(first, len(x.dates)):
        d = x.dates[i]
        for key, t in book["tracks"].items():
            if t["state"] is None:
                if not all_open_after(d, t["frozen"]):
                    continue
                s = copy.deepcopy(book["active"])
                s.update(switch=True, first_open=None, cost=0.0, high=s["nav"], start_nav=s["nav"], dd=0.0)
                if w[key] == w["active"]:
                    s.update(switch=False, first_open=str(d))
                t["state"] = s
                t["prior_active_nav"] = s["nav"]
                starts[key] = s["nav"]
            series[key].append(step(x, i, t["state"], w[key], True))
        for key in ("active", "baseline"):
            series[key].append(step(x, i, book[key], w[key]))

    def stats(key, from_index=0):
        z = series[key][from_index:]
        base = series[key][from_index - 1]["nav"] if from_index else starts[key]
        return metrics([v["nav"] for v in z], base, sum(v["cost"] for v in z), sum(v["rebalance"] for v in z))

    book["as_of"] = str(x.dates[-1])
    book["quarter"] = q
    book["metrics"] = {key: stats(key) for key in series if series[key]}
    for key, t in book["tracks"].items():
        delta = len(series["active"]) - len(series[key])
        ref = stats("active", delta) if series[key] else None
        t["reference"] = ref
        t["result"] = cfg.record(
            t["result"],
            q,
            t["frozen"],
            book["metrics"].get(key),
            ref,
            full_end and delta == 0 and bool(t["state"] and t["state"]["first_open"]),
        )
    return book, series

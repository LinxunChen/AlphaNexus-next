"""Vectorized V9 decision-budget replay, checked against the scalar ledger.

Only portfolios are vectorized. Dates, order sequence, calendars, cash funding,
proxy handovers and local opens remain chronological. No return approximation.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from alphanexus.backtest.core.execution import EPSILON, _commission_terms, instrument_for_date, next_local_open
from alphanexus.backtest.static_allocation_research import _causal_period_end_dates, _dates

if TYPE_CHECKING:
    from datetime import date


@dataclass
class BatchInputs:
    prepared: dict

    def __post_init__(self):
        p = self.prepared
        self.dates = _dates(p)
        self.symbols = list(p["physical_symbols"])
        self.logical = [c["symbol"] for c in p["components"]]
        self.usd = np.array([p["currency_by_symbol"][s] == "USD" for s in self.symbols])
        self.fx = np.array([p["fx_curve"][d] for d in self.dates])
        self.rates = np.array([[p["rate_curves"][c][d] for c in ("CNY", "USD")] for d in self.dates])
        self.elapsed = np.array([0, *[(b - a).days for a, b in zip(self.dates, self.dates[1:], strict=False)]])
        self.close = np.zeros((len(self.dates), len(self.symbols)))
        self.opens = np.full_like(self.close, np.nan)
        self.execution = []
        self.maps = []
        self.active_order = []
        self.terms = [
            _commission_terms(market=p["market_by_symbol"][s], cost_model=p["cost_model"]) for s in self.symbols
        ]
        self.ends = {f: _causal_period_end_dates(p, f) for f in ("daily", "monthly", "quarterly")}
        for t, day in enumerate(self.dates):
            if t:
                self.close[t] = self.close[t - 1]
            for j, symbol in enumerate(self.symbols):
                if day in p["close_prices"][symbol]:
                    self.close[t, j] = p["close_prices"][symbol][day]
                if day in p["open_prices"][symbol]:
                    self.opens[t, j] = p["open_prices"][symbol][day]
            self.execution.append(
                [
                    next_local_open(dates=p["calendars_by_market"][p["market_by_symbol"][s]], after=day)
                    for s in self.symbols
                ]
            )
            mapping = np.zeros((len(self.logical), len(self.symbols)))
            order = []
            for j, logical in enumerate(self.logical):
                physical = instrument_for_date(p["instrument_timeline"][logical], day)["symbol"]
                index = self.symbols.index(physical)
                mapping[j, index] = 1
                if index not in order:
                    order.append(index)
            self.maps.append(mapping)
            self.active_order.append(order)


def _execute_arrays(shares, cash, *, symbol, mask, target, budget, price, usd, spot, terms, pressure):
    """Batch equivalent of core.execute_target and the research pressure ledger."""
    fx = spot if usd else 1.0
    currency = int(usd)
    other = 1 - currency
    rate, minimum = terms
    previous_cash = cash.copy()
    delta = np.maximum(0, target * budget / (price * fx)) - shares[:, symbol]
    delta = np.where(mask, delta, 0)
    buying, selling = delta > EPSILON, delta < -EPSILON
    desired = np.abs(delta) * price
    cost = np.where(desired > EPSILON, np.maximum(desired * rate, minimum), 0)
    required = delta * price + cost
    convert = buying & (cash[:, currency] + EPSILON < required)
    shortfall = required - cash[:, currency]
    other_required = shortfall * spot if usd else shortfall / spot
    transferred = np.where(convert, np.minimum(cash[:, other], other_required), 0)
    cash[:, other] -= transferred
    cash[:, currency] += transferred / spot if usd else transferred * spot
    affordable = np.maximum(0, cash[:, currency] - cost)
    quantity = np.where(
        buying, np.minimum(delta, affordable / price), np.where(selling, np.minimum(-delta, shares[:, symbol]), 0)
    )
    notional = quantity * price
    cost = np.where(quantity > EPSILON, np.maximum(notional * rate, minimum), 0)
    over = buying & (notional + cost > cash[:, currency] + EPSILON)
    quantity = np.where(over, np.maximum(0, (cash[:, currency] - minimum) / (price * (1 + rate))), quantity)
    notional = quantity * price
    cost = np.where(quantity > EPSILON, np.maximum(notional * rate, minimum), 0)
    cash[:, currency] += np.where(buying, -notional - cost, np.where(selling, notional - cost, 0))
    shares[:, symbol] += np.where(buying, quantity, -quantity)
    slip = np.where(notional > EPSILON, notional * 0.0005 * pressure, 0)
    cash[:, currency] -= slip
    asset_delta = np.where(buying, -notional - cost, notional - cost)
    funded = np.abs(cash[:, currency] + slip - previous_cash[:, currency] - asset_delta)
    fx_cost = np.where((notional > EPSILON) & (funded > EPSILON), funded * fx * 0.001 * pressure, 0)
    paid_cny = np.minimum(cash[:, 0], fx_cost)
    cash[:, 0] -= paid_cny
    cash[:, 1] -= (fx_cost - paid_cny) / spot
    return notional * fx, cost * fx + slip * fx + fx_cost


def replay_batch(inputs: BatchInputs, allocations: list[dict], policy, *, pressure=0.0, rate_cut=()) -> dict:
    if pressure < 0 or not np.isfinite(pressure) or not allocations:
        raise ValueError("无效批量回放参数")
    dates, symbols = inputs.dates, inputs.symbols
    n, s = len(allocations), len(symbols)
    logical = np.array([[a[k] for k in inputs.logical] for a in allocations])
    cash_target = np.array([[a["cash_cny"], a["cash_usd"]] for a in allocations])
    cash_ratio = cash_target[:, 0] / cash_target.sum(axis=1)
    shares = np.zeros((n, s))
    cash = np.column_stack([np.full(n, 1e6), np.zeros(n)])
    navs = np.empty((n, len(dates)))
    minimum_cash = np.ones(n)
    total_notional, total_cost, initial_notional, initial_cost = (np.zeros(n) for _ in range(4))
    subsequent_turnover_at_decision_nav = np.zeros(n)
    trade_count, initial_trades, rebalance_count, proxy_count, decision_count = (
        np.zeros(n, dtype=int) for _ in range(5)
    )
    pending = defaultdict(list)
    resets = {}
    pending_count = np.zeros(n, dtype=int)
    built = np.zeros(n, dtype=bool)
    previous_active = None
    calendar = policy.calendar_frequency or ("monthly" if policy.schedule == "monthly" else "quarterly")
    scheduled = set() if policy.schedule == "buy_and_hold" else inputs.ends[calendar]
    mode = policy.trigger_mode or (
        "calendar" if policy.schedule in {"monthly", "quarterly"} else "drift" if policy.schedule == "drift" else "or"
    )
    drift_frequency = policy.drift_check_frequency
    rate_delta = np.array([1.0 if c in rate_cut else 0.0 for c in ("CNY", "USD")])
    for t, day in enumerate(dates):
        spot = inputs.fx[t]
        cash *= 1 + (inputs.rates[t] - rate_delta) / 100 * inputs.elapsed[t] / 365
        for j, mask, targets, budgets, initial, proxy, counted in pending.pop(day, []):
            price = inputs.opens[t, j]
            if not np.isfinite(price) or price <= 0:
                raise ValueError(f"{symbols[j]} 在 {day} 缺少开盘价")
            notional, costs = _execute_arrays(
                shares,
                cash,
                symbol=j,
                mask=mask,
                target=targets,
                budget=budgets,
                price=price,
                usd=inputs.usd[j],
                spot=spot,
                terms=inputs.terms[j],
                pressure=pressure,
            )
            traded = mask & (notional > EPSILON)
            total_notional += notional
            subsequent_turnover_at_decision_nav += np.where(
                initial,
                0.0,
                np.divide(notional, budgets, out=np.zeros_like(notional), where=budgets > EPSILON),
            )
            total_cost += costs
            initial_notional += np.where(initial, notional, 0)
            initial_cost += np.where(initial, costs, 0)
            trade_count += traded
            initial_trades += traded & initial
            new_event = traded & ~counted & ~initial
            rebalance_count += new_event & ~proxy
            proxy_count += new_event & proxy
            counted |= traded
            pending_count -= mask
        if day in resets:
            mask, initial = resets.pop(day)
            before = cash[:, 0].copy()
            total = cash[:, 0] + cash[:, 1] * spot
            cash[:, 0] = np.where(mask, total * cash_ratio, cash[:, 0])
            cash[:, 1] = np.where(mask, total * (1 - cash_ratio) / spot, cash[:, 1])
            fee = np.where(mask, np.abs(cash[:, 0] - before) * 0.001 * pressure, 0)
            paid = np.minimum(cash[:, 0], fee)
            cash[:, 0] -= paid
            cash[:, 1] -= (fee - paid) / spot
            total_cost += fee
            initial_cost += np.where(initial, fee, 0)
        values = shares * inputs.close[t] * np.where(inputs.usd, spot, 1)
        cash_values = cash * [1, spot]
        nav = values.sum(axis=1) + cash_values.sum(axis=1)
        if (nav <= 0).any() or not np.isfinite(nav).all():
            raise ValueError("批量净值无效")
        navs[:, t] = nav
        minimum_cash = np.minimum(minimum_cash, cash_values.sum(axis=1) / nav)
        targets = logical @ inputs.maps[t]
        active = targets > EPSILON
        proxy = np.zeros(n, bool) if previous_active is None else np.any(active != previous_active, axis=1)
        drift_due = drift_frequency is None or drift_frequency == "daily" or day in inputs.ends[drift_frequency]
        # A monthly/quarterly rule must not spend a full vector calculation on
        # every non-checking day.  This is an execution-equivalent shortcut:
        # proxy handovers are handled separately and the threshold cannot be
        # observed until ``drift_due`` is true.
        if drift_due:
            # Scalar drift checks all mapped physical symbols, including zero
            # weights, but not obsolete proxies absent from the current map.
            mapped = inputs.maps[t].sum(axis=0) > 0
            asset_core_gaps = np.abs(values[:, mapped] / nav[:, None] - targets[:, mapped])
            cash_core_gaps = np.abs(cash_values / nav[:, None] - cash_target)
            core_drift = np.maximum(np.max(asset_core_gaps, axis=1), np.max(cash_core_gaps, axis=1))
            drift = core_drift.copy()
            if policy.drift_basis == "whole_investable_assets":
                if policy.drift_scaling != "fixed_core_weight" or policy.fixed_core_weight is None:
                    raise ValueError("全资产偏离口径缺少固定核心仓位比例")
                drift = drift * float(policy.fixed_core_weight)
            asset_targets = targets[:, mapped]
            all_core_gaps = np.concatenate([asset_core_gaps, cash_core_gaps], axis=1)
            all_targets = np.concatenate([asset_targets, np.broadcast_to(cash_target, cash_core_gaps.shape)], axis=1)
            relative_drift = np.max(
                np.divide(all_core_gaps, all_targets, out=np.zeros_like(all_core_gaps), where=all_targets > EPSILON), axis=1,
            )
            absolute_tolerance = policy.absolute_tolerance
            if absolute_tolerance is None:
                absolute_tolerance = policy.tolerance
            score = np.zeros(n, dtype=float)
            if absolute_tolerance is not None:
                score = np.maximum(score, drift / float(absolute_tolerance))
            if policy.relative_tolerance is not None:
                score = np.maximum(score, relative_drift / float(policy.relative_tolerance))
            threshold = score >= 1.0
        else:
            threshold = np.zeros(n, dtype=bool)
        trigger = proxy.copy()
        if mode == "calendar":
            trigger |= day in scheduled
        elif policy.schedule == "buy_and_hold":
            trigger |= t == 0
        elif mode == "drift":
            trigger |= (t == 0) | ((pending_count == 0) & threshold)
        elif mode == "or":
            trigger |= (day in scheduled) | ((pending_count == 0) & threshold)
        trigger |= t == 0
        if trigger.any():
            initial = ~built
            counted = np.zeros(n, bool)
            last_dates: dict[date, np.ndarray] = {}
            has_execution = np.zeros(n, bool)
            exits = (shares > EPSILON) & ~active
            # Exits precede active logical targets, as in target_weights_with_held_exits.
            ordered = [(j, exits[:, j]) for j in range(s)] + [
                (j, ~exits[:, j] & (active[:, j] | (shares[:, j] > EPSILON))) for j in inputs.active_order[t]
            ]
            for j, eligible in ordered:
                mask = trigger & eligible
                execution = inputs.execution[t][j]
                if not mask.any() or execution is None:
                    continue
                pending[execution].append(
                    (j, mask.copy(), targets[:, j].copy(), nav.copy(), initial.copy(), proxy.copy(), counted)
                )
                pending_count += mask
                has_execution |= mask
                last_dates.setdefault(execution, np.zeros(n, bool))
                last_dates[execution] |= mask
            # A reset occurs on each portfolio's last local fill day; later
            # decisions replace only the affected portfolios' reset metadata.
            seen = np.zeros(n, bool)
            for execution in sorted(last_dates, reverse=True):
                mask = last_dates[execution] & ~seen
                seen |= last_dates[execution]
                old_mask, old_initial = resets.get(execution, (np.zeros(n, bool), np.zeros(n, bool)))
                resets[execution] = (old_mask | mask, np.where(mask, initial, old_initial))
            decision_count += has_execution
            built |= has_execution & initial
        previous_active = active
    return {
        "navs": navs,
        "total_notional": total_notional,
        "total_cost": total_cost,
        "initial_notional": initial_notional,
        "initial_cost": initial_cost,
        "subsequent_turnover_at_decision_nav": subsequent_turnover_at_decision_nav,
        "trade_count": trade_count,
        "initial_trades": initial_trades,
        "rebalance_count": rebalance_count,
        "proxy_count": proxy_count,
        "decision_count": decision_count,
        "minimum_cash": minimum_cash,
        "pending_orders": pending_count,
    }


def batch_summaries(inputs: BatchInputs, result: dict) -> list[dict]:
    navs = result["navs"]
    returns = navs[:, 1:] / navs[:, :-1] - 1
    excess = returns - inputs.rates[1:, 0] / 100 * inputs.elapsed[1:] / 365
    std = excess.std(axis=1, ddof=1)
    sharpe = np.divide(excess.mean(axis=1) * np.sqrt(252), std, out=np.zeros_like(std), where=std > EPSILON)
    dd = np.min(navs / np.maximum.accumulate(navs, axis=1) - 1, axis=1)
    annual = (navs[:, -1] / navs[:, 0]) ** (365 / (inputs.dates[-1] - inputs.dates[0]).days) - 1
    elapsed_years = max((inputs.dates[-1] - inputs.dates[0]).days / 365.0, EPSILON)
    rows = []
    for i in range(len(navs)):
        rows.append(
            {
                "annualized_return": float(annual[i]),
                "cumulative_return": float(navs[i, -1] / 1e6 - 1),
                "max_drawdown": float(dd[i]),
                "sharpe_ratio": float(sharpe[i]) if std[i] > EPSILON else None,
                "turnover_subsequent": float((result["total_notional"][i] - result["initial_notional"][i]) / 1e6),
                "annualized_turnover_subsequent": float(
                    result["subsequent_turnover_at_decision_nav"][i] / elapsed_years
                ),
                "total_transaction_cost": float(result["total_cost"][i]),
                "trade_count_subsequent": int(result["trade_count"][i] - result["initial_trades"][i]),
                "strategy_rebalance_count": int(result["rebalance_count"][i]),
                "proxy_switch_count": int(result["proxy_count"][i]),
                "decision_count": int(result["decision_count"][i]),
                "minimum_cash_weight": float(result["minimum_cash"][i]),
                "pending_orders": int(result["pending_orders"][i]),
            }
        )
    return rows

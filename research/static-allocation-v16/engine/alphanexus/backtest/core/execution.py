"""Shared execution and multi-currency ledger primitives."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from collections.abc import Sequence


EPSILON = 1e-9


@dataclass(slots=True)
class Position:
    shares: float = 0.0


@dataclass(slots=True)
class SingleMarketPosition:
    """Position ledger used by one-market template strategy replays."""

    shares: float = 0.0
    avg_cost: float = 0.0
    avg_entry_index: float = 0.0


def next_local_open(*, dates: Sequence[object], after: date) -> date | None:
    """Return the first local trading session strictly after a decision day."""

    for item in dates:
        candidate = item if isinstance(item, date) else pd.to_datetime(item).date()
        if candidate > after:
            return candidate
    return None


def instrument_for_date(
    entries: Sequence[Mapping[str, object]], item: date
) -> Mapping[str, object] | None:
    """Resolve the physical ETF that represents a logical component on a date."""

    for entry in reversed(entries):
        starts_on = entry.get("starts_on")
        ends_on = entry.get("ends_on")
        if isinstance(starts_on, date) and item < starts_on:
            continue
        if isinstance(ends_on, date) and item > ends_on:
            continue
        return entry
    return None


def map_logical_target_weights(
    *,
    logical_target_weights: Mapping[str, float],
    instrument_timeline: Mapping[str, Sequence[Mapping[str, object]]],
    decision_date: date,
) -> dict[str, float]:
    """Merge logical allocations that map to the same tradable ETF."""

    grouped: dict[str, float] = defaultdict(float)
    for logical_symbol, target_weight in logical_target_weights.items():
        entries = instrument_timeline.get(logical_symbol)
        if entries is None:
            raise ValueError(f"{logical_symbol} 缺少可交易标的时间线")
        instrument = instrument_for_date(entries, decision_date)
        if instrument is None:
            raise ValueError(f"{logical_symbol} 在 {decision_date.isoformat()} 没有可交易标的")
        grouped[str(instrument["symbol"])] += float(target_weight)
    if any(value < -EPSILON or value > 1.0 + EPSILON for value in grouped.values()):
        raise ValueError("有效物理目标权重必须在 0 到 100% 之间")
    if sum(grouped.values()) > 1.0 + EPSILON:
        raise ValueError("有效物理目标权重超过 100%")
    return dict(grouped)


def target_weights_with_held_exits(
    *,
    target_weights: Mapping[str, float],
    positions: Mapping[str, Position],
) -> dict[str, float]:
    """Add zero-weight exit orders for physical instruments no longer targeted.

    A logical component can switch from a historical proxy to its real ETF.
    The active target map only contains the new instrument, but the ledger may
    still hold the old proxy.  Scheduling the full exit first makes the
    handover explicit, releases cash before the replacement buy, and prevents
    a stale proxy from silently remaining in a buy-and-hold portfolio.
    """

    exits = {
        symbol: 0.0
        for symbol, position in positions.items()
        if position.shares > EPSILON and float(target_weights.get(symbol, 0.0)) <= EPSILON
    }
    active_targets = {
        symbol: float(target_weight)
        for symbol, target_weight in target_weights.items()
        if float(target_weight) > EPSILON or positions[symbol].shares > EPSILON
    }
    return {**exits, **active_targets}


def execute_target(
    *,
    symbol: str,
    target_weight: float,
    nav_before: float,
    price: float,
    fx: float,
    current_date: date,
    market: str,
    currency: str,
    positions: Mapping[str, Position],
    cash: dict[str, float],
    cost_model: Mapping[str, object] | None = None,
    funding_fx: float | None = None,
) -> dict[str, object]:
    """Execute one target weight at a canonical adjusted local open.

    The default commission model preserves the published V2.0b assumptions:
    CN uses ``max(0.012%, 5 CNY)`` and US is zero commission.  Portfolio
    callers pass the validated configuration so the displayed and executed
    assumptions stay aligned; direct core callers keep the same defaults.
    """

    if price <= EPSILON or fx <= EPSILON:
        raise ValueError("成交价和汇率必须为正数")
    position = positions[symbol]
    target_quantity = max(0.0, target_weight * nav_before / (price * fx))
    delta_quantity = target_quantity - position.shares
    notional_local = abs(delta_quantity) * price
    commission_rate, minimum = _commission_terms(market=market, cost_model=cost_model)
    cost_local = max(notional_local * commission_rate, minimum) if notional_local > EPSILON else 0.0
    if delta_quantity > EPSILON:
        required = delta_quantity * price + cost_local
        ensure_local_cash(cash=cash, currency=currency, required=required, fx=fx if funding_fx is None else funding_fx)
        affordable = max(0.0, cash[currency] - cost_local)
        executed_quantity = min(delta_quantity, affordable / price)
        notional_local = executed_quantity * price
        cost_local = max(notional_local * commission_rate, minimum) if executed_quantity > EPSILON else 0.0
        if notional_local + cost_local > cash[currency] + EPSILON:
            executed_quantity = max(0.0, (cash[currency] - minimum) / (price * (1.0 + commission_rate)))
            notional_local = executed_quantity * price
            cost_local = max(notional_local * commission_rate, minimum) if executed_quantity > EPSILON else 0.0
        cash[currency] -= notional_local + cost_local
        position.shares += executed_quantity
        direction = "buy"
    elif delta_quantity < -EPSILON:
        executed_quantity = min(-delta_quantity, position.shares)
        notional_local = executed_quantity * price
        cost_local = max(notional_local * commission_rate, minimum) if executed_quantity > EPSILON else 0.0
        cash[currency] += notional_local - cost_local
        position.shares -= executed_quantity
        direction = "sell"
    else:
        executed_quantity = 0.0
        direction = "hold"
    return {
        "trade_date": current_date.isoformat(),
        "symbol": symbol,
        "side": direction,
        "quantity": executed_quantity,
        "execution_price_adjusted": price,
        "notional_local_currency": notional_local,
        "currency": currency,
        "cost_local_currency": cost_local,
        "notional_reporting_currency": notional_local * fx,
        "cost_reporting_currency": cost_local * fx,
    }


def _commission_terms(
    *, market: str, cost_model: Mapping[str, object] | None
) -> tuple[float, float]:
    """Resolve one market's commission terms without changing core defaults."""

    default_rate, default_minimum = (0.00012, 5.0) if market == "CN" else (0.0, 0.0)
    if cost_model is None:
        return default_rate, default_minimum
    market_terms = cost_model.get(market)
    if not isinstance(market_terms, Mapping):
        return default_rate, default_minimum
    rate = market_terms.get("commission_rate", default_rate)
    minimum = market_terms.get("minimum_commission", default_minimum)
    if not isinstance(rate, (int, float)) or not isinstance(minimum, (int, float)):
        raise ValueError(f"{market} commission terms must be numeric")
    if rate < 0 or minimum < 0:
        raise ValueError(f"{market} commission terms must be non-negative")
    return float(rate), float(minimum)


def ensure_local_cash(*, cash: dict[str, float], currency: str, required: float, fx: float) -> None:
    if cash[currency] + EPSILON >= required:
        return
    other = "USD" if currency == "CNY" else "CNY"
    shortfall = required - cash[currency]
    other_required = shortfall / fx if currency == "CNY" else shortfall * fx
    transferred = min(cash[other], other_required)
    cash[other] -= transferred
    cash[currency] += transferred * fx if currency == "CNY" else transferred / fx


def rebalance_cash_currencies(
    *, cash: dict[str, float], ratio: Mapping[str, float], fx: float, reporting_currency: str
) -> None:
    if reporting_currency == "USD":
        return
    total_cny = cash["CNY"] + cash["USD"] * fx
    desired_cny = total_cny * float(ratio["CNY"])
    cash["CNY"] = desired_cny
    cash["USD"] = (total_cny - desired_cny) / fx


def portfolio_nav(
    *,
    cash: Mapping[str, float],
    positions: Mapping[str, Position],
    last_close: Mapping[str, float],
    currency_by_symbol: Mapping[str, object],
    fx: Mapping[object, object],
    current_date: date,
    reporting_currency: str,
) -> float:
    if reporting_currency == "CNY":
        total = float(cash["CNY"]) + float(cash["USD"]) * float(fx[current_date])
    else:
        total = float(cash["USD"])
    for symbol, position in positions.items():
        multiplier = (
            float(fx[current_date])
            if reporting_currency == "CNY" and str(currency_by_symbol[symbol]) == "USD"
            else 1.0
        )
        total += position.shares * float(last_close.get(symbol, 0.0)) * multiplier
    return total


def portfolio_weights(
    *,
    cash: Mapping[str, float],
    positions: Mapping[str, Position],
    last_close: Mapping[str, float],
    currency_by_symbol: Mapping[str, object],
    fx: Mapping[object, object],
    current_date: date,
    reporting_currency: str,
    nav: float,
) -> dict[str, float]:
    if nav <= EPSILON:
        return {}
    result: dict[str, float] = {}
    for symbol, position in positions.items():
        multiplier = (
            float(fx[current_date])
            if reporting_currency == "CNY" and str(currency_by_symbol[symbol]) == "USD"
            else 1.0
        )
        result[symbol] = position.shares * float(last_close.get(symbol, 0.0)) * multiplier / nav
    if reporting_currency == "CNY":
        result["cash_cny"] = float(cash["CNY"]) / nav
        result["cash_usd"] = float(cash["USD"]) * float(fx[current_date]) / nav
    else:
        result["cash_usd"] = float(cash["USD"]) / nav
    return result


def single_currency_nav(
    *, cash: float, positions: Mapping[str, SingleMarketPosition], valuation_prices: Mapping[str, float | None]
) -> float:
    """Mark a single-currency portfolio at adjusted prices."""

    value = cash
    for symbol, state in positions.items():
        price = valuation_prices.get(symbol)
        if price is None or pd.isna(price) or state.shares <= EPSILON:
            continue
        value += state.shares * float(price)
    return float(value)


def single_currency_weights(
    *, cash: float, positions: Mapping[str, SingleMarketPosition], valuation_prices: Mapping[str, float | None]
) -> dict[str, float]:
    """Return invested weights, excluding the separately reported cash weight."""

    nav = single_currency_nav(cash=cash, positions=positions, valuation_prices=valuation_prices)
    if nav <= EPSILON:
        return {symbol: 0.0 for symbol in positions}
    result: dict[str, float] = {}
    for symbol, state in positions.items():
        price = valuation_prices.get(symbol)
        if price is None or pd.isna(price):
            continue
        value = state.shares * float(price)
        if value > EPSILON:
            result[symbol] = float(value / nav)
    return result


def execute_single_currency_targets(
    *,
    trade_date: date,
    target_weights: Mapping[str, float],
    positions: Mapping[str, SingleMarketPosition],
    cash: float,
    valuation_prices: Mapping[str, float | None],
    execution_prices: Mapping[str, float | None],
    market: str,
    trade_index: int,
    asset_name_by_symbol: Mapping[str, str],
) -> dict[str, object]:
    """Execute a template target at next local adjusted open.

    Sells precede buys so the same canonical commission and funding rule works
    for every template strategy.  The detailed realized-P/L fields are kept
    here because they are execution facts, not a template allocation rule.
    """

    nav_open = single_currency_nav(cash=cash, positions=positions, valuation_prices=valuation_prices)
    current_values = {
        symbol: state.shares * float(valuation_prices.get(symbol) or 0.0)
        for symbol, state in positions.items()
    }
    target_values = {symbol: float(weight) * nav_open for symbol, weight in target_weights.items()}
    sell_orders: list[tuple[str, float, float, float]] = []
    buy_orders: list[tuple[str, float, float, float]] = []
    for symbol in sorted({*positions.keys(), *target_weights.keys()}):
        execution_price = execution_prices.get(symbol)
        if not _is_tradeable(execution_price):
            continue
        price = float(execution_price)
        current_value = float(current_values.get(symbol, 0.0))
        target_value = float(target_values.get(symbol, 0.0))
        delta_value = target_value - current_value
        if abs(delta_value) <= EPSILON:
            continue
        if delta_value < 0:
            desired_notional = min(abs(delta_value), positions[symbol].shares * price)
            if desired_notional > EPSILON:
                sell_orders.append((symbol, price, desired_notional, current_value))
        else:
            buy_orders.append((symbol, price, delta_value, current_value))

    rows: list[dict[str, object]] = []
    total_cost = 0.0
    total_notional = 0.0
    winning_sells = 0
    sell_count = 0
    sold_quantity = 0.0
    sold_holding_days = 0.0
    for symbol, price, desired_notional, current_value in sell_orders:
        state = positions[symbol]
        quantity = min(state.shares, desired_notional / price)
        if quantity <= EPSILON:
            continue
        notional = quantity * price
        fee = single_market_transaction_cost(market=market, notional=notional)
        cash += notional - fee
        realized_pnl = notional - fee - quantity * state.avg_cost
        holding_days = max(0.0, float(trade_index) - state.avg_entry_index)
        state.shares -= quantity
        if state.shares <= EPSILON:
            state.shares = 0.0
            state.avg_cost = 0.0
            state.avg_entry_index = float(trade_index)
        total_cost += fee
        total_notional += notional
        sell_count += 1
        sold_quantity += quantity
        sold_holding_days += holding_days * quantity
        if realized_pnl > 0:
            winning_sells += 1
        rows.append(_single_market_trade_row(
            trade_date=trade_date, symbol=symbol, asset_name=asset_name_by_symbol.get(symbol), side="sell",
            price=price, quantity=quantity, notional=notional, fee=fee, realized_pnl=realized_pnl,
            current_value=current_value, target_value=target_weights.get(symbol, 0.0) * nav_open,
        ))

    for symbol, price, desired_notional, current_value in buy_orders:
        affordable = max_affordable_single_market_notional(cash=cash, market=market)
        if affordable <= EPSILON:
            break
        notional = min(desired_notional, affordable)
        if notional <= EPSILON:
            continue
        fee = single_market_transaction_cost(market=market, notional=notional)
        quantity = notional / price
        state = positions[symbol]
        existing_cost = state.shares * state.avg_cost
        total_shares = state.shares + quantity
        if total_shares <= EPSILON:
            continue
        cash -= notional + fee
        state.avg_cost = (existing_cost + notional + fee) / total_shares
        state.avg_entry_index = (
            float(trade_index)
            if state.shares <= EPSILON
            else (state.shares * state.avg_entry_index + quantity * float(trade_index)) / total_shares
        )
        state.shares = total_shares
        total_cost += fee
        total_notional += notional
        rows.append(_single_market_trade_row(
            trade_date=trade_date, symbol=symbol, asset_name=asset_name_by_symbol.get(symbol), side="buy",
            price=price, quantity=quantity, notional=notional, fee=fee, realized_pnl=None,
            current_value=current_value, target_value=target_weights.get(symbol, 0.0) * nav_open,
        ))

    return {
        "cash": cash,
        "transaction_cost": total_cost,
        "traded_notional": total_notional,
        "trade_rows": rows,
        "winning_sell_trade_count": winning_sells,
        "total_sell_trade_count": sell_count,
        "sold_quantity_total": sold_quantity,
        "sold_holding_days_total": sold_holding_days,
    }


def max_affordable_single_market_notional(*, cash: float, market: str) -> float:
    if cash <= EPSILON:
        return 0.0
    if market != "CN":
        return cash
    rate = 0.00012
    minimum = 5.0
    proportional = cash / (1.0 + rate)
    if proportional >= minimum / rate:
        return float(proportional)
    return float(max(cash - minimum, 0.0))


def single_market_transaction_cost(*, market: str, notional: float) -> float:
    if notional <= EPSILON:
        return 0.0
    return float(max(notional * 0.00012, 5.0)) if market == "CN" else 0.0


def _is_tradeable(value: object) -> bool:
    return value is not None and pd.notna(value) and float(value) > EPSILON


def _single_market_trade_row(
    *, trade_date: date, symbol: str, asset_name: str | None, side: str, price: float, quantity: float,
    notional: float, fee: float, realized_pnl: float | None, current_value: float, target_value: float,
) -> dict[str, object]:
    return {
        "trade_date": trade_date.isoformat(), "symbol": symbol, "asset_name": asset_name, "side": side,
        "price": price, "quantity": quantity, "notional": notional, "transaction_cost": fee,
        "realized_pnl": realized_pnl, "current_value_before_trade": current_value, "target_value": target_value,
    }

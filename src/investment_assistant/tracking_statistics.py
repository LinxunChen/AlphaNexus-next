"""Read-only interval statistics from the continuous account and its cash ledger."""

from datetime import date
from math import expm1, isfinite, log, sqrt
from statistics import mean, stdev

from .market_clock import sessions

MIN_SHARPE_RETURNS = 20
MIN_CALMAR_RETURNS = 20


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def interval_sharpe(points, cash_points, *, market, initial_capital=None):
    """Annualized sample Sharpe; never skip a missing return or assume zero cash yield.

    fixed75 retains a cash balance. Adding back its signed trade notional and
    fees recovers cash before trading, hence the cash factor actually applied.
    This also covers an opening execution whose closing cash_factor is only 1.
    """
    count = len(points) - (initial_capital is None)

    def result(status, value=None):
        return {"status": status, "value": value, "returns": max(0, count)}

    dates = [p["date"] for p in points]
    if not dates or dates != [p["date"] for p in cash_points]:
        return result("missing")
    if count < MIN_SHARPE_RETURNS:
        return result("insufficient")
    if market not in {"US", "CN"}:
        return result("unsupported_market")
    try:
        if dates != sessions(dates[0], dates[-1], market):
            return result("missing")
    except (KeyError, ValueError):
        return result("missing")

    start = 0 if initial_capital is not None else 1
    previous_nav = initial_capital if start == 0 else points[0].get("nav")
    previous_cash = initial_capital if start == 0 else cash_points[0].get("cash")
    if start and (points[0].get("cash_valid") is False or cash_points[0].get("cash_valid") is False):
        return result("missing")
    excess = []
    for point, cash_point in zip(points[start:], cash_points[start:], strict=True):
        nav, cash = point.get("nav"), cash_point.get("cash")
        if (not all(_number(v) for v in (nav, cash, previous_nav, previous_cash))
                or min(nav, previous_nav, previous_cash) <= 0 or cash < 0
                or point.get("cash_valid") is False or cash_point.get("cash_valid") is False):
            return result("missing")
        trades = cash_point.get("trades")
        if not isinstance(trades, list):
            return result("missing")
        cash_outflow = 0.0
        for trade in trades:
            if trade.get("status") == "skipped":
                continue
            change, price, cost = (trade.get(k) for k in ("change", "price", "cost"))
            execution_date = trade.get("execution_date", trade.get("date"))
            if (not all(_number(v) for v in (change, price, cost)) or price <= 0 or cost < 0
                    or execution_date != point["date"]):
                return result("missing")
            cash_outflow += change * price + cost
        cash_factor = (cash + cash_outflow) / previous_cash
        if not isfinite(cash_factor) or cash_factor <= 0:
            return result("missing")
        differential = nav / previous_nav - cash_factor
        if not isfinite(differential):
            return result("missing")
        excess.append(differential)
        previous_nav, previous_cash = nav, cash
    volatility = stdev(excess)
    if volatility <= 1e-12:
        return result("zero_volatility")
    value = mean(excess) / volatility * sqrt(252)
    return result("available", value) if isfinite(value) else result("missing")


def interval_calmar(points, *, market, initial_capital=None):
    """Selected-window compound annual return / absolute maximum drawdown.

    Annualization uses actual elapsed calendar days / 365. All history includes
    entry costs; a closing-value window begins at its first displayed close.
    """
    count = len(points) - (initial_capital is None)

    def result(status, value=None, annualized_return=None, max_drawdown=None):
        return {"status": status, "value": value, "returns": max(0, count),
                "annualized_return": annualized_return, "max_drawdown": max_drawdown}

    if count < MIN_CALMAR_RETURNS:
        return result("insufficient")
    if market not in {"US", "CN"}:
        return result("unsupported_market")
    dates = [point["date"] for point in points]
    try:
        days = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days
        if days <= 0 or dates != sessions(dates[0], dates[-1], market):
            return result("missing")
    except (KeyError, ValueError):
        return result("missing")
    base = initial_capital if initial_capital is not None else points[0].get("nav")
    if not _number(base) or base <= 0:
        return result("missing")
    peak, max_drawdown = base, 0.0
    for point in points:
        nav = point.get("nav")
        if not _number(nav) or nav < 0 or point.get("cash_valid") is False:
            return result("missing")
        peak = max(peak, nav)
        max_drawdown = max(max_drawdown, 1 - nav / peak)
    try:
        annualized = -1.0 if nav == 0 else expm1((log(nav) - log(base)) * 365 / days)
    except OverflowError:
        return result("missing")
    if not isfinite(annualized):
        return result("missing")
    if max_drawdown <= 1e-12:
        return result("zero_drawdown", annualized_return=annualized, max_drawdown=max_drawdown)
    value = annualized / max_drawdown
    return (result("available", value, annualized, max_drawdown)
            if isfinite(value) else result("missing"))

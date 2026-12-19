"""Own-price technical indicators; shared contract in docs/technical-drawdown.md."""

from decimal import Decimal
from math import fsum
from typing import Any

from .market_clock import sessions


def coverage(rows: list[dict[str, Any]], start: str, end: str, market: str = "US") -> dict[str, Any]:
    expected = sessions(start, end, market)
    dates = {row["date"] for row in rows}
    missing = sorted(set(expected) - dates)
    return {
        "start": rows[0]["date"] if rows else None,
        "end": rows[-1]["date"] if rows else None,
        "expected_start": start,
        "rows": len(rows),
        "expected_rows": len(expected),
        "missing_sessions": missing,
        "complete": not missing,
    }


def previous_drawdown(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Last recovered cycle reaching 5%; input is validated, complete own history."""
    peak = trough = rows[0]
    previous = None
    for row in rows[1:]:
        price = row["adj_close"]
        if price >= peak["adj_close"]:
            # Decimal comparison keeps the inclusive 5% boundary independent
            # of floating-point division and display rounding.
            if Decimal(str(trough["adj_close"])) <= Decimal(str(peak["adj_close"])) * Decimal("0.95"):
                previous = {
                    "value": (trough["adj_close"] / peak["adj_close"] - 1) * 100,
                    "peak_date": peak["date"],
                    "trough_date": trough["date"],
                    "recovery_date": row["date"],
                    "reference": peak["adj_close"],
                    "trough_price": trough["adj_close"],
                }
            peak = trough = row
        elif price < trough["adj_close"]:
            trough = row
    return previous


def wilder_rsi(prices: list[float], period: int = 14) -> float:
    """SMA seed, then Wilder smoothing over validated, consecutive own closes."""
    if period < 2 or len(prices) <= period:
        raise ValueError("RSI needs period + 1 consecutive closing prices")
    changes = [current - previous for previous, current in zip(prices[:-1], prices[1:], strict=True)]
    gain = fsum(max(change, 0.0) for change in changes[:period]) / period
    loss = fsum(max(-change, 0.0) for change in changes[:period]) / period
    for change in changes[period:]:
        gain = ((period - 1) * gain + max(change, 0.0)) / period
        loss = ((period - 1) * loss + max(-change, 0.0)) / period
    total = gain + loss
    # No price movement is neutral, distinct from one-sided gains or losses.
    return 100 * gain / total if total > 0 else 50.0


def indicators(rows: list[dict[str, Any]], start: str, *, symbol: str, market: str) -> list[dict[str, Any]]:
    result = [
        {
            "key": key,
            "label": label,
            "value": None,
            "status": "missing",
            "unit": "points" if key == "rsi14" else "percent",
            "subject": symbol,
            "date": rows[-1]["date"] if rows else None,
            "price_basis": "forward_adjusted",
            "reason": "缺少同标的前复权行情",
        }
        for key, label in [("ma60", "MA60 乖离"), ("ma250", "MA250 乖离"),
                           ("drawdown_history", "当前回撤幅度"), ("drawdown_previous", "参考上轮回撤幅度"),
                           ("rsi14", "RSI14")]
    ]
    rsi = result[-1]
    rsi.update(method="wilder", period=14, coverage_start=start)
    if not rows:
        return result
    end = rows[-1]["date"]
    days = sessions(start, end, market)
    prices = {row["date"]: row["adj_close"] for row in rows}
    current = rows[-1]["adj_close"]
    for item, window in zip(result[:2], (60, 250), strict=True):
        window_days = days[-window:]
        complete_window = len(window_days) == window and all(day in prices for day in window_days)
        if complete_window:
            reference = fsum(prices[day] for day in window_days) / window
            value = (current / reference - 1) * 100
            item.update(
                value=0.0 if abs(value) < 1e-10 else value,
                status="available",
                reason=None,
                window_start=window_days[0],
                samples=window,
                reference=reference,
            )
        else:
            item.update(
                status="insufficient_history" if len(days) < window else "incomplete_window",
                reason=f"不足{window}个交易日" if len(days) < window else f"最近{window}个应有交易日存在缺口",
            )
    complete_history = coverage(rows, start, end, market)["complete"]
    if len(days) < 15:
        rsi.update(status="insufficient_history", reason="不足15个交易日收盘价，无法形成14次涨跌")
    elif not complete_history:
        rsi.update(status="incomplete_history", reason="自身历史存在缺口，无法连续递推Wilder RSI14")
    else:
        rsi.update(value=wilder_rsi([prices[day] for day in days]), status="available", reason=None,
                   window_start=days[0], seed_end=days[14], samples=len(days))
    current_drawdown, previous_cycle = result[2:4]
    for item in (current_drawdown, previous_cycle):
        item.update(coverage_start=start, high_date_rule="并列高点取最近交易日")
    previous_cycle.update(minimum_drawdown_percent=5, trough_date_rule="并列谷底取首次交易日")
    if not complete_history:
        for item in (current_drawdown, previous_cycle):
            item.update(status="incomplete_history", reason="自身历史存在缺口，无法确认历史高点及完整回撤周期")
        return result
    peak = max(prices.values())
    high_dates = [day for day, price in prices.items() if price == peak]
    value = (current / peak - 1) * 100
    current_drawdown.update(
        status="available",
        value=0.0 if abs(value) < 1e-10 else value,
        high_date=max(high_dates),
        reference=peak,
        tied_high=len(high_dates) > 1,
        reason=None,
    )
    previous = previous_drawdown(rows)
    if previous is None:
        previous_cycle.update(status="no_completed_cycle", reason="暂无最大跌幅≥5%的已完成回撤周期")
    else:
        previous_cycle.update(previous, status="available", reason=None)
    return result

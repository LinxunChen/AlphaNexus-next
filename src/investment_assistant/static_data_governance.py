"""Pure original-price tolerances and complete source coverage checks."""

import math

from .market_clock import sessions

PRICE_FIELDS = ("open", "high", "low", "close", "adj_close")


def number(value, *, positive=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or (positive and value <= 0)
    ):
        raise ValueError("nonfinite/missing/nonpositive canonical value")


def validate_prices(payload, asset, end):
    if payload["source"] != asset["source"]:
        raise ValueError("price canonical source mismatch")
    rows = payload["rows"]
    dates = [r["trade_date"] for r in rows]
    if len(dates) != len(set(dates)) or set(dates) != set(sessions(asset["start"], end, asset["market"])):
        raise ValueError("price history coverage/duplicate gap: " + asset["symbol"])
    for row in rows:
        if (row["symbol"], row["market"], row["source_name"]) != (asset["symbol"], asset["market"], asset["source"]):
            raise ValueError("price instrument identity differs")
        for key in PRICE_FIELDS:
            number(row[key], positive=True)
        number(row["volume"])
        if (
            row["volume"] < 0
            or row["low"] > min(row["open"], row["close"])
            or row["high"] < max(row["open"], row["close"])
            or row["high"] < row["low"]
        ):
            raise ValueError("invalid OHLC/volume relationship")
        for key in ["dividend", "split"]:
            if key in row:
                number(row[key])
                if row[key] < 0:
                    raise ValueError("invalid corporate action")
    return sorted(rows, key=lambda r: r["trade_date"])


def validate_macro(payload, series, start, end):
    if payload["source"] != series["source"]:
        raise ValueError("macro canonical source mismatch")
    rows = payload["rows"]
    seen = set()
    if not rows:
        raise ValueError("macro source empty")
    for row in rows:
        key = (row["observation_date"], row["release_date"])
        if key in seen or not start <= key[0] <= end or key[1] != key[0]:
            raise ValueError("macro vintage/date compatibility differs")
        seen.add(key)
        if (row["market"], row["series_key"], row["source_name"]) != (
            series["market"],
            series["key"],
            series["source"],
        ):
            raise ValueError("macro identity differs")
        number(row["observation_value"], positive=series["key"] == "usd_cny_spot")
    return sorted(rows, key=lambda r: (r["observation_date"], r["release_date"]))


def semantic(payload):
    return {
        "source": payload["source"],
        "version": payload["version"],
        "rows": [{k: v for k, v in row.items() if k != "source_timestamp"} for row in payload["rows"]],
    }


def compare(first, second):
    """Two complete same-contract reads; volume-only drift remains a warning."""
    changes: list[str] = []
    warnings: list[str] = []
    if first.keys() != second.keys():
        return ["dataset identity changed"], []
    for key in first:
        a, b = semantic(first[key]), semantic(second[key])
        if a["source"] != b["source"] or a["version"] != b["version"] or len(a["rows"]) != len(b["rows"]):
            changes.append(key + ": source/version/coverage")
            continue
        for x, y in zip(a["rows"], b["rows"], strict=True):
            if x.keys() != y.keys():
                changes.append(key + ": fields")
                break
            for field in x:
                if field in PRICE_FIELDS:
                    equal = math.isclose(
                        float(format(x[field], ".6g")), float(format(y[field], ".6g")), rel_tol=1e-5, abs_tol=1e-6
                    )
                else:
                    equal = x[field] == y[field]
                if not equal:
                    (warnings if field == "volume" else changes).append(key + ":" + field)
    return sorted(set(changes)), sorted(set(warnings))

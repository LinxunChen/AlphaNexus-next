"""Read-only L3 review of newer periods, independent of the model's own fixed lag."""

import math
from datetime import date

from .feature_timing import instant

_PAIR = ("cd1y", "cn1y")
_FINANCIALS = ("equivalent_b_shares", "reported_operating_ytd_million", "investment_income_aftertax_ytd_million")


def _visible(row, frozen):
    return all(
        instant(row[k]) <= frozen
        for k in (
            "collected_at",
            "first_available_at",
            "released_at",
            "source_available_at",
            "received_at",
            "visible_at",
        )
        if row.get(k)
    )


def _periods(series, day, frozen):
    if not series.get("collected_at") or not _visible(series, frozen):
        return {}
    periods = {}
    for r in series["observations"]:
        period = r["date"]
        if period > day or not _visible(r, frozen):
            continue
        if period in periods:
            raise ValueError("同一期存在多条记录")
        value = r.get("value")
        if r.get("withdrawn") or r.get("status") in ("withdrawn", "invalid", "conflict"):
            continue
        if type(value) in (int, float) and math.isfinite(value):
            ref = r.get("reference_date", period)
            if ref <= day:
                periods[period] = ref
    return periods


def _latest_filing(series, day, frozen):
    if (
        not series.get("collected_at")
        or not _visible(series, frozen)
        or series.get("verification", {}).get("status") != "passed"
    ):
        return None
    return max(
        (
            r["report_date"]
            for r in series["reports"]
            if r.get("filed")
            and r.get("release_date")
            and max(r["filed"], r["release_date"], r["report_date"]) <= day
            and (r.get("revision_effective_date") or "") <= day
            and r.get("raw_sha256")
            and _visible(r, frozen)
            and not r.get("withdrawn")
            and all(type(r.get(k)) in (int, float) and math.isfinite(r[k]) for k in _FINANCIALS)
        ),
        default=None,
    )


def _gold_period(primary, day, frozen):
    from .gold_treasury import read_rates

    if primary is None:
        return None
    return read_rates(primary, day, frozen)["latest"]["date"]


def _review_gold(primary, day, frozen, series, name, old, cache):
    from .factor_production import READ_ERRORS
    from .gold_treasury import FIELDS, fx, period_status, read_rates

    previous = series[name].get("evidence", {}).get("lookback", {}).get("date")
    info = period_status(name, day, old, previous)
    out = dict(field=name, adopted=old, **info)
    group = "basket" if name == FIELDS[2] else "rate"
    try:
        if group not in cache:
            cache[group] = (
                fx.read_feature(fx.default_store(primary), day, frozen)
                if group == "basket"
                else read_rates(primary, day, frozen)
            )
        receipt = cache[group]
        if receipt["status"] != "available":
            raise ValueError("缺收件")
        latest = receipt["latest"]["date"]
        value = receipt[{"DFII10": "level", "DFII10_chg60": "change_60cn", "ECB_FIXED6_CHANGE": "value"}[name]]
        same_value = math.isclose(series[name]["value"], value, abs_tol=1e-12, rel_tol=0)
        matched = info["freshness"] in {"fresh", "unchanged"} and latest == old and same_value
        return dict(
            out,
            latest=latest,
            status="matched" if matched else "review",
            same_value=same_value,
            received=receipt["received_at"],
            latest_source="us-treasury" if group == "rate" else fx.SOURCE,
        )
    except READ_ERRORS as exc:
        return dict(out, latest=None, status="unknown", error=type(exc).__name__)


def review_periods(primary, day, frozen, fields, snapshot):
    """Inspect only evidence available at freeze. A lead requires research, never an override."""
    from .factor_production import READ_ERRORS

    frozen = instant(frozen)
    used = {}
    for f in fields:
        if f["kind"] != "raw" or f.get("adopted_session") not in (None, day):
            continue
        name = f["field"]
        used[name] = max(used.get(name, ""), f["observation_date"])
    series = snapshot.get("series", {})
    checks = []
    gold_cache = {}
    for name, old in sorted(used.items()):
        try:
            if primary is not None and name in ("DFII10", "DFII10_chg60", "ECB_FIXED6_CHANGE") and name in series:
                checks.append(_review_gold(primary, day, frozen, series, name, old, gold_cache))
                continue
            if name in ("adj_close", "own_close"):
                new = day if any(p["date"] == day for p in snapshot["prices"]) else None
            elif name in _PAIR:
                new = max(set.intersection(*(set(_periods(series[k], day, frozen)) for k in _PAIR)), default=None)
            elif name in _FINANCIALS:
                new = _latest_filing(series["financials"], day, frozen)
            elif name in ("DFII10", "DFII10_chg60"):
                new = _gold_period(primary, day, frozen)
            elif name == "ECB_FIXED6_CHANGE":
                from .gold_dollar_basket_ecb import previous_target

                # The calendar can confirm the endpoint. It cannot prove receipt of an absent basket.
                new = old if previous_target(date.fromisoformat(day)).isoformat() == old else None
            else:
                periods = _periods(series[name], day, frozen)
                new = periods.get(max(periods, default=None))
            status = "review" if new and new > old else "matched" if new == old else "unknown"
            checks.append(dict(field=name, adopted=old, latest=new, status=status))
        except READ_ERRORS as exc:
            checks.append(dict(field=name, adopted=old, status="unknown", error=type(exc).__name__))
    return checks


def weekly_review(rows):
    checked = [r for r in rows if "period_review" in r.get("evidence", {})]
    if not checked:
        return {}
    fields = [
        dict(symbol=r["symbol"], session=r["session"], model_version=r["model_version"], **f)
        for r in checked
        for f in r["evidence"]["period_review"]
    ]
    return dict(
        period_review=dict(
            originals=len(checked),
            matched=sum(f["status"] == "matched" for f in fields),
            unknown=sum(f["status"] == "unknown" for f in fields),
            review=[f for f in fields if f["status"] == "review"],
            exceptions=[
                f
                for f in fields
                if f.get("freshness") in {"unchanged", "unknown", "stale"}
                or ("expected" in f and f["status"] != "matched")
            ],
        )
    )

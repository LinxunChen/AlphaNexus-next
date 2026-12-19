"""518850 Treasury-only rate candidate and independent checks of actual adoption."""

import hashlib
import json
import math
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path

from . import gold_dollar_basket_ecb as fx
from . import treasury_real_yield as treasury
from .dashboard_metrics import expected_dates
from .feature_timing import LOCAL, instant, resolve_features
from .gold_macro_receipt_features import _ENVELOPE
from .gold_pit_features import _clock, window_start
from .market_clock import calendar
from .pipeline import digest
from .source_admission import _hash as source_fingerprint
from .storage import connection

VERSION = treasury.VERSION + ";518850-cn-decision-v1"
FIELDS = ("DFII10", "DFII10_chg60", "ECB_FIXED6_CHANGE")
VALIDATOR = "gold_treasury_latest_v1"
CALENDAR_FILE = Path(__file__).resolve().parents[2] / "config/factor-library/gold-ai-treasury-calendar-20261212.json"


@lru_cache(maxsize=1)
def _baseline():
    # US bond-market holidays are shared with the existing Treasury AI input.
    raw = CALENDAR_FILE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != "4a5dd70e82603bda72cd5735b6966f4f77f81d69465aec4b2460d325fe09424d":
        raise ValueError("财政部日历版本或指纹不符")
    return json.loads(raw)["calendar"]


def _calendar():
    from .market_publications import bonds
    return bonds(_baseline())


@lru_cache(maxsize=8192)
def rate_day(session):
    """Most recent US quote due before this Chinese close. Never infer a holiday from a missing row."""
    d = date.fromisoformat(session) - timedelta(days=1)
    cal = _calendar()
    if session > cal["last"]:
        raise ValueError("财政部发布日历待更新")
    if d.isoformat() >= cal["first"]:
        while d.weekday() >= 5 or d.isoformat() in cal["closed"]:
            d -= timedelta(days=1)
        return d.isoformat()
    return max(quote_days((d - timedelta(days=14)).isoformat(), d.isoformat()))


@lru_cache(maxsize=4096)
def quote_days(start, end):
    """Include exceptional US bond sessions without inferring closures from a hole in the series."""
    cal = _calendar()
    if end > cal["last"]:
        raise ValueError("财政部发布日历待更新")
    expected = set(expected_dates(start, end, "US_FED"))
    expected.difference_update({"2012-10-30", "2018-12-05"})
    extra = {
        "2012-04-06",
        "2015-04-03",
        "2017-11-10",
        "2021-04-02",
        "2021-06-18",
        "2021-12-31",
        "2023-04-07",
        "2023-11-10",
    }
    expected.update(x for x in extra if start <= x <= end)
    d = date.fromisoformat(max(cal["first"], start))
    while d.isoformat() <= end:
        if d.weekday() < 5 and d.isoformat() not in cal["closed"]:
            expected.add(d.isoformat())
        else:
            expected.discard(d.isoformat())
        d += timedelta(days=1)
    return frozenset(expected)


def expected_period(field, day):
    if field == FIELDS[2]:
        return fx.previous_target(date.fromisoformat(day)).isoformat()
    if field in FIELDS[:2]:
        return rate_day(day)
    raise ValueError("不支持的黄金特征")


def period_status(field, day, observed, previous=None):
    grid = calendar("CN").sessions
    i = grid.searchsorted(day)
    if i < 1 or i >= len(grid) or grid[i].date().isoformat() != day:
        raise ValueError("非境内交易日")
    expected = expected_period(field, day)
    last = expected_period(field, grid[i - 1].date().isoformat())
    origin = expected_period(field, window_start(day)) if field != FIELDS[0] else None
    if not observed:
        status = "unknown"
    elif observed != expected or (origin and previous and previous != origin):
        status = "stale"
    elif origin and not previous:
        status = "unknown"
    else:
        status = "unchanged" if expected == last else "fresh"
    return dict(
        expected=expected,
        previous_expected=origin,
        previous_observed=previous,
        freshness=status,
        new_period_due=expected != last,
    )


def rate_rule(field=FIELDS[0]):
    if field not in FIELDS[:2]:
        raise ValueError("利率字段不符")
    key = digest(["518850", "量化评分", field, "us-treasury", VERSION])[:18]
    policy = dict(
        version=VERSION,
        market="CN",
        calendar="US_TREASURY",
        timezone="America/New_York",
        source="us-treasury",
        source_version=VERSION,
        role="required",
        frequency="session",
        period="published",
        join_method="asof",
        lag_sessions=0,
        age_unit="sessions",
        max_staleness=0,
        lag_basis="verified_publication",
        publication_basis="official_receipt",
        period_rule="取美国债市最近应发布的十年期实际利率，缺期等待，休市保留最近一期",
        available_by="19:30",
        cutoff_local=None,
        window=1 if field == FIELDS[0] else 61,
        dependencies=[] if field == FIELDS[0] else [FIELDS[0]],
        revision="latest_valid",
        missing="wait_then_block",
        evidence="verify_each_delivery",
    )
    return dict(
        key=key,
        asset="518850",
        use="量化评分",
        field=field,
        source="us-treasury",
        source_version=VERSION,
        unit="%" if field == FIELDS[0] else "百分点",
        availability_policy=policy,
    )


def decode(doc):
    """Check the stored content hashes, current file, yearly CSV and timestamps without consulting FRED."""
    target = doc["treasury_target"]
    receipt = doc["treasury_receipt"]
    if (
        doc["source"],
        doc["source_version"],
        doc["subject"],
        doc["unit"],
        doc["market"],
        doc["calendar"],
        doc["source_url"],
    ) != ("us-treasury", treasury.VERSION, "DFII10", "percent", "US", "US_FED", treasury.HOST + treasury.CURRENT):
        raise ValueError("财政部原件身份、列或单位错误")
    rows = treasury._curve(receipt, target, instant(doc["collected_at"]))
    if (
        not rows
        or rows != doc["observations"]
        or rows[-1]["date"] != receipt["effective_date"]
        or doc["source_available_at"] != receipt["published_at"]
        or doc.get("target", target) != target
    ):
        raise ValueError("财政部原件与采用读数不一致")
    return {r["date"]: r["value"] for r in rows}


def dashboard_packet(row):
    ident, revision, at, raw = row
    doc = json.loads(raw)
    proof = doc["source_admission"]
    if (
        doc["published_at"] != at
        or doc["key"] != FIELDS[0]
        or doc["revision"] != revision
        or digest({k: v for k, v in doc.items() if k not in _ENVELOPE}) != revision
        or proof["binding"] != "dashboard/DFII10/treasury"
        or proof["publication_proof"] != doc["treasury_receipt"]["files"][treasury.CURRENT]["sha256"]
        or proof["payload_sha256"] != source_fingerprint({k: v for k, v in doc.items() if k != "source_admission"})
    ):
        raise ValueError("财政部收件凭证或版本指纹不符")
    return doc, dict(publication_id=ident, revision=revision, visible_at=at)


def store_for(db):
    return Path(db).resolve().parent / "local-artifacts/factor-library/gold-treasury-v1"


def packets(db, day, at, *, store=None):
    from .gold_treasury_capture import read_packets

    expected = rate_day(day)
    start = datetime.combine(date.fromisoformat(expected), time.min, treasury.NY)
    with connection(Path(db), readonly=True) as conn:
        ids = [
            (i, t)
            for i, t in conn.execute("SELECT id,published_at FROM dashboard_publications WHERE key='DFII10'")
            if start <= instant(t) <= at
        ]
        for ident, _ in ids:
            row = conn.execute(
                "SELECT id,revision,published_at,payload FROM dashboard_publications WHERE id=?", (ident,)
            ).fetchone()
            if json.loads(row[3]).get("source") == "us-treasury":
                yield dashboard_packet(row)
    yield from read_packets(store or store_for(db), start, at)


class MissingPeriod(ValueError):
    """No Treasury publication for the required date yet."""


def choose(items, day, at):
    target = rate_day(day)
    editions = {}
    for doc, proof in items:
        visible = instant(proof["visible_at"])
        received = instant(doc["collected_at"])
        released = instant(doc["treasury_receipt"]["published_at"])
        if visible > at:
            continue
        if not released <= received <= visible:
            raise ValueError("财政部发布、收件、存档顺序不符")
        effective = doc["treasury_receipt"]["effective_date"]
        if effective < target:
            continue
        if effective != target:
            raise ValueError("财政部观察日超出应发布期次，需核对日历")
        values = decode(doc)
        if released in editions and editions[released][0] != values:
            raise ValueError("财政部同一版原值冲突")
        if released not in editions or visible > instant(editions[released][1]["visible_at"]):
            editions[released] = (
                values,
                dict(
                    proof,
                    received_at=doc["collected_at"],
                    released_at=doc["source_available_at"],
                    official_sha256=doc["treasury_receipt"]["files"][treasury.CURRENT]["sha256"],
                ),
            )
    if not editions:
        raise MissingPeriod(f"截止前缺少美国财政部 {target} 实际利率原件")
    return editions[max(editions)]


def rate_features(day, at, values, receipt, *, frozen_at=None, publications=None):
    """Select both endpoints by each anchor's source calendar, and values by this decision's edition."""
    at = _clock(day, at)
    origin = window_start(day)
    current, old = rate_day(day), rate_day(origin)
    limit = instant(frozen_at) if frozen_at is not None else at
    if (
        not instant(receipt["released_at"])
        <= instant(receipt["received_at"])
        <= instant(receipt["visible_at"])
        <= limit
    ):
        raise ValueError("利率原件尚未发布、收件或入库")
    required = quote_days(old, current)
    if not (required | {old, current}) <= values.keys():
        raise ValueError("财政部60日变化窗口缺期")
    if any(type(values[d]) not in (int, float) or not math.isfinite(values[d]) for d in required):
        raise ValueError("利率窗口含无效值")
    rule = rate_rule()
    points = []
    for session, obs in ((day, current), (origin, old)):
        # period_day is the CN session on which this US observation is due. Selection
        # explicitly requires the precise observation, including across closures.
        bound = datetime.combine(date.fromisoformat(session), at.time(), LOCAL)
        first = (publications or {}).get(obs)
        if not first and session == day and frozen_at is None:
            first = receipt["released_at"]
        inferred = not first
        if inferred:
            first = datetime.combine(date.fromisoformat(obs), time(18), treasury.NY).isoformat()
        if instant(first) > bound or (
            session == day and frozen_at is None and instant(first) != instant(receipt["released_at"])
        ):
            raise ValueError("端点未发布或尚不可见")
        row = dict(
            observation_date=obs,
            period_day=session,
            value=values[obs],
            first_available_at=first,
            availability_basis="inferred_18_et" if inferred else "official",
            **receipt,
        )
        if frozen_at is not None:
            if at > instant(frozen_at):
                raise ValueError("研究冻结晚于数据截止")
            mode = "latest_revised"
            limit = frozen_at
        else:
            # The earlier observation is fixed by its historical clock; its accepted
            # revision may be contained in today's actual official annual archive.
            mode = "live" if session == day else "latest_revised"
            limit = at
        result = resolve_features(
            [rule], {rule["key"]: [row]}, signal_session=session, decision_at=bound, mode=mode, frozen_at=limit
        )
        item = result["selected"].get(rule["key"])
        if not item or item["observation_date"] != obs:
            raise ValueError("未取得预期利率端点")
        points.append(
            dict(
                date=obs,
                value=item["value"],
                cn_session=session,
                publication_basis=row["availability_basis"],
                first_available_at=first,
            )
        )
    latest, previous = points
    return dict(
        **receipt,
        target=day,
        status="available",
        latest=latest,
        lookback=previous,
        level=latest["value"],
        change_60cn=latest["value"] - previous["value"],
        reference_cn_session=origin,
    )


def read_rates(db, day, at, *, store=None):
    when = _clock(day, at)
    values, receipt = choose(packets(db, day, when, store=store), day, when)
    return rate_features(day, when, values, receipt)


def combine(day, at, rate, basket):
    at = _clock(day, at)
    if (
        rate["status"] != "available"
        or rate["target"] != day
        or basket["day"] != day
        or basket["status"] != "available"
        or instant(basket["received_at"]) > at.replace(hour=15, minute=0, second=0, microsecond=0)
    ):
        raise ValueError("缺少截止前美元篮子原件")
    out = {}
    for field, value, unit in zip(
        FIELDS,
        (rate["level"], rate["change_60cn"], basket["value"]),
        ("percent", "percentage_points", "log_change"),
        strict=True,
    ):
        is_fx = field == FIELDS[2]
        receipt = basket if is_fx else rate
        considered = period_status(field, day, receipt["latest"]["date"], receipt["lookback"]["date"])
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("黄金特征非有限数值")
        if considered["freshness"] not in ("fresh", "unchanged") or receipt["reference_cn_session"] != window_start(
            day
        ):
            raise ValueError("黄金宏观输入不是应取期次")
        out[field] = dict(
            target=day,
            object=field,
            value=value,
            unit=unit,
            source=fx.SOURCE if is_fx else "us-treasury",
            source_version=fx.VERSION if is_fx else VERSION,
            observation_date=receipt["latest"]["date"],
            collected_at=receipt["received_at"],
            evidence=receipt,
        )
    return out


def source_fields(db, day, at):
    when = _clock(day, at)
    selected = combine(day, when, read_rates(db, day, when), fx.read_feature(fx.default_store(db), day, when))
    return {
        name: dict(row, primary=str(Path(db).resolve()), decision_at=when.isoformat(), selector=VALIDATOR)
        for name, row in selected.items()
    }

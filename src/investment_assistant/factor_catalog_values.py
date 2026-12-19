"""Reconstruct qualified values from time-stamped source publications without a Web or model call."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import factor_catalog as catalog
from .ai_observation_model import TECHNICAL
from .asset_catalog import ASSETS, DATASETS
from .dashboard_metrics import project_metric
from .display_source_admission import admit as admit_dashboard
from .market_clock import sessions
from .market_notifications import score_deadline
from .source_admission import SourceAdmissionError, admit
from .technical import indicators

MARKETS = {a["symbol"]: a["market"] for a in ASSETS}
WINDOW_KEYS = (
    "years",
    "method",
    "actual_start",
    "start",
    "end",
    "samples",
    "status",
    "coverage_fraction",
    "start_date",
    "end_date",
    "window_start",
    "coverage_start",
    "price_basis",
)
RANK = ("passed", "not_applicable", "insufficient", "unchecked", "failed")


class WitnessError(ValueError):
    def __init__(self, status, dimension, reason):
        super().__init__(reason)
        self.status = status
        self.dimension = dimension


def _open(db):
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    conn.create_function(
        "factor_instant", 1, lambda raw: catalog._timestamp(raw).isoformat(timespec="microseconds"), deterministic=True
    )
    conn.execute("BEGIN")
    return conn


def _worst(statuses):
    return max(statuses, key=RANK.index, default="insufficient")


def _numeric(v):
    return type(v) in (float, int) and math.isfinite(v)


def _window(value):
    return {k: value[k] for k in WINDOW_KEYS if value.get(k) is not None}


def _verify_source_values(saved, cutoff):
    source = saved["source"]
    if source == "tushare":
        from .cn_prices import _positive, _records

        symbol = saved["identity"]["symbol"]
        if symbol.split(".")[0] != saved["symbol"]:
            raise WitnessError("failed", "accuracy", "基金行情原件与申报标的不符")
        parts: dict[str, dict] = {"fund_daily": {}, "fund_adj": {}}
        for capture in saved["raw_response"]:
            params = capture["params"]
            if params["ts_code"] != symbol:
                raise WitnessError("failed", "accuracy", "基金行情分段标的不符")
            decoded = _records(capture["response"], symbol)
            same = parts[capture["api"]]
            if any(same[k] != decoded[k] for k in same.keys() & decoded.keys()):
                raise WitnessError("failed", "accuracy", "行情分段的重叠原值不一致")
            same.update(decoded)
        days = sessions(saved["history_start"], saved["target"], "CN")
        if any(set(parts[api]) != set(days) for api in parts):
            raise WitnessError("insufficient", "accuracy", "基金日线或复权因子原件缺少交易日")
        base = _positive(parts["fund_adj"][days[-1]]["adj_factor"])
        expected: list[tuple] = []
        for day in days:
            factor = _positive(parts["fund_adj"][day]["adj_factor"])
            close: float | None
            close = _positive(parts["fund_daily"][day]["close"])
            expected.append((day, close, close * factor / base, factor))
        if expected != [(r["date"], r["close"], r["adj_close"], r["adj_factor"]) for r in saved["rows"]]:
            raise WitnessError("failed", "accuracy", "冻结行情与同标的日线、复权因子原件不一致")
        return "日线及复权因子原件逐日复算"
    if source == "lixinger":
        rows = saved["raw_response"]["data"]
        metric = saved["source_metric"]
        if any(r["stockCode"] != saved["subject"] for r in rows):
            raise WitnessError("failed", "accuracy", "估值来源混入其他指数")
        expected = sorted((r["date"][:10], r.get(metric)) for r in rows)
        if expected != [(r["date"], r["value"]) for r in saved["observations"]]:
            raise WitnessError("failed", "accuracy", "冻结估值序列与原始接口数值不符")
        for window in saved.get("provider_percentiles", {}).values():
            raw: dict = next(
                (
                    r
                    for r in saved["provider_percentile_response"]["data"]
                    if r["stockCode"] == saved["subject"] and r["date"][:10] == window["date"]
                ),
                {},
            )
            if raw.get(window["metric"]) != window["raw_value"] or not math.isclose(
                window["raw_value"] * 100, window["value"]
            ):
                raise WitnessError("failed", "accuracy", "供应商分位与同日同指标的原件不符")
        return "逐日核对来源原值及供应商分位"
    if source == "yahoo-chart":
        from .source_calendars import dxy_verified_close

        chart = saved["raw_response"]["chart"]
        (entry,) = chart["result"]
        if chart.get("error") or entry["meta"]["symbol"] != saved["subject"]:
            raise WitnessError("failed", "accuracy", "美元指数原始身份不符")
        ny = ZoneInfo(entry["meta"]["exchangeTimezoneName"])
        values = {}
        for stamp, value in zip(entry["timestamp"], entry["indicators"]["quote"][0]["close"], strict=True):
            values[datetime.fromtimestamp(stamp, ny).date().isoformat()] = value
        if probe := saved.get("dxy_close_probe"):
            close = dxy_verified_close(
                probe["raw_response"], saved["target"], catalog._timestamp(saved["collected_at"])
            )
            if close is None:
                raise WitnessError("insufficient", "accuracy", "缺少美元指数补收盘回执")
            values[saved["target"]] = close
        if any(r["date"] not in values or r["value"] != values[r["date"]] for r in saved["observations"]):
            raise WitnessError("failed", "accuracy", "美元指数观察值与原始日线不符")
        return "逐日核对原始指数日线"
    if source == "fred":
        receipt = saved["source_receipt"]
        if (
            receipt["series_id"] != saved["subject"]
            or receipt["raw_sha256"] != saved["raw_sha256"]
            or len(receipt["raw_sha256"]) != 64
            or not saved["raw_bytes"]
            or catalog._timestamp(receipt["fetched_at"]) > cutoff
        ):
            raise WitnessError("failed", "reproducibility", "FRED系列、原始收件指纹或收件时钟不符")
        return "冻结标准化观察及官方收件指纹；供应商历史首次可见版本另核"
    return "按来源准入合同复验原件"


def _publication(conn, asset, key, cutoff, bindings):
    cutoff = catalog._timestamp(cutoff)
    stamp = cutoff.isoformat(timespec="microseconds")
    if key == "price:QQQM":
        args: tuple
        table, clause, args = "publications", "", (stamp,)
    else:
        table, clause, args = "dashboard_publications", "key=? AND ", (key, stamp)
    # SQLite julianday rounds to milliseconds. Sort normalized UTC microseconds
    # on the small identifying columns, then fetch only the selected large payload.
    row = conn.execute(
        f"""SELECT id,published_at,revision,payload FROM {table} WHERE id=(
        SELECT id FROM {table} WHERE {clause}factor_instant(published_at)<=?
        ORDER BY factor_instant(published_at) DESC,id DESC LIMIT 1)""",
        args,
    ).fetchone()
    if table == 'dashboard_publications':
        from .source_vintages import checked_dashboard_row
        row = checked_dashboard_row(conn,key,row,stamp)
    if not row:
        raise AwaitingObservation("insufficient", "timeliness", "截止时点前无来源发布回执")
    saved = json.loads(row["payload"])
    proof = saved.get("source_admission") or {}
    if not proof.get("payload_sha256"):
        raise WitnessError("insufficient", "reproducibility", "原始发布缺少准入指纹")
    material = {k: v for k, v in saved.items() if k != "source_admission"}
    if saved.get("revision") != row["revision"]:
        raise WitnessError("failed", "reproducibility", "发布原件、准入指纹或修订号不一致")
    if key.startswith("price:"):
        base = "price/QQQM" if asset == "QQQM" else "dashboard/" + key
        subject = saved.get("symbol")
        expected = asset
    else:
        base = "dashboard/" + key
        subject = saved.get("subject")
        expected = DATASETS[key]["subject"]
    binding = proof.get("binding")
    if subject != expected or binding is None or binding not in bindings or not (binding == base or binding.startswith(base + "/")):
        raise WitnessError("failed", "accuracy", "发布主体或来源绑定与资格不符")
    current = bindings[binding]
    if current is None or current["semantic_id"] != proof.get("semantic_id"):
        raise WitnessError("failed", "accuracy", "来源版本、语义或实现已变化，须重新验证")
    try:
        # Replay the publisher's own selection of the registered dashboard variant.
        # Its binding suffix (e.g. "treasury") need not be the payload's source name.
        rebuilt = admit_dashboard(base, material) if base.startswith("dashboard/") else admit(binding, material)
    except (SourceAdmissionError, ValueError, KeyError, TypeError) as exc:
        raise WitnessError("failed", "reproducibility", "原始发布未能通过该来源的实现和原件核验") from exc
    # Other sources can change under the global contract. Compare the exact scoped
    # binding above and all of this source's independently reconstructed proofs.
    if {k: v for k, v in rebuilt.items() if k != "contract_sha256"} != {
        k: v for k, v in proof.items() if k != "contract_sha256"
    }:
        raise WitnessError("failed", "reproducibility", "重算来源凭证与原始发布指纹不符")
    for field in ("published_at", "collected_at", "source_available_at"):
        stamp = row["published_at"] if field == "published_at" else saved.get(field)
        if not stamp:
            if field == "collected_at":
                raise WitnessError("insufficient", "timeliness", "缺少收件时间")
        elif catalog._timestamp(stamp) > cutoff:
            raise WitnessError("failed", "timeliness", "来源收件或可见时间晚于冻结时点")
    raw_check = _verify_source_values(saved, cutoff)
    if asset == "QQQM" and key == "DFII10":
        from .qqqm_ai_treasury import verify_receipt

        release = bindings.get("_catalog_release")
        # The actual session must also match the same-session timing rule.
        if not release or "gold_ai_treasury_calendar" not in release["files"]:
            raise WitnessError("insufficient", "timeliness", "未登记该时点的美国债市日历")
        calendar = catalog._part(release, "gold_ai_treasury_calendar")["calendar"]
        from .market_publications import bonds
        verify_receipt(saved, rebuilt, row["published_at"], cutoff, bonds(calendar))
    return saved, {
        "revision": row["revision"],
        "source": saved["source"],
        "source_version": saved["source_version"],
        "published_at": row["published_at"],
        "collected_at": saved["collected_at"],
        "evidence": {
            "publication_id": row["id"],
            "binding": binding,
            "payload_sha256": proof["payload_sha256"],
            "contract_sha256": proof.get("contract_sha256"),
            "source_available_at": saved.get("source_available_at"),
            "raw_check": raw_check,
            **({"publication_proof": rebuilt["publication_proof"]} if "publication_proof" in rebuilt else {}),
        },
    }


def _bindings(release):
    current = catalog._read_repo("config/source-admission.json")
    expected = catalog._part(release, "origins")["bindings"]
    definitions = {**current["bindings"], **current.get("display_variants", {})}
    latest = catalog.releases()[-1]
    pairs = {}
    earlier = {}
    if release["id"] != latest["id"] and "source_replay_compatibility" in latest["files"]:
        compatibility = catalog._part(latest, "source_replay_compatibility")
        pairs = compatibility["bindings"]
        earlier = compatibility.get("earlier", {})
    verified = {}
    for key, rule in definitions.items():
        live = catalog.fingerprint(rule)
        historical = expected.get(key)
        # The publisher still rechecks the source payload, every implementation and its original proof.
        reviewed_pair = pairs.get(key)
        reviewed = reviewed_pair and reviewed_pair[-1] == live and historical in earlier.get(key, ())
        verified[key] = rule if live == historical or reviewed_pair == [historical, live] or reviewed else None
    verified["_catalog_release"] = release
    return verified


def _verify_calculation(release, family):
    from .source_admission import implementation_hash

    formulas = catalog._part(release, "calculations").get(family, {})
    def implementation(ref):
        # The original function still executes for its historical qualification.
        if family == 'gold_ai_treasury_regular_v1' and ref == 'factor_catalog_values.py:read_ai_fields':
            ref = 'factor_catalog_regular.py:read_ai_fields'
        return implementation_hash(ref)
    expected = catalog.fingerprint(formulas)
    actual = {ref: implementation(ref) for ref in formulas}
    if formulas and actual == formulas:
        return expected

    # Archived receipts keep the original family fingerprint. Replay only a
    # reviewed pair of complete implementations, never a mix of both versions.
    latest = catalog.releases()[-1]
    if formulas and release["id"] != latest["id"] and "calculation_replay_compatibility" in latest["files"]:
        pairs = catalog._part(latest, "calculation_replay_compatibility")["families"]
        current = catalog._part(latest, "calculations").get(family)
        if [expected, catalog.fingerprint(actual)] in pairs.get(family, []):
            if actual == current:
                return expected
            # The registered v1 reader is still called by the new wrapper. Check both
            # readers and require all other functions to match the live implementation.
            entry = "factor_catalog_values.py:read_ai_fields"
            if (family == "gold_ai_treasury_regular_v1" and entry in formulas
                    and {**actual, entry: implementation_hash(entry)} == current):
                return expected
    raise WitnessError("failed", "reproducibility", "计算或窗口实现与资格版本不符，需要重新核验")


def _metric_values(rule, saved, key, session, cutoff, cache):
    if key.startswith("price:"):
        rows = saved["rows"]
        if not rows or rows[-1]["date"] != session:
            raise WitnessError("failed", "timeliness", "收盘行情未到该标的应评分日")
        price = rows[-1]
        if rule["card"] == "quote":
            if rule["attribute"] == "close":
                if saved["unit"] != rule["unit"]:
                    raise WitnessError("failed", "accuracy", "价格单位与资格不符")
                return price["close"], session, {}
            adjacent = len(rows) >= 2 and sessions(rows[-2]["date"], session, MARKETS[rule["asset"]]) == [
                rows[-2]["date"],
                session,
            ]
            if not adjacent:
                raise WitnessError("insufficient", "accuracy", "单日涨跌缺相邻交易日")
            return (
                (price["adj_close"] / rows[-2]["adj_close"] - 1) * 100,
                session,
                {"start": rows[-2]["date"], "end": session},
            )
        if key not in cache:
            cache[key] = {
                i["key"]: i
                for i in indicators(rows, saved["history_start"], symbol=rule["asset"], market=MARKETS[rule["asset"]])
            }
        item = cache[key][rule["card"]]
        if item["status"] != "available":
            raise WitnessError("insufficient", "accuracy", "技术指标的实际窗口不足")
        return item["value"], session, _window(item)
    contract = DATASETS[key]
    if saved["unit"] != contract["unit"] or rule["subject"] != contract["subject"]:
        raise WitnessError("failed", "accuracy", "来源主体或原值单位不符")
    if key not in cache:
        # The pure projection kernel works on a single immutable source receipt.
        # It never fetches a dashboard snapshot or reads another card.
        cache[key] = project_metric(
            key,
            contract,
            saved,
            None,
            {"closed_session": session, "expected_session": session, "read_at": cutoff.isoformat()},
        )
    item = cache[key]
    day = item.get("date")
    if not day or day > session or item.get("status") != "current":
        raise WitnessError("failed", "timeliness", "观察日不在该来源允许的发布窗口")
    attr = rule["attribute"]
    if attr == "value":
        if item["unit"] != rule["unit"]:
            raise WitnessError("failed", "accuracy", "换算单位与资格不符")
        return item["value"], day, {"status": item["status"]}
    if attr.startswith("change"):
        period = attr.removeprefix("change")
        w = (item.get("changes") or {str((item.get("change") or {}).get("periods")): item.get("change") or {}}).get(
            period, {}
        )
        if w.get("status") != "available" or w.get("unit") != rule["unit"]:
            raise WitnessError("insufficient", "accuracy", "变化值的起止观察、单位或中间窗口未核实")
        return w["value"], day, _window(w)
    if attr.startswith("display_p"):
        years = attr.removeprefix("display_p")
        w = item["display_percentiles"][years]
        allowed = {"available", rule["window"].get("status")}
        if w.get("status") not in allowed or w.get("method") != rule["method"]:
            raise WitnessError("failed", "accuracy", "分位来源算法或实际窗口超出准入范围")
        return w["value"], day, _window(w) | {"years": int(years)}
    if attr == "trend60":
        points = item["trend"]
        if len(points) != 60 or any(d >= points[0]["date"] for d in item["coverage"]["missing_dates"]):
            raise WitnessError("insufficient", "accuracy", "趋势的60个观察位置不完整")
        return points, day, {"start": points[0]["date"], "end": points[-1]["date"], "samples": 60}
    raise WitnessError("insufficient", "reproducibility", "尚无该资格的原值复算器")


def read_ai_fields(db, asset, session, cutoff, fields, *, qualification_asof=None):
    from . import factor_catalog_regular
    from .gold_ai_treasury import verify_published_receipt

    fields = list(fields)
    result = factor_catalog_regular.read_ai_fields(db, asset, session, cutoff, fields, qualification_asof=qualification_asof)
    if asset != '518850' or 'DFII10.value' not in result:
        return result
    at = catalog._timestamp(qualification_asof if qualification_asof is not None else cutoff)
    rules = catalog.eligible_fields(at, asset, 'AI评分')
    keys = {item.get('key') for item in fields}
    current = result['DFII10.value']
    if current['status'] == 'passed' and any(r['key'] in keys and
            r.get('calculation_family') == 'gold_ai_treasury_calendar_v2' for r in rules):
        try:
            calendar = catalog._part(catalog._release(at), 'gold_ai_treasury_calendar')['calendar']
            from .market_publications import bonds
            verify_published_receipt(current, session, catalog._timestamp(cutoff), bonds(calendar))
        except WitnessError as exc:
            current.update(status=exc.status, reason=str(exc))
            current['dimensions'][exc.dimension] = exc.status
            current.pop('value', None)
            current.pop('value_sha256', None)
    return result


class AwaitingObservation(WitnessError):
    """A later publication for the same session may satisfy the existing contract."""


def _brk_pb_observation(saved, session, cutoff):
    """Verify the published target observation and its rolling window against one OpenD response."""
    from .dashboard_metrics import calendar_start
    from .futu_opend import _normalize

    latest = saved["observations"][-1]
    if latest["date"] < session:
        raise AwaitingObservation("insufficient", "timeliness", "尚无目标交易日已发布的富途市净率")
    if latest["date"] != session or saved["target"] != session:
        raise WitnessError("failed", "timeliness", "富途发布目标与估值观察日不符")
    received = catalog._timestamp(saved["collected_at"])
    if received > cutoff:
        raise WitnessError("failed", "timeliness", "富途收件晚于冻结时点")
    vendor, receipt = saved["provider_response"], saved["source_receipt"]
    raw = {
        "identity": vendor["identity"]["data"]["basic_list"],
        "snapshot": vendor["snapshot"]["data"]["snapshot_list"],
        "valuation": {**vendor["valuation"]["data"], "valuation_type": "PB"},
    }
    if vendor["valuation"]["data"]["valuation_type"] != 2 or any(v["ret_code"] != 0 for v in vendor.values()):
        raise WitnessError("failed", "accuracy", "富途估值指标或原始响应状态不符")
    for name, value in raw.items():
        call = receipt["calls"][name]
        expected = hashlib.sha256(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        if (
            call["sdk_return"] != 0
            or call["raw_sha256"] != expected
            or not catalog._timestamp(call["started_at"]) <= catalog._timestamp(call["finished_at"]) <= received
        ):
            raise WitnessError("failed", "reproducibility", "富途原响应指纹或收件时间不符")
    rebuilt = _normalize({**raw, "calls": receipt["calls"], "sdk_version": receipt["sdk_version"]}, session, received)
    quote = raw["snapshot"][0]
    quote_time = datetime.strptime(quote["update_time"], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=ZoneInfo("America/New_York")
    )
    closed = catalog._timestamp(rebuilt["source_receipt"]["observation_close_utc"])
    if (
        rebuilt["source_receipt"] != receipt
        or quote_time.date().isoformat() != session
        or not closed <= quote_time <= received
        or catalog._timestamp(rebuilt["provider_updated_at"]) > received
        or quote["pb_ratio"] != latest["value"]
        or raw["valuation"]["trend"]["historical_items"][-1]["time_str"] != session
        or rebuilt["observations"][-1] != latest
        or raw["valuation"]["trend"]["current_value"] != latest["value"]
    ):
        raise WitnessError("failed", "accuracy", "富途已发布原值与目标日原件不符")
    start = calendar_start(session, 5)
    history = [r for r in rebuilt["observations"] if r["date"] >= start]
    published = [r for r in saved["observations"] if r["date"] >= start]
    return history, published


def _brk_five_year_window(session, history, published):
    from .dashboard_metrics import calendar_start

    expected = sessions(calendar_start(session, 5), session, "US")
    if (
        published != history
        or [r["date"] for r in history] != expected
        or any(not _numeric(r["value"]) or r["value"] <= 0 for r in history)
    ):
        raise WitnessError("failed", "accuracy", "富途同一修订的五年实收窗口与美股交易日或有效数值不符")


def _brk_ten_year_percentile(saved, session):
    """Read the actual vendor percentile only after checking its entire dated source window."""
    from .dashboard_metrics import calendar_start

    start = calendar_start(session, 10)
    window = saved.get("source_window", {})
    receipt = saved.get("source_receipt", {})
    if (
        saved.get("transport") != "opend"
        or receipt.get("interval") != "YEAR_10"
        or window.get("years") != 10
        or window.get("as_of") != session
        or window.get("lower_bound_exclusive") != start
    ):
        raise WitnessError("failed", "accuracy", "富途十年窗口的结束日或起算日与目标交易日不符")
    raw = saved["provider_response"]["valuation"]["data"]["trend"]
    history = raw["historical_items"]
    dates = [day for day in sessions(start, session, "US") if day > start]
    published = [row for row in saved["observations"] if start < row["date"] <= session]
    if (
        [row["time_str"] for row in history] != dates
        or [(row["time_str"], row["value"]) for row in history] != [(row["date"], row["value"]) for row in published]
        or any(not _numeric(row["value"]) or row["value"] <= 0 for row in history)
    ):
        raise WitnessError("failed", "accuracy", "富途十年原始市净率窗口与目标日美股交易日或发布值不符")
    reported = saved.get("provider_percentiles", {}).get("10") or {}
    value = raw.get("valuation_percentile")
    if (
        not _numeric(value)
        or not 0 <= value <= 100
        or reported.get("date") != session
        or reported.get("value") != value
        or reported.get("raw_value") != value
        or reported.get("raw_unit") != "percent"
        or reported.get("current_value") != raw["current_value"]
        or reported.get("source") != "futu"
        or reported.get("subject") != "BRK-B"
        or reported.get("window") != "y10"
        or reported.get("metric") != "PB.YEAR10.valuation_percentile"
        or "10" in (saved.get("retained_statistics") or {}).get("windows", [])
    ):
        raise WitnessError("failed", "accuracy", "缺少该次富途原报的同日十年分位")
    rank = 1 + sum(row["value"] < raw["current_value"] for row in history)
    if not math.isclose(value, rank * 100 / len(history), rel_tol=0, abs_tol=1e-7):
        raise WitnessError("failed", "accuracy", "富途十年分位与同一原件独立复算不符")
    return value, session, {
        "method": "provider_precomputed", "years": 10, "start": dates[0], "end": session,
        "samples": len(history), "status": "available",
    }


def _read_ai_rules(db, asset, session, instant, fields, approved, qualified_at):
    # Admission review may privately test a proposed rule. Production callers
    # enter through read_ai_fields, which always restricts this to an L2 release.
    instant = catalog._timestamp(instant)
    result = {}
    brk_history = None
    brk_verified = None
    receipts, computed, algorithms = {}, {}, {}  # type: tuple[dict, dict, dict]
    release = catalog._release(qualified_at)
    bindings = _bindings(release) if release else {}
    base = {
        "cutoff": instant.isoformat(),
        "qualification_asof": qualified_at.isoformat(),
        "controlled_replay": qualified_at != instant,
    }
    try:
        conn = _open(db)
    except sqlite3.Error:
        conn = None
    try:
        for requested in fields:
            name = requested["field"]
            info = {}
            dims = dict.fromkeys(catalog.DIMENSIONS, "insufficient")
            try:
                rule = approved.get(requested.get("key"))
                if not rule or any(
                    rule.get(k) != requested.get(k) for k in ("field", "asset", "source", "source_version", "use")
                ):
                    raise WitnessError("failed", "accuracy", "无此标的、用途和来源版本的有效资格")
                if rule.get("receipt_validator") == "gold_dollar_ecb_v1":
                    witness = _gold_dollar_witness(db, rule, session, instant, algorithms, release, "AI评分")
                    receipt = witness["evidence"]
                    start, end = receipt["lookback"]["date"], receipt["latest"]["date"]
                    result[name] = {
                        **base,
                        **witness,
                        "unit": rule["unit"],
                        "source": receipt["source"],
                        "source_version": receipt["version"],
                        "revision": receipt["receipt_id"],
                        "collected_at": receipt["received_at"],
                        "observation_date": end,
                        "published_at": receipt["official_publication_bounds"][end],
                        "window": {"start": start, "end": end, "start_date": start, "end_date": end,
                                   "method": "60个境内交易日两端定盘对数变化"},
                        "value_sha256": catalog.fingerprint(receipt["value"]),
                    }
                    continue
                if conn is None:
                    raise WitnessError("insufficient", "reproducibility", "缺少原始发布数据库")
                family = rule.get("calculation_family") or (
                    "quote" if rule["card"] == "quote" else "technical" if rule["card"] in TECHNICAL else "series"
                )
                if family not in algorithms:
                    algorithms[family] = _verify_calculation(release, family)
                key = "price:" + asset if rule["card"] in {*TECHNICAL, "quote"} else rule["card"]
                if key not in receipts:
                    try:
                        receipts[key] = _publication(conn, asset, key, instant, bindings)
                    except WitnessError as exc:
                        receipts[key] = exc
                pub = receipts[key]
                if isinstance(pub, WitnessError):
                    raise pub
                saved, info = pub
                dims["reproducibility"] = "passed"
                if (saved["source"], saved["source_version"]) != (rule["source"], rule["source_version"]):
                    raise WitnessError("failed", "accuracy", "实收来源版本与准入版本不同")
                if key == "price:BRK-B" and rule["field"] == "quote.close":
                    last = saved["rows"][-1]
                    if saved["unit"] != rule["unit"] or not _numeric(last.get("close")) or last["close"] <= 0:
                        raise WitnessError("failed", "accuracy", "伯克希尔收盘报价或单位无效")
                    day = last["date"]
                    if day < session and sessions(day, session, "US") == [day, session]:
                        raise AwaitingObservation(
                            "insufficient", "timeliness", "尚无目标交易日已发布的伯克希尔收盘报价"
                        )
                brk_ten_year = key == "brkb_pb" and rule["field"] == "brkb_pb.display_p10"
                if brk_ten_year or key == "brkb_pb" and rule["field"] in ("brkb_pb.value", "brkb_pb.display_p5"):
                    if (rule.get("paired_qualification") or brk_ten_year) and instant > score_deadline("US", session):
                        raise WitnessError("failed", "timeliness", "本次取数时刻超过该交易日 AI评分截止")
                    if family in {'brk_pb_pair_close_v2', 'brk_pb_ten_year_close_v2',
                                  'brk_pb_pair_close_v3', 'brk_pb_ten_year_close_v3'}:
                        from . import brk_close_evidence, brk_close_precision

                        if saved['observations'][-1]['date'] < session:
                            raise AwaitingObservation('insufficient', 'timeliness', '尚无目标交易日已发布的富途市净率')
                        if brk_verified is None:
                            try:
                                price = brk_close_evidence.price_publication(db, session, instant)
                                if family in {'brk_pb_pair_close_v3', 'brk_pb_ten_year_close_v3'}:
                                    brk_verified = brk_close_precision.verify_registered(release, saved, price, session, instant)
                                else:
                                    brk_verified = brk_close_evidence.verified_pb(saved, price, session, instant)
                            except (ValueError, RuntimeError) as exc:
                                raise WitnessError('failed', 'accuracy', str(exc)) from exc
                        saved = brk_verified
                        evidence = saved['close_evidence']
                        info = {**info, 'evidence': {**info['evidence'], 'close_evidence': evidence}}
                        if rule['attribute'] == 'display_p5' and evidence.get('five_year_error'):
                            raise WitnessError('failed', 'accuracy', evidence['five_year_error'])
                        if brk_ten_year and saved.get('provider_percentile_error'):
                            raise WitnessError('failed', 'accuracy', saved['provider_percentile_error'])
                    else:
                        if brk_history is None:
                            brk_history = _brk_pb_observation(saved, session, instant)
                        history, published = brk_history
                        if rule["attribute"] == "display_p5":
                            _brk_five_year_window(session, history, published)
                if brk_ten_year:
                    value, day, window = _brk_ten_year_percentile(saved, session)
                else:
                    value, day, window = _metric_values(rule, saved, key, session, instant, computed)
                if not _numeric(value) and not (
                    rule["attribute"] == "trend60"
                    and isinstance(value, list)
                    and all(p["value"] is None or _numeric(p["value"]) for p in value)
                ):
                    raise WitnessError("failed", "accuracy", "原值或复算值无效")
                result[name] = {
                    **base,
                    **info,
                    "status": "passed",
                    "value": value,
                    "unit": rule["unit"],
                    "observation_date": day,
                    "window": window,
                    "dimensions": dict.fromkeys(catalog.DIMENSIONS, "passed"),
                    "reason": "按截止前来源回执重算",
                    "value_sha256": catalog.fingerprint(value),
                    "calculation_sha256": algorithms[family],
                }
            except WitnessError as exc:
                dims[exc.dimension] = exc.status
                result[name] = {**base, **info, "status": exc.status, "reason": str(exc), "dimensions": dims}
                if isinstance(exc, AwaitingObservation):
                    result[name]["awaiting_observation"] = True
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                ZeroDivisionError,
                sqlite3.Error,
                OSError,
                ArithmeticError,
            ) as exc:
                result[name] = {
                    **base,
                    **info,
                    "status": "insufficient",
                    "reason": "原件结构或核算证据不足：" + type(exc).__name__,
                    "dimensions": dims,
                }
    finally:
        if conn:
            conn.close()
    return result


def due_sessions(version, asof):
    """Freeze source-use deadlines independently of successful publications or scores."""
    from .dividend_brief_schedule import index_close_brief_cutoff

    end = catalog._timestamp(asof)
    start = end - timedelta(days=7)
    by_asset = {}
    for asset, market in MARKETS.items():
        rows = []
        for day in sessions(
            (start.date() - timedelta(days=1)).isoformat(), end.astimezone(catalog.LOCAL).date().isoformat(), market
        ):
            at = score_deadline(market, day)
            deadlines = {"AI评分": at, "量化评分": at}
            if asset == "159209" and at < index_close_brief_cutoff(day):
                deadlines["量化延时上限"] = index_close_brief_cutoff(day)
            elif market == "US":
                from .market_notifications import US_CATCHUP_FIRST_SESSION, US_READINESS_START

                if US_CATCHUP_FIRST_SESSION <= day < US_READINESS_START:
                    deadlines["量化延时上限"] = at + timedelta(minutes=30)
            if asset == "563020":
                deadlines["备用"] = at.replace(hour=23, minute=59, second=59)
            valid = {
                k: t.isoformat()
                for k, t in deadlines.items()
                if start < t <= end and (catalog._release(t) or {}).get("id") == version["id"]
            }
            if valid:
                rows.append({"session": day, "deadlines": valid})
        by_asset[asset] = rows
    return by_asset


def _quant_receipt(db, asset, session, cutoff):
    from .ai_observation import online_route
    from .factor_production_inputs import quant_fields, recompute_quant
    from .pipeline import digest

    route = online_route(db, asset, cutoff)
    if not route:
        raise WitnessError("insufficient", "reproducibility", "当日没有可还原的模型登记")
    with closing(_open(route["path"])) as conn:
        row = conn.execute(
            """SELECT r.id,r.snapshot_id,r.payload,r.observed_at,s.payload snapshot,s.collected_at
            FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id
            WHERE r.symbol=? AND r.date=? AND r.model_version=? AND r.record_kind='original'
            AND julianday(r.observed_at)<=julianday(?) ORDER BY r.rowid LIMIT 1""",
            (asset, session, route["model_version"], cutoff.isoformat()),
        ).fetchone()
        if not row:
            raise WitnessError("insufficient", "timeliness", "当日合同截止前缺少可核对的原分输入")
        record = json.loads(row["payload"])
        snapshot = json.loads(row["snapshot"])
        if (
            digest(snapshot) != row["snapshot_id"]
            or digest({k: v for k, v in record.items() if k != "record_id"}) != row["id"]
            or record.get("input_snapshot_id") != row["snapshot_id"]
            or record.get("model_version") != route["model_version"]
        ):
            raise WitnessError("failed", "reproducibility", "原分或冻结输入的版本指纹不符")
        adm = conn.execute(
            """SELECT payload FROM score_admissions WHERE target=? AND model_version=? AND record_id=?
            AND snapshot_id=? AND julianday(checked_at)<=julianday(?) ORDER BY rowid LIMIT 1""",
            (session, record["model_version"], row["id"], row["snapshot_id"], cutoff.isoformat()),
        ).fetchone()
        proof = json.loads(adm[0]) if adm else {}
        if (
            proof.get("status") != "passed"
            or proof.get("id") != digest({k: v for k, v in proof.items() if k != "id"})
            or proof.get("record_id") != row["id"]
            or proof.get("snapshot_id") != row["snapshot_id"]
        ):
            raise WitnessError("insufficient", "reproducibility", "缺少匹配冻结输入的完整准入回执")
    if catalog._timestamp(row["collected_at"]) > catalog._timestamp(row["observed_at"]):
        raise WitnessError("failed", "timeliness", "冻结输入收件晚于出分")
    replay = recompute_quant(record, snapshot)
    if not replay["score_matches"] or not replay["factors_match"]:
        raise WitnessError("failed", "reproducibility", "按冻结输入重算原分或分项不一致")
    return dict(
        snapshot=snapshot,
        model=record["model_version"],
        definition_id=record.get("model_definition_id"),
        fields=quant_fields(record, snapshot),
        evidence={
            "record_id": row["id"],
            "snapshot_id": row["snapshot_id"],
            "admission_id": proof["id"],
            "collected_at": row["collected_at"],
            "recomputed": replay,
        },
    )


def _quant_value(rule, receipt, session):
    if rule.get("dependency_type") == "standby":
        import pandas as pd

        from .bounded_dividend_research import tanh, technical_features
        from .dividend_structural_features import structural_technicals
        from .native_score_research import align_observations
        from .x0599_model import factor_basis

        snap = receipt["snapshot"]
        key = rule["field"]
        if rule["asset"] != "563020" or rule["source_version"] != "563020-X0599-v1":
            raise WitnessError("insufficient", "accuracy", "备用资格未登记复算公式")
        prices = pd.Series({pd.Timestamp(r["date"]): r["adj_close"] for r in snap["prices"]}, dtype=float)
        name = key.split("::")[0]
        if name == "dy_change_60d":
            dy = pd.Series(
                {pd.Timestamp(r["date"]): r["value"] for r in snap["series"]["dy"]["observations"]}, dtype=float
            )
            grid = pd.DatetimeIndex(sessions(str(dy.index[0].date()), session, "CN"))
            aligned = dy.reindex(grid)
            actual = align_observations(tanh(aligned.diff(60), 0, 0.005), grid, lag=2, carry=5).at[
                pd.Timestamp(session), "value"
            ]
            endpoint = len(grid) - 3
            while endpoint >= len(grid) - 8 and endpoint >= 60:
                if pd.notna(aligned.iloc[endpoint]) and pd.notna(aligned.iloc[endpoint - 60]):
                    break
                endpoint -= 1
            if endpoint < len(grid) - 8 or endpoint < 60:
                raise WitnessError("insufficient", "accuracy", "备用股息率的两端或延用窗口不足")
            delta = float(aligned.iloc[endpoint] - aligned.iloc[endpoint - 60])
            basis = {
                "start": str(grid[endpoint - 60].date()),
                "end": str(grid[endpoint].date()),
                "lag": 2,
                "carry": len(grid) - 3 - endpoint,
            }
            expected = 5 + 5 * math.tanh(delta / 0.005)
        else:
            basis = factor_basis(snap, session, key)
            z = (basis["derived_value"] - basis["center"]) / basis["scale"]
            expected = 5 - 5 * math.tanh(z)
            kernel = structural_technicals if name == "momentum_60d" else technical_features
            actual = 10 - kernel(prices).at[pd.Timestamp(session), name]
        if not math.isclose(expected, actual, abs_tol=1e-9):
            raise WitnessError("failed", "accuracy", "备用特征独立公式与研究计算不符")
        return {"value": float(actual), "window": basis}
    if rule["model"] != receipt["model"] or rule.get("definition_id") != receipt["definition_id"]:
        raise WitnessError("insufficient", "reproducibility", "当前模型无需此资格，缺少本周原公式专用输入")
    named = [f for f in receipt["fields"] if f["field"] == rule["field"]]
    if not named:
        raise WitnessError("insufficient", "reproducibility", "冻结资料缺少该字段")
    matches = [f for f in named if (f["source"], f["source_version"]) == (rule["source"], rule["source_version"])]
    if not matches or any(not _numeric(f.get("value")) for f in matches):
        raise WitnessError("failed", "accuracy", "实用原值或来源版本与该资格不符")
    return {"value": matches[0]["value"], "observation_date": matches[0].get("observation_date")}


def _gold_dollar_witness(db, rule, day, cutoff, cache, release, use):
    from csv import Error as CsvError
    from zipfile import BadZipFile
    from zlib import error as ZlibError

    from pypdf.errors import PyPdfError

    from . import gold_dollar_basket_ecb as basket

    if (rule["asset"], rule["use"], rule["field"], rule["source"], rule["source_version"]) != (
        "518850", use, "ECB_FIXED6_CHANGE", basket.SOURCE, basket.VERSION,
    ):
        raise WitnessError("failed", "accuracy", "六币种美元篮子的资格身份或取值版本不符")
    if (rule.get("lookback_cn_sessions"), rule.get("cutoff_cn")) != (60, "15:00"):
        raise WitnessError("failed", "accuracy", "美元篮子窗口或取值时点不符")
    release = release or catalog._release(cutoff)
    if not release:
        raise WitnessError("insufficient", "reproducibility", "缺少美元篮子核验所需的目录版本")
    formula_key = ("formula", release["id"], rule["receipt_validator"])
    if formula_key not in cache:
        cache[formula_key] = _verify_calculation(release, rule["receipt_validator"])
    try:
        receipt = basket.read_feature(basket.default_store(db), day, cutoff)
    except (BadZipFile, CsvError, EOFError, PyPdfError, ZlibError) as exc:
        raise WitnessError("failed", "reproducibility", "美元篮子原件无法解析：" + type(exc).__name__) from exc
    if receipt["status"] != "available":
        raise WitnessError("insufficient", "timeliness", receipt["reason"])
    return dict(status="passed", reason="按收盘前收到的六币种定盘原件重算两端及60日变化",
                value=receipt["value"], evidence=receipt, calculation_sha256=cache[formula_key],
                dimensions=dict.fromkeys(catalog.DIMENSIONS, "passed"))


def _weekly_quant(db, rule, day, cutoff, cache, *, release=None):
    k = (rule["asset"], day, cutoff)
    try:
        if rule.get("receipt_validator") == "gold_dollar_ecb_v1":
            return _gold_dollar_witness(db, rule, day, cutoff, cache, release, "量化评分")
        if rule.get("receipt_validator") == "gold_treasury_latest_v1":
            from .gold_treasury_qualification import weekly_witness

            return weekly_witness(db, rule, day, cutoff, cache, release or catalog._release(cutoff))
        if rule.get("receipt_validator") == "gold_macro_fred_asof_v1":
            from .gold_macro_receipt_features import gold_macro_receipt_feature

            release = release or catalog._release(cutoff)
            if not release:
                raise WitnessError("insufficient", "reproducibility", "缺少本次实际利率核验的目录版本")
            formula_key = ("formula", release["id"], rule["receipt_validator"])
            if formula_key not in cache:
                cache[formula_key] = _verify_calculation(release, rule["receipt_validator"])
            fields = {"DFII10": "level", "DFII10_chg60": "change_60cn"}
            if (rule["asset"] != "518850" or rule["use"] != "量化评分" or rule.get("receipt_series") != "DFII10"
                    or rule["field"] not in fields or rule.get("cutoff_cn") != "15:00"):
                raise WitnessError("failed", "accuracy", "实际利率资格与收件口径不符")
            decision = datetime.fromisoformat(day + "T15:00:00").replace(tzinfo=catalog.LOCAL)
            stamp = min(decision, cutoff)
            key = ("gold_macro_fred_asof_v1", day, stamp)
            if key not in cache:
                with closing(_open(db)) as conn:
                    cache[key] = gold_macro_receipt_feature(conn, "DFII10", day, stamp)
            receipt = cache[key]
            if receipt["status"] != "available":
                raise WitnessError("insufficient", "timeliness", "实际利率截止前缺合规的 FRED 两端原件：" + receipt["reason"])
            if (rule.get("source") != "fred" or rule.get("receipt_source_version") != receipt["source_version"]
                    or rule.get("lookback_cn_sessions") != (60 if rule["field"] == "DFII10_chg60" else 0)):
                raise WitnessError("failed", "accuracy", "FRED 收件版本或资格窗口不符")
            return dict(status="passed", reason="按境内收盘前的 FRED 回执重建实际利率窗口",
                        dimensions=dict.fromkeys(catalog.DIMENSIONS, "passed"),
                        value=receipt[fields[rule["field"]]], evidence=receipt,
                        calculation_sha256=cache[formula_key])
        if k not in cache:
            try:
                cache[k] = _quant_receipt(db, rule["asset"], day, cutoff)
            except (
                WitnessError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                sqlite3.Error,
                OSError,
                RuntimeError,
            ) as exc:
                cache[k] = exc
        receipt = cache[k]
        if isinstance(receipt, Exception):
            raise receipt
        value = _quant_value(rule, receipt, day)
        return dict(
            status="passed",
            reason="按截止时已收冻结输入复算",
            dimensions=dict.fromkeys(catalog.DIMENSIONS, "passed"),
            **receipt["evidence"],
            **value,
        )
    except WitnessError as exc:
        dims = dict.fromkeys(catalog.DIMENSIONS, "insufficient")
        dims[exc.dimension] = exc.status
        return dict(status=exc.status, reason=str(exc), dimensions=dims)
    except (ValueError, TypeError, KeyError, IndexError, sqlite3.Error, OSError, RuntimeError, ArithmeticError) as exc:
        return dict(
            status="insufficient",
            reason="量化冻结输入或公式证据不足：" + type(exc).__name__,
            dimensions=dict.fromkeys(catalog.DIMENSIONS, "insufficient"),
        )


def _conditional_receipt(db, asset, day, stamp):
    from .notification_store import state

    key = "index_close_wait_until" if asset == "159209" else "us_catchup_wait_until"
    try:
        with state(Path(db), readonly=True) as conn:
            row = conn.execute(
                "SELECT id,payload FROM batches WHERE market=? AND session=?", (MARKETS[asset], day)
            ).fetchone()
        held = json.loads(row["payload"]).get(key) if row else None
        if held and catalog._timestamp(held) == catalog._timestamp(stamp):
            return {"batch_id": row["id"], "decision": key, "until": held}
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        pass
    return None


def weekly_evidence(db, version, rules, frozen, asof):
    grouped = defaultdict(list)
    by_key = defaultdict(list)
    for r in rules:
        grouped[r["record_id"]].append(r)
        by_key[r["key"]].append(r)
    qcache: dict = {}
    reads = {}
    result = []
    for key in frozen["planned"]["L2"]:
        witnesses = by_key[key]
        if len(witnesses) != 1:
            result.append(
                catalog._row(
                    key,
                    "failed",
                    "资格定义缺项或重复",
                    {"release": version["id"]},
                    dimensions=dict.fromkeys(catalog.DIMENSIONS, "insufficient"),
                )
            )
            continue
        r = witnesses[0]
        core = {k: r[k] for k in ("asset", "field", "use", "source", "source_version", "record_id")}
        baseline_issue = catalog.qualification_evidence_issue(version, r)
        dates = []
        for schedule in frozen["sessions"][r["asset"]]:
            stamp = schedule["deadlines"].get(r["use"])
            if not stamp:
                continue
            day, cutoff = schedule["session"], catalog._timestamp(stamp)
            if not catalog.active_qualification(r, cutoff):
                continue
            if baseline_issue:
                witness = {
                    "status": "failed",
                    "reason": baseline_issue,
                    "dimensions": dict.fromkeys(catalog.DIMENSIONS, "insufficient") | {"reproducibility": "failed"},
                }
            elif r["use"] == "AI评分":
                k = (r["asset"], day, cutoff)
                if k not in reads:
                    subset = [v for v in rules if v["asset"] == r["asset"] and v["use"] == "AI评分" and v.get("card")]
                    reads[k] = read_ai_fields(db, r["asset"], day, cutoff, subset)
                if r.get("dependency_type") == "underlying":
                    primary = [v for v in grouped[r["record_id"]] if v.get("card")]
                    name = primary[0]["field"] if len(primary) == 1 else None
                else:
                    name = r["field"]
                witness = reads[k].get(
                    name,
                    {
                        "status": "insufficient",
                        "reason": "底层算法与实际资格尚未对应",
                        "dimensions": dict.fromkeys(catalog.DIMENSIONS, "insufficient"),
                    },
                )
                # Store a hash and source receipt, not the complete trend a second time.
                witness = {
                    k: v
                    for k, v in witness.items()
                    if k not in ("value", "cutoff", "qualification_asof", "controlled_replay")
                }
            else:
                witness = _weekly_quant(db, r, day, cutoff, qcache, release=version)
                extended = schedule["deadlines"].get("量化延时上限") if r["use"] == "量化评分" else None
                if (
                    extended
                    and witness["status"] == "insufficient"
                    and witness["reason"] == "当日合同截止前缺少可核对的原分输入"
                ):
                    late = _weekly_quant(db, r, day, catalog._timestamp(extended), qcache, release=version)
                    if late["status"] == "passed":
                        decision = _conditional_receipt(db, r["asset"], day, extended)
                        witness = dict(late, conditional_deadline=extended, conditional_receipt=decision)
                        if not decision:
                            witness.update(
                                status="insufficient",
                                reason="延时上限内已取得原件；缺少当日允许延时的独立回执",
                                dimensions={**late["dimensions"], "timeliness": "insufficient"},
                            )
            dates.append(dict(session=day, cutoff=stamp, **witness))
        statuses = [s["status"] for s in dates]
        dimensions = {
            d: _worst(s["dimensions"][d] for s in dates) if dates else "not_applicable" for d in catalog.DIMENSIONS
        }
        baseline = r.get("baseline_dimensions") or []
        if len(baseline) != 3 or not all(baseline) or not r["definition"] or not r["source_version"]:
            dimensions["accuracy"] = "insufficient"
            statuses.append("insufficient")
        if r.get("evidence_expires_at") and catalog._timestamp(r["evidence_expires_at"]) <= catalog._timestamp(asof):
            dimensions["reproducibility"] = "insufficient"
            statuses.append("insufficient")
        if baseline_issue:
            dimensions["reproducibility"] = "failed"
            statuses.append("failed")
        status = _worst(statuses) if statuses else "not_applicable"
        reason = (
            "有效期间本周无到期交易日"
            if status == "not_applicable"
            else "全部应取日三维通过"
            if status == "passed"
            else "；".join(dict.fromkeys(s["reason"] for s in dates if s["status"] != "passed"))
            or baseline_issue
            or "资格证据到期或缺少三维证明"
        )
        result.append(
            catalog._row(
                key,
                status,
                reason,
                {"release": version["id"], "baseline": r["evidence"], "sessions": dates},
                dimensions=dimensions,
                qualification_id=key,
                **core,
            )
        )
    return result


def expected_publications(schedules):
    from .cfets_usdcny import enabled

    active = {
        name: spec
        for name, spec in DATASETS.items()
        if spec.get("assets") and (name != "CFETS_USDCNY_1630" or enabled())
    }
    active["QQQM"] = {"market": "US", "assets": ["QQQM"]}
    result = {}
    for key, spec in active.items():
        # This is an availability check on each dashboard source, independent of
        # which consumers use it. Historical-only series have no daily obligation.
        asset = next(a for a in MARKETS if MARKETS[a] == spec["market"])
        dates = [item["session"] for item in schedules[asset] if "AI评分" in item["deadlines"]]
        if dates:
            result[key] = dates
    return result


def source_inventory(db, version, asof, *, expected=None):
    """Check published dataset identities against the registry, including unexpected producers."""
    end = catalog._timestamp(asof)
    start = max(end - timedelta(days=7), catalog._timestamp(version["effective_from"]))
    versions = catalog.releases()
    for item in versions:
        until = catalog._timestamp(item["effective_from"])
        if until > catalog._timestamp(version["effective_from"]):
            end = min(until, end)
            break
    observed: dict[str, list] = {}
    unknown = []
    missing = {}
    declared = catalog._part(version, "origins")["bindings"]
    try:
        with closing(_open(db)) as conn:
            # Group by actual source binding as well as dataset. A rogue source
            # publishing between two good runs still appears in the inventory.
            for table in ("publications", "dashboard_publications"):
                keyexpr = "json_extract(payload,'$.symbol')" if table == "publications" else "key"
                rows = conn.execute(
                    f"""SELECT {keyexpr} k,json_extract(payload,'$.source_admission.binding') binding,
                    json_extract(payload,'$.source_version') version,count(*) publications,min(published_at) first,
                    max(published_at) last FROM {table} WHERE julianday(published_at)>=julianday(?)
                    AND julianday(published_at)<=julianday(?) GROUP BY k,binding,version""",
                    (start.isoformat(), end.isoformat()),
                )
                for row in rows:
                    key = row["k"]
                    binding = row["binding"]
                    prefix = ("price/" if table == "publications" else "dashboard/") + str(key)
                    fact = dict(row)
                    if binding not in declared or (binding != prefix and not str(binding).startswith(prefix + "/")):
                        unknown.append(fact)
                    else:
                        observed.setdefault(binding, []).append(fact)
            # A missing weekly update and a missing original both need evidence.
            # Check the full source list even when there are no returned records.
            observed_keys = {r["k"] for rows in observed.values() for r in rows}
            for key, days in (expected or {}).items():
                if key in observed_keys:
                    continue
                if key == "QQQM":
                    missing[key] = {"sessions": days, "reason": "到期期间缺本标的行情发布"}
                    continue
                runs = conn.execute(
                    """SELECT DISTINCT runs.status FROM dashboard_runs d JOIN runs ON runs.id=d.run_id
                    WHERE d.key=? AND d.target BETWEEN ? AND ? AND julianday(runs.started_at)<=julianday(?)""",
                    (key, days[0], days[-1], end.isoformat()),
                ).fetchall()
                missing[key] = {
                    "sessions": days,
                    "reason": "到期期间无新发布，需核查上游或有效续用回执",
                    "run_states": sorted(r[0] for r in runs),
                }
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError) as exc:
        return dict(
            status="unchecked", reason="来源发布未读全：" + type(exc).__name__, observed=observed, unregistered=unknown
        )
    return {
        "status": "failed" if unknown else "insufficient" if missing else "passed",
        "reason": "发现未登记或身份不符的发布"
        if unknown
        else "本周到期来源缺少已登记发布"
        if missing
        else "本周实际发布均已登记",
        "missing_upstream": missing,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "observed": observed,
        "unregistered": unknown,
    }

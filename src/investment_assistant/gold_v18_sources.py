"""Gold score inputs captured at their registered daily cutoffs, with both endpoints retained."""

from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import gold_dollar_basket_ecb as ecb
from .gold_macro_receipt_features import gold_macro_receipt_feature
from .market_clock import sessions
from .pipeline import digest
from .score_promotion_research import write_new
from .storage import connection
from .x0599_sources import X0599Inputs

CN = ZoneInfo("Asia/Shanghai")
FROZEN_THROUGH = "2026-12-04"
REAL_VERSION = "investment-assistant-fred-capture-v1;518850-cn15-lag2-carry5-v1"
MACRO_KEYS = ("DFII10", "DFII10_chg60", "ECB_FIXED6_CHANGE")


def source_fields(primary, store, day):
    cutoff = datetime.combine(date.fromisoformat(day), time(15), CN)
    with connection(primary, readonly=True) as conn:
        rate = gold_macro_receipt_feature(conn, "DFII10", day, cutoff)
    dollar = ecb.read_feature(store, day, cutoff)
    for label, item in (("美国实际利率", rate), ("ECB 美元篮子", dollar)):
        if item["status"] != "available":
            raise ValueError(f"{day} 15:00 前未取得合格的{label}输入：{item.get('reason')}")
    common = dict(
        target=day, cutoff=cutoff.isoformat(), primary=str(Path(primary).resolve()), store=str(Path(store).resolve())
    )
    result = {}
    for key, value, unit in (
        ("DFII10", rate["level"], "percent"),
        ("DFII10_chg60", rate["change_60cn"], "percentage_points"),
        ("ECB_FIXED6_CHANGE", dollar["value"], "log_change"),
    ):
        fx = key == "ECB_FIXED6_CHANGE"
        witness = dollar if fx else rate
        result[key] = dict(
            **common,
            object=key,
            unit=unit,
            source=ecb.SOURCE if fx else "fred",
            source_version=ecb.VERSION if fx else REAL_VERSION,
            value=value,
            observation_date=witness["latest"]["date"],
            collected_at=witness["received_at" if fx else "fetched_at"],
            evidence=witness,
        )
    return result


def verify_fields(fields):
    """Re-select and decode immutable source packets, including original publication timestamps."""
    if set(fields) != set(MACRO_KEYS):
        raise ValueError("黄金 v18 缺少已登记的宏观输入")
    route = fields["DFII10"]
    expected = source_fields(route["primary"], route["store"], route["target"])
    if fields != expected:
        raise ValueError("黄金 v18 宏观值、源版本或两个端点与收盘前冻结的原件不符")


def origin_days(target):
    grid = pd.DatetimeIndex(sessions(FROZEN_THROUGH, target, "CN"))
    return [
        str(a.date())
        for a, b in zip(grid, grid[1:], strict=False)
        if a > pd.Timestamp(FROZEN_THROUGH) and a.month != b.month
    ]


def attach(base, primary, store, now):
    target = base["requested_target"]
    if base["kind"] != "current_capture" or base["prices"][-1]["date"] != target:
        raise ValueError("v18 需要真实当期收盘价")
    if now < datetime.combine(date.fromisoformat(target), time(15), CN):
        raise ValueError("黄金收盘前尚不能使用当日收盘价")
    series = source_fields(primary, store, target)
    past = {day: source_fields(primary, store, day) for day in origin_days(target)}
    return {
        **base,
        "series": {**base["series"], **series},
        "collected_at": now.isoformat(),
        "price_capture_path": base.get("capture_path"),
        "v18_origin_receipts": past,
        "collection_freshness": {key: {"collection_status": "current"} for key in MACRO_KEYS},
    }


class GoldV18Inputs(X0599Inputs):
    def __init__(self, cache, *, primary, store=None, **kwargs):
        super().__init__(
            cache,
            symbol="518850",
            history_start="2020-06-05",
            cash_start="2020-01-01",
            required_series={"cash"},
            **kwargs,
        )
        self.primary = Path(primary)
        self.store = store or ecb.default_store(primary)

    def fetch(self, target):
        snap = attach(super().fetch(target), self.primary, self.store, datetime.now(UTC))
        snap.pop("capture_path", None)
        path = self.cache / (digest(snap) + ".json")
        write_new(path, {"snapshot": snap})
        self.snapshot = {**snap, "capture_path": str(path)}
        return self.snapshot


def admit_field(binding, item):
    """Return a submission proof for a qualified v18 source from the verified reader."""
    from .source_admission import SourceAdmissionError, _hash, implementation_hash

    field = binding.rsplit("/", 1)[-1]
    if field not in MACRO_KEYS or item.get("object") != field:
        raise SourceAdmissionError("黄金宏观来源或输入身份不匹配")
    try:
        expected = source_fields(item["primary"], item["store"], item["target"])[field]
        if item != expected:
            raise ValueError("原始来源的端点、时点、版本或数值不同")
    except (KeyError, ValueError, OSError, TypeError) as exc:
        raise SourceAdmissionError(f"{binding}: 宏观实收校验失败：{exc}") from exc
    reader = (
        "gold_dollar_basket_ecb.py:read_feature"
        if field == "ECB_FIXED6_CHANGE"
        else "gold_macro_receipt_features.py:gold_macro_receipt_feature"
    )
    semantic = [field, item["source"], item["source_version"], implementation_hash(reader)]
    return dict(
        version="gold-v18-source-admission-v1",
        binding=binding,
        semantic_id=item["source_version"],
        contract_sha256=_hash(semantic),
        payload_sha256=_hash(item),
    )

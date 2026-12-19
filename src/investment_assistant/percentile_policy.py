"""Choose a verifiable display statistic without changing local ECDF or models."""

from math import isfinite
from typing import TypeGuard

from .asset_catalog import LIXINGER_INDEX_FIELDS


def _finite(value: object) -> TypeGuard[float | int]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def select_percentiles(key, saved, rows, current, local):
    providers, selected = {}, {}
    supplied = saved.get("provider_percentiles")
    supplied = supplied if isinstance(supplied, dict) else {}
    raw_metric = LIXINGER_INDEX_FIELDS.get(key)
    futu = key == "brkb_pb" and saved.get("source") == "futu"
    for years, reference in local.items():
        original = supplied.get(years)
        fallback = {**reference, "method": "local_empirical", "source": "local"}
        selected[years] = fallback
        if not isinstance(original, dict):
            if saved.get("provider_percentile_error"):
                fallback["selection_reason"] = "供应商分位采集失败，使用本地复算。"
            continue
        value = original.get("value")
        candidate = {**original, "value": value if _finite(value) and 0 <= value <= 100 else None,
                     "method": "provider_precomputed", "status": "unknown_window",
                     "reason": "供应商窗口及覆盖尚未独立核验；不替代本地分位"}
        providers[years] = candidate
        expected_metric = f"{raw_metric.rsplit('.', 1)[0]}.y{years}.mcw.cvpos" if raw_metric else None
        futu_identity = (futu and years == "10" and original.get("source") == "futu"
                         and original.get("subject") == "BRK-B" and original.get("date") == current["date"]
                         and original.get("window") == "y10" and original.get("metric") == "PB.YEAR10.valuation_percentile"
                         and original.get("raw_unit") == "percent" and original.get("current_value") == current["value"])
        identity = futu_identity or (raw_metric is not None and saved.get("source") == "lixinger"
                    and saved.get("source_metric") == raw_metric
                    and original.get("source") == "lixinger" and original.get("subject") == saved["subject"]
                    and original.get("date") == current["date"] and original.get("window") == "y" + years
                    and original.get("metric") == expected_metric
                    and _finite(original.get("current_value")) and original["current_value"] == current["value"])
        raw_value = original.get("raw_value")
        missing = reference.get("missing_dates") or []
        expected = reference.get("expected_samples") or 0
        coverage = 1 - len(missing) / expected if expected else 0
        # Only a full ten-year span with <=0.5% internal gaps may remain a
        # disclosed reference. Short histories and unknown calendars never pass.
        small_gap = (years == "10" and reference["status"] == "incomplete_history"
                     and bool(missing) and coverage >= .995)
        if not identity:
            candidate["reason"] = "供应商对象、日期、指标或窗口未通过同口径核验；使用本地复算。"
        elif not _finite(value) or candidate["value"] is None or not _finite(raw_value) or not 0 <= raw_value <= (100 if futu else 1) or abs(raw_value * (1 if futu else 100) - value) > 1e-10:
            candidate.update(status="unverified", reason="供应商分位数值或比例单位无效；使用本地复算。")
        elif reference["status"] != "available" and not small_gap:
            candidate.update(status=reference["status"], reason="本地同口径历史未覆盖完整窗口；不因供应商返回分位而补足历史。")
        else:
            # This per-revision comparison is not a claim about the supplier's
            # undocumented algorithm in every scenario. Drift falls back safely.
            window = [r for r in rows if (reference["start"] <= r["date"] <= current["date"] if futu else reference["start"] < r["date"] < current["date"]) and r["value"] is not None]
            count = sum(r["value"] <= current["value"] for r in window)
            calculated = count / len(window) * 100 if window else None
            matched = calculated is not None and abs(calculated - value) <= 1e-8
            lower = sum(r["value"] < current["value"] for r in window) / len(window) * 100 if window else None
            if futu:
                matched = calculated is not None and lower is not None and lower - 1e-8 <= value <= calculated + 1e-8
            candidate["verification"] = {"matched": matched, "reference_samples": len(window),
                                         "local_samples": reference["samples"], "less_or_equal": count,
                                         "reference_value": calculated, "difference_pp": None if calculated is None else value - calculated,
                                         "local_difference_pp": value - reference["value"],
                                         "method": "同源历史显示精度与并列值区间核对；本地ECDF包含当日，非供应商完整算法声明" if futu else "本次修订独立核对：排除窗口起日与当日，统计≤当前值；非供应商完整算法声明",
                                         "lower_bound": lower if futu else None}
            if matched:
                candidate.update(status="incomplete_history" if small_gap else "available",
                                 reason=f"10年窗口缺{len(missing)}个交易日，有效覆盖{coverage:.2%}；忽略缺失观察，未填充原值，作为有缺口参考。" if small_gap else None,
                                 coverage_fraction=coverage, missing_dates=missing,
                                 actual_start=reference.get("actual_start"), start=reference["start"], end=current["date"],
                                 samples=None, sample_count_note="供应商未返回样本数；核对样本来自本地同口径历史，非供应商披露数量。")
                selected[years] = candidate
            else:
                candidate.update(status="unverified", reason="供应商分位无法由本次同口径历史核对；使用本地复算。")
        if selected[years] is fallback:
            fallback["selection_reason"] = candidate["reason"]
    return providers, selected

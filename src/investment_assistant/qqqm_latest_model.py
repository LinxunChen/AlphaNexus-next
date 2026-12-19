"""RD-CAL with revised values for periods available at each endpoint."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from . import qqqm_calibrated_model as prior
from . import qqqm_rd_model as rd
from . import timing_candidates
from .feature_timing import check_quant_timing, ordinal
from .market_clock import sessions
from .pipeline import digest

VERSION = timing_candidates.VERSIONS["QQQM"]
REQUIRED_SERIES, COEFFICIENTS, WARP = prior.REQUIRED_SERIES, prior.COEFFICIENTS, prior.WARP
ROOT = Path(__file__).resolve().parents[2]
PERIOD_FILE = "config/qqqm-rd-cal-v3-received.json"
score_metadata = prior.score_metadata


def algorithm_definition():
    return timing_candidates.definition("QQQM")


MAPPING = algorithm_definition()["mapping"]


@lru_cache(maxsize=1)
def _received():
    return json.loads((ROOT / PERIOD_FILE).read_text())


def past_receipt(conn, days):
    """Freeze only the old endpoint's first original period, never its stale numeric value."""
    endpoint = str(days[-64].date())
    if endpoint <= max(_received()):
        return {}
    record = conn.execute(
        """SELECT r.snapshot_id,s.payload FROM score_records r
        JOIN score_snapshots s ON s.id=r.snapshot_id
        WHERE r.symbol='QQQM' AND r.model_version=? AND r.record_kind='original' AND r.date=?
        ORDER BY r.observed_at,r.rowid LIMIT 1""",
        (VERSION, endpoint),
    ).fetchone()
    if not record:
        return {}
    snap = json.loads(record[1])
    if (
        digest(snap) != record[0]
        or snap["requested_target"] != endpoint
        or snap["model_version"] != VERSION
        or snap["kind"] != "current_capture"
    ):
        raise ValueError("DGS2 历史端点原件不符")
    return {endpoint: dict(period=_latest(snap, endpoint), snapshot_id=record[0])}


def _latest(snapshot, day):
    rows = timing_candidates.keyed(snapshot, ["DGS2"])["DGS2"]
    if max(rows) > day or rows[max(rows)].get("withdrawn"):
        raise ValueError("DGS2 未来或撤回期次")
    return max(d for d, row in rows.items() if row["value"] is not None)


def bind_capture(inputs, snapshot, day):
    periods = {d: v["period"] for d, v in snapshot.get("rate_endpoint_receipts", {}).items() if d <= day}
    if snapshot["requested_target"] == day:
        periods[day] = _latest(snapshot, day)
    inputs["DGS2"].attrs["received_periods"] = periods


def _align(raw, days):
    # The unobserved historical fallback matches timing_candidates._first:
    # a dated rate first becomes available on the following calendar day.
    valid = raw.dropna()
    offsets = valid.index.searchsorted(days, side="left") - 1
    choices = np.full(len(days), np.datetime64("NaT", "ns"), dtype="datetime64[ns]")
    choices[offsets >= 0] = valid.index.to_numpy()[offsets[offsets >= 0]]
    for d, period in {**_received(), **raw.attrs.get("received_periods", {})}.items():
        key = pd.Timestamp(d)
        if key not in days:
            continue
        if period > d:
            raise ValueError("DGS2 观察日晚于端点")
        choices[days.get_loc(key)] = np.datetime64(period)
    idx = pd.DatetimeIndex(choices)
    age = np.arange(len(days)) - days.searchsorted(idx)
    values = pd.Series(valid.reindex(idx).to_numpy(), index=days)
    return values.where((age >= 0) & (age <= 5)), idx


def map_inputs(inputs, days):
    if (
        set(inputs) != REQUIRED_SERIES
        or days.empty
        or days.strftime("%Y-%m-%d").tolist() != sessions(str(days[0].date()), str(days[-1].date()), "US")
    ):
        raise ValueError("QQQM 缺少自身完整价格日历或 DGS2")
    for series in inputs.values():
        if (
            not isinstance(series.index, pd.DatetimeIndex)
            or series.index.has_duplicates
            or not series.index.is_monotonic_increasing
            or np.isinf(series.dropna()).any()
            or (series.index > days[-1]).any()
        ):
            raise ValueError("原值日期、次序或数值无效")
    px = inputs["adj_close"].reindex(days)
    if (px.dropna() <= 0).any():
        raise ValueError("复权价格必须为正数")
    rates, periods = _align(inputs["DGS2"], days)
    result = pd.DataFrame({"RATE2_D63": -rates.diff(63) / 100, "DD252": -np.log(px / px.rolling(252).max())})
    features = result.to_numpy()
    pred = np.full(len(px), np.nan)
    for i in np.flatnonzero(np.isfinite(features).all(axis=1)):
        pred[i] = (rd.MEAN + ((features[i : i + 1] - rd.CENTER) / rd.SCALE) @ rd.BETA).item()
    result["prediction"] = pred
    result["score"] = timing_candidates.qqqm_values(px, rates)
    result.attrs["periods"] = tuple(periods)
    return result


def _endpoint(inputs, days, mapped, i):
    observed = mapped.attrs["periods"][i]
    period = str(observed.date())
    endpoint = str(days[i].date())
    age = ordinal("US", endpoint) - ordinal("US", period)
    if not 0 <= age <= 5 or period > endpoint:
        raise ValueError("DGS2 端点已过期")
    return dict(
        series_id="DGS2",
        label="两年期美债收益率",
        value=float(inputs["DGS2"].loc[observed]),
        unit="percent",
        observation_date=period,
        adopted_session=endpoint,
        lag_sessions=0,
        carry_sessions=age,
    )


def check_timing(fields, snapshot, rules, day, now):
    """Recheck both session horizons against raw data, independently of the stored explanation."""
    days = [p["date"] for p in snapshot["prices"]]
    rates = [f for f in fields if f["field"] == "DGS2"]
    if (
        len(days) < 252
        or days[-1] != day
        or len(rates) != 2
        or {f.get("adopted_session") for f in rates} != {day, days[-64]}
    ):
        return ["DGS2"], []
    past = days[-64]
    old = snapshot.get("rate_endpoint_receipts", {})
    period = _received().get(past) if past <= max(_received()) else old.get(past, {}).get("period")
    item = snapshot["series"]["DGS2"]
    observations = item["observations"]
    if any(r.get("withdrawn") for r in observations if r["date"] in {f["observation_date"] for f in rates}):
        return ["DGS2"], []
    failures, checks = [], []
    for endpoint in (day, past):
        rows = [
            r
            for r in observations
            if r["value"] is not None and (endpoint == day or (r["date"] <= period if period else r["date"] < past))
        ]
        if not rows or (endpoint == past and period and rows[-1]["date"] != period):
            return ["DGS2"], checks
        subset = [f for f in fields if (f.get("adopted_session") if f["field"] == "DGS2" else day) == endpoint]
        scoped = dict(snapshot, series={"DGS2": dict(item, observations=rows)})
        errors, verified = check_quant_timing(subset, scoped, rules, day, now)
        failures.extend(errors)
        checks.extend(verified)
    return failures, checks


def explain_factors(inputs, days, mapped, target):
    day = pd.Timestamp(target)
    row = mapped.loc[day]
    index = int(days.get_loc(day))
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError("complete model inputs and native warmup required")
    z = (row[["RATE2_D63", "DD252"]].to_numpy() - rd.CENTER) / rd.SCALE
    fixed = dict(
        series_id="fixed_model_parameter",
        label="冻结初训／展示参数",
        value=rd.NORMAL,
        unit="收益小数",
        observation_date="2017-03-31",
        adopted_session=target,
        lag_sessions=0,
        carry_sessions=0,
        provenance_kind="fixed_model_parameter",
    )
    price = inputs["adj_close"].reindex(days)
    peak = float(price.iloc[index - 251 : index + 1].max())
    factors: list[dict] = [
        dict(
            id=rd.BASE,
            label="初训收益均值与常态参照之差",
            subscore=5 + rd.MEAN - rd.NORMAL,
            coefficient=COEFFICIENTS[rd.BASE],
            inputs=[fixed],
            mapping="(初训均值-常态参照)×固定线性尺度",
            reference={"initial_mean": rd.MEAN, "normal_reference": rd.NORMAL},
        ),
        dict(
            id=rd.RATE,
            label="两年期利率63日变化",
            subscore=5 + float(z[0]),
            coefficient=COEFFICIENTS[rd.RATE],
            inputs=[_endpoint(inputs, days, mapped, index), _endpoint(inputs, days, mapped, index - 63)],
            mapping="原固定收益系数×标准化利率下降；再进入共同S形换算",
            reference={
                "window_sessions": 63,
                "raw_feature": float(row.RATE2_D63),
                "center": float(rd.CENTER[0]),
                "scale": float(rd.SCALE[0]),
                "return_coefficient": float(rd.BETA[0]),
            },
        ),
        dict(
            id=rd.DD,
            label="近252日高点回撤",
            subscore=5 + float(z[1]),
            coefficient=COEFFICIENTS[rd.DD],
            inputs=[
                dict(
                    series_id="adj_close",
                    label="QQQM自身复权收盘价",
                    value=float(price.iloc[index]),
                    unit="USD/份",
                    observation_date=target,
                    adopted_session=target,
                )
            ],
            mapping="原固定收益系数×标准化对数回撤；再进入共同S形换算",
            reference={
                "window_sessions": 252,
                "reference_price": peak,
                "raw_feature": float(row.DD252),
                "center": float(rd.CENTER[1]),
                "scale": float(rd.SCALE[1]),
                "return_coefficient": float(rd.BETA[1]),
            },
        ),
    ]
    linear = sum(f["coefficient"] * (f["subscore"] - 5) for f in factors)
    factors.append(
        dict(
            id=rd.MAP,
            label="共同S形换算调整（非新增因子）",
            subscore=5 + (float(row.score) - 5 - linear),
            coefficient=1.0,
            inputs=[fixed],
            mapping="5*tanh((预测收益-常态参照)/尺度)-线性换算项合计",
            reference={
                "forecast_value": float(row.prediction),
                "normal_reference": rd.NORMAL,
                "economic_gap": rd.GAP,
                "scale": rd.WIDTH,
            },
        )
    )
    factors[-1].update(
        label="共同固定映射调整（非新增因子）", mapping="固定S形及末端保序映射后的评分减去线性换算项合计"
    )
    factors[-1]["reference"]["terminal_mapping"] = WARP.copy()
    return factors


def load_admission(path):
    """Verify the approved timing report, the frozen seed and the live calculation."""
    from .bundle_implementation import verify
    from .score_promotion_report import _digest, _json, get_report

    root = path.parent.resolve()
    admission = json.loads(path.read_bytes())
    manifest = json.loads((root / "manifest.json").read_bytes())
    identity = timing_candidates.identities("QQQM")
    rid = admission["promotion_report_id"]
    if (
        admission.get("symbol") != "QQQM"
        or admission.get("model_version") != VERSION
        or admission.get("model_definition_id") != identity["model_definition_id"]
        or admission.get("input_manifest_digest") != digest(manifest)
        or admission.get("formal_promotion") is not False
        or admission.get("research_checks_passed") is not True
    ):
        raise ValueError("QQQM 时效版身份或资格不符")
    required = {
        "prefixes/DGS2.receipt.json",
        "approval.json",
        "report.json",
        "reproduction.json",
        "adaptation.json",
        "algorithm.json",
        "tracking-seed.json",
        "score-promotions.sqlite",
    }
    if (
        not required <= manifest["files"].keys()
        or not {
            PERIOD_FILE,
            "src/investment_assistant/qqqm_latest_model.py",
            "src/investment_assistant/timing_candidates.py",
        }
        <= manifest["implementation_files"].keys()
    ):
        raise ValueError("QQQM 发布包证据不全")
    verify(root, manifest, identity["model_definition_id"], root=ROOT)
    for k, h in manifest["files"].items():
        item = (root / k).resolve()
        if not item.is_relative_to(root) or hashlib.sha256(item.read_bytes()).hexdigest() != h:
            raise ValueError("QQQM 发布包指纹不符")

    def read(name):
        return json.loads((root / (name + ".json")).read_bytes())

    report = read("report")
    approved = get_report(root / "score-promotions.sqlite", rid)
    if (
        not approved
        or approved["approval"] != read("approval")
        or approved["decision"] != "timing_eligible"
        or _digest(_json(report)) != rid
        or any(report.get(k) != v for k, v in identity.items())
        or read("algorithm") != algorithm_definition()
        or report["timing_policy"]["stage"] != "released_observation"
    ):
        raise ValueError("QQQM 未绑定同版时效批准")
    for key in ("reproduction", "adaptation"):
        proof = read(key)
        if (
            proof["status"] != "passed"
            or proof["report_id"] != rid
            or proof["model_definition_id"] != identity["model_definition_id"]
            or proof["native"] != report["rows"]
            or proof["native"] <= 0
            or proof["subject"] != "QQQM"
        ):
            raise ValueError("QQQM 时效复算或适配证据不符")
    return admission

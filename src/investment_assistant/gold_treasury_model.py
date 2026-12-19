"""518850 Treasury exp1. The training origins are rebuilt, not the incumbent's features."""

from datetime import UTC, datetime
from functools import lru_cache
import gzip
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import gold_treasury as rates, gold_treasury_qualification as quality, gold_v18_model as v18
from .feature_timing import instant
from .gold_pit_features import _clock
from .pipeline import digest
from .score_promotion_research import write_new
from .storage import connection
from .x0599_sources import X0599Inputs

SYMBOL = "518850"
VERSION = "518850-V18-ECB-J4-TREASURY-exp1"
STAGE = v18.STAGE
HISTORY_START = v18.HISTORY_START
TRACKING_START = v18.TRACKING_START
SCORE_HISTORY_START = v18.SCORE_HISTORY_START
SEED_EXCLUDE_LATEST = True
COEFFICIENTS = v18.COEFFICIENTS
DEPENDENCIES = v18.DEPENDENCIES
SCORING_DEPENDENCIES = v18.SCORING_DEPENDENCIES
CODE_DEPENDENCIES = [
    *v18.CODE_DEPENDENCIES,
    "gold_treasury_model.py",
    "personal_gold.py",
    "gold_treasury.py",
    "gold_treasury_qualification.py",
    "treasury_real_yield.py",
    "gold_pit_features.py",
    "feature_timing.py",
]
STATE = Path(__file__).resolve().parents[2] / "config/gold-treasury-exp1-state.json.gz"
STATE_SHA = "df679f3881c1ff88ac8c870738ffa54b5289fc4e3da25ee047eed65fa2ef0864"
raw_scores = v18.raw_scores


@lru_cache(maxsize=1)
def _load(raw):
    if hashlib.sha256(raw).hexdigest() != STATE_SHA:
        raise ValueError("财政部版本的训练样本或得分路径已变化")
    state = json.loads(gzip.decompress(raw))
    if (
        state["model"]["version"] != VERSION
        or state["model"]["algorithm_definition_id"] != digest(state["algorithm"])
        or state["algorithm"]["incumbent_state"] != v18.STATE_SHA
    ):
        raise ValueError("黄金算法、现金或训练起点的身份不同")
    return state


def bundle():
    return _load(STATE.read_bytes())


def definition():
    return bundle()["model"].copy()


def _origins(primary, target, decision, *, verify=False):
    """Pre-installation training is disjoint from live monthly observations."""
    from .personal_gold import origins
    from .x0599_runtime import model_path

    days = v18.origin_days(target)
    with connection(model_path(Path(primary), SYMBOL), readonly=True) as c:
        out = origins(c, target, decision)
        for day in days:
            if day in out:
                continue
            rows = c.execute(
                """SELECT r.payload,s.payload FROM score_records r
                JOIN score_snapshots s ON s.id=r.snapshot_id WHERE r.record_kind='original'
                AND r.model_version=? AND r.date=?""",
                (VERSION, day),
            ).fetchall()
            if len(rows) != 1:
                raise ValueError(f"黄金月末 {day} 缺少唯一的同版本原始评分")
            record, snap = map(json.loads, rows[0])
            if (
                digest(snap) != record["input_snapshot_id"]
                or record["model_definition_id"] != digest(definition())
                or snap["requested_target"] != day
                or snap["kind"] != "current_capture"
            ):
                raise ValueError("黄金月末原分或绑定快照身份不符")
            fields = {k: snap["series"][k] for k in rates.FIELDS}
            if verify and fields != rates.source_fields(primary, day, fields["DFII10"]["decision_at"]):
                raise ValueError("黄金月末原件无法复核")
            out[day] = fields
    return out


def attach(base, primary, at, *, reference=None):
    day = base["requested_target"]
    if base["kind"] != "current_capture" or base["prices"][-1]["date"] != day or set(base["series"]) != {"cash"}:
        raise ValueError("黄金需要当期自身收盘价与现金参考")
    # A deep check re-reads today's prices but selects the macro original as of the score.
    decision = instant(reference["collected_at"]) if reference is not None else instant(at)
    frozen = quality.freeze(primary, day, decision)
    snap = {
        **base,
        **frozen,
        "series": {**base["series"], **frozen["series"]},
        "price_capture_path": base.get("capture_path"),
        "treasury_origins": _origins(primary, day, decision),
        "collection_freshness": {k: {"collection_status": "current"} for k in rates.FIELDS},
    }
    snap.pop("capture_path", None)
    if reference is not None:
        snap.update(kind="controlled", quality_decision=decision.isoformat(), collected_at=instant(at).isoformat())
    return snap


class TreasuryInputs(X0599Inputs):
    def __init__(self, cache, *, primary, **kwargs):
        super().__init__(
            cache,
            symbol=SYMBOL,
            history_start=HISTORY_START,
            cash_start="2020-01-01",
            required_series={"cash"},
            **kwargs,
        )
        self.primary = Path(primary).resolve()

    def _capture(self, target, reference):
        prices = super().fetch(target)
        snap = attach(prices, self.primary, datetime.now(UTC), reference=reference)
        file = self.cache / (digest(snap) + ".json")
        write_new(file, {"snapshot": snap})
        self.snapshot = dict(snap, capture_path=str(file))
        return self.snapshot

    def fetch(self, target):
        _clock(target, datetime.now(UTC))
        return self._capture(target, None)

    def reread(self, target, snapshot):
        return self._capture(target, snapshot)


def estimate(snapshot, target):
    data = bundle()
    spec = data["algorithm"]
    cols = spec["feature_set"]["columns"]
    proxy = dict(
        v18.proxy_cohort(), features=pd.DataFrame.from_dict(data["proxy_origins"], orient="index", columns=cols)
    )
    tech = v18.technical(snapshot)
    current = {k: snapshot["series"][k] for k in rates.FIELDS}
    if any(v["target"] != target for v in current.values()):
        raise ValueError("黄金宏观输入与评分日期不符")
    features = pd.DataFrame.from_dict(data["native_origins"], orient="index", columns=cols)
    past = snapshot["treasury_origins"]
    if set(past) != set(v18.origin_days(target)):
        raise ValueError("黄金月末训练起点不完整")
    for day, fields in sorted(past.items()):
        if any(v["target"] != day for v in fields.values()):
            raise ValueError("黄金训练输入日期不符")
        features.loc[day] = v18.feature_row(tech, day, fields)
    path = v18.native_path(snapshot, target)
    if list(features.index) != list(path["decision_dates"]):
        raise ValueError("黄金月末训练日期与标签不一致")
    native = dict(id="native", subject=SYMBOL, path_inputs=path, labels=v18.holding_labels(path, 12), features=features)
    query = pd.DataFrame([v18.feature_row(tech, target, current)], index=[target], columns=cols)
    if not np.isfinite(query.values).all():
        raise ValueError("黄金特征窗口不完整")
    scores, audit, _, _ = v18.generate(
        query,
        [proxy, native],
        {spec["id"]: spec["parameters"]},
        {"interaction": spec["feature_set"]},
        {"update": spec["policy"]},
    )
    return float(scores.iat[0, 0]), audit.iloc[0]


def frames(snapshot):
    target = snapshot["prices"][-1]["date"]
    data = bundle()
    scores = pd.Series({**data["historical_scores"], **data["extension"]}, dtype=float).loc[:target]
    if target > data["through"] and snapshot.get("series", {}).get("DFII10", {}).get("target") == target:
        scores.loc[target] = estimate(snapshot, target)[0]
    scores.index = pd.DatetimeIndex(scores.index)
    return scores.to_frame("v18_return_risk")


def raw_usage(item, target):
    if item.get("object") not in rates.FIELDS:
        return v18.raw_usage(item, target)
    return dict(
        source_date=item["observation_date"],
        latest_date=target,
        lag_sessions=int(item["object"] == rates.FIELDS[2]),
        carry_sessions=0,
    )


def validate_snapshot(snapshot, target, now):
    if snapshot.get("requested_target") != target or set(snapshot["series"]) != {"cash", *rates.FIELDS}:
        raise ValueError("黄金当日必需特征或目标不符")
    at = instant(snapshot["collected_at"])
    decision = at
    if "quality_decision" in snapshot:
        if snapshot["kind"] != "controlled":
            raise ValueError("线上不得覆盖真实推理时点")
        decision = instant(snapshot["quality_decision"])
    if decision > at or at > now:
        raise ValueError("黄金采集或复核时间在未来")
    price_at = snapshot.get("price_capture", {}).get("latest_response_at")
    if price_at and instant(price_at) > at:
        raise ValueError("黄金行情在冻结后才收到")
    v18.gold_model.validate_snapshot({**snapshot, "series": {"cash": snapshot["series"]["cash"]}}, target, at)
    primary = Path(snapshot["gold_primary"])
    current = {k: snapshot["series"][k] for k in rates.FIELDS}
    if current != rates.source_fields(primary, target, decision) or snapshot["treasury_origins"] != _origins(
        primary, target, decision, verify=True
    ):
        raise ValueError("黄金实收原件或训练起点不一致")
    calculate(snapshot, target)
    return digest(definition())


def calculate(snapshot, target):
    score, audit = estimate(snapshot, target)
    row = snapshot["prices"][-1]
    if row["date"] != target:
        raise ValueError("黄金当前收盘价不属于评分日")
    inputs = [
        dict(
            series_id="adj_close",
            label=DEPENDENCIES["price"],
            value=row["adj_close"],
            unit="CNY/份",
            observation_date=target,
            adopted_session=target,
            lag_sessions=0,
            carry_sessions=0,
        )
    ]
    for key in rates.FIELDS:
        item = snapshot["series"][key]
        use = raw_usage(item, target)
        inputs.append(
            dict(
                series_id=key,
                label=DEPENDENCIES[key],
                value=item["value"],
                unit=item["unit"],
                observation_date=use["source_date"],
                adopted_session=target,
                lag_sessions=use["lag_sessions"],
                carry_sessions=use["carry_sessions"],
            )
        )
    details = {
        k: float(audit[k])
        for k in ("predicted_return", "reference_return", "predicted_drawdown", "reference_drawdown", "stress_gap")
    }
    details.update(
        mature_cases=int(audit["n"]),
        unfinished_cases=int(audit["active_pool_n"]),
        latest_maturity=audit["latest_exit"],
        fit_id=audit["fit_id"],
    )
    return [
        dict(
            id="v18_return_risk",
            label="黄金一年期收益与回撤综合评分",
            subscore=score,
            coefficient=1.0,
            provenance_kind="final_model_output",
            inputs=inputs,
            reference=details,
            mapping="按已到期历史案例估算超现金收益与回撤，纳入尚未到期案例的回撤压力，再将净吸引力换算为 0 到 10 分。",
        )
    ]

"""Independent evidence checks shared by v4 research, report creation and release replay."""

import json
from datetime import datetime, UTC
from pathlib import Path

import numpy as np
import pandas as pd

from .market_clock import session_close_at


def check_trial(rows, study, stage):
    """Compare the actual pre-mapping prediction, or a fixed calibration's final score."""
    ref = study.get("_trial_path")
    if not ref or stage != ("mapped" if study["upgrade_mode"] == "mapping" else "algorithm"):
        return
    from .score_promotion_research import checked

    sealed = pd.read_csv(checked(Path.cwd(), ref), index_col="date", float_precision="round_trip")
    current = pd.DataFrame(rows).set_index("date")["score"].replace("", np.nan).astype(float)
    if "trial" not in sealed or not sealed.index.is_unique or not sealed.index.is_monotonic_increasing:
        raise ValueError("实验日线缺少唯一、有序的原生评分")
    window = study["evaluation_window"]
    expected = sealed.loc[window["start"] : window["end"], "trial"].astype(float)
    if (
        not expected.index.equals(current.index)
        or not np.allclose(expected, current, equal_nan=True, atol=1e-10, rtol=0)
        or not expected.rank().equals(current.rank())
    ):
        raise ValueError("实验与正式评价的交易日、原分、排序或并列不同")


def observation(base, source, study, primary, native):
    from .factor_production import _active_route
    from .score_promotion_research import checked, read, reference
    from .pipeline import digest
    from .storage import connection

    if isinstance(source, str):
        if source not in {"尚无前瞻记录", "无", "尚无", "0个月", "尚无实际观察", "无实际留存"}:
            raise ValueError("请提供实际观察原件或明确填写尚无前瞻记录")
        return source
    if not isinstance(source, dict) or source.get("sha256") == native["sha256"]:
        raise ValueError("历史回测不能作为实际观察")
    path = checked(base, source)
    if path.suffix.lower() != ".json":
        raise ValueError("实收证据需要原分记录清单")
    doc = read(path)
    keys = ("asset", "model_version", "model_definition_id")
    if not isinstance(doc, dict) or any(doc.get(k) != study[k] for k in keys):
        raise ValueError("实收证据身份不符")
    records = doc.get("records")
    if not isinstance(records, list) or not records:
        raise ValueError("实收证据缺少记录")
    days = set()
    for item in records:
        day = item["date"]
        at = session_close_at(day, study["market"])
        if not at or at > datetime.now(UTC) or day in days:
            raise ValueError("实收交易日错误")
        route = _active_route(primary, study["asset"], at)
        if not route or any(route[k] != study[k] for k in keys[1:]):
            raise ValueError("缺少当日同版实际部署")
        with connection(Path(route["path"]), readonly=True) as conn:
            row = conn.execute(
                """SELECT r.payload, r.snapshot_id, s.payload, r.observed_at, s.collected_at FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id
                WHERE r.id=? AND r.date=? AND r.symbol=? AND r.model_version=? AND r.record_kind='original'""",
                (item["record_id"], day, study["asset"], study["model_version"]),
            ).fetchone()
        result = json.loads(row[0]) if row else {}
        if (
            not row
            or result.get("record_id") != item["record_id"]
            or result.get("record_kind") != "original"
            or digest({k: v for k, v in result.items() if k != "record_id"}) != item["record_id"]
            or result.get("input_snapshot_id") != row[1]
            or digest(json.loads(row[2])) != row[1]
            or not datetime.fromisoformat(row[4]) <= datetime.fromisoformat(row[3]) <= datetime.now(UTC)
            or result.get("date") != day
            or result.get("symbol") != study["asset"]
            or any(result.get(k) != study[k] for k in keys[1:])
            or result.get("score") is None
        ):
            raise ValueError("缺少同版原始评分和快照")
        days.add(day)
    return dict(**reference(path), detail=f"已核验 {len(days)} 个交易日的原始量化评分，{min(days)} 至 {max(days)}。")

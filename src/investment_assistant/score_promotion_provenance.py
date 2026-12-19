"""Match each scored session to the frozen inputs and their historical release times."""

from __future__ import annotations

import csv
import math
from datetime import date, datetime

from .market_clock import session_close_at


def _observations(path, manifest, subject, *, permit_rates=False):
    from .score_promotion_research import checked, read

    archive = read(checked(path.parent, manifest["observations"]))
    if archive.get("schema_version") != "score-factor-observations-v1" or archive.get("subject") != subject:
        raise ValueError("缺少同一标的的历史因子观察原件")
    by_id = {}
    for record in archive["observations"]:
        key = record.get("id")
        if not isinstance(key, str) or not key or key in by_id:
            raise ValueError("历史因子观察编号缺失或重复")
        if type(record.get("value")) not in (float, int) or not math.isfinite(record["value"]):
            raise ValueError("历史因子值缺失或非有限数")
        try:
            day = date.fromisoformat(record["observation_date"])
            available = datetime.fromisoformat(record["source_available_at"])
            field = tuple(record[k] for k in ("field", "source", "source_version"))
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("历史因子缺少观察日、实际可用时间或来源版本") from exc
        if record.get("estimated") or record.get("mode") == "latest_revised" or record.get("availability_basis") == "inferred":
            if not (permit_rates and field[0] in ("DFII10", "DFII10_chg60") and field[1] == "us-treasury"):
                raise ValueError("推定时间或最新修订研究结果不能作为正式时点证据")
        if available.utcoffset() is None or not all(isinstance(x, str) and x for x in field):
            raise ValueError("历史因子可用时间须有时区，来源版本须完整")
        by_id[key] = (field, day, available)
    return by_id


def verify_daily_factors(path, rows, study, *, stage):
    """Verify field, vintage, cutoff and stage score. A manifest is not a numerical model replay."""
    from .market_notifications import score_deadline
    from .score_promotion_research import read

    manifest = read(path)
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != "score-daily-factor-evidence-v1"
        or manifest.get("subject") != study["asset"]
        or any(
            manifest.get(k) != study[k]
            for k in ("market", "model_version", "model_definition_id", "algorithm_definition_id")
        )
    ):
        raise ValueError("需要同一标的、算法和模型版本的逐日因子证据")
    if stage not in ("algorithm", "mapped"):
        raise ValueError("未知逐日评分阶段")
    clock = study.get("signal_clock", "session_close")
    if clock not in ("session_close", "session_brief", "first_ready"):
        raise ValueError("研究预登记未指定受支持的交易日信号时点")
    if any(x.get("mode") == "latest_revised" or x.get("estimated") for x in (study, manifest)):
        raise ValueError("诊断研究不能用作正式晋升证据")
    permit_rates = False
    if "exception_review" in study:
        from .gold_treasury_consent import historical_rates

        permit_rates = historical_rates(study, path)
    observed = _observations(path, manifest, study["asset"], permit_rates=permit_rates)
    declared = {(f["field"], f["source"], f["source_version"]): f["role"] for f in study["factor_inputs"]}
    required = {field for field, role in declared.items() if role == "required"}
    by_date = {}
    for row in manifest["days"]:
        if row["date"] in by_date:
            raise ValueError("逐日因子证据日期重复")
        by_date[row["date"]] = row
    for row in rows:
        day = row["date"]
        evidence = by_date.pop(day, None)
        score = row["score"]
        if score is None or score == "":
            if evidence is not None and (evidence.get(stage + "_score") is not None or evidence.get("inputs")):
                raise ValueError(f"{day} 缺分状态与该阶段证据不一致")
            continue
        if evidence is None:
            raise ValueError(f"{day} 缺少当日评分的因子证据")
        frozen = evidence.get(stage + "_score")
        if type(frozen) not in (int, float) or not math.isfinite(frozen) or frozen != float(score):
            raise ValueError(f"{day} 评分与该阶段的冻结值不同")
        inputs = evidence.get("inputs")
        if not isinstance(inputs, list) or not inputs or len(set(inputs)) != len(inputs):
            raise ValueError(f"{day} 实取因子编号缺失或重复")
        cutoff = (
            session_close_at(day, study["market"])
            if clock == "session_close"
            else score_deadline(study["market"], day)
        )
        if clock == "first_ready":
            close = session_close_at(day, study["market"])
            decision = datetime.fromisoformat(evidence.get("decision_at") or "")
            if permit_rates:
                # The counterfactual study evaluates the reviewed 17:00–19:30 policy.
                # Its decision need not have been on time for the retired 18:00 brief.
                from .gold_pit_features import _clock

                cutoff = _clock(day, decision)
            if decision.utcoffset() is None or close is None or not close <= decision <= cutoff:
                raise ValueError("实际冻结时点不在允许班次")
            cutoff = decision
        session = date.fromisoformat(day)
        used = set()
        readings = set()
        for key in inputs:
            if key not in observed:
                raise ValueError(f"{day} 缺少因子观察原件")
            field, observed_day, available = observed[key]
            if field not in declared or (field, observed_day) in readings:
                raise ValueError(f"{day} 历史实取字段超出登记或同一观察日重复取值")
            if cutoff is None or observed_day > session or available > cutoff:
                raise ValueError(f"{day} 使用了信号截止后才可取得的历史因子")
            readings.add((field, observed_day))
            used.add(field)
        if not required <= used:
            raise ValueError(f"{day} 缺少登记的必需因子")
    if by_date:
        raise ValueError("逐日因子证据含评价窗口以外的日期")


def _market_values(path, columns):
    if path.suffix == ".csv":
        with path.open(newline="") as stream:
            for row in csv.DictReader(stream):
                yield row["date"], tuple(float(row[c]) for c in columns)
    elif path.suffix == ".npz":
        import numpy as np

        names = {"open": "opens", "close": "closes", "cash_factor": "cash_daily_factor"}
        with np.load(path, allow_pickle=False) as archive:
            for day, *values in zip(archive["dates"], *(archive[names[c]] for c in columns), strict=True):
                yield str(day), tuple(float(v) for v in values)
    else:
        raise ValueError("自身复权行情与现金的原始数据须为冻结的 CSV 或 ResearchInputs NPZ")


def verify_daily_market(prices_path, cash_path, rows, study, *, score_path):
    from .asset_catalog import ASSETS
    from .score_promotion_research import checked, read

    asset = next((a for a in ASSETS if a["symbol"] == study["asset"]), None)
    if asset is None or asset["market"] != study["market"]:
        raise ValueError("冻结行情主体与标的市场登记不符")
    if any(r["date"] < asset["history_start"] for r in rows):
        raise ValueError(f"{study['asset']} 自身交易历史始于 {asset['history_start']}，此前行情不能用于正式晋升")
    for kind, path, columns in (
        ("adjusted_prices", prices_path, ("open", "close")),
        ("cash", cash_path, ("cash_factor",)),
    ):
        source = read(path)
        if (
            not isinstance(source, dict)
            or source.get("schema_version") != "score-native-market-evidence-v1"
            or source.get("kind") != kind
            or source.get("subject") != study["asset"]
            or source.get("currency") != asset["currency"]
            or source.get("market") != asset["market"]
            or any(not isinstance(source.get(k), str) or not source[k].strip() for k in ("source", "source_version"))
            or (kind == "adjusted_prices" and source.get("price_basis") != "split_dividend_adjusted")
        ):
            raise ValueError(f"{kind} 原件缺少标的、币种、来源版本或复权口径")
        data = checked(path.parent, source["data"])
        if data.samefile(score_path):
            raise ValueError("候选日分表不能同时充当原始行情或现金")
        expected = {r["date"]: tuple(float(r[c]) for c in columns) for r in rows}
        seen = set()
        for day, values in _market_values(data, columns):
            if day not in expected:
                continue
            if day in seen or any(not math.isfinite(v) or v <= 0 for v in values) or values != expected[day]:
                raise ValueError(f"{day} {kind} 与同日冻结原件不同或重复")
            seen.add(day)
        if seen != expected.keys():
            raise ValueError(f"{kind} 冻结原件缺少评价窗口内的交易日")

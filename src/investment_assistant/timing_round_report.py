"""Rebuild the December timing comparison from frozen daily rows, versions and receipt clocks."""

import gzip
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import score_promotion_metrics as metrics
from .factor_catalog import fingerprint
from .feature_timing import instant
from .market_clock import session_close_at
from .market_notifications import score_deadline
from .pipeline import digest
from .score_promotion_report import CONTRACTS, STANDARD
from .score_promotion_research import quality_checks, strategy_execution, strategy_replay
from .score_release_workflow import check_ref, ref
from .score_timing_research import strategy
from .score_timing_review import POLICY, RULE, evaluate
from .timing_candidates import CLOCKS, INPUTS, definition, identities


def require(test, reason):
    if not test:
        raise ValueError(reason)


def read(item):
    p = check_ref(item)
    return json.loads(gzip.decompress(p.read_bytes()) if p.suffix == ".gz" else p.read_bytes())


def validate_rules(plan, prior):
    a = plan["asset"]
    grants = plan["grants"]
    catalog = read(plan["catalog"])["versions"][-1]
    fields = plan["factor_inputs"]
    old = {(q["field"], q["source"]): q for q in prior["inputs"]}
    require(
        grants["version"] == catalog["id"] and grants["asset"] == a and grants["use"] == "量化评分",
        "候选目录或用途有变化",
    )
    require(
        len(plan["rules"]) == len(old) == len(fields) and len(set(q["key"] for q in plan["rules"])) == len(old),
        "候选用途不完整",
    )
    source = check_ref(plan["catalog"]).parent

    def part(key):
        f = catalog["files"][key]
        return read(dict(path=str(source / f["path"]), sha256=f["sha256"]))

    table = {q["key"]: q for q in part("qualifications")}
    policies = part("feature_timing")
    expected = []
    for rule in plan["rules"]:
        q = old.pop((rule["field"], rule["source"]))
        key = rule["key"]
        require(rule == {**table[key], "availability_policy": policies[key]}, "候选规则与隔离目录不同")
        proof = part("timing_" + key)
        require(
            proof["prior_qualification"] == q["key"]
            and proof["receipt"] == plan["live"]
            and proof["policy"] == policies[key],
            "时效规则缺少对应原件",
        )
        require(
            (rule["model"], rule["definition_id"], rule["asset"], rule["use"])
            == (plan["model_version"], plan["model_definition_id"], a, "量化评分"),
            "不同候选定义",
        )
        computed = q["source"] == "模型计算"
        version = plan["model_version"] if computed else q["source_version"]
        expected_policy = dict(
            q["availability_policy"],
            source_version=version,
            period_rule=CLOCKS[a],
            effective_from=catalog["effective_from"],
        )
        if not computed and q["field"] in INPUTS[a]:
            expected_policy.update(
                join_method="same_session" if a == "563020" else "asof", lag_basis=None, lag_sessions=0
            )
            if a == "563020":
                expected_policy.update(max_staleness=0)
            if a == "159209" and q["field"] in ("cd1y", "cn1y"):
                expected_policy.update(max_staleness=7)
        require(
            policies[key] == expected_policy and rule["source_version"] == version and q["unit"] == rule["unit"],
            "只能改变已登记的可见期次",
        )
        expected.append(
            dict(
                field=q["field"],
                source=q["source"],
                source_version=version,
                role="required",
                qualification_id=key,
                rule_sha256=fingerprint(rule),
            )
        )
    require(
        grants["fields"] == expected
        and fields == [{k: v for k, v in f.items() if k != "rule_sha256"} for f in expected],
        "L2指纹不同",
    )


def panel(plan):
    from .timing_candidates import compare_scores

    a = plan["asset"]
    market = "US" if a in ("QQQM", "BRK-B") else "CN"
    info = identities(a)
    require(
        all(plan[k] == v for k, v in info.items())
        and plan["market"] == market
        and plan["policy"] == POLICY
        and plan["limits"] == RULE,
        "候选身份或容差变化",
    )
    freeze = read(plan["freeze"])
    require(
        freeze[a]["live"] == plan["live"]
        and freeze[a]["prior"] == plan["prior"]
        and freeze[a]["last"] == info["prior_version"],
        "冻结基线不同",
    )
    check_ref(plan["code"])
    check_ref(plan["scope"])
    prior = read(plan["prior"])
    require(all(prior[k] == info[k] for k in ("asset", "prior_version", "prior_definition_id")), "原版路由不同")
    validate_rules(plan, prior)
    if a == "QQQM":
        for f in plan["fit_inputs"]:
            check_ref(f)
        require(
            plan["fit_check"] == prior["availability"]["fit_check"]
            and plan["fit_check"]["n"] == 60
            and plan["fit_check"]["max_error"] < 1e-12
            and prior["availability"]["parameters"] == definition(a)["mapping"]["prediction"],
            "训练参数或成熟期次变化",
        )
    snap = read(plan["snapshot"])
    require(instant(snap.get("collected_at") or snap["captured_at"]) <= instant(freeze["time"]), "冻结晚于登记")
    records = read(plan["live"])
    actual = {}
    for item in records:
        day = item["day"]
        r = item["original"]
        stamp = instant(item["at"])
        require(
            day not in actual
            and r["date"] == day
            and r["symbol"] == a
            and item["sha256"] == digest(item["snapshot"]) == r["input_snapshot_id"]
            and r["model_version"] == info["prior_version"]
            and r["model_definition_id"] == info["prior_definition_id"]
            and session_close_at(day, market) <= stamp <= score_deadline(market, day)
            and stamp <= instant(freeze["time"]),
            "原分、快照或实际收件时点不符",
        )
        actual[day] = item
    require(len(records) == freeze[a]["count"] > 0, "缺少班次内收件")
    frame = pd.read_csv(check_ref(prior["score_file"]), float_precision="round_trip")
    frame = frame.loc[frame.date >= prior["paired"]["start"]].reset_index(drop=True)
    require(
        frame.date.iloc[-1] == plan["as_of"] == prior["paired"]["end"] and len(frame) == prior["paired"]["rows"],
        "原生样本边界不同",
    )
    if a == "BRK-B":
        from .disclosure_clock import compare

        old, new, choices = compare(
            snap, frame.date.tolist(), actual, read(plan["submission_clock"]), plan["exclusion"]
        )
    else:
        old, new, choices = compare_scores(a, snap, frame.date.tolist(), plan["rules"], freeze["time"], actual)
    require(np.array_equal(old.to_numpy(), frame.revised.to_numpy()) and np.isfinite(old).all(), "原版重算不一致")
    diff = frame.loc[(frame.exp - new.to_numpy()).abs() > 1e-12, "date"].tolist()
    frame["exp"] = new.to_numpy()
    return (
        frame,
        choices,
        dict(
            archived_receipts=len(actual),
            observed_sessions=int((choices.basis == "received").sum()),
            assumed_sessions=int((choices.basis != "received").sum()),
            changed_from_initial_research=diff,
            missing=frame.loc[frame.exp.isna(), "date"].tolist(),
        ),
    )


def build_report(path):
    plan = json.loads(Path(path).read_bytes())
    reg = read(plan["registration"])
    a = reg["asset"]
    frame, choices, arrival = panel(reg)
    market = reg["market"]
    native = frame[["date", "open", "close", "cash_factor", "exp"]].rename(columns={"exp": "score"})
    require(native.equals(pd.read_csv(check_ref(plan["native"]), float_precision="round_trip")), "候选逐日分数不符")
    require(choices.to_csv(index=False).encode() == check_ref(plan["choices"]).read_bytes(), "时点明细与原件复算不符")
    prior = dict(zip(frame.date, frame.revised, strict=True))
    pair = metrics.evaluate_replacement(native, prior, market=market, mode="ranking", target="advantage")
    account = strategy_replay(native, market, prior)
    study = dict(
        rows=len(frame), timing_only=dict(comparison=pair), strategy=strategy(frame, market), strategy_replay=account
    )
    for k in ("revised", "exp"):
        study[k] = dict(
            valid=int(frame[k].count()),
            quality=metrics.evaluate_daily_promotion(frame.assign(score=frame[k]), market=market),
        )
    checks = evaluate(study)
    stage = "released_observation" if market == "US" else "research_observation_unqualified"
    code = [
        "timing_round_report.py",
        "timing_candidates.py",
        "score_timing_review.py",
        "score_timing_promotion.py",
        "score_timing_research.py",
        "score_promotion_metrics.py",
        "feature_timing.py",
        "score_promotion_research.py",
        "replay.py",
        "score_promotion_report.py",
        "fixed_score_warp.py",
    ]
    code += {
        "BRK-B": ["brkb_x_model.py", "brkb_calibrated_model.py", "disclosure_clock.py", "fixed_score_shape.py"],
        "563020": ["sg041_model.py", "sg041_center45_model.py"],
        "159209": ["dividend_quality_model.py"],
        "QQQM": ["qqqm_rd_model.py", "qqqm_calibrated_model.py"],
    }[a]
    return dict(
        **identities(a),
        standard_id=STANDARD,
        upgrade_mode="timing",
        report_kind="formal_candidate",
        market=market,
        as_of=reg["as_of"],
        strategy_scope="score_only",
        strategy_validation=dict(status="unverified", detail="策略不变，不申请独立策略晋升。"),
        timing_policy=dict(
            id=POLICY,
            rules=RULE,
            markdown=(CONTRACTS / (POLICY + ".md")).read_text(),
            stage=stage,
            scope="same_qualification_only",
            seen_before_registration=True,
            historical_availability="received_or_inferred",
            live_receipts_required=True,
        ),
        implementation={k: ref(Path(__file__).with_name(k))["sha256"] for k in code},
        factor_qualification=reg["grants"],
        factor_inputs=reg["factor_inputs"],
        source_plan=ref(path),
        availability=arrival,
        sources=dict(
            native_backtest=dict(**plan["native"], subject=a, detail="完整原生期次，推定时间单列。"),
            index_backtest="原训练使用代理数据，保持原系数。" if a == "QQQM" else "保持既有算法，仅比较标的自身表现。",
            live_observation=dict(**reg["live"], detail="真实收件复核，未将回放当作实盘。"),
        ),
        checks=checks,
        absolute_checks=quality_checks(study["exp"]["quality"]),
        metrics=study["exp"]["quality"],
        prior_metrics=study["revised"]["quality"],
        replacement=pair,
        strategy_replay=account,
        strategy_execution=strategy_execution(market),
        cost_comparison=study["strategy"],
        changed=int(((frame.exp - frame.revised).abs() > 1e-12).sum()),
        rows=len(frame),
    )

import csv
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest
from factor_evidence_fixture import make_native_sources

from investment_assistant import score_promotion_research as research
from investment_assistant.factor_catalog import eligible_fields
from investment_assistant.market_clock import sessions
from investment_assistant.pipeline import digest


def put(path, data):
    path.write_text(json.dumps(data))
    return research.reference(path)


def sample_plan(tmp_path):
    asset = "BRK-B"
    grant = next(iter(eligible_fields(datetime.now(UTC), asset, "量化评分")))
    definition = {"symbol": asset, "version": "research-test", "factor": grant["key"]}
    fields = [
        {
            **{k: grant[k] for k in ("field", "source", "source_version")},
            "qualification_id": grant["key"],
            "role": "required",
        }
    ]
    study = dict(
        standard_id=research.STANDARD,
        asset=asset,
        market="US",
        asset_type="equity",
        model_version="research-test",
        model_definition_id=digest(definition),
        algorithm_definition_id=digest(definition),
        algorithm_definition=put(tmp_path / "algorithm.json", definition),
        evaluation_window={"start": "2019-01-02", "end": "2021-12-31"},
        purpose="排序",
        selection_rule="单一候选",
        stop_rule="预算结束",
        candidate_budget=1,
        factor_inputs=fields,
        upgrade_mode="initial",
        model_definition=put(tmp_path / "definition.json", definition),
    )
    study["native_sources"] = make_native_sources(tmp_path / "inputs", study, sample_rows(study))
    return study


def test_registration_checks_real_factor_library_before_formal_research(tmp_path):
    plan = sample_plan(tmp_path)
    source = tmp_path / "plan.json"
    put(source, plan)
    receipt = research.register(source, tmp_path / "frozen")
    assert receipt == research.register(source, tmp_path / "frozen")
    reg = research.read(receipt["path"])
    assert reg["factor_qualification"]["fields"][0]["qualification_id"] == plan["factor_inputs"][0]["qualification_id"]
    plan["factor_inputs"][0]["source_version"] = "wrong"
    put(source, plan)
    with pytest.raises(ValueError):
        research.register(source, tmp_path / "another")
    with pytest.raises(ValueError):
        research.checked(tmp_path, reg["study"])


def test_holdout_cannot_cherry_pick_a_month_or_skip_a_rebalance(tmp_path):
    dates = sessions("2023-12-01", "2025-01-31", "US")
    rows = [dict(date=d, open=101, close=101, score=5.0, cash_factor=1.0) for d in dates]
    replay = research.strategy_replay(rows, "US", holdout={"start": "2024-01-01", "end": "2024-12-31"})
    assert replay["first"] == "2024-01-02" and replay["last"] == "2024-12-31"
    assert replay["accounts"]["model"] == replay["accounts"]["fixed75"]
    assert replay["status"] == "failed" and replay["sharpe_gain"]["fixed75"] == pytest.approx(0.0)
    rows[next(i for i, d in enumerate(dates) if d == "2024-01-31")]["score"] = ""
    assert research.strategy_replay(rows, "US")["status"] == "insufficient"
    study = sample_plan(tmp_path)
    study.update(strategy_scope="activate_strategy", holdout={"start": "2024-01-02", "end": "2024-12-31"})
    put(tmp_path / "plan.json", study)
    with pytest.raises(ValueError, match="完整"):
        research.register(tmp_path / "plan.json", tmp_path / "r")


def test_holdout_weighs_sharpe_and_preserves_benchmark_risk_budget(monkeypatch):
    from investment_assistant import replay

    dates = sessions("2023-12-01", "2024-12-31", "US")
    rows = [dict(date=d, open=100, close=100, score=7.0, cash_factor=1.0001) for d in dates]
    old = {d: 2.0 for d in dates}
    window = {"start": "2024-01-01", "end": "2024-12-31"}
    paths = {7: [0.005, -0.001], 5: [0.04, -0.02], 2: [0.00025, -0.00010]}

    def accounts(inputs, scores, *, friction):
        assert friction == pytest.approx(0.0005)
        excess = np.resize(paths[scores[0]], len(inputs.dates))
        return SimpleNamespace(daily_nav=np.cumprod(inputs.cash_daily_factor + excess))

    monkeypatch.setattr(replay, "replay_daily", accounts)
    check = research.strategy_replay(rows, "US", old, window)
    model, fixed, previous = (check["accounts"][k] for k in ("model", "fixed75", "old"))
    assert check["status"] == "passed"
    assert model["net_return"] < fixed["net_return"]
    assert previous["max_drawdown"] < model["max_drawdown"] <= check["drawdown_limit"] == fixed["max_drawdown"]
    expected = np.resize(paths[7], len(sessions(window["start"], window["end"], "US")))
    assert model["sharpe"] == pytest.approx(expected.mean() / expected.std(ddof=1) * np.sqrt(252))
    assert check["sharpe_gain"]["old"] == pytest.approx(model["sharpe"] - previous["sharpe"])

    # The same daily draws clustered in time can breach the policy portfolio's drawdown ceiling.
    paths[7] = np.repeat(paths[7], 50)
    breached = research.strategy_replay(rows, "US", old, window)
    assert min(breached["sharpe_gain"].values()) > 0
    assert breached["status"] == "failed" and "超过固定75%风险上限" in breached["detail"]
    assert research.strategy_replay(rows, "US", old)["status"] == "passed"

    paths[7] = [0.0]
    missing = research.strategy_replay(rows, "US", old, window)
    assert missing["status"] == "insufficient"
    assert missing["accounts"]["model"]["sharpe_status"] == "zero_volatility"
    assert missing["accounts"]["model"]["sharpe"] is None and missing["sharpe_gain"]["fixed75"] is None
    assert research.strategy_replay(rows, "US", old)["status"] == "insufficient"


def test_paired_strategy_requires_every_signal_in_declared_common_calendar():
    dates = sessions("2023-12-01", "2024-08-30", "US")
    rows = [dict(date=d, open=100.0, close=101.0 + i % 2, score=7.0, cash_factor=1) for i, d in enumerate(dates)]
    start, end = "2024-01-10", "2024-07-12"
    old = {d: 4.0 for d in sessions(start, end, "US")}
    complete = research.strategy_replay(rows, "US", old)
    assert (complete["status"], complete["first"], complete["last"]) == ("passed", "2024-02-01", end)
    for day, missing in (("2024-01-31", None), ("2024-03-28", np.nan), ("2024-06-28", "")):
        old_rows = [{"date": d, "score": missing if d == day else value} for d, value in old.items()]
        parsed = research._prior_calendar(old_rows, "US", start, end)
        assert parsed[day] is None
        for value in (None, np.nan):
            result = research.strategy_replay(rows, "US", {**parsed, day: value})
            assert result["status"] == "insufficient" and day in result["detail"]
    without_day = {d: v for d, v in old.items() if d != "2024-02-06"}
    assert "交易日历不完整" in research.strategy_replay(rows, "US", without_day)["detail"]

    short = {d: v for d, v in old.items() if "2024-01-30" <= d <= "2024-02-06"}
    short_result = research.strategy_replay(rows, "US", short)
    assert short_result["status"] == "insufficient"
    assert short_result["accounts"]["model"]["sharpe_status"] == "insufficient"


def test_render_explicit_five_decisions():
    checks = {
        k: {"status": "passed", "detail": "已核验"} for k in ("rank", "value", "distribution", "strategy", "upgrade")
    }
    checks["distribution"] = {"status": "insufficient", "detail": "高档缺3个月"}
    checks["upgrade"] = {"status": "not_applicable", "detail": "首版"}
    result = research.render_report(
        {
            "asset": "A",
            "as_of": "2026-12-04",
            "model_version": "v",
            "checks": checks,
            "sources": {"live_observation": "0个月", "index_backtest": "指数", "native_backtest": "自身"},
        },
        "a" * 64,
    )
    assert "不晋升" in result and "未通过（样本不足）。高档缺3个月" in result and "不适用。首版" in result


def csv_ref(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return research.reference(path)


def sample_rows(study):
    dates = sessions(study["evaluation_window"]["start"], study["evaluation_window"]["end"], study["market"])
    scores = [3, 5, 7]
    return [
        dict(date=day, score=scores[i % 3], open=100 / (1 + 0.1 * (scores[(i - 1) % 3] - 4)), close=100, cash_factor=1)
        for i, day in enumerate(dates)
    ]


def set_prior(tmp_path, study, rows):
    old_rows = [{"date": r["date"], "score": r["score"] * 0.3 + 6} for r in rows]
    old = csv_ref(tmp_path / "old.csv", old_rows)
    identity = {
        "subject": study["asset"],
        "model_definition_id": "previous-model",
        "start": rows[0]["date"],
        "end": rows[-1]["date"],
    }
    origin = put(
        tmp_path / "old-origin.json",
        {
            **identity,
            "daily_sha256": old["sha256"],
            "score_source": put(
                tmp_path / "old-model-run.json",
                {
                    "model_version": "v1",
                    "subject": study["asset"],
                    "model_definition_id": "previous-model",
                    "source": "test-old",
                    "source_version": "test-1",
                },
            ),
            "observations": csv_ref(tmp_path / "archived-scores.csv", old_rows),
        },
    )
    study.update(
        upgrade_mode="mapping",
        target="repair",
        repair={"kind": "coverage"},
        prior_definition_id="previous-model",
        prior_version="v1",
        prior_scores={**old, **identity, "provenance": origin},
    )


def input_ref(tmp_path, study, rows, name):
    csv_file = csv_ref(tmp_path / (name + ".csv"), rows)
    identity = {"subject": study["asset"], "model_definition_id": study["model_definition_id"]}
    manifest = put(
        tmp_path / (name + "-origin.json"),
        {
            **identity,
            **study["native_sources"],
            "daily_sha256": csv_file["sha256"],
            "algorithm_definition_id": study["algorithm_definition_id"],
        },
    )
    return {**csv_file, **identity, "provenance": manifest, "kind": "native"}


def test_registered_mapping_report_and_frozen_inputs(tmp_path):
    from investment_assistant.score_promotion_metrics import evaluate_daily_promotion

    study = sample_plan(tmp_path)
    rows = sample_rows(study)
    set_prior(tmp_path, study, rows)
    put(tmp_path / "study.json", study)
    reg = research.register(tmp_path / "study.json", tmp_path / "reg")
    native = input_ref(tmp_path, study, rows, "native")
    plan = {"native": native, "as_of": rows[-1]["date"], "registration": reg, "prior_scores": study["prior_scores"]}
    algo_path = tmp_path / "algorithm-plan.json"
    put(algo_path, plan)
    stage = research.algorithm_review(algo_path)
    assert stage["passed"]
    dist = evaluate_daily_promotion(rows, market=study["market"])["distribution"]
    investigation = put(
        tmp_path / "investigation.json",
        {
            "evidence_id": dist["evidence_id"],
            "resolved_triggers": dist["triggers"],
            "evidence": "冻结三种输入",
            "conclusion": "固定映射可复算",
            "source": put(tmp_path / "reconstruction.json", {"checked": True}),
        },
    )
    final = {
        **plan,
        "algorithm_review": put(tmp_path / "stage.json", stage),
        "investigation": investigation,
        "sources": {"index_backtest": "单体示例", "live_observation": "尚无前瞻记录"},
    }
    report_path = tmp_path / "report-plan.json"
    put(report_path, final)
    report = research.build_report(report_path)
    assert report["checks"]["distribution"]["status"] == "unverified"
    proof = {
        "model_definition_id": study["model_definition_id"], "daily_sha256": native["sha256"],
        "as_of": plan["as_of"], "evidence_id": dist["evidence_id"],
        "observations": {k: {"measurement": dist[k.split("_")[0]]["peak"], "input": "固定序列",
                             "formula": "3,5,7循环"} for k in dist["triggers"]},
    }
    detail = research.read(tmp_path / "investigation.json")
    detail["source"] = put(tmp_path / "reviewed.json", proof)
    detail["decisions"] = {k: {"status": "passed", "evidence_id": dist["evidence_id"],
                               "reviewer": "test", "cause": "三种固定分数", "counterexample": "三档实数与构造一致"}
                           for k in dist["triggers"]}
    final["investigation"] = put(tmp_path / "per-trigger.json", detail)
    put(report_path, final)
    report = research.build_report(report_path)
    assert all(v["status"] == "passed" for v in report["checks"].values())
    assert report["strategy_execution_id"] == digest(research.strategy_execution("US"))

    altered = dict(final, native=input_ref(tmp_path, study, rows[10:], "cropped"))
    put(report_path, altered)
    with pytest.raises(ValueError, match="裁剪"):
        research.build_report(report_path)

    bad_source = {
        **study,
        "native_sources": {**study["native_sources"], "cash": put(tmp_path / "other.json", {"cash": 0})},
    }
    put(report_path, dict(final, native=input_ref(tmp_path, bad_source, rows, "changed")))
    with pytest.raises(ValueError, match="不同的来源"):
        research.build_report(report_path)

    replacement = csv_ref(
        tmp_path / "truncated.csv", [{"date": r["date"], "score": 6 + r["score"] * 0.3} for r in rows[2:]]
    )
    put(report_path, dict(final, prior_scores={**study["prior_scores"], **replacement}))
    with pytest.raises(ValueError, match="登记冻结"):
        research.build_report(report_path)

    # Moving the omission into the original plan must not excuse a cropped baseline.
    set_prior(tmp_path, study, rows[2:])
    cut_path = tmp_path / "cropped-prior-study.json"
    put(cut_path, study)
    with pytest.raises(ValueError, match="相同的登记窗口"):
        research.register(cut_path, tmp_path / "cropped-reg")
    set_prior(tmp_path, study, rows)
    prior = study["prior_scores"]
    derived = csv_ref(
        tmp_path / "blanked.csv",
        [{"date": r["date"], "score": "" if i == 1 else 6 + r["score"] * 0.3} for i, r in enumerate(rows)],
    )
    prior.update(derived)
    prior["provenance"] = put(
        tmp_path / "blanked-origin.json",
        {**research.read(prior["provenance"]["path"]), "daily_sha256": derived["sha256"]},
    )
    put(cut_path, study)
    with pytest.raises(ValueError, match="原始评分记录逐日一致"):
        research.register(cut_path, tmp_path / "blanked-reg")


def test_historical_strategy_holdout_binding_and_order(tmp_path):
    study = sample_plan(tmp_path)
    start, end = "2020-01-01", "2020-12-31"
    receipt = {
        "subject": study["asset"],
        "strategy_execution_id": digest(research.strategy_execution("US")),
        "model_definition_id": study["model_definition_id"],
        "start": start,
        "end": end,
        "sealed_at": "2019-01-01T00:00:00Z",
        "selection_started_at": "2019-02-01T00:00:00Z",
    }
    receipt["seal_record"] = put(
        tmp_path / "seal-event.json",
        {
            **{k: receipt[k] for k in ("subject", "model_definition_id", "strategy_execution_id", "start", "end")},
            "event": "holdout_sealed",
            "recorded_at": receipt["sealed_at"],
        },
    )
    receipt["selection_record"] = put(
        tmp_path / "selection-event.json",
        {
            **{k: receipt[k] for k in ("subject", "model_definition_id")},
            "event": "selection_started",
            "recorded_at": receipt["selection_started_at"],
            "excluded_holdout_sha256": receipt["seal_record"]["sha256"],
        },
    )

    def register(receipt_data, name):
        study.update(
            strategy_scope="activate_strategy",
            holdout={
                "start": start,
                "end": end,
                "independence_basis": "封存区间不用于训练与比较候选",
                "sealed_evidence": put(tmp_path / (name + "-seal.json"), receipt_data),
            },
        )
        put(tmp_path / (name + ".json"), study)
        return research.register(tmp_path / (name + ".json"), tmp_path / name)

    assert register(receipt, "valid")
    with pytest.raises(ValueError, match="留出记录"):
        register(dict(receipt, subject="different"), "unrelated")
    with pytest.raises(ValueError, match="选版"):
        register(dict(receipt, sealed_at="2019-03-01T00:00:00Z"), "late")
    with pytest.raises(ValueError, match="原始封存"):
        register(dict(receipt, selection_record=put(tmp_path / "unknown.json", {"event": "unrelated"})), "forged")


def test_forward_holdout_appends_only_after_registration(tmp_path, monkeypatch):
    from investment_assistant.score_promotion_metrics import evaluate_daily_promotion

    study = sample_plan(tmp_path)
    rows = sample_rows(study)
    through = "2019-11-29"
    history = [r for r in rows if r["date"] <= through]
    all_sources = study["native_sources"]
    definitions = {}
    actual = {}
    for key, original in all_sources.items():
        data = research.read(original["path"])
        definitions[key] = put(
            tmp_path / (key + "-definition.json"),
            {
                k: data[k]
                for k in ("subject", "market", "kind", "source", "source_version", "price_basis", "currency")
                if k in data
            },
        )
        actual[key] = put(
            tmp_path / (key + "-extended.json"),
            {
                **data,
                "source_definition_sha256": definitions[key]["sha256"],
            },
        )
    historical_pit = make_native_sources(tmp_path / "history", study, history)["point_in_time"]
    set_prior(tmp_path, study, history)
    study.update(
        native_sources=definitions,
        forward_extension={
            "through": through,
            "point_in_time": historical_pit,
            "algorithm": csv_ref(tmp_path / "historical-algorithm.csv", history),
            "mapped": csv_ref(tmp_path / "historical-mapped.csv", history),
        },
        strategy_scope="activate_strategy",
        prior_strategy_execution_id=digest(research.strategy_execution("US")),
        holdout={"start": "2020-01-01", "end": "2020-12-31"},
    )
    study_path = tmp_path / "plan.json"
    put(study_path, study)
    # Exercise the clock boundary with a controlled grant, independently of the real catalog's launch date.
    qualification = research.check_fields(study["asset"], "量化评分", study["factor_inputs"], datetime.now(UTC))
    monkeypatch.setattr(research, "check_fields", lambda *args: qualification)
    clock = datetime(2019, 12, 1, tzinfo=UTC)

    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock

    monkeypatch.setattr(research, "datetime", TestClock)
    reg = research.register(study_path, tmp_path / "reg")
    clock = datetime(2022, 1, 2, tzinfo=UTC)
    assert reg == research.register(study_path, tmp_path / "reg")
    old = study["prior_scores"]

    def previous(series, name):
        archive = csv_ref(tmp_path / (name + ".csv"), series)
        source = put(
            tmp_path / (name + ".json"),
            {
                **research.read(old["provenance"]["path"]),
                "end": rows[-1]["date"],
                "daily_sha256": archive["sha256"],
                "observations": csv_ref(tmp_path / (name + "-raw.csv"), series),
            },
        )
        return {**old, **archive, "end": rows[-1]["date"], "provenance": source}

    old_rows = [{"date": r["date"], "score": r["score"] * 0.3 + 6} for r in rows]
    native_study = {**study, "native_sources": actual}
    native = input_ref(tmp_path, native_study, rows, "result")
    plan = {
        "native": native,
        "as_of": rows[-1]["date"],
        "registration": reg,
        "prior_scores": previous(old_rows, "complete"),
    }
    algo_path = tmp_path / "algorithm-plan.json"
    put(algo_path, plan)
    stage = put(tmp_path / "stage.json", research.algorithm_review(algo_path))
    dist = evaluate_daily_promotion(rows, market=study["market"])["distribution"]
    final = {
        **plan,
        "algorithm_review": stage,
        "sources": {"index_backtest": "测试指数", "live_observation": "无"},
        "investigation": put(
            tmp_path / "investigation.json",
            {
                "evidence_id": dist["evidence_id"],
                "resolved_triggers": dist["triggers"],
                "evidence": "重算原始证据",
                "conclusion": "固定映射可复算",
                "source": historical_pit,
            },
        ),
    }
    report_path = tmp_path / "final.json"
    put(report_path, final)
    report = research.build_report(report_path)
    validation = report["strategy_validation"]
    assert (validation["first"], validation["last"]) == ("2020-01-02", "2020-12-31")
    assert set(validation["accounts"]) == {"old", "model", "fixed75"}
    assert validation["strategy_execution_id"] == report["strategy_execution_id"]
    assert report["checks"]["strategy"]["status"] == validation["status"] == "passed"
    put(report_path, {**final, "prior_scores": previous([{**old_rows[0], "score": 1}, *old_rows[1:]], "rewritten")})
    with pytest.raises(ValueError, match="改写了原有"):
        research.build_report(report_path)
    changed = dict(
        native_study,
        native_sources={
            **actual,
            "cash": put(
                tmp_path / "wrong-cash.json", {**research.read(actual["cash"]["path"]), "source": "unregistered"}
            ),
        },
    )
    put(report_path, {**final, "native": input_ref(tmp_path, changed, rows, "other-provider")})
    with pytest.raises(ValueError, match="登记来源定义不同"):
        research.build_report(report_path)
    damaged = [{**rows[0], "score": 1}, *rows[1:]]
    put(report_path, {**final, "native": input_ref(tmp_path, native_study, damaged, "damaged")})
    with pytest.raises(ValueError, match="已冻结的历史"):
        research.build_report(report_path)

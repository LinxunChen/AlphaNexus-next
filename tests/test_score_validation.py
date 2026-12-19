import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant import score_promotion_metrics as m
from investment_assistant.score_feature_review import draft
from investment_assistant.score_investigation import verified_review
from investment_assistant.score_promotion_research import reference
from investment_assistant.score_rolling import Recipe, blocks, diagnose, forward_selection, targets, train
from investment_assistant.score_validation import ResearchCache, compare
from investment_assistant.score_validation_study import budget, calibrator, validate_panel


@pytest.fixture(scope="module")
def market():
    idx = pd.DatetimeIndex(m.sessions("2015-01-02", "2025-12-31", "US"))
    i = np.arange(len(idx))
    prices = np.exp(4 + np.sin(i / 91) / 5 + i / 2700)
    return pd.DataFrame(
        dict(
            score=5 + 3 * np.sin(i / 32), open=prices, close=prices * 1.002, cash_factor=1.00001, feature=np.sin(i / 37)
        ),
        index=idx,
    )


@pytest.fixture(scope="module")
def mature(market):
    return targets(market)


def test_causal_prefix_no_future_label_or_full_sample_normalization(market, mature):
    start, stop = next(blocks(mature, 36, 24))
    original, receipt = train(mature, market, start, ["feature"], Recipe(horizon=24), 36, 24)
    assert receipt["months"] >= 36 and pd.Timestamp(receipt["latest_exit"]) < start
    altered = mature.copy()
    altered.loc[~(mature.exit24 < start), "y24"] = 999
    feature = market.copy()
    feature.loc[start:, "feature"] = 10000
    changed, r = train(altered, feature, start, ["feature"], Recipe(horizon=24), 36, 24)
    assert r == receipt
    pd.testing.assert_series_equal(original(market.loc[start:stop]), changed(market.loc[start:stop]))
    with pytest.raises(ValueError, match="标签"):
        train(mature, market, start, ["feature"], Recipe(horizon=24), 36, 12)
    with pytest.raises(ValueError, match="36"):
        list(blocks(mature, 35))
    with pytest.raises(ValueError, match="日历"):
        validate_panel(market.drop(market.index[12]), "US")


def test_folds_and_mask(market, mature):
    start, end = next(blocks(mature, 36))
    panel = pd.DataFrame({"control": market.score, "trial": market.score})
    assert diagnose(mature, panel, [(start, end)])["status"] == "证据不足"
    with pytest.raises(ValueError, match="重叠"):
        diagnose(mature, panel, [(start, end)] * 2)
    panel.loc[start:end, "trial"] = np.nan
    with pytest.raises(ValueError, match="覆盖"):
        diagnose(mature, panel, [(start, end)])
    with pytest.raises(ValueError, match="删减"):
        compare(mature, panel.control, panel.trial)


def test_cache_isolation(market):
    cache = ResearchCache()
    f = market.iloc[:700].copy()
    first = cache.outcomes(f)
    old = first.excess.iloc[0]
    first.iloc[0, first.columns.get_loc("excess")] = 99.0
    z = cache.outcomes(f.assign(score=10 - f.score))
    assert z.excess.iloc[0] == old and z.score.iloc[0] == 10 - f.score.iloc[0]
    r, _ = cache.portfolios(f, f.score, "US")
    r["5"]["fixed75"]["weight"] = 0
    second, _ = cache.portfolios(f, f.score, "US")
    assert second["5"]["fixed75"]["weight"] > 0
    for col in ("cash_factor", "open", "close", "score"):
        t = f.copy()
        t.loc[t.index[3], col] = np.nan if col == "score" else 1.25
        cache.outcomes(t)
    cache.outcomes(f.iloc[:-1])
    assert cache.counts["labels_hits"] == 1 and cache.counts["labels_misses"] == 6
    assert cache.counts["replay_hits"] > 0
    invalid = f.copy()
    invalid.loc[invalid.index[2], "close"] = np.nan
    with pytest.raises(ValueError):
        cache.outcomes(invalid)


def test_per_trigger_review_does_not_accept_other_definitions_or_expired_evidence(tmp_path, market):
    f = market.drop(columns="feature").iloc[:800].copy()
    f.loc[f.index[-250:], "score"] = 4.5
    cutoff = str(f.index[-1].date())
    dist = m._distribution(f, "US", cutoff, None)
    assert "recent_high_sparse" in dist["triggers"]
    e = dist["evidence_id"]
    file = tmp_path / "proof.json"
    finding = dict(measurement=dict(n=250), input="x", formula="s=4.5")
    file.write_text(
        json.dumps(
            dict(
                model_definition_id="M",
                daily_sha256="daily",
                as_of=cutoff,
                evidence_id=e,
                observations={"recent_concentration": finding},
            )
        )
    )
    decision = dict(cause="固定4.5", counterexample="原分分散", reviewer="test", status="passed", evidence_id=e)
    review = dict(
        evidence_id=e,
        source=reference(file),
        resolved_triggers=dist["triggers"],
        evidence="proof",
        conclusion="单项",
        decisions={"recent_concentration": decision},
    )

    def check(q, model="M", daily="daily"):
        return verified_review(q, model, daily, cutoff, tmp_path)

    verified = check(review)
    assert verified["resolved_triggers"] == ["recent_concentration"]
    assert "recent_high_sparse" in m._distribution(f, "US", cutoff, verified)["unresolved_triggers"]
    assert not check(review, "another")["resolved_triggers"]
    assert not check(review, daily="updated")["resolved_triggers"]
    assert not check(dict(review, expires_on="2001-01-01"))["resolved_triggers"]
    normal = f.assign(score=np.arange(len(f)) % 10)
    assert m._distribution(normal, "US", cutoff, None)["passed"]


def test_l2_draft_never_grants_and_rejects_wrong_proof(tmp_path):
    identity = dict(
        asset="X",
        use="量化评分",
        field="a",
        source="feed",
        source_version="v",
        window="63",
        cutoff="close",
        definition="原值",
    )
    raw = tmp_path / "daily"
    raw.write_text("row")
    proofs = {}
    for axis in ("accuracy", "timeliness", "reproducibility"):
        path = tmp_path / (axis + ".json")
        path.write_text(
            json.dumps(dict(identity=identity, axis=axis, observations=[1], sources=[reference(raw)], verified=True))
        )
        proofs[axis] = reference(path)
    item = dict(**identity, proofs=proofs)
    valid = draft(item, tmp_path)
    assert valid["local_status"] == "ready_for_review" and valid["active"] is False
    assert draft(dict(item, proofs={}), tmp_path)["local_status"] == "blocked"
    for bad in ({"use": "AI评分"}, {"asset": "Y"}, {"source_version": "old"}, {"source": "模型计算"}):
        with pytest.raises(ValueError):
            draft(dict(item, **bad), tmp_path)
    raw.write_text("new row")
    with pytest.raises(ValueError, match="改变"):
        draft(item, tmp_path)


def test_stop_and_dedup():
    spec = {"X": dict(rounds=1, cols=["x"], maximum=1)}
    base = dict(id="r1", hypothesis="h", change={"horizon": 3})
    plan = dict(
        round=1,
        rationale="r",
        stop="one",
        target="advantage",
        selection="evaluate_all_research_only",
        cases={"X": [base]},
    )
    budget(plan, spec, [])
    for cases in (
        [base] * 4,
        [base, dict(base, id="dup")],
        [dict(base, change={"horizon": 6, "loss": "pair"})],
        [dict(base, change={"add": "slow"})],
        [dict(base, change={"loss": "wrong"})],
    ):
        with pytest.raises(ValueError):
            budget(dict(plan, cases={"X": cases}), spec, [])
    with pytest.raises(ValueError):
        budget(dict(plan, round=2), spec, [plan])


def test_sequential_selection_rejects_redundancy_and_rolls_back():
    good = dict(status="有效", eligible=True, gain=0.02, complexity=1)
    pool = dict(
        A=good,
        B=dict(good, gain=0.01),
        C=dict(good, gain=0.009),
        D=dict(good, status="无效"),
        E=dict(good, eligible=False),
        F=dict(good, status="证据不足"),
    )

    def assess(before, after):
        assert "D" not in after and "E" not in after and "F" not in after
        return not (before == ("B",) and after == ("A", "B"))

    keep, log = forward_selection(pool, assess)
    assert keep == ("A", "C")
    assert [row["accepted"] for row in log] == [True, False, True]


def test_calibration_rejects_too_few_or_negative_slope(market, mature):
    with pytest.raises(ValueError):
        calibrator(mature.iloc[:200], market.score, 36)
    with pytest.raises(ValueError):
        calibrator(mature, -mature.excess, 36)


def test_frozen_combination_needs_matching_paths_and_actual_increment(market, mature):
    from investment_assistant.score_combination import validate_combinations

    pool = dict(A=dict(status="有效", eligible=True, gain=0.03, complexity=1, case=dict(change={"loss": "rank"})))
    dates = list(blocks(mature, 36))
    context = dict(development=mature, native=mature, periods=dates)
    original = dict(native=market.score, rolling=market.score, verified=True)
    missing = validate_combinations(pool, panels={(): original}, **context)
    assert not missing["kept"] and "未登记" in missing["comparisons"][0]["reason"]
    paths = {(): original, ("A",): original}
    unchanged = validate_combinations(pool, panels=paths, **context)
    assert not unchanged["kept"] and not unchanged["release_eligible"]
    assert not unchanged["comparisons"][0]["native"]["passed"]
    paths[("A",)] = dict(original, native=market.score.iloc[1:])
    with pytest.raises(ValueError, match="交易日不一致"):
        validate_combinations(pool, panels=paths, **context)

"""Build fixed-model observation evidence and seed; no operational database writes."""
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant import qqqm_synthesis_model as model
from investment_assistant.explanation import additive_explanation
from investment_assistant.frozen_inputs import ResearchInputs, load_inputs
from investment_assistant.market_clock import sessions
from investment_assistant.pipeline import digest
from investment_assistant.storage import connection, latest
from investment_assistant.tracking_research import history_accounts

OUT = ROOT / "data/local-artifacts/qqqm-synthesis-launch-v1"
BUNDLE = OUT / "bundle-canonical-prices-v2"
RESEARCH = ROOT / "data/local-artifacts/score-research/QQQ/synthesis-v1"


def read(p):
    return json.loads(p.read_text())


def write(p, value):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)+"\n")


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def raw_series(snapshot):
    output = {k: pd.Series({r["date"]: r["value"] for r in v["observations"]}, dtype=float)
              for k, v in snapshot["series"].items()}
    for v in output.values():
        v.index = pd.DatetimeIndex(v.index)
    return output


def fixed_reproduction():
    prefix = {}
    for key in ("DGS1MO", "DGS2", "DGS5", "T10YIE"):
        x = read(BUNDLE/"prefixes"/(key+".receipt.json"))
        prefix[key] = pd.Series({r["observation_date"]: r["value"] for r in x["observations"]}, dtype=float)
        prefix[key].index = pd.DatetimeIndex(prefix[key].index)
    qqq = pd.read_csv(ROOT/"research/qqq-r006-v1/frozen/bars.csv", float_precision="round_trip").set_index("trade_date")
    qqq.index = pd.DatetimeIndex(qqq.index)
    qqqm = pd.DataFrame(read(ROOT/"data/local-artifacts/score-research/QQQ/simple-v1/validation-inputs/QQQM-capture.json")["rows"]).set_index("date")
    qqqm.index = pd.DatetimeIndex(qqqm.index)
    common = pd.DataFrame(read(ROOT/"data/local-artifacts/score-research/QQQ/simple-v1/validation-inputs/QQQ-capture.json")["rows"]).set_index("date")
    common.index = pd.DatetimeIndex(common.index)
    paths = {name: model.map_inputs({**prefix, "adj_close": bars.adj_close}, bars.index)
             for name, bars in (("QQQ", qqq), ("QQQM", qqqm), ("QQQ_common", common))}
    cells, leaf_errors, score_errors, account_errors = 0, {}, {}, {}
    for subject, case in (("QQQ", "QQQ_native"), ("QQQM", "QQQM_native"), ("QQQ_common", "QQQ_common")):
        frame = pd.read_csv(RESEARCH/"main-inputs"/(case+"-features.csv.gz"), index_col="date", float_precision="round_trip")
        frame.index = pd.DatetimeIndex(frame.index)
        ix = frame.index.intersection(paths[subject].index)
        for key in (model.MOM, model.MA, model.RISK, *model.MACRO):
            a, b = paths[subject].loc[ix, key], frame.loc[ix, key]
            known = a.notna() & b.notna()
            np.testing.assert_allclose(a[known], b[known], rtol=0, atol=1e-12)
            cells += int(known.sum())
            leaf_errors[subject+":"+key] = float((a[known]-b[known]).abs().max())
    for label, cases in (("main-revision", ["QQQ_native", "QQQ_2011_2016", "QQQ_2011_2026", "QQQ_common", "QQQM_native"]),
                         ("crisis-revision", ["QQQ_macro_early", "QQQ_macro_full"])):
        for case in cases:
            data = pd.read_csv(RESEARCH/label/f"EWPRICE_MACRO4-{case}-scores.csv.gz", index_col="date", float_precision="round_trip")
            data.index = pd.DatetimeIndex(data.index)
            subject = "QQQM" if case == "QQQM_native" else "QQQ_common" if case == "QQQ_common" else "QQQ"
            value = paths[subject].score.reindex(data.index)
            inputs_folder = "crisis-inputs" if label.startswith("crisis") else "main-inputs"
            bundle = read(RESEARCH/inputs_folder/"bundle.json")
            item = bundle["cases"][case]
            inputs = load_inputs(RESEARCH/inputs_folder/item["inputs"])
            begin, end = str(inputs.decision_dates[0]), str(inputs.dates[-1])
            a, b = value.loc[begin:end], data.score.loc[begin:end]
            np.testing.assert_allclose(a, b, rtol=0, atol=1e-12, equal_nan=True)
            assert a.notna().all()
            score_errors[case] = {"points": len(a), "max_abs_error": float((a-b).abs().max())}
            if case in {"QQQ_native", "QQQM_native"}:
                monthly = value.reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                rebuilt, errors = history_accounts(inputs, monthly)
                account_errors[case] = errors
                reference = read(RESEARCH/label/f"EWPRICE_MACRO4-{case}-result.json")
                own = next(x for x in rebuilt if x["strategy"] == "model" and x["friction"] == 0.)
                np.testing.assert_allclose(own["points"][-1]["nav"]/100-1, reference["total_return"], rtol=0, atol=1e-10)
                if case == "QQQ_native":
                    research_view = {"symbol": "QQQ", "title": "QQQ 长历史研究", "start": str(inputs.dates[0]),
                                     "end": str(inputs.dates[-1]), "initial_capital": 100.,
                                     "model_version": "QQQ-EWPRICE-MACRO4-frozen-v1",
                                     "input_identity": sha(RESEARCH/inputs_folder/item["inputs"]),
                                     "scenarios": [{**x, "points": [{k: p[k] for k in ("date", "nav", "peak", "drawdown")}
                                                                   for p in x["points"]]} for x in rebuilt],
                                     "reference_errors": errors, "limitations": "冻结QQQ研究；非QQQM原生账户，历史PIT及独立样本未验证"}
    report = {"status": "passed", "model_version": model.VERSION,
              "model_definition_id": digest(model.algorithm_definition()),
              "leaf_cells": cells, "leaf_max_errors": leaf_errors,
              "score_parity": score_errors, "nine_account_reference_errors": account_errors,
              "qualification": "calculation reproduction only; historical economic failures retained"}
    return report, research_view


def prepare_seed(snapshot, native, research_view):
    rows = pd.DataFrame(native["rows"]).set_index("date")
    rows.index = pd.DatetimeIndex(rows.index)
    target = str(rows.index[-1].date())
    expected = pd.DatetimeIndex(sessions("2020-10-13", target, "US"))
    assert rows.index.equals(expected)
    raw = raw_series(snapshot)
    mapped = model.map_inputs({**raw, "adj_close": rows.adj_close}, rows.index)
    target_score = float(mapped.score.iloc[-1])
    factors = model.explain_factors({**raw, "adj_close": rows.adj_close}, rows.index, mapped, target)
    explanation = additive_explanation({"symbol": "QQQM", "model_version": model.VERSION, "date": target}, factors)
    np.testing.assert_allclose(explanation["score"], target_score, rtol=0, atol=1e-12)
    first = pd.Timestamp("2021-12-31")
    interval = expected[expected > first]
    pairs = [(first, 0)]
    for i, day in enumerate(interval[:-1]):
        if interval[i+1].month != day.month:
            pairs.append((day, i+1))
    scores = mapped.score.reindex([p[0] for p in pairs]).to_numpy()
    if not np.isfinite(scores).all():
        raise ValueError("historical own-price monthly score missing")
    dff = pd.Series({r["date"]: r["value"] for r in native["dff"]["observations"]}, dtype=float)
    dff.index = pd.DatetimeIndex(dff.index)
    rates = model.aligned(dff, expected).reindex(interval)
    gaps = np.diff(np.r_[first.to_datetime64().astype("datetime64[D]"), interval.to_numpy(dtype="datetime64[D]")]).astype("timedelta64[D]").astype(int)
    cash = 1+rates.to_numpy()/100*gaps/365
    cash[0] = 1.
    assert np.isfinite(cash).all()
    own = rows.loc[interval]
    ends = [i for i, d in enumerate(interval) if i == len(interval)-1 or interval[i+1].month != d.month]
    inputs = ResearchInputs(np.asarray(interval.strftime("%Y-%m-%d"), dtype=object),
                            own.adj_open.to_numpy(), own.adj_close.to_numpy(), cash,
                            np.asarray([str(p[0].date()) for p in pairs]), np.asarray([p[1] for p in pairs]),
                            np.asarray(ends), np.empty((0, 0, 0)), scores)
    scenarios, errors = history_accounts(inputs, scores)
    seed = {"symbol": "QQQM", "market": "US", "model_version": model.VERSION,
            "model_definition_id": digest(model.algorithm_definition()),
            "start": "2022-01-03", "boundary": target, "initial_capital": 100.,
            "record_kind": "historical_rebuild", "input_identity": digest({"native": native, "model": snapshot}),
            "price_anchor": {"date": target, "adj_close": float(rows.adj_close.iloc[-1]), "close": float(rows.close.iloc[-1])},
            "history_inputs": {"symbol": "QQQM", "native": native, "current_model": snapshot,
                               "collected_at": native["collected_at"]},
            "daily_scores": [{"date": str(d.date()), "score": float(v), "record_kind": "historical_rebuild"}
                             for d, v in mapped.score.loc["2022-01-03":].items()],
            "reference_errors": errors, "scenarios": scenarios, "research_views": [research_view]}
    assert all(np.isfinite(p["score"]) for p in seed["daily_scores"])
    from investment_assistant.score_research_diagnostics import quality_auditor
    quality = quality_auditor()(pd.Series({p["date"]: p["score"] for p in seed["daily_scores"]}), "US")
    if quality["status"] != "passed":
        raise ValueError("current native history score quality failed; cannot silently activate")
    return seed, {"status": "passed", "target": target, "score": target_score,
                  "explanation": explanation, "native_sessions": len(rows),
                  "current_native_quality": quality, "account_errors": errors,
                  "source_dates": {k: v["observations"][-1]["date"] for k, v in snapshot["series"].items()}}


def main():
    if (BUNDLE/"manifest.json").exists():
        raise ValueError("already frozen observation bundle; do not overwrite")
    prefixes = BUNDLE/"prefixes"
    prefixes.mkdir(parents=True, exist_ok=True)
    for path in (OUT/"bundle/prefixes").iterdir():
        (prefixes/path.name).write_bytes(path.read_bytes())
    reproduction, view = fixed_reproduction()
    source = read(OUT/"current-model.json")
    native = read(OUT/"current-tracking.json")
    with connection(ROOT/"data/runtime.sqlite", readonly=True) as conn:
        publication = latest(conn)
    assert publication["rows"][-1]["date"] == native["rows"][-1]["date"]
    for key in ("adj_close", "close"):
        np.testing.assert_allclose(publication["rows"][-1][key], native["rows"][-1][key], rtol=0, atol=1e-8)
    from investment_assistant.price_revisions import assess_prices
    precision = assess_prices(publication, native)
    if precision["classification"] not in {"precision", "unchanged"}:
        raise ValueError("current native capture is not the retained accepted price vintage")
    accepted = {r["date"]: r for r in publication["rows"]}
    assert [r["date"] for r in native["rows"]] == list(accepted)
    # Preserve both actual source captures. Rebuild all accounts and signals on
    # one accepted share basis, retaining raw Open and identical raw Close.
    native = {**native, "rows": [{**r, "adj_close": accepted[r["date"]]["adj_close"],
                                  "adj_open": r["open"]*accepted[r["date"]]["adj_close"]/r["close"]}
                                 for r in native["rows"]],
              "price_normalization": {"accepted_publication": publication["revision"],
                                      "capture_path": str(OUT/"current-tracking.json"),
                                      "capture_sha256": sha(OUT/"current-tracking.json"),
                                      "assessment": precision,
                                      "reason": "canonical accepted adj-close; own raw open times same daily adjustment ratio"}}
    seed, current = prepare_seed(source, native, view)
    old = read(RESEARCH/"adaptation.json")["EWPRICE_MACRO4"]
    assert old["status"] == "passed"
    adaptation = {**old, "model_version": model.VERSION,
                  "model_definition_id": digest(model.algorithm_definition()),
                  "source_evidence": str(RESEARCH/"adaptation.json"),
                  "source_evidence_sha256": sha(RESEARCH/"adaptation.json")}
    write(BUNDLE/"reproduction.json", reproduction)
    write(BUNDLE/"adaptation.json", adaptation)
    write(BUNDLE/"tracking-seed.json", seed)
    write(BUNDLE/"current-input-validation.json", current)
    write(BUNDLE/"algorithm.json", model.algorithm_definition())
    write(OUT/"preparation-summary.json", {"status": "passed", "target": seed["boundary"],
          "score": current["score"], "native_sessions": current["native_sessions"],
          "parity": reproduction, "current_native_quality": current["current_native_quality"]})
    manifest = {"model_version": model.VERSION, "created_at": datetime.now(UTC).isoformat(),
                "files": {str(p.relative_to(BUNDLE)): sha(p) for p in BUNDLE.rglob("*") if p.is_file()},
                "implementation_files": {f: sha(ROOT/f) for f in (
                    "src/investment_assistant/qqqm_synthesis_model.py", "src/investment_assistant/qqqm_models.py")},
                "research": {"experiment": "161e59c12a0d4f94a6a102db0d09fccbb5f344f8c943611ac24c212a265b781c",
                             "historical_pit": "unverified", "independent_evidence": "unverified", "formal_promotion": False}}
    write(BUNDLE/"manifest.json", manifest)
    admission = {"symbol": "QQQM", "model_version": model.VERSION,
                 "model_definition_id": digest(model.algorithm_definition()),
                 "research_checks_passed": True, "check_scope": "observation reproduction and native adaptation",
                 "input_manifest_digest": digest(manifest),
                 "reproduction": {"path": "reproduction.json", "digest": digest(reproduction)},
                 "adaptation": {"path": "adaptation.json", "digest": digest(adaptation)},
                 "notification_baseline_session": seed["boundary"],
                 "historical_pit": "unverified", "independent_evidence": "unverified", "formal_promotion": False,
                 "historical_failures": ["2011-2016 economic failures", "some mapping failures", "incomplete native economic neighborhood"]}
    write(BUNDLE/"admission.json", admission)
    model.load_admission(BUNDLE/"admission.json")
    print({"status": "passed", "bundle": str(BUNDLE), "target": seed["boundary"],
           "score": current["score"], "native_sessions": current["native_sessions"],
           "fixed_feature_cells": reproduction["leaf_cells"]})


if __name__ == "__main__":
    main()

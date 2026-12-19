"""Finite, resumable fixed-map research; qualification always uses the shared audit.

Inputs are frozen before any candidate is evaluated. No operational DB is opened.
"""

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path

import pandas as pd

from . import fixed_score_shape, fixed_score_warp, score_distribution, score_meaning_v2, score_meaning_v7
from .artifact_jobs import budgeted_research
from .artifact_store import ObjectStore, copy_file, copy_tree, evidence_path, store_root, verify_tree
from .score_acceptance_policy import for_role

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "score-iteration-v1"
RESEARCH_POLICY = "limited-score-research-v1"


def research_mode(plan):
    value = plan.get("research_policy")
    if value is not None and value != RESEARCH_POLICY:
        raise ValueError("unknown limited research policy")
    return value == RESEARCH_POLICY


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def bindings():
    return {
        **score_meaning_v7.implementation_bindings(),
        "src/investment_assistant/score_iteration.py": sha(Path(__file__)),
        "src/investment_assistant/score_iteration_plot.py": sha(Path(__file__).with_name("score_iteration_plot.py")),
        "src/investment_assistant/score_strategy_review.py": sha(Path(__file__).with_name("score_strategy_review.py")),
        "src/investment_assistant/score_rank_screen.py": sha(Path(__file__).with_name("score_rank_screen.py")),
        "src/investment_assistant/score_phase_coverage.py": sha(Path(__file__).with_name("score_phase_coverage.py")),
        "src/investment_assistant/score_release_gate.py": sha(Path(__file__).with_name("score_release_gate.py")),
        "research/contracts/limited-score-research-v1.json": sha(ROOT / "research/contracts/limited-score-research-v1.json"),
        "src/investment_assistant/score_algorithm_review.py": sha(Path(__file__).with_name("score_algorithm_review.py")),
        "research/contracts/score-stages-v1.json": sha(ROOT / "research/contracts/score-stages-v1.json"),
        "src/investment_assistant/artifact_store.py": sha(Path(__file__).with_name("artifact_store.py")),
        "src/investment_assistant/artifact_jobs.py": sha(Path(__file__).with_name("artifact_jobs.py")),
    }


def current_rules():
    return score_meaning_v7.policy()


def definition(asset, market, clock, role, daily, rows, calibration, cutoff, reference, *, minimum_n, minimum_years):
    """Build adapter fields from the current authority, never an asset's old thresholds."""
    rule, shape = current_rules(), score_distribution.active_policy()
    legacy = dict(
        minimum_central_range=shape["p95_p05_diagnostic_reference"],
        maximum_two_point_mass=shape["maximum_sliding_interval_mass"],
        maximum_endpoint_mass=shape["maximum_exact_endpoint_mass"],
        median_bounds=shape["median_bounds"],
    )
    support, semantic = for_role(role, version="v7")
    return score_meaning_v7.adopt(dict(
        asset=asset,
        market=market,
        clock=clock,
        sampling_role=role,
        acceptance_revision=rule["revision"],
        purpose="distribution_only",
        distribution_standard_id=shape["standard_id"],
        objective="ordinary_return_opportunity",
        horizon_months=12,
        return_definition="annualized_simple_cash_excess_return",
        evaluation_cutoff=cutoff,
        daily_start=str(daily.date.min()),
        daily_end=str(daily.date.max()),
        evaluation_signal_dates=rows.signal_date.tolist(),
        neutral_bounds=rule["neutral_bounds"],
        support=support,
        rules={**legacy, **semantic},
        rank_reference=reference,
        reference=dict(
            comparison="unselected_same_cohort",
            cutoff=calibration["cutoff"],
            minimum_n=minimum_n,
            minimum_years=minimum_years,
            signal_dates=calibration["signal_dates"],
        ),
    ))


def screen(daily, *, market, sample_identity, purpose, outcome_n=None, limited_research=False):
    """Cheap structural blockers precede fitting; a pretty shape cannot repair them."""
    d = pd.DataFrame(daily)
    distribution = score_distribution.review(d, market=market, start=d.date.min(), end=d.date.max(), rules=score_distribution.active_policy())
    blockers = []
    if purpose != "ordinary_return_opportunity":
        blockers.append("purpose_requires_return_model_research")
    if sample_identity.get("kind") != "native" or sample_identity.get("subject") != sample_identity.get(
        "product_asset"
    ):
        blockers.append("primary_native_identity_missing")
    if outcome_n is not None and outcome_n < 3 * current_rules()["support"]["minimum_n"]:
        blockers.append("mature_band_support_insufficient")
    deferred = [x for x in blockers if limited_research and x in read(
        ROOT / "research/contracts/limited-score-research-v1.json")["deferred_blockers"]]
    active = [x for x in blockers if x not in deferred]
    if limited_research and outcome_n == 0:
        active.append("no_mature_outcomes_for_semantic_comparison")
    return dict(blockers=active, qualification_blockers=blockers, distribution=distribution,
                optimization_possible=not active)


def _load_case(path):
    path = Path(path)
    raw = read(path)
    key = "training" if "calibration" in raw["definition"] else "calibration"
    plan, inputs = score_meaning_v2._inputs(path, (key, "outcomes", "daily", "rank_reference"))
    frames = {name: pd.DataFrame(values) if values else pd.read_csv(
        (path.parent / plan["inputs"][name]["path"]).resolve(), float_precision="round_trip")
        for name, values in inputs.items()}
    if key == "training":
        frames["calibration"] = frames.pop("training")
    return plan["definition"], frames


@budgeted_research
def freeze(plan_path, directory):
    plan_path, directory = Path(plan_path).resolve(), Path(directory).resolve()
    plan = read(plan_path)
    limited = research_mode(plan)
    if (
        plan.get("schema_version") != SCHEMA
        or not plan.get("asset")
        or not plan.get("cases")
        or not plan.get("reference_model_definition_id")
    ):
        raise ValueError("explicit finite score-iteration plan and cases required")
    if plan.get("optimization_reason") not in current_rules()["mapping_change_reasons"]:
        raise ValueError("substantive optimization_reason required; uniformity alone is not an objective")
    ids = [c["id"] for c in plan["candidates"]]
    cases = [c["id"] for c in plan["cases"]]
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", x) for x in ids + cases):
        raise ValueError("safe simple candidate/case identifiers required")
    if not ids or len(ids) != len(set(ids)) or len(cases) != len(set(cases)):
        raise ValueError("nonempty unique candidates and cases required")
    budget = plan["budget"]
    if not 0 < len(ids) <= budget["max_candidates"] or len(ids) * len(cases) > budget["max_evaluations"]:
        raise ValueError("finite candidate/evaluation budget exceeded")
    if plan["ledger"]["prior_positions"] < 0 or not plan["ledger"].get("evidence"):
        raise ValueError("prior cumulative ledger and evidence required")
    expected_selection = "evaluate_all_research_only" if limited else "first_fully_passed_in_frozen_order"
    if plan.get("selection") != expected_selection:
        raise ValueError("predeclared first-pass selection required; no return maximization")
    if any(c.get("role", "candidate") not in {"candidate", "reference"} for c in plan["candidates"]):
        raise ValueError("candidate or reference role required")
    if any(
        c["mapping"]["kind"]
        not in {"mean_iqr_tanh", "median_iqr_tanh", fixed_score_shape.KIND, *fixed_score_warp.KINDS, "fixed_predictive_dispersion"}
        for c in plan["candidates"]
    ):
        raise ValueError("unsupported mapping needs separately tested shared implementation")
    algorithm_path = None
    if not limited:
        if plan.get("purpose") != "ordinary_return_opportunity":
            raise ValueError("purpose requires algorithm research, not opportunity-score mapping")
        from .score_algorithm_review import admission

        item = plan.get("algorithm_review")
        if not isinstance(item, dict):
            raise ValueError("algorithm research admission required before formal score mapping")
        algorithm_path = (plan_path.parent / item["path"]).resolve(strict=True)
        if directory.is_relative_to(algorithm_path.parent):
            raise ValueError("mapping directory must be separate from algorithm review evidence")
        if sha(algorithm_path) != item["sha256"]:
            raise ValueError("algorithm admission fingerprint changed")
        cases = [(c, *_load_case((plan_path.parent / c["plan"]).resolve(strict=True))) for c in plan["cases"]]
        admitted, _ = admission(algorithm_path, asset=plan["asset"],
            algorithm_definition_id=plan["reference_model_definition_id"], cases=cases)
        if admitted["primary_clock"] != plan["primary_clock"]:
            raise ValueError("algorithm-admitted primary clock differs")
    directory.mkdir(parents=True, exist_ok=False)
    copy_tree(ROOT / "src", directory / "runtime/src")
    copy_tree(ROOT / "research/contracts", directory / "runtime/research/contracts")
    # One runtime for the whole finite batch; all case CSVs are copied and hashed.
    frozen = deepcopy(plan)
    if algorithm_path is not None:
        manifest = directory / "algorithm-review.tree.json"
        ObjectStore(store_root(directory)).capture_tree(algorithm_path.parent, manifest)
        frozen["algorithm_review"] = dict(path=manifest.name, sha256=sha(manifest),
                                          tree_member="result.json", member_sha256=sha(algorithm_path))
    else:
        frozen.pop("algorithm_review", None)
    primary = False
    calibrations = set()
    for case in frozen["cases"]:
        source = (plan_path.parent / case["plan"]).resolve(strict=True)
        d, frames = _load_case(source)
        if (
            d["asset"] != plan["asset"]
            or d["sampling_role"] != case["role"]
            or d["clock"] != case["clock"]
            or d["rank_reference"]["model_definition_id"] != plan["reference_model_definition_id"]
        ):
            raise ValueError("case asset/clock/role or original reference model differs")
        primary |= case["role"] == "primary"
        raw_case = read(source)
        calibration_key = "training" if "training" in raw_case["inputs"] else "calibration"
        calibrations.add(sha((source.parent / raw_case["inputs"][calibration_key]["path"]).resolve()))
        folder = directory / "cases" / case["id"]
        folder.mkdir(parents=True)
        inputs = {}
        raw = read(source)
        for key, item in raw["inputs"].items():
            src = (source.parent / item["path"]).resolve(strict=True)
            dst = folder / (("calibration" if key == "training" else key) + ".csv")
            copy_file(src, dst)
            inputs[key] = dict(path=dst.name, sha256=sha(dst))
        write(folder / "plan.json", dict(definition=d, inputs=inputs))
        case["plan"] = str((folder / "plan.json").relative_to(directory))
    if len(calibrations) != 1:
        raise ValueError("one shared frozen calibration across clocks and phases required")
    if not primary:
        raise ValueError("at least one primary case required")
    if frozen.get("strategy"):
        for key in ("inputs", "old_scores"):
            item = frozen["strategy"][key]
            src = (plan_path.parent / item["path"]).resolve(strict=True)
            if sha(src) != item["sha256"]:
                raise ValueError("strategy input fingerprint changed")
            dest = directory / "strategy-inputs" / src.name
            dest.parent.mkdir(exist_ok=True)
            copy_file(src, dest)
            frozen["strategy"][key] = dict(path=str(dest.relative_to(directory)), sha256=sha(dest))
    frozen["rule_fingerprint"] = bindings()
    frozen["source_plan_sha256"] = sha(plan_path)
    write(directory / "registration.json", frozen)
    write(
        directory / "freeze.json",
        {
            str(p.relative_to(directory)): sha(p)
            for folder in ["runtime", "cases", "strategy-inputs", "algorithm-review"]
            for p in (directory / folder).rglob("*")
            if p.is_file()
        }
        | {"registration.json": sha(directory / "registration.json")}
        | ({"algorithm-review.tree.json": sha(directory / "algorithm-review.tree.json")}
           if (directory / "algorithm-review.tree.json").exists() else {}),
    )
    return dict(
        status="frozen", directory=str(directory), candidates=len(ids), cases=len(cases), changes_live_state=False
    )


def _verify(directory):
    p = read(directory / "registration.json")
    if bindings() != p["rule_fingerprint"]:
        raise ValueError("run/recover with the frozen runtime; current rules or implementation differ")
    for name, h in read(directory / "freeze.json").items():
        if sha(directory / name) != h:
            raise ValueError("frozen input/runtime changed: " + name)
    if p.get("algorithm_review", {}).get("tree_member"):
        verify_tree(directory / p["algorithm_review"]["path"])
    return p


@budgeted_research
def run(directory):
    directory = Path(directory).resolve()
    p = _verify(directory)
    limited = research_mode(p)
    if (directory / "result.json").exists():
        if sha(directory / "result.json") != read(directory / "completion.json")["result_sha256"]:
            raise ValueError("completed iteration summary changed")
        saved = read(directory / "result.json")
        for name, h in saved["result_files"].items():
            if sha(directory / name) != h:
                raise ValueError("completed iteration evidence changed: " + name)
        return saved
    prepared = {}
    source_ranks = {}
    blockers = []
    qualification_blockers = []
    admitted_ranks = {}
    if not limited:
        with evidence_path(directory, p["algorithm_review"]) as algorithm:
            admission = read(algorithm)
            admitted_ranks = {(c["clock"], c["phase"]): read(
                algorithm.parent / c["report"]) for c in admission["cases"]}
    for c in p["cases"]:
        d, f = _load_case(directory / c["plan"])
        if d["acceptance_revision"] != current_rules()["revision"]:
            raise ValueError("case must explicitly adopt current acceptance revision")
        checked = screen(
            f["daily"],
            market=d["market"],
            sample_identity=c["sample_identity"],
            purpose=p["purpose"],
            outcome_n=len(f["outcomes"]) if c['clock'] == p['primary_clock'] and c['role'] == 'primary' else None,
            limited_research=limited,
        )
        blockers.extend(checked["blockers"])
        qualification_blockers.extend(checked["qualification_blockers"])
        from .score_meaning_v7 import rank_review as rank_screen

        if len(f["outcomes"]) and not checked["blockers"]:
            from .score_phase_coverage import validate as validate_cohort

            validate_cohort(d, f["outcomes"], "month_end" if c["role"] == "primary" else d["sampling_phase"])
            key = (c["clock"], "month_end" if c["role"] == "primary" else d["sampling_phase"])
            source_ranks[c["id"]] = (admitted_ranks[key] if not limited else
                rank_screen(f["outcomes"], f["rank_reference"], sampling_role=d['sampling_role']))
            if c["clock"] == p["primary_clock"] and c["role"] == "primary" and source_ranks[c["id"]]["status"] != "passed":
                reason = "original_rank_failed" if source_ranks[c["id"]]["status"] == "not_passed" else "original_rank_insufficient"
                qualification_blockers.append(reason)
                if not limited or reason == "original_rank_failed":
                    blockers.append(reason)
        # Auxiliary subjects also stay explicit; proxy cases never qualify the primary product.
        prepared[c["id"]] = d, f, checked
    records, selected, pending_review = [], None, None
    if not blockers:
        for number, candidate in enumerate(p["candidates"], 1):
            results = []
            for case in p["cases"]:
                d, f, _ = prepared[case["id"]]
                d = deepcopy(d)
                d["mapping"] = candidate["mapping"]
                d = score_meaning_v7.adopt(d, reason=p["optimization_reason"])
                if limited:
                    d["research_policy"] = RESEARCH_POLICY
                d.pop("distribution_investigation", None)
                if candidate.get("distribution_investigation"):
                    d["distribution_investigation"] = candidate["distribution_investigation"][case["id"]]
                identity = dict(
                    asset=p["asset"],
                    original=p["reference_model_definition_id"],
                    mapping=candidate["mapping"],
                    training=sha(directory / "cases" / case["id"] / "calibration.csv"),
                )
                d["model_definition_id"] = score_meaning_v2.digest(identity)
                shape = candidate["mapping"]["kind"] == fixed_score_shape.KIND
                warp = candidate["mapping"]["kind"] in fixed_score_warp.KINDS
                noise = candidate["mapping"]["kind"] == "fixed_predictive_dispersion"
                try:
                    if noise:
                        from .weighted_score_calibration import generate

                        training = f["calibration"][
                            [
                                k
                                for k in [
                                    "signal_date",
                                    "entry_date",
                                    "exit_date",
                                    "raw_signal",
                                    "simple_excess",
                                    "horizon",
                                ]
                                if k in f["calibration"]
                            ]
                        ].copy()
                        spec = dict(
                            generator_contract="causal-score-calibration-v2",
                            mode="fixed",
                            slope_mode="estimated",
                            scale_policy="predictive_dispersion",
                            initial_cutoff=d["reference"]["cutoff"],
                            initial_signal_dates=d["reference"]["signal_dates"],
                            training_signal_dates=training.signal_date.tolist(),
                            market=d["market"],
                            minimum_n=d["reference"]["minimum_n"],
                            minimum_years=d["reference"]["minimum_years"],
                            every_months=1,
                            max_states=1,
                            memory_n=len(training),
                            width_multiplier=candidate["mapping"]["width_multiplier"],
                            training_clock=p["primary_clock"],
                            inference_clock=case["clock"],
                        )
                        d["calibration"] = spec
                        daily, params = generate(training, f["daily"][["date", "raw_signal"]], spec)
                    else:
                        params = (fixed_score_warp.parameters if warp else fixed_score_shape.parameters if shape else score_meaning_v2.calibration_parameters)(
                            f["calibration"], d
                        )
                        mapper = fixed_score_warp.map_scores if warp else fixed_score_shape.map_scores if shape else score_meaning_v2.map_scores
                        daily = f["daily"].copy()
                        daily["score"] = mapper(daily.raw_signal.to_numpy(), params)
                except ValueError as exc:
                    if not any(
                        word in str(exc)
                        for word in ("nonpositive", "positive response", "constant calibration", "constant training")
                    ):
                        raise
                    folder = directory / "iterations" / candidate["id"] / case["id"]
                    result = dict(
                        case=case["id"],
                        status="not_passed",
                        failed_checks=["positive_fixed_mapping"],
                        official_audit=None,
                        reason=str(exc),
                        curve="not_generated_no_valid_model",
                    )
                    write(folder / "fit-blocked.json", result)
                    results.append(result)
                    continue
                outcomes = f["outcomes"].copy()
                for field in daily.columns:
                    if field != "date":
                        outcomes[field] = daily.set_index("date")[field].reindex(outcomes.signal_date).to_numpy()
                distribution = score_distribution.review(
                    daily, market=d["market"], start=d["daily_start"], end=d["daily_end"], rules=score_distribution.active_policy()
                )
                folder = directory / "iterations" / candidate["id"] / case["id"]
                folder.mkdir(parents=True, exist_ok=True)
                write(folder / "parameters.json", params)
                daily.to_csv(folder / "daily.csv", index=False)
                outcomes.to_csv(folder / "outcomes.csv", index=False)
                from .score_order import review as order_review

                write(folder / "order-review.json", order_review(f["rank_reference"], daily, outcomes, numeric_policy=current_rules()["numeric_order"]))
                if distribution["status"] != "passed":
                    # Deterministic necessary condition fails: no expensive semantics or fake pass.
                    write(
                        folder / "screen.json",
                        dict(status="not_passed", distribution=distribution, semantics="skipped_shape_failed"),
                    )
                    result = dict(
                        case=case["id"], status="not_passed", failed_checks=["distribution"], official_audit=None
                    )
                else:
                    frames = dict(f, daily=daily, outcomes=outcomes)
                    if noise:
                        frames.pop("calibration")
                        frames["training"] = training
                    refs = {}
                    for frame_name, frame in frames.items():
                        dst = folder / (frame_name + ".csv")
                        frame.to_csv(dst, index=False)
                        refs[frame_name] = dict(path=dst.name, sha256=sha(dst))
                    write(
                        folder / "input-plan.json",
                        dict(definition=d, inputs=refs, frozen_runtime=str(directory / "runtime")),
                    )
                    audited = folder / "audit"
                    if audited.exists():
                        saved_definition, saved_frames = _load_case(audited / "plan.json")
                        actual = score_meaning_v7.review(
                            saved_definition,
                            *(saved_frames[k] for k in ["calibration", "outcomes", "daily", "rank_reference"]),
                        )
                        if actual != read(audited / "meaning-review.json"):
                            raise ValueError("interrupted-case evidence differs from recomputation")
                    else:
                        actual = score_meaning_v7.audit_file(folder / "input-plan.json", audited)
                    result = dict(
                        case=case["id"],
                        status=actual["objective_status"],
                        failed_checks=[k for k, v in actual["checks"].items() if v != "passed"],
                        official_audit=str((audited / "meaning-review.json").relative_to(directory)),
                        model_definition_id=d["model_definition_id"],
                    )
                if case["role"] == "primary":
                    from .score_iteration_plot import render

                    render(
                        folder / "curve.png",
                        daily,
                        f["daily"],
                        outcomes,
                        title=p["asset"] + " / " + candidate["id"] + " / " + case["id"],
                        status=result["status"],
                    )
                results.append(result)
            main_ids = {c["id"] for c in p["cases"] if c["clock"] == p["primary_clock"] and c["role"] == "primary"}
            passed = all(x["status"] == "passed" for x in results if x["case"] in main_ids) and all(
                not x.get("failed_checks") or not set(x["failed_checks"]) - {"neutrality", "band_support", "band_order", "high_group_risk", "source_rank", "ordinary_reference_support"}
                for x in results if x["case"] not in main_ids)
            candidate_strategy = None
            if limited and p.get("strategy"):
                from .score_strategy_review import review as strategy_review

                primary = next(c for c in p["cases"] if c["role"] == "primary" and c["clock"] == p["primary_clock"])
                item = next(x for x in results if x["case"] == primary["id"])
                folder = directory / "iterations" / candidate["id"]
                if item.get("official_audit"):
                    candidate_strategy = strategy_review(
                        directory / p["strategy"]["inputs"]["path"], folder / primary["id"] / "daily.csv",
                        directory / p["strategy"]["old_scores"]["path"], model_definition_id=item["model_definition_id"])
                    write(folder / "strategy-review.json", candidate_strategy)
            new_trials = sum(c.get("role", "candidate") != "reference" for c in p["candidates"][:number])
            record = dict(
                candidate=candidate["id"],
                position=p["ledger"]["prior_positions"] + new_trials,
                passed=passed,
                cases=results,
            )
            if limited:
                record.update(role=candidate.get("role", "candidate"), research_only=True,
                              strategy_review="completed" if candidate_strategy else "not_evaluated")
            write(directory / "iterations" / candidate["id"] / "result.json", record)
            records.append(record)
            if passed and not limited:
                selected = candidate["id"]
                break
            if all(x["status"] == "pending" and x["failed_checks"] == ["distribution_investigation"] for x in results):
                pending_review = candidate["id"]
                break  # Inspect this existing curve; do not search more maps for missing review evidence.
    status = (
        "limited_research_complete"
        if limited and not blockers
        else "score_prerequisite_passed"
        if selected
        else "structural_blocker"
        if blockers
        else "distribution_review_required"
        if pending_review
        else "finite_budget_complete_no_qualified_mapping"
    )
    strategy = None
    if limited and records and records[-1].get("strategy_review") == "completed":
        strategy = read(directory / "iterations" / records[-1]["candidate"] / "strategy-review.json")
    if selected and p.get("strategy"):
        from .score_strategy_review import review as strategy_review

        primary = next(c for c in p["cases"] if c["role"] == "primary" and c["clock"] == p["primary_clock"])
        chosen = directory / "iterations" / selected / primary["id"]
        chosen_id = next(c["model_definition_id"] for c in records[-1]["cases"] if c["case"] == primary["id"])
        strategy = strategy_review(
            directory / p["strategy"]["inputs"]["path"],
            chosen / "daily.csv",
            directory / p["strategy"]["old_scores"]["path"],
            model_definition_id=chosen_id,
        )
        write(directory / "iterations" / selected / "strategy-review.json", strategy)
    outputs = {str(x.relative_to(directory)): sha(x) for x in (directory / "iterations").rglob("*") if x.is_file()}
    from .score_basic_quality import quality_checks

    primary_ids = {c['id'] for c in p['cases'] if c['clock'] == p['primary_clock'] and c['role'] == 'primary'}
    rank_state = score_meaning_v7._status([x['status'] for k,x in source_ranks.items() if k in primary_ids]) if source_ranks else 'pending'
    rank_message = ('序准不通过：先检查数据和评价口径，再优化评分算法；停止末端映射调优。'
                    if rank_state == 'not_passed' else '序准样本不足：补证据，不能靠映射凑通过。'
                    if rank_state == 'insufficient' else '先完成数据、序准检查，再检查值准与映射。'
                    if rank_state == 'pending' else '序准通过；值准、分布、策略分别检查。')
    latest = [read(directory / x['official_audit']) for x in records[-1]['cases']
              if x.get('official_audit') and x['case'] in primary_ids] if records else []
    value_state = score_meaning_v7._status([x['value_status'] for x in latest]) if latest else 'pending'
    distribution_state = score_meaning_v7._status([x['checks']['distribution_investigation'] for x in latest]) if latest else 'pending'
    result = dict(
        status=status,
        asset=p["asset"],
        selected=selected,
        pending_distribution_review=pending_review,
        blockers=sorted(set(blockers)),
        source_rank_checks=source_ranks,
        iterations=records,
        evaluated_candidates=len(records),
        cumulative_positions=p["ledger"]["prior_positions"] + sum(
            c.get("role", "candidate") != "reference" for c in p["candidates"][:len(records)]),
        rule_fingerprint=p["rule_fingerprint"],
        strategy_review="completed" if strategy else "not_evaluated",
        result_files=outputs,
        next_action="prepare_independent_runtime_and_eight_release_gates"
        if selected
        else "inspect_failed_constraints_and_new_information; no automatic threshold/grid expansion",
        changes_live_state=False,
        independent_evidence="unverified",
        quality_checks=quality_checks(dict(status=rank_state, next_action=rank_message), value_state, distribution_state),
        strategy_function_check='completed' if strategy else 'not_evaluated',
    )
    if limited:
        result.update(research_only=True, release_eligible=False,
                      qualification_blockers=sorted(set(qualification_blockers)),
                      next_action="review_finite_evidence_and_limits; no score qualification or release")
    result["research_stage"] = "评分映射阶段"
    result["algorithm_review"] = p.get("algorithm_review")
    _verify(directory)
    write(directory / "result.json", result)
    write(directory / "completion.json", dict(result_sha256=sha(directory / "result.json")))
    return result


def prepare_package(directory, destination):
    """Build the pre-route package from computed artifacts; never hand-fill pass flags."""
    directory, destination = Path(directory).resolve(), Path(destination).resolve()
    p = _verify(directory)
    if research_mode(p):
        raise ValueError("limited research cannot produce a release package; full qualification required")
    result = run(directory)
    if not result["selected"] or result["strategy_review"] != "completed":
        raise ValueError("all score cases and four-control account review required before packaging")
    selected = next(x for x in result["iterations"] if x["candidate"] == result["selected"])
    identities = {x["model_definition_id"] for x in selected["cases"]}
    if len(identities) != 1:
        raise ValueError("one fixed deployed definition across all clocks/phases required")
    destination.mkdir(parents=True, exist_ok=False)
    protocol = destination / "protocol.json"
    write(
        protocol,
        dict(
            asset=p["asset"],
            clocks=list(dict.fromkeys(c["clock"] for c in p["cases"])),
            primary_clock=p["primary_clock"],
            algorithm_definition_id=p["reference_model_definition_id"],
            registration_sha256=sha(directory / "registration.json"),
        ),
    )

    def ref(path):
        return dict(path=__import__("os").path.relpath(path, destination), sha256=sha(path))

    cases = []
    for case in p["cases"]:
        item = next(x for x in selected["cases"] if x["case"] == case["id"])
        artifact = directory / item["official_audit"]
        d = read(artifact)["definition"]
        cases.append(
            dict(
                clock=case["clock"],
                phase="month_end" if case["role"] == "primary" else d["sampling_phase"],
                sample_identity=case["sample_identity"],
                report=ref(artifact),
            )
        )
    primary = next(c for c in p["cases"] if c["role"] == "primary" and c["clock"] == p["primary_clock"])
    folder = directory / "iterations" / result["selected"]
    package = dict(
        schema_version="score-release-preflight-v1",
        asset=p["asset"],
        market=read(directory / primary["plan"])["definition"]["market"],
        purpose=p["purpose"],
        quality_standard=score_meaning_v7.QUALITY,
        model_definition_id=next(iter(identities)),
        protocol=ref(protocol),
        algorithm_review={**p["algorithm_review"], **ref(directory / p["algorithm_review"]["path"])},
        cases=cases,
        strategy=dict(
            report=ref(folder / "strategy-review.json"),
            inputs=ref(directory / p["strategy"]["inputs"]["path"]),
            candidate=ref(folder / primary["id"] / "daily.csv"),
            old_scores=ref(directory / p["strategy"]["old_scores"]["path"]),
        ),
    )
    write(destination / "preflight.json", package)
    from .score_release_gate import validate

    return validate(destination / "preflight.json")


def execute_frozen(directory, *, destination=None):
    """Always execute the captured module, even after unrelated workspace edits."""
    import os
    import subprocess
    import sys

    directory = Path(directory).resolve()
    runtime = directory / "runtime/src"
    action = "run" if destination is None else "prepare_package"
    code = (
        "import json,sys;from investment_assistant.score_iteration import "
        + action
        + ";v="
        + action
        + "(*sys.argv[1:]);print(json.dumps(v,ensure_ascii=False,allow_nan=False))"
    )
    args = [str(directory)] if destination is None else [str(directory), str(Path(destination).resolve())]
    result = subprocess.run(
        [sys.executable, "-c", code, *args],
        env=dict(os.environ, PYTHONPATH=str(runtime), PYTHONDONTWRITEBYTECODE="1"),
        cwd=directory,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise ValueError("frozen iteration failed: " + result.stderr[-1800:])
    return json.loads(result.stdout)

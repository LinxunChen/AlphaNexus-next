"""Bounded, resumable research orchestration. Never opens an operational database."""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import itertools
import json
import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from . import score_research_models as models
from .artifact_jobs import budgeted_registration
from .replay import replay_daily
from .score_evaluation import ROOT, STANDARD, evaluate_candidate, fingerprint, metrics, neighbors, rank_candidates
from .score_research_adapters import input_files, load_cases, resolved, validate_profile
from .score_research_diagnostics import (
    QUALITY_SOURCE,
    month_end_sensitivity,
    quality_auditor,
    quantitative_constraints,
    scenarios,
    scope,
    trade_stats,
)

ASSETS = ROOT / "research/assets"
QUALITY = ROOT / "research/contracts/score-quality-v2.json"


def clean(value):
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (tuple, list, np.ndarray)):
        return [clean(v) for v in value]
    if isinstance(value, np.generic):
        return clean(value.item())
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value, *, exclusive=False):
    path = Path(path)
    content = json.dumps(clean(value), ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    if exclusive:
        temporary = path.with_name(path.name + ".uncommitted")
        with temporary.open("w") as stream:
            stream.write(content)
        try:
            os.link(temporary, path)
        finally:
            temporary.unlink()
    else:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(content)
        temporary.replace(path)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def now():
    return datetime.now(UTC).isoformat()


def append(path, value):
    with Path(path).open("a") as stream:
        stream.write(json.dumps(clean(value), ensure_ascii=False, allow_nan=False) + "\n")


@contextmanager
def locked(path):
    with Path(path).open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("research operation already running; do not duplicate") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def asset_directory(asset, root=ASSETS):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", asset) or ".." in asset:
        raise ValueError("invalid asset identifier")
    root = Path(root).resolve()
    direct = root / asset
    if direct.exists():
        return direct
    matches = [p.parent for p in root.glob("*/profile.json") if asset in read(p).get("aliases", [])]
    if len(matches) > 1:
        raise ValueError("ambiguous asset alias")
    return matches[0] if matches else direct


def initialize(asset, root=ASSETS):
    directory = asset_directory(asset, root)
    directory.mkdir(parents=True, exist_ok=False)
    profile = {
        "schema_version": 1,
        "asset": asset,
        "aliases": [],
        "product_asset": None,
        "market": None,
        "currency": None,
        "cash": None,
        "costs": [0, 0.0005, 0.001],
        "source": None,
        "input_adapter": "portable",
        "factor_contracts": {},
        "maximum_factors": None,
        "sample_policy": {"native_subject": asset, "registered_cases": [], "proxy": None},
        "historical_pit": "unverified",
        "default_max_rounds": 3,
        "model_adapter": None,
    }
    write(directory / "profile.json", profile, exclusive=True)
    write(
        directory / "current.json",
        {"asset": asset, "research_status": "configuration_required", "live_model": None},
        exclusive=True,
    )
    (directory / "CURRENT.md").write_text(
        f"# {asset}研究摘要\n\n尚未研究。先补齐资产身份、现金、数据、因子及样本边界。\n"
    )
    (directory / "lessons.jsonl").touch()
    (directory / "experiments.jsonl").touch()
    write(directory / "structures.json", {}, exclusive=True)
    return status(asset, root)


def code_bindings(profile):
    names = [
        "score_research_workflow.py",
        "artifact_store.py",
        "artifact_jobs.py",
        "score_research_models.py",
        "score_research_adapters.py",
        "score_research_diagnostics.py",
        "score_evaluation.py",
        "replay.py",
        "frozen_inputs.py",
        "market_clock.py",
        "dividend_optimization.py",
        "native_score_research.py",
        "bounded_dividend_research.py",
        "score_experiments.py",
        "research.py",
        "r006_model.py",
        "score_sources.py",
    ]
    files = [ROOT / "src/investment_assistant" / name for name in names]
    files += [QUALITY_SOURCE, ROOT / "scripts/run_score_research.py"]
    adapter = profile.get("model_adapter")
    if adapter:
        files += [resolved(adapter["path"]), *[resolved(p) for p in adapter.get("dependencies", [])]]
    return {str(p.resolve()): sha(p) for p in files}


def load_model_adapter(profile):
    adapter = profile.get("model_adapter")
    if not adapter:
        return models
    path = resolved(adapter["path"])
    if not path.is_relative_to(ROOT) or path.suffix != ".py":
        raise ValueError("model adapter must be a reviewed project Python module")
    spec = importlib.util.spec_from_file_location("research_model_" + sha(path)[:12], path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("canonical", "path", "mapping_neighbors", "ablations"):
        if not callable(getattr(module, name, None)):
            raise ValueError("model adapter missing " + name)
    if adapter.get("continuous_mapping") is not True:
        raise ValueError("custom adapter must document continuous mappings and any initial state")
    return module


def events(directory):
    path = directory / "experiments.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def contracts():
    return {str(STANDARD): sha(STANDARD), str(QUALITY): sha(QUALITY)}


def refresh_overview(folder, entry):
    """Replace only the current summary block; retain every preexisting note and record."""
    folder = Path(folder)
    path = folder/'OVERVIEW.md'
    start, end = '<!-- current-research:start -->', '<!-- current-research:end -->'
    text = path.read_text() if path.exists() else ''
    if start in text and end in text:
        before, rest = text.split(start, 1)
        _, after = rest.split(end, 1)
        text = (before + after).lstrip('\n')
    deployment = read(folder/'deployment.json') if (folder/'deployment.json').exists() else {}
    def short(value):
        return ' '.join(str(value).split())[:400].replace('|', '／')
    block = (f'{start}\n# 当前研究摘要\n\n'
        f'| 项目 | 状态 |\n|---|---|\n'
        f'| 研究状态 | {short(entry.get("status", "closed"))} |\n'
        f'| 结论 | {short(entry["conclusion"])} |\n'
        f'| 下一步 | {short(entry["next_steps"])} |\n'
        f'| 重启条件 | {short(entry["restart_conditions"])} |\n'
        f'| 独立证据 | {short(entry.get("independent_evidence", "unverified"))} |\n'
        f'| 部署记录 | {short(deployment.get("model_version") or deployment.get("live_model") or "未记录")}；实际路由未在研究收尾核验 |\n\n'
        f'证据：[本轮报告]({entry["latest_report"]})；[完整历史](CURRENT.md)。'
        f'下方保留既有备注，冲突时以本块和机器current的本轮指针为准。\n{end}\n')
    path.write_text(block + text)


def _status_profile(directory, current):
    root_profile = read(directory / "profile.json")
    pointers = current
    if not (current.get("active_profile") or current.get("active_assets_root")) and (directory / "index.json").exists():
        pointers = read(directory / "index.json")
    active_root = resolved(pointers["active_assets_root"]) if pointers.get("active_assets_root") else None
    if pointers.get("active_profile"):
        profile_path = resolved(pointers["active_profile"])
    elif active_root:
        profile_path = asset_directory(root_profile["asset"], active_root) / "profile.json"
    else:
        profile_path = directory / "profile.json"
    profile = read(profile_path)
    if profile["asset"] != root_profile["asset"] or (
        active_root and profile_path != asset_directory(root_profile["asset"], active_root) / "profile.json"
    ):
        raise ValueError("active profile identity/path differs from the requested asset")
    return profile, profile_path, active_root or profile_path.parent.parent


def status(asset, root=ASSETS, *, verify_history=True):
    directory = asset_directory(asset, root)
    current = read(directory / "current.json")
    profile, profile_path, active_root = _status_profile(directory, current)
    history = events(directory) if verify_history else []
    qualification, details = {}, {}
    for eid, event in {e["experiment_id"]: e for e in history}.items():
        experiment = Path(event.get("directory", ""))
        detail: dict[str, str | None] = {"profile": None, "reason": None}
        try:
            if event.get('evaluation_kind') == 'multi_horizon_experimental':
                from .multi_horizon_research import verify_completed
                if verify_completed(experiment, event['review_directory']) != profile['asset']:
                    raise ValueError('experimental generation asset differs')
                qualification[eid] = 'frozen_experimental_evidence_not_v6_qualification'
                detail['profile'] = str(profile_path)
                detail['reason'] = 'Frozen experimental generation verified; no current-code, v6 or independent qualification inherited.'
                details[eid] = detail
                continue
            registration = read(experiment / "preregistration.json")
            detail["profile"] = registration["profile_path"]
            verify_bindings(experiment)
            if registration["asset"] != profile["asset"]:
                raise ValueError("registered experiment asset identity differs")
            if registration.get("evaluation_kind") == "long_horizon":
                from . import long_horizon_research
                expected_code = long_horizon_research.code_bindings(registration["profile"])
            else:
                expected_code = code_bindings(registration["profile"])
            if registration["code"] != expected_code:
                raise ValueError("registered dependency manifest differs from the current implementation")
            qualification[eid] = "bound_to_current_contracts"
        except (OSError, ValueError, KeyError, TypeError) as exc:
            qualification[eid] = "pending_re_evaluation"
            detail["reason"] = str(exc)
        details[eid] = detail
    gaps = []
    try:
        validate_profile(profile)
    except (ValueError, KeyError) as exc:
        gaps.append(str(exc))
    historical_bindings = current.get("reviewed_contracts", {})
    historical_applicability = (
        "pending_re_evaluation"
        if not historical_bindings
        or any(not Path(path).exists() or sha(path) != digest for path, digest in historical_bindings.items())
        else "see_individual_evidence"
    )
    deployment_path = directory / "deployment.json"
    deployment = read(deployment_path) if deployment_path.exists() else None
    if deployment and deployment.get("asset") not in {profile["asset"], profile.get("product_asset")}:
        raise ValueError("deployment record asset identity differs")
    return {
        "asset": profile["asset"],
        "profile": str(profile_path),
        "root_profile": str(directory / "profile.json"),
        "active_assets_root": str(active_root),
        "current": current,
        "current_summary": str(directory / "CURRENT.md"),
        "lessons": str(directory / "lessons.jsonl"),
        "experiments": history,
        "historical_bindings_checked": verify_history,
        "current_applicability": qualification,
        "applicability_details": details,
        "configuration_gaps": gaps,
        "legacy_qualification": current.get("legacy_qualification", {}),
        "historical_standard_applicability": historical_applicability,
        "deployment_record": deployment,
        "deployment_record_path": str(deployment_path) if deployment else None,
        "deployment_routing_verified": False,
        "long_horizon": current.get("long_horizon", {"status": "not_evaluated", "formal_promotion": False}),
        "changes_live_state": False,
    }


def verify_bindings(directory):
    directory = Path(directory)
    if read(directory / "preregistration.json").get("evaluation_kind") == "long_horizon":
        from . import long_horizon_research
        return long_horizon_research.verify_bindings(directory)
    registration = read(directory / "preregistration.json")
    receipt = read(directory / "registration-receipt.json")
    if sha(directory / "preregistration.json") != receipt["preregistration_sha256"]:
        raise ValueError("preregistration changed after freeze")
    for group in ("contracts", "code", "inputs"):
        for path, digest in registration[group].items():
            if not Path(path).is_file() or sha(path) != digest:
                raise ValueError(f"{group} changed; create a new experiment or re-evaluate: {path}")
    if sha(Path(registration["profile_path"])) != registration["profile_sha256"]:
        raise ValueError("asset profile changed after registration")
    return registration


@budgeted_registration
def register(asset, plan_path, directory, root=ASSETS):
    if read(plan_path).get("evaluation_kind", "execution") == "long_horizon":
        from . import long_horizon_research
        return long_horizon_research.register(asset, plan_path, directory, root)
    asset_dir = asset_directory(asset, root)
    profile_path = asset_dir / "profile.json"
    profile, plan = read(profile_path), read(plan_path)
    validate_profile(profile)
    for field in (
        "hypothesis",
        "new_information",
        "campaign_id",
        "budget",
        "selection",
        "stop_rule",
        "candidates",
        "main_case",
    ):
        if not plan.get(field):
            raise ValueError("research plan missing " + field)
    if plan["main_case"] not in profile["sample_policy"]["registered_cases"]:
        raise ValueError("main case not registered by asset profile")
    budget = plan["budget"]
    for key in ("max_candidates", "max_neighbor_paths", "max_case_evaluations"):
        if not isinstance(budget.get(key), int) or budget[key] < 1:
            raise ValueError("explicit positive budget required: " + key)
    limit = plan.get("max_rounds", profile.get("default_max_rounds", 3))
    if not isinstance(limit, int) or not 1 <= limit <= profile.get("default_max_rounds", 3):
        raise ValueError("campaign round limit exceeds asset authorization")
    if plan.get("purpose", "research") not in ("research", "reproduction"):
        raise ValueError("purpose must be research or reproduction")
    data = load_cases(profile)
    adapter = load_model_adapter(profile)
    candidates = plan["candidates"]
    if len(candidates) > budget["max_candidates"]:
        raise ValueError("candidate budget exceeded")
    ids, signatures, neighbors_total, case_total = set(), set(), 0, 0
    known = read(asset_dir / "structures.json")
    for model in candidates:
        mid = model["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", mid) or mid in ids:
            raise ValueError("duplicate or invalid candidate id")
        ids.add(mid)
        canonical = adapter.canonical(model)
        token = fingerprint(canonical)
        if token in signatures:
            raise ValueError("duplicate formula under different candidate IDs")
        signatures.add(token)
        reference = model.get("role") == "reference" or plan.get("purpose") == "reproduction"
        if plan.get("purpose") == "reproduction" and token not in known:
            raise ValueError("reproduction requires a previously indexed frozen formula")
        if token in known and not reference:
            raise ValueError(f"already researched formula {mid}; use an explicit reference or a new hypothesis")
        coeff = canonical["coefficients"]
        if not coeff or len(coeff) > profile["maximum_factors"]:
            raise ValueError("candidate exceeds registered factor complexity bound")
        for key in coeff:
            if key not in profile["factor_contracts"]:
                raise ValueError("factor contract missing: " + key)
        for case in data.values():
            if not set(coeff) <= set(case.frame):
                raise ValueError("candidate factor missing from input bundle")
            step = json.loads(STANDARD.read_text())["neighbor_transfer"]
            neighbors_total += len(neighbors(coeff, case.universe, case.aliases, transfer=step)) + len(
                adapter.mapping_neighbors(model)
            )
            case_total += 1 + len(adapter.ablations(model))
    if neighbors_total > budget["max_neighbor_paths"] or case_total > budget["max_case_evaluations"]:
        raise ValueError("neighborhood/ablation budget exceeded; never truncate legal neighbors")
    directory = Path(directory).resolve()
    # Experiment writes must not target research sources, SQLite, or live runtime directories.
    if directory.is_relative_to(ROOT) and not directory.is_relative_to(ROOT / "data/local-artifacts"):
        raise ValueError("experiment output must use data/local-artifacts")
    with locked(asset_dir / ".workflow.lock"):
        history = events(asset_dir)
        campaign = {v["experiment_id"]: v for v in history if v.get("campaign_id") == plan["campaign_id"]}
        if len(campaign) >= limit:
            raise ValueError("campaign round budget exhausted; close out instead of expanding")
        if campaign and not plan.get("parent_experiment"):
            raise ValueError("later round must reference its parent experiment")
        if plan.get("parent_experiment") and plan["parent_experiment"] not in campaign:
            raise ValueError("parent experiment does not belong to this campaign")
        for event in campaign.values():
            previous = read(Path(event["directory"]) / "preregistration.json")["plan"]
            if previous.get("max_rounds", profile.get("default_max_rounds", 3)) != limit:
                raise ValueError("campaign round budget was frozen; cannot extend it after results")
        for v in campaign.values():
            state = read(Path(v["directory"]) / "status.json")["status"]
            if state not in ("complete", "closed"):
                raise ValueError("resume or close out the unfinished campaign round first")
        inputs = {str(p.resolve()): sha(p) for p in input_files(profile) if p.is_file()}
        binding = {
            "schema_version": 1,
            "asset": profile["asset"],
            "registered_at": now(),
            "plan": plan,
            "profile": profile,
            "profile_path": str(profile_path.resolve()),
            "profile_sha256": sha(profile_path),
            "contracts": contracts(),
            "code": code_bindings(profile),
            "inputs": inputs,
            "preflight": {"neighbor_paths": neighbors_total, "case_evaluations_including_ablations": case_total},
            "same_history_exploration": True,
            "independent_evidence": "unverified",
            "formal_promotion": False,
        }
        eid = fingerprint(binding)
        directory.mkdir(parents=True, exist_ok=False)
        write(directory / "preregistration.json", {"experiment_id": eid, **binding}, exclusive=True)
        write(
            directory / "registration-receipt.json",
            {"preregistration_sha256": sha(directory / "preregistration.json")},
            exclusive=True,
        )
        write(directory / "status.json", {"status": "registered", "experiment_id": eid, "completed": []})
        event = {
            "experiment_id": eid,
            "campaign_id": plan["campaign_id"],
            "parent_experiment": plan.get("parent_experiment"),
            "directory": str(directory),
            "status": "registered",
            "at": now(),
        }
        append(asset_dir / "experiments.jsonl", event)
        for model in candidates:
            known.setdefault(fingerprint(adapter.canonical(model)), []).append(
                {"experiment_id": eid, "candidate": model["id"]}
            )
        write(asset_dir / "structures.json", known)
    return {
        "experiment_id": eid,
        "directory": str(directory),
        "status": "registered",
        "preflight": binding["preflight"],
    }


def _function(adapter, frame, model, decision_dates):
    monthly = frame.reindex(list(map(str, decision_dates)))

    def calculate(weights, atoms):
        if adapter is models:
            # Built-in paths are pointwise. Use the frozen monthly values
            # directly, including QQQ's alternatives without daily history.
            return adapter.path(pd.DataFrame(atoms), model, weights).to_numpy()
        if not set(weights) <= set(frame):
            raise ValueError("neighbor requires unavailable daily path inputs")
        full = frame
        for key, values in atoms.items():
            if key in monthly and not np.array_equal(values, monthly[key].to_numpy(), equal_nan=True):
                if not np.all(np.asarray(values) == 5):
                    raise ValueError("unsupported feature modification")
                if full is frame:
                    full = frame.copy()
                full[key] = 5.0
        return adapter.path(full, model, weights).reindex(list(map(str, decision_dates))).to_numpy()

    return calculate


def evaluate_model(case, model, adapter, registration, case_id, directory):
    inputs, frame = case.inputs, case.frame
    monthly = (
        case.monthly_frame if case.monthly_frame is not None else frame.reindex(list(map(str, inputs.decision_dates)))
    )
    daily = adapter.path(frame, model)
    scores = daily.reindex(list(map(str, inputs.decision_dates))).to_numpy()
    if not np.isfinite(scores).all():
        raise ValueError("candidate missing required monthly features; no imputation")
    atoms = {key: monthly[key].to_numpy() for key in monthly}
    mapping_neighbors = []
    for changed in adapter.mapping_neighbors(model):
        mapping_neighbors.append(adapter.path(frame, changed).reindex(monthly.index).to_numpy())
    if registration["profile"].get("model_adapter"):
        for day in inputs.decision_dates:
            prefix = adapter.path(frame.loc[frame.index <= str(day)], model)
            if not np.isclose(prefix.iloc[-1], daily.loc[str(day)], rtol=0, atol=1e-12, equal_nan=True):
                raise ValueError("custom model causal prefix parity failed")
    result = evaluate_candidate(
        inputs,
        model["coefficients"],
        atoms,
        universe=case.universe,
        aliases=case.aliases,
        identity={
            "asset": registration["asset"],
            "candidate_id": model["id"],
            "case_id": case_id,
            "experiment_id": registration["experiment_id"],
        },
        daily_scores=scope(daily, inputs),
        continuous_mapping=True,
        path_function=_function(adapter, frame, model, inputs.decision_dates),
        mapping_neighbor_scores=mapping_neighbors,
    )
    replay = replay_daily(inputs, scores)
    baseline = replay_daily(inputs, np.full(len(scores), 5.0))
    result.update(
        quality=quality_auditor()(scope(daily, inputs), inputs.market),
        scenarios=scenarios(inputs, scores),
        trade=trade_stats(inputs, replay, scores),
        target_sensitivity=month_end_sensitivity(daily, inputs),
        quantitative_constraints=quantitative_constraints(inputs, replay, baseline),
        total_return=float(replay.daily_nav[-1] - 1),
        baseline_total_return=float(baseline.daily_nav[-1] - 1),
        historical_pit=registration["profile"]["historical_pit"],
        sample_identity=case.sample_identity,
    )
    result["ablations"] = {}
    for label, changed in adapter.ablations(model).items():
        curve = adapter.path(frame, changed)
        values = curve.reindex(list(map(str, inputs.decision_dates))).to_numpy()
        if not np.isfinite(values).all():
            result["ablations"][label] = {"status": "unverified", "reason": "missing input"}
            continue
        replay_deleted = replay_daily(inputs, values)
        result["ablations"][label] = {
            "model": changed,
            "metrics": metrics(inputs, replay_deleted),
            "quality": quality_auditor()(scope(curve, inputs), inputs.market),
            "scenarios": scenarios(inputs, values),
            "delta_cagr_full_minus_deleted": replay.cagr - replay_deleted.cagr,
            "delta_drawdown_full_minus_deleted": replay.max_drawdown - replay_deleted.max_drawdown,
            "no_refitting_or_weight_redistribution": True,
        }
    pd.DataFrame(
        {
            "date": inputs.dates,
            "candidate_nav": replay.daily_nav,
            "baseline_nav": baseline.daily_nav,
            "candidate_weight": replay.daily_weight,
        }
    ).to_csv(directory / f"{model['id']}-{case_id}-nav.csv.gz", index=False)
    pd.DataFrame({"date": daily.index, "score": daily.to_numpy()}).to_csv(
        directory / f"{model['id']}-{case_id}-scores.csv.gz", index=False
    )
    return clean(result)


def run(directory, root=ASSETS):
    if read(Path(directory) / "preregistration.json").get("evaluation_kind") == "long_horizon":
        from . import long_horizon_research
        return long_horizon_research.run(directory)
    directory = Path(directory).resolve()
    with locked(directory / ".run.lock"):
        registration = verify_bindings(directory)
        data = load_cases(registration["profile"])
        adapter = load_model_adapter(registration["profile"])
        state = read(directory / "status.json")
        if state["status"] in ("complete", "closed"):
            verify_results(directory)
            return read(directory / "report.json")
        state.update(status="running", updated_at=now())
        write(directory / "status.json", state)
        try:
            for model, (case_id, case) in itertools.product(registration["plan"]["candidates"], data.items()):
                checkpoint = directory / f"{model['id']}-{case_id}-result.json"
                if checkpoint.exists():
                    for name, digest in read(checkpoint)["artifact_hashes"].items():
                        if sha(directory / name) != digest:
                            raise ValueError("checkpoint changed; cannot resume")
                    continue
                row = evaluate_model(case, model, adapter, registration, case_id, directory)
                names = [f"{model['id']}-{case_id}-nav.csv.gz", f"{model['id']}-{case_id}-scores.csv.gz"]
                row["artifact_hashes"] = {name: sha(directory / name) for name in names}
                write(checkpoint, row, exclusive=True)
                state["completed"] = [
                    [m["id"], key]
                    for m, key in itertools.product(registration["plan"]["candidates"], data)
                    if (directory / f"{m['id']}-{key}-result.json").exists()
                ]
                write(directory / "status.json", state)
            verify_bindings(directory)
            report = build_report(directory)
            if (directory / "report.json").exists() and read(directory / "report.json") != report:
                raise ValueError("unsealed report differs from resumed results")
            write(directory / "report.json", report)
            (directory / "report.md").write_text(render_report(report))
            manifest = {
                str(p.relative_to(directory)): sha(p)
                for p in sorted(directory.iterdir())
                if p.is_file() and p.name not in ("status.json", ".run.lock", "evidence-manifest.json")
            }
            if (directory / "evidence-manifest.json").exists() and read(
                directory / "evidence-manifest.json"
            ) != manifest:
                raise ValueError("frozen manifest differs from resumed results")
            write(directory / "evidence-manifest.json", manifest)
            state.update(status="complete", updated_at=now())
            write(directory / "status.json", state)
            asset_dir = asset_directory(registration["asset"], root)
            with locked(asset_dir / ".workflow.lock"):
                append(
                    asset_dir / "experiments.jsonl",
                    {
                        "experiment_id": registration["experiment_id"],
                        "campaign_id": registration["plan"]["campaign_id"],
                        "directory": str(directory),
                        "status": "complete",
                        "at": now(),
                    },
                )
                current = read(asset_dir / "current.json")
                if registration["plan"].get("purpose") == "reproduction":
                    current.update(
                        latest_reproduction=registration["experiment_id"],
                        reproduction_report=str(directory / "report.md"),
                        reproduction_summary=report["summary"],
                        updated_at=now(),
                    )
                else:
                    current.update(
                        latest_experiment=registration["experiment_id"],
                        latest_report=str(directory / "report.md"),
                        research_status="research_completed",
                        last_result=report["summary"],
                        updated_at=now(),
                    )
                write(asset_dir / "current.json", current)
            return report
        except Exception as exc:
            state.update(status="interrupted", error=str(exc), updated_at=now())
            write(directory / "status.json", state)
            raise


def verify_results(directory):
    if read(Path(directory) / "preregistration.json").get("evaluation_kind") == "long_horizon":
        from . import long_horizon_research
        return long_horizon_research.verify_results(directory)
    for name, digest in read(directory / "evidence-manifest.json").items():
        if sha(directory / name) != digest:
            raise ValueError("frozen result changed: " + name)


def build_report(directory):
    if read(Path(directory) / "preregistration.json").get("evaluation_kind") == "long_horizon":
        from . import long_horizon_research
        return long_horizon_research.report(directory)
    registration = verify_bindings(directory)
    rows = [read(p) for p in sorted(directory.glob("*-result.json"))]
    main = registration["plan"]["main_case"]
    ranked = rank_candidates([r for r in rows if r["case_id"] == main])
    candidates = registration["plan"]["candidates"]
    eligible = [
        m["id"]
        for m in candidates
        if all(
            r["quality"]["status"] == "passed" and all(v is True for v in r["checks"].values())
            for r in rows
            if r["candidate_id"] == m["id"]
        )
    ]
    return {
        "asset": registration["asset"],
        "experiment_id": registration["experiment_id"],
        "main_case": main,
        "contracts": registration["contracts"],
        "rows": rows,
        "economic_ranking": [r["candidate_id"] for r in ranked],
        "economic_and_quality_eligible": eligible,
        "summary": {
            "candidates": len(candidates),
            "case_evaluations": len(rows),
            "eligible": eligible,
            "independent_evidence": "unverified",
            "formal_promotion": False,
        },
        "optimization_objective": "higher CAGR and shallower drawdown than same-condition 75% asset + 25% cash",
        "constraints": "common economic v1 plus score-quality v2; failure and unknown retained",
        "same_history_search_is_independent_validation": False,
        "changes_live_state": False,
    }


def render_report(report):
    lines = [
        f"# {report['asset']} 研究结果",
        "",
        report["optimization_objective"],
        "",
        report["constraints"],
        "",
        "收益与回撤均按完整精度判断；负回撤越接近0越好。约束通过不代表正式晋升。",
        "",
    ]
    for case in dict.fromkeys(row["case_id"] for row in report["rows"]):
        rows = [r for r in report["rows"] if r["case_id"] == case]
        lines += [
            f"## {case}",
            "",
            "| 策略 | 年化 | 对照年化 | 累计 | 回撤 | 对照回撤 | 延迟高成本年化 | 波动 | 夏普 | 换手 | 均仓 | 因子 | 较差持有期超额 | 共同约束 | 分数质量 | 反向配对 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---:|",
        ]

        def percent(value):
            return f"{value:.2%}" if value is not None else "未验证"

        for r in rows:
            m, b = r["metrics"], r["baseline"]
            checks = r["checks"].values()
            state = (
                "失败" if any(v is False for v in checks) else "通过" if all(v is True for v in checks) else "未验证"
            )
            values = [
                r["candidate_id"],
                percent(m["cagr"]),
                percent(b["cagr"]),
                percent(r["total_return"]),
                percent(m["max_drawdown"]),
                percent(b["max_drawdown"]),
                percent(r["scenarios"]["lag1_cost0.001"]["candidate"]["cagr"]),
                percent(m["volatility"]),
                f"{m['sharpe']:.3f}" if m["sharpe"] is not None else "未验证",
                percent(m["turnover"]),
                percent(m["average_weight"]),
                str(r["active_expression_count"]),
                percent(m["worst_rolling_excess"]),
                state,
                r["quality"]["status"],
                percent(r["trade"]["opposite_matched_20session_fraction"]),
            ]
            lines.append("| " + " | ".join(values) + " |")
        lines += [
            "",
            "完整逐项经济/质量约束、六情景、单项与联合/映射删项、起点、同均仓位、3/30、现金、换手与末5日敏感度见 report.json。",
            "",
        ]
    lines += ["独立证据与历史PIT分别记录；同历史继续探索不形成独立验证。", ""]
    return "\n".join(lines)


def report(directory):
    if read(Path(directory) / "preregistration.json").get("evaluation_kind") == "long_horizon":
        from . import long_horizon_research
        return long_horizon_research.report(directory)
    directory = Path(directory).resolve()
    verify_results(directory)
    registration = read(directory / "preregistration.json")
    applicability = (
        "current"
        if all(
            Path(p).exists() and sha(p) == digest
            for p, digest in {**registration["contracts"], **registration["code"]}.items()
        )
        else "pending_re_evaluation"
    )
    return {
        "report": str(directory / "report.md"),
        "details": str(directory / "report.json"),
        "current_standard_applicability": applicability,
        "summary": read(directory / "report.json")["summary"],
    }


def closeout(directory, conclusions, root=ASSETS):
    if read(Path(directory) / "preregistration.json").get("evaluation_kind") == "long_horizon":
        from . import long_horizon_research
        return long_horizon_research.closeout(directory, conclusions)
    directory = Path(directory).resolve()
    registration = read(directory / "preregistration.json")
    state = read(directory / "status.json")
    allowed = {"conclusion", "lessons", "next_steps", "restart_conditions"}
    if set(conclusions) != allowed:
        raise ValueError("closeout requires exactly conclusion/lessons/next_steps/restart_conditions")
    for lesson in conclusions["lessons"]:
        for key in ("hypothesis", "finding", "scope", "status", "evidence"):
            if not lesson.get(key):
                raise ValueError("lesson missing " + key)
    if state["status"] not in ("complete", "registered", "interrupted", "closed"):
        raise ValueError("cannot close a running experiment")
    if (directory / "evidence-manifest.json").exists():
        verify_results(directory)
    asset_dir = asset_directory(registration["asset"], root)
    with locked(asset_dir / ".workflow.lock"):
        path = directory / "closeout.json"
        if path.exists():
            value = read(path)
            if {key: value[key] for key in allowed} != conclusions:
                raise ValueError("closeout already frozen; cannot overwrite prior conclusions")
        else:
            value = {
                "experiment_id": registration["experiment_id"],
                "at": now(),
                "completed_evaluation": state["status"] == "complete",
                **conclusions,
            }
            write(path, value, exclusive=True)
        known = {
            json.loads(line).get("lesson_id")
            for line in (asset_dir / "lessons.jsonl").read_text().splitlines()
            if line.strip()
        }
        for lesson in conclusions["lessons"]:
            lid = fingerprint({"experiment_id": registration["experiment_id"], **lesson})
            if lid not in known:
                append(
                    asset_dir / "lessons.jsonl",
                    {**lesson, "experiment_id": registration["experiment_id"], "lesson_id": lid},
                )
        current = read(asset_dir / "current.json")
        reproduction = registration["plan"].get("purpose") == "reproduction"
        if reproduction:
            current.update(reproduction_closeout=conclusions["conclusion"], updated_at=now())
        else:
            current.update(
                research_status="closed",
                conclusion=conclusions["conclusion"],
                next_steps=conclusions["next_steps"],
                restart_conditions=conclusions["restart_conditions"],
                updated_at=now(),
            )
        write(asset_dir / "current.json", current)
        marker = f"<!-- closeout:{registration['experiment_id']} -->"
        summary = asset_dir / "CURRENT.md"
        if marker not in summary.read_text():
            label = "复现验收" if reproduction else "批次收尾"
            with summary.open("a") as stream:
                stream.write(
                    f"\n{marker}\n## {value['at']} {label}\n\n{conclusions['conclusion']}\n\n下一步：{conclusions['next_steps']}\n\n重启条件：{conclusions['restart_conditions']}\n\n证据：{directory}\n"
                )
        if not any(
            event.get("experiment_id") == registration["experiment_id"] and event.get("status") == "closed"
            for event in events(asset_dir)
        ):
            append(
                asset_dir / "experiments.jsonl",
                {
                    "experiment_id": registration["experiment_id"],
                    "campaign_id": registration["plan"]["campaign_id"],
                    "directory": str(directory),
                    "status": "closed",
                    "at": now(),
                },
            )
    state.update(status="closed")
    write(directory / "status.json", state)
    return value

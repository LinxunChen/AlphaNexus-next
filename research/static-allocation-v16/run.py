"""Dedicated V16 process: frozen inputs, explicit budgets, local outputs only."""
import argparse
import gzip
import hashlib
import itertools
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT / "src"), str(HERE / "engine")]

from investment_assistant.research_boundary import install

install()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n")
    temporary.replace(path)


def verify():
    provenance = json.loads((HERE / "provenance.json").read_text())
    for name, expected in provenance["files"].items():
        path = (HERE / name).resolve()
        if not path.is_relative_to(HERE) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("V16 implementation fingerprint mismatch: " + name)


def verify_preflight_materials():
    for name, expected in json.loads((HERE / "preflight-materials.json").read_text()).items():
        path = (ROOT / name).resolve()
        if not path.is_relative_to(ROOT) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("V15 preflight material fingerprint differs")


def context(snapshot=None):
    from alphanexus.backtest.portfolio_research import _filter_static_input_window
    from alphanexus.backtest.portfolio_strategy import prepare_portfolio_market_inputs
    from alphanexus.backtest.static_allocation_batch import BatchInputs

    from investment_assistant.static_snapshot import load_snapshot_input
    if (ROOT / "data/personal/installed.json").is_file():
        if not snapshot or not snapshot.is_dir() or not snapshot.resolve().is_relative_to(ROOT / "data/local-artifacts"):
            raise ValueError("personal installations require an independently refreshed canonical snapshot")
        verify()
        for name, expected in json.loads((HERE / "inputs.json").read_bytes()).items():
            if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != expected:
                raise ValueError("static method inputs changed")
    else:
        from investment_assistant.static_research import validate_static

        validate_static(ROOT / "research/static-allocation")
    frozen = ROOT / "research/static-allocation/V16"
    spec = json.loads((frozen / "spec.json").read_text())
    config = json.loads((HERE / "portfolio_strategies.json").read_text())
    snapshot = snapshot or frozen / "input-snapshot.json.gz"
    if snapshot.is_file() and snapshot.resolve() != (frozen / "input-snapshot.json.gz").resolve():
        raise ValueError("external input needs a governed canonical snapshot directory")
    raw = load_snapshot_input(snapshot, config)
    if snapshot.is_dir():
        spec["universe"]["end_date"] = json.loads((snapshot / "manifest.json").read_text())["as_of"]
    raw = _filter_static_input_window(raw, spec)
    prepared = prepare_portfolio_market_inputs(strategy=config["strategies"]["core_cny_multi_asset"], config=config, bars=raw["bars"], calendars=raw["calendars"], macro_frame=raw["macro"], use_historical_proxies=True)
    if snapshot.is_dir():
        manifest = json.loads((snapshot / "manifest.json").read_text())
        expected_end = min(manifest["market_cutoffs"].values())
        if str(prepared["valuation_dates"][-1]) != expected_end:
            raise ValueError("prepared research sample does not reach declared market cutoffs")
    return spec, config, raw, BatchInputs(prepared)


def bind_experiment(directory, *, resume):
    """Refuse cached shards from any other complete execution identity."""
    paths = [HERE / "provenance.json", HERE / "run.py", HERE / "portfolio_strategies.json",
             HERE / "preflight-materials.json", ROOT / "src/investment_assistant/static_snapshot.py",
             directory / "spec.json", directory / "input-snapshot.json.gz"]
    identity = {str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else p.name:
                hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    path = directory / "execution-identity.json"
    if resume:
        if json.loads(path.read_text()) != identity:
            raise ValueError("experiment execution identity changed; use a new experiment")
    else:
        write(path, identity)


def diagnostic(directory, snapshot):
    from alphanexus.backtest.portfolio_research import _write_input_snapshot
    from alphanexus.backtest.portfolio_research_audit import _review_payload, semantic_input_hash
    from alphanexus.backtest.portfolio_research_reassessment import controlled_variants
    from alphanexus.backtest.static_allocation_parameters import GROUPS, cells_from_formal_core_strategy, fingerprint
    from alphanexus.backtest.static_allocation_v9 import replay_record, scalar_parity
    from alphanexus.backtest.static_allocation_v10 import severe_drawdown_mean
    from alphanexus.backtest.static_allocation_v13_research import (
        _cells_from_indices,
        _refinement_indices,
        _Retention,
        _screen_stage,
        _valid_cells,
    )
    from alphanexus.backtest.static_allocation_v14 import monthly_3_30_policy
    from alphanexus.backtest.static_allocation_v16 import (
        V16_PROTOCOL,
        candidate_tier_v16,
        enrich_review_v16,
        enrich_screening_v16,
        style_rankings_v16,
    )
    from alphanexus.reporting.static_allocation_reader import parameter_tables, result_table, share_image, table
    from alphanexus.reporting.static_allocation_v14 import _write_curve_artifacts

    spec, config, raw, inputs = context(snapshot)
    config_bytes = (HERE / "portfolio_strategies.json").read_bytes()
    plan = {"kind": "diagnostic", "maximum_screened": 24, "maximum_complete_reviews": 3, "hypothesis": "Original V16 search/review/selection/report/audit interfaces work in isolation. Fixture-derived domain is only for execution validation.", "domain_source": "Frozen V16 parameters plus bounded block recombinations; not a fresh global search", "full_search": False, "protocol": V16_PROTOCOL, "implementation_sha256": hashlib.sha256((HERE / "provenance.json").read_bytes()).hexdigest(), "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "config_sha256": hashlib.sha256(config_bytes).hexdigest(), "snapshot_semantic_hash": semantic_input_hash(raw, end_date=spec["universe"]["end_date"])}
    if (directory / "preregistration.json").exists() and json.loads((directory / "preregistration.json").read_text()) != json.loads(json.dumps(plan)):
        raise ValueError("diagnostic contract changed; use a new directory")
    write(directory / "preregistration.json", plan)
    spec["research_id"] = directory.name
    spec["diagnostic"] = plan
    write(directory / "spec.json", spec)
    _write_input_snapshot(directory / "input-snapshot.json.gz", spec_hash=fingerprint(spec), inputs=raw)
    cells = cells_from_formal_core_strategy(config["strategies"]["core_cny_multi_asset"])
    policy = monthly_3_30_policy(config["portfolio_layer"]["core_weight"])
    baseline, base_replay = replay_record(inputs, cells, policy)
    baseline["severe_drawdown_mean"] = float(severe_drawdown_mean(base_replay["navs"])[0])
    baseline["downside_capture_ratio"] = 100.0
    frozen = json.loads((HERE / "diagnostic-parameters.json").read_bytes())
    parameters = [row["parameters"] for row in frozen["representatives"]]
    levels = []
    for _, keys in GROUPS:
        choices = {}
        for row in [cells, *parameters]:
            block = {k: row[k] for k in keys}
            choices[fingerprint(block)] = block
        levels.append(list(choices.values()))
    anchors = [tuple(next(i for i, block in enumerate(levels[j]) if all(abs(block[k]-row[k]) < 1e-10 for k in keys)) for j, (_, keys) in enumerate(GROUPS)) for row in parameters]
    domain = []
    for indices in itertools.chain(anchors, itertools.product(*[range(len(level)) for level in levels])):
        if indices not in domain and _valid_cells(_cells_from_indices(cells, levels, indices), core_weight=0.8, fixed_satellite_gold=0.0, protocol=V16_PROTOCOL):
            domain.append(indices)
        if len(domain) == 20:
            break
    retention, seen, stages = _Retention(), set(), {}
    for name, rows in [("pilot", domain[:6]), ("coarse", domain[6:13]), ("global", domain[13:])]:
        stages[name] = _screen_stage(name=name, index_rows=rows, levels=levels, baseline_cells=cells, inputs=inputs, baseline=baseline, baseline_nav=base_replay["navs"][0], policy=policy, core_weight=0.8, fixed_satellite_gold=0.0, directory=directory, batch_size=8, retention=retention, seen=seen, progress=lambda *a: None, workers=1, protocol=V16_PROTOCOL, require_prevalidated=True, screening_enricher=enrich_screening_v16)
    refined = []
    for index in _refinement_indices(retention.rows(), levels, cells, limit=200):
        if index not in domain and _valid_cells(_cells_from_indices(cells, levels, index), core_weight=0.8, fixed_satellite_gold=0.0, protocol=V16_PROTOCOL):
            refined.append(index)
        if len(refined) == 4:
            break
    stages["refine-1"] = _screen_stage(name="refine-1", index_rows=refined, levels=levels, baseline_cells=cells, inputs=inputs, baseline=baseline, baseline_nav=base_replay["navs"][0], policy=policy, core_weight=0.8, fixed_satellite_gold=0.0, directory=directory, batch_size=8, retention=retention, seen=seen, progress=lambda *a: None, workers=1, protocol=V16_PROTOCOL, require_prevalidated=True, screening_enricher=enrich_screening_v16)
    records = retention.rows()
    queues = style_rankings_v16(records, baseline, core_weight=0.8, protocol=V16_PROTOCOL)
    write(directory / "screening-records.json", records)
    queue_ids = {style: [r["candidate_id"] for r in queue] for style, queue in queues.items()}
    write(directory / "selection.json", queue_ids)
    chosen = []
    for style in ["全局均衡型", "收益增强型", "稳健防守型", "少改动型"]:
        for row in queues.get(style, []):
            if row["candidate_id"] not in [r["candidate_id"] for r in chosen]:
                chosen.append({**row, "diagnostic_style": style})
                break
        if len(chosen) == 2:
            break
    if not chosen:
        raise ValueError("diagnostic domain produced no eligible review candidate")
    reviews = []
    for row in chosen:
        reviews.append({"candidate_id": row["candidate_id"], "style": row["diagnostic_style"], **_review_payload(inputs, row["parameters"], baseline, cells, policy=policy, core_weight=0.8, fixed_satellite_gold_weight=0.0, protocol=V16_PROTOCOL, classifier=candidate_tier_v16, review_enricher=enrich_review_v16)})
    # A fresh controlled structural diagnostic, with all original gates.
    label, variant = controlled_variants(chosen[0]["parameters"])[1]
    human = {"variant": label, **_review_payload(inputs, variant, baseline, cells, policy=policy, core_weight=0.8, fixed_satellite_gold_weight=0.0, protocol=V16_PROTOCOL, classifier=candidate_tier_v16, review_enricher=enrich_review_v16)}
    write(directory / "reviews.json", reviews)
    write(directory / "human-correction-audit.json", {"diagnostic_only": True, "changes_candidate_classification": False, "result": human})
    curves = []
    for row in chosen:
        record, replay = replay_record(inputs, row["parameters"], policy)
        curves.append({"style": row["diagnostic_style"], "curve": [{"trade_date": d.isoformat(), "nav": float(n)} for d, n in zip(inputs.dates, replay["navs"][0], strict=True)]})
    chart_result = {"baseline_curve": [{"trade_date": d.isoformat(), "nav": float(n)} for d, n in zip(inputs.dates, base_replay["navs"][0], strict=True)], "baseline": baseline, "representatives": [], "research_id": directory.name, "generated_at": datetime.now(UTC).isoformat()}
    _write_curve_artifacts(chart_result, directory, curves)
    share_image(directory / "allocation-share.png", chosen[0]["parameters"], variant, core=0.8, date_label=datetime.now(UTC).date().isoformat(), sample_label=inputs.dates[0].isoformat()+"—"+inputs.dates[-1].isoformat(), diagnostic=True)
    header = "# V16小预算全链路诊断\n\n仅验证执行链路；未完成全搜索，不形成推荐或认证。\n"
    sections = ["研究哲学", "研究设计", "诊断结果", "完整配置参数", "累计收益曲线", "大类配置", "小类配置", "人工校正", "执行规则", "证据与边界"]
    reader_rows = [("正式基准", baseline), *[(row["style"], row) for row in reviews], ("人工校正诊断", human)]
    evidence = {
        1: "保留原核心仓资产池与月度再平衡纪律；本轮只检验程序链路，不提出新投资选择。",
        2: f"共同样本{inputs.dates[0]}—{inputs.dates[-1]}，{len(inputs.dates)}个估值日。最多24套筛选、3次完整复核，原候选门槛不变；诊断域含冻结候选和有限参数重组。",
        3: result_table(reader_rows),
        4: parameter_tables(reader_rows),
        5: "![同源累计收益曲线](equity-curves.svg)",
        6: parameter_tables([(name, row) for name, row in reader_rows]),
        7: "各小类比例及分母见上表；代理切换、汇率和现金采用本轮冻结输入，未换为Web关注标的。",
        8: result_table([("量化诊断配置", reviews[0]), (label, human)]) + "\n\n人工变体仅作结构敏感性诊断，不改变候选等级。",
        9: "CNY100万元；决策收盘预算、下一本地开盘；每月全资产绝对3pp或相对30%触发，核心固定80%折算。原SOFR/Shibor和ACT365保留。",
        10: table(["诊断项", "实际结果"], [[row["style"], f"{row['tier']}；邻域{row['valid_neighbour_count']}；压力{len(row['stress_checks'])}项；FX={row['fx_stress_passed']}"] for row in reviews]) + "\n\n这些是有限域执行结果；没有全局搜索收敛或新正式认证。完整逐项证据在技术附件。",
    }
    text = header + "\n".join(f"\n## {i}. {title}\n\n" + evidence[i] for i, title in enumerate(sections, 1))
    (directory / "report.md").write_text(text + "\n")
    (directory / "technical-appendix.md").write_text("# 诊断技术附件\n\n" + json.dumps({"stages": stages, "reviews": reviews, "human": human}, ensure_ascii=False, indent=2) + "\n")
    # Independent replay and re-selection from persisted records, not stored flags.
    saved = json.loads((directory / "screening-records.json").read_text())
    reranked = style_rankings_v16(saved, baseline, core_weight=0.8, protocol=V16_PROTOCOL)
    parity = scalar_parity(inputs, [r["allocation"] for r in chosen], policies=[policy])
    artifact_hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.iterdir() if p.is_file() and p.name not in {"certification.json", "workflow-status.json"}}
    audit = {"certification_status": "not_certified_diagnostic", "calculation": parity, "selection_recomputed": queue_ids == {s: [r["candidate_id"] for r in q] for s, q in reranked.items()}, "input_semantic_hash": semantic_input_hash(raw, end_date=spec["universe"]["end_date"]), "artifacts": artifact_hashes, "search_complete": False, "formal_promotion": False}
    write(directory / "certification.json", audit)
    return {"status": "passed" if parity["passed"] and audit["selection_recomputed"] else "failed", "action": "diagnose", "screened": len(seen), "complete_reviews": len(reviews)+1, "stages": ["contract", "input", "search", "refinement", "complete_review", "selection", "human_correction", "report", "audit"], "full_search": False, "certification_status": audit["certification_status"], "directory": str(directory)}


def full_action(action, directory, snapshot, authorized):
    from alphanexus.backtest.portfolio_research import _write_input_snapshot, validate_research_spec
    from alphanexus.backtest.portfolio_research_audit import audit_portfolio_research
    from alphanexus.backtest.static_allocation_parameters import fingerprint
    from alphanexus.backtest.static_allocation_v16 import run_static_allocation_v16
    from alphanexus.reporting.static_allocation_reader import render_reader

    result_path = directory / "result.json"
    if action in {"run", "resume"}:
        if not authorized:
            raise ValueError("full search not authorized")
        verify_preflight_materials()
        if action == "resume":
            bind_experiment(directory, resume=True)
            from alphanexus.backtest.portfolio_research import _load_input_snapshot
            spec = json.loads((directory / "spec.json").read_text())
            config = json.loads((HERE / "portfolio_strategies.json").read_text())
            raw = _load_input_snapshot(directory / "input-snapshot.json.gz", expected_spec_hash=fingerprint(spec))
        else:
            if (directory / "spec.json").exists():
                raise ValueError("existing experiment must use resume, not run")
            spec, config, raw, _ = context(snapshot)
            spec["research_id"] = directory.name
            if snapshot is not None:
                spec.pop("frozen_input_reuse", None)
            dependencies = ROOT / "data/local-artifacts/static-allocation/source/dependencies"
            for entry in [*spec["compatibility_inputs"], spec["preflight_input"], *([spec["frozen_input_reuse"]] if "frozen_input_reuse" in spec else [])]:
                path = ROOT / "data/local-artifacts/static-allocation-full/source/V15-preflight/result.json" if entry is spec["preflight_input"] else dependencies / entry["path"]
                if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
                    raise ValueError("historical input fingerprint differs")
                entry["path"] = str(path.relative_to(ROOT))
            spec = validate_research_spec(spec, config=config).data
            write(directory / "spec.json", spec)
            _write_input_snapshot(directory / "input-snapshot.json.gz", spec_hash=fingerprint(spec), inputs=raw)
            bind_experiment(directory, resume=False)
        result = run_static_allocation_v16(spec, inputs=raw, config=config, artifact_root=directory.parent, workers=2, batch_size=512, progress=lambda *a: None)
        write(result_path, result)
        return {"status": "calculated", "action": action, "directory": str(directory), "next": "audit", "formal_promotion": False}
    if action == "audit":
        if snapshot is None:
            raise ValueError("audit needs an explicit independent comparison snapshot")
        bind_experiment(directory, resume=True)
        cert = audit_portfolio_research(result_path, db_path=snapshot)
        return {"status": "passed" if cert["certification_status"] == "certified" else "failed", "action": action, "certification": cert, "formal_promotion": False}
    if action == "render":
        from alphanexus.reporting.static_allocation_v16 import _certification_is_current
        cert = json.loads((directory / "certification.json").read_text())
        if not _certification_is_current(cert, result_path):
            raise ValueError("cannot render a recommendation before independent certification")
        bind_experiment(directory, resume=True)
        render_reader(result_path)
        return {"status": "passed", "action": action, "directory": str(directory), "formal_promotion": False}
    raise ValueError("unsupported full workflow action")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action")
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--authorize-full-search", action="store_true")
    args = parser.parse_args()
    directory = args.directory.resolve()
    try:
        verify()
        if args.action == "status":
            print((directory / "workflow-status.json").read_text())
            return
        directory.mkdir(parents=True, exist_ok=True)
        if args.action == "check-snapshot":
            _, _, _, inputs = context(args.snapshot)
            result = {"status": "passed", "valuation_days": len(inputs.dates), "sample_end": str(inputs.dates[-1]), "action": args.action}
        elif args.action == "preflight":
            from alphanexus.backtest.portfolio_research import validate_research_spec
            from alphanexus.backtest.static_allocation_v16 import run_v15_preflight
            verify_preflight_materials()
            spec, config, _, _ = context(args.snapshot)
            validate_research_spec(spec, config=config)
            preflight = run_v15_preflight(v15_directory=ROOT / "data/local-artifacts/static-allocation-full/source/V15-preflight", output_path=directory / "v15-preflight.json")
            result = {"status": "passed", "action": args.action, "preflight": preflight, "full_search": False}
        elif args.action == "diagnose":
            result = diagnostic(directory, args.snapshot)
        else:
            result = full_action(args.action, directory, args.snapshot, args.authorize_full_search)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        result = {"status": "failed", "action": args.action, "reason": str(exc), "formal_promotion": False}
    write(directory / "workflow-status.json", result)
    print(json.dumps(result, ensure_ascii=False, default=str))
    raise SystemExit(1 if result["status"] == "failed" else 0)


if __name__ == "__main__":
    main()

"""Asset-neutral pre-route gate. Score prerequisite and actual release remain distinct."""

import json
from calendar import monthrange
from pathlib import Path

import pandas as pd

from .market_clock import sessions
from .score_iteration import read, sha
from .score_meaning_v7 import QUALITY, verify_artifact

SCHEMA = "score-release-preflight-v1"
PHASES = ("month_end", "day5", "day10", "day15")


def reference(parent, item):
    path = (parent / item["path"]).resolve(strict=True)
    if sha(path) != item["sha256"]:
        raise ValueError("preflight evidence fingerprint changed")
    return path


def validate(path, *, primary=None):
    """Recompute every declared native primary/auxiliary case, including sample dates."""
    path = Path(path).resolve(strict=True)
    p = read(path)
    from .score_promotion_report import PACKAGE, ledger_path, validate_package
    if p.get("schema_version") == PACKAGE:
        r = validate_package(p, ledger_path(primary))
        return dict(status="score_prerequisite_passed", asset=r["asset"], model_version=r["model_version"],
                    model_definition_id=r["model_definition_id"], promotion_report_id=r["report_id"],
                    preflight_sha256=sha(path), changes_live_state=False)
    if p.get("schema_version") != SCHEMA or p.get("quality_standard") != QUALITY:
        raise ValueError("new score release requires current unified quality preflight")
    if p.get("purpose") != "ordinary_return_opportunity":
        raise ValueError("risk-state purpose cannot claim opportunity-score qualification")
    protocol = read(reference(path.parent, p["protocol"]))
    if (
        protocol["asset"] != p["asset"]
        or not protocol["clocks"]
        or len(set(protocol["clocks"])) != len(protocol["clocks"])
    ):
        raise ValueError("predeclared asset/clocks required")
    expected = {(clock, phase) for clock in protocol["clocks"] for phase in PHASES}
    actual = {(c["clock"], c["phase"]) for c in p["cases"]}
    if actual != expected or len(p["cases"]) != len(expected):
        raise ValueError("every predeclared clock and monthly phase required exactly once")
    checked = []
    algorithm_cases = []
    main_daily = None
    for c in p["cases"]:
        subject = c["sample_identity"]
        if subject.get("kind") != "native" or subject.get("subject") != p["asset"]:
            raise ValueError("proxy/index cases cannot qualify native product release")
        is_primary = c['clock'] == protocol.get('primary_clock', protocol['clocks'][0]) and c['phase'] == 'month_end'
        report = verify_artifact(
            reference(path.parent, c["report"]),
            p["asset"],
            p["model_definition_id"],
            root=path.parents[0] if p.get("restrict_inputs_to_package") else None,
            require_passed=is_primary,
        )
        d = report["definition"]
        from .score_meaning_v2 import _inputs
        from .score_meaning_v7 import rank_review as rank_screen

        _, raw = _inputs(reference(path.parent, c["report"]).parent / "plan.json", ("outcomes", "rank_reference"))
        _, algorithm_inputs = _inputs(reference(path.parent, c["report"]).parent / "plan.json", ("outcomes", "rank_reference", "daily"))
        algorithm_cases.append((dict(clock=c["clock"], role="primary" if c["phase"] == "month_end" else "auxiliary"),
                                d, {key: pd.DataFrame(value) for key, value in algorithm_inputs.items()}))
        if c["clock"] == protocol.get("primary_clock", protocol["clocks"][0]) and c["phase"] == "month_end":
            _, daily_inputs = _inputs(reference(path.parent, c["report"]).parent / "plan.json", ("daily",))
            main_daily = pd.DataFrame(daily_inputs["daily"])[["date", "score"]].reset_index(drop=True)
        from .score_phase_coverage import validate as validate_cohort

        coverage = validate_cohort(d, raw["outcomes"], c["phase"])
        rank = rank_screen(raw["outcomes"], raw["rank_reference"], sampling_role=d['sampling_role'])
        if is_primary and rank["status"] != "passed":
            raise ValueError("original G/order/risk must pass; distribution cannot repair it")
        role = "primary" if c["phase"] == "month_end" else "auxiliary"
        if d["market"] != p["market"] or d["clock"] != c["clock"] or d["sampling_role"] != role:
            raise ValueError("report market/clock/role differs from release protocol")
        for date in d["evaluation_signal_dates"]:
            year, month = int(date[:4]), int(date[5:7])
            native = sessions(
                f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{monthrange(year, month)[1]}", p["market"]
            )
            ordinal = -1 if role == "primary" else int(c["phase"][3:]) - 1
            if date != native[ordinal]:
                raise ValueError("report origins differ from actual native monthly phase")
        checked.append(
            dict(
                clock=c["clock"],
                phase=c["phase"],
                status=report["objective_status"],
                report_sha256=c["report"]["sha256"],
                cohort=coverage,
                quality_checks=report['quality_checks'],
            )
        )
    from .score_algorithm_review import admission

    if not p.get("algorithm_review") or not protocol.get("algorithm_definition_id"):
        raise ValueError("formal release requires the algorithm-stage admission record")
    from .artifact_store import evidence_path

    with evidence_path(path.parent, p["algorithm_review"]) as algorithm:
        admission(algorithm, asset=p["asset"],
                  algorithm_definition_id=protocol["algorithm_definition_id"], cases=algorithm_cases)
    strategy_spec = p["strategy"]
    from .score_strategy_review import review as strategy_review

    strategy_path = reference(path.parent, strategy_spec["report"])
    args = [reference(path.parent, strategy_spec[k]) for k in ("inputs", "candidate", "old_scores")]
    strategy_daily = pd.read_csv(args[1], float_precision="round_trip")[["date", "score"]].reset_index(drop=True)
    if main_daily is None or not main_daily.equals(strategy_daily):
        raise ValueError("strategy candidate must equal the qualified primary daily score path")
    # Executed monthly decisions must stay inside the qualified score regions.
    # A display-only observation of an unsupported region uses the separate
    # research-observation route, not an automatically traded qualified score.
    for c in p["cases"]:
        report = read(reference(path.parent, c["report"]))
        if c['clock'] == protocol.get('primary_clock', protocol['clocks'][0]) and c['phase'] == 'month_end' and report["usage_scope"]["unsupported_regions"]:
            raise ValueError("automatic strategy requires supported score regions; restrict use or research-observation stage")
    strategy = strategy_review(*args, model_definition_id=p["model_definition_id"])
    if strategy != read(strategy_path):
        raise ValueError("strategy/four-control result differs from recomputation")
    from .score_basic_quality import aggregate
    return dict(
        status="score_prerequisite_passed",
        asset=p["asset"],
        model_definition_id=p["model_definition_id"],
        cases=checked,
        preflight_sha256=sha(path),
        engineering_status="eight_actual_release_gates_still_required",
        changes_live_state=False,
        quality_checks=aggregate(checked, primary_clock=protocol.get('primary_clock', protocol['clocks'][0])),
        strategy_function_check='completed',
    )


def _quiescent(primary, *, promotion_report_id=None):
    # The frozen historical research-observation implementation calls this gate
    # with only a database. Keep its read-only/continuation fingerprints intact.
    if not promotion_report_id:
        raise ValueError("研究观察只可隔离验证；线上切换须通过正式晋升并取得用户批准")
    from .storage import connection

    with connection(Path(primary), readonly=True) as c:
        for table in ("runtime_ticks", "runs"):
            if c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                if c.execute(f"SELECT 1 FROM {table} WHERE status='running'").fetchone():
                    raise ValueError("existing writer must be quiescent before route apply")


def _apply_preflight(primary, package_path, readiness, now, **route):
    from .score_release_workflow import verify_ready
    if not readiness:
        raise ValueError("正式晋升须有工程验收准备记录和用户明确批准")
    package = read(package_path)
    timing_only = package.get("upgrade_mode") == "timing"
    if timing_only:
        from .score_release_workflow import qqqm_timing_route
        if qqqm_timing_route(package):
            if route.get("prepared") or not route.get("tracking_id") or not route.get("bundle"):
                raise ValueError("QQQM 时效替换必须绑定独立跟踪账户和模型包")
        elif package.get("asset") == "QQQM" or not route.get("prepared"):
            raise ValueError("时效替换必须使用独立观察库")
    stage = "research-observation" if timing_only else "qualified-score"
    receipt = verify_ready(readiness, primary=primary, package=package_path, stage=stage,
                           now=now, applying=True, **route)
    identity = receipt["identity"]
    if timing_only:
        from .score_promotion_report import ledger_path, validate_package
        report = validate_package(read(package_path), ledger_path(primary), require_approval=True)
        if (report["decision"] != "timing_eligible" or receipt["promotion"]["report_id"] != report["report_id"]):
            raise ValueError("缺少时效切换的同版批准")
    from .factor_candidate import release_evidence
    from .factor_model_registry import check_service_catalogues
    database = route.get("prepared", primary)
    inputs = release_evidence(identity, read(package_path), primary, now, database=database)
    keys = ("asset", "use", "version", "fields")
    if not inputs or any(inputs[k] != receipt["factor_inputs"][k] for k in ("asset", "use", "fields")):
        raise ValueError("实际切换库与隔离候选的 L2 依赖不一致")
    contract = {k: inputs[k] for k in keys}
    check_service_catalogues(primary, package_path, now, contract)
    return dict(status="score_prerequisite_passed", asset=identity["asset"], model_version=identity["model_version"],
                model_definition_id=identity["model_definition_id"], promotion_report_id=receipt["promotion"]["report_id"],
                target=identity["target"], factor_inputs=contract, preflight_sha256=sha(package_path),
                original_sha256=inputs["preview_record_sha256"], snapshot_sha256=inputs["snapshot_sha256"])


def route_observation(primary, prepared_path, package_path, *, now, readiness=None):
    """The supported operator route for new qualified scores. Rollback is separate."""
    if not readiness:
        raise ValueError("正式晋升须有工程验收准备记录和用户明确批准")
    from .score_promotion_report import hold_approved_decision, ledger_path
    with hold_approved_decision(ledger_path(primary)):
        checked = _apply_preflight(primary, package_path, readiness, now, prepared=prepared_path)
        return _route_prepared(primary, prepared_path, checked, now)


def _route_prepared(primary, prepared_path, checked, now):
    _quiescent(primary, promotion_report_id=checked["promotion_report_id"])
    from .factor_model_registry import register
    from .observation_models import model_for_path
    from .score_admission import score_eligible
    from .storage import connection
    from .x0599_runtime import activation_valid, verify_retained

    path = Path(prepared_path).resolve(strict=True)
    symbol = checked["asset"]
    with connection(path, readonly=True) as c:
        value = activation_valid(c)
        verify_retained(c)
        model_for_path(path, symbol=symbol)
        if (value["symbol"] != symbol or value["model_definition_id"] != checked["model_definition_id"]
                or value["model_version"] != checked["model_version"]):
            raise ValueError("prepared runtime differs from recomputed score preflight")
        # Keep the legacy observation-specific checks in addition to the common readiness gate.
        if value.get("stage") or value["model_version"] in {
            "563020-SG041-v1", "518850-DOWN-ATAN-MEM3-v1", "BRK-B-X-v1", "BRK-B-X-CAL-v2", "BRK-B-X-CAL-v3",
        }:
            attempt = c.execute("SELECT payload FROM score_attempts ORDER BY id DESC LIMIT 1").fetchone()
            latest = c.execute("SELECT payload FROM score_records ORDER BY rowid DESC LIMIT 1").fetchone()
            last = json.loads(attempt[0]) if attempt else {}
            original = json.loads(latest[0]) if latest else {}
            if (last.get("status") != "complete" or last.get("target") != checked["target"]
                    or original.get("model_version") != checked["model_version"]
                    or not score_eligible(c, original, now=now)
                    or not c.execute("SELECT 1 FROM score_history_archives LIMIT 1").fetchone()):
                raise ValueError("实际切换库的当前评分或历史档案未就绪")
    with connection(Path(primary)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS observation_models(symbol TEXT PRIMARY KEY,path TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS observation_model_history(symbol TEXT NOT NULL,path TEXT NOT NULL,
                     registered_at TEXT NOT NULL,PRIMARY KEY(symbol,path))""")
        old = conn.execute("SELECT path FROM observation_models WHERE symbol=?", (symbol,)).fetchone()
        if old and not conn.execute("SELECT 1 FROM observation_model_history WHERE symbol=? AND path=?",
                                    (symbol, old[0])).fetchone():
            with connection(Path(old[0]), readonly=True) as prior:
                first = prior.execute("SELECT activated_at FROM model_activation ORDER BY julianday(activated_at) LIMIT 1").fetchone()
            if not first:
                raise ValueError("旧路由缺少可核对的生效时间")
            conn.execute("INSERT INTO observation_model_history VALUES(?,?,?)", (symbol, old[0], first[0]))
        conn.execute("INSERT OR IGNORE INTO observation_model_history VALUES(?,?,?)", (symbol, str(path), now.isoformat()))
        conn.execute("INSERT INTO observation_models VALUES(?,?) ON CONFLICT(symbol) DO UPDATE SET path=excluded.path",
                     (symbol, str(path)))
        registration = register(conn, checked, path, now)
    return dict(checked, changes_live_state=True, applied_at=now.isoformat(), factor_registration_sha256=registration,
                route=str(path), release_completed=False)


def route_qqqm(primary, tracking_id, bundle, package_path, *, now, reason, readiness=None):
    """QQQM uses its separate activation table; the same preflight runs first."""
    if not readiness:
        raise ValueError("正式晋升须有工程验收准备记录和用户明确批准")
    from .score_promotion_report import hold_approved_decision, ledger_path
    with hold_approved_decision(ledger_path(primary)):
        checked = _apply_preflight(primary, package_path, readiness, now, tracking_id=tracking_id, bundle=bundle)
        return _route_qqqm_checked(primary, tracking_id, bundle, checked, now, reason)


def _route_qqqm_checked(primary, tracking_id, bundle, checked, now, reason):
    if checked["asset"] != "QQQM":
        raise ValueError("QQQM activation requires QQQM native qualification")
    _quiescent(primary, promotion_report_id=checked["promotion_report_id"])
    from .daily_scoring import load_admission
    from .storage import connection

    admission = load_admission(Path(bundle) / "admission.json")
    if (admission["model_definition_id"] != checked["model_definition_id"]
            or admission["model_version"] != checked["model_version"]):
        raise ValueError("QQQM bundle differs from score preflight")
    if admission.get("promotion_report_id") and admission["promotion_report_id"] != checked["promotion_report_id"]:
        raise ValueError("QQQM 模型包和批准的报告不一致")
    import uuid

    with connection(Path(primary)) as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            raise ValueError("writer must be quiescent before activation")
        row = c.execute("SELECT payload FROM tracking_versions WHERE id=?", (tracking_id,)).fetchone()
        if not row or json.loads(row[0])["model_definition_id"] != checked["model_definition_id"]:
            raise ValueError("prepared QQQM account differs from score preflight")
        meta = json.loads(row[0])
        if meta["symbol"] != "QQQM" or meta["model_version"] != admission["model_version"]:
            raise ValueError("QQQM bundle/account subject or version differs")
        value = dict(
            id=str(uuid.uuid4()),
            activated_at=now.isoformat(),
            model_version=meta["model_version"],
            tracking_id=tracking_id,
            bundle=str(Path(bundle).resolve()),
            reason=reason,
            score_preflight_sha256=checked["preflight_sha256"],
            promotion_report_id=checked["promotion_report_id"],
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS qqqm_model_activation(id TEXT PRIMARY KEY,activated_at TEXT NOT NULL,payload TEXT NOT NULL)"
        )
        from .factor_model_registry import register
        registration = register(c, checked, primary, now)
        c.execute(
            "INSERT INTO qqqm_model_activation VALUES (?,?,?)", (value["id"], value["activated_at"], json.dumps(value))
        )
    return dict(checked, changes_live_state=True, applied_at=now.isoformat(), factor_registration_sha256=registration,
                release_completed=False)

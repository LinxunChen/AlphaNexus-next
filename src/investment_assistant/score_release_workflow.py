"""Reusable preparation receipts. No model fitting, service control or route writes."""

import csv
import fcntl
import hashlib
import json
import shutil
import sqlite3
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

from .tracking_metric_audit import release_acceptance

ROOT = Path(__file__).resolve().parents[2]
IDENTITY = ("asset", "model_version", "model_definition_id", "tracking_id", "target", "stage")


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def ref(path):
    path = Path(path).resolve(strict=True)
    return dict(path=str(path), sha256=sha(path))


def check_ref(item):
    path = Path(item["path"]).resolve(strict=True)
    wal = Path(str(path) + "-wal")
    if path.suffix in {".sqlite", ".db"} and wal.exists() and wal.stat().st_size:
        raise ValueError("freeze SQLite with backup API before hashing; nonempty WAL: " + str(path))
    if sha(path) != item["sha256"]:
        raise ValueError("evidence changed: " + str(path))
    return path


def write_new(path, value):
    with Path(path).open("x") as out:
        out.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def implementation():
    """Conservative dependency closure, including actual rendering assets and contracts."""
    paths = sorted(
        [
            p
            for folder in ("src/investment_assistant", "research/contracts")
            for p in (ROOT / folder).rglob("*")
            if p.is_file() and p.suffix in {".py", ".json", ".css", ".js"}
        ]
    )
    paths += [ROOT / "pyproject.toml", ROOT / "scripts/run_score_release.py", ROOT / "scripts/score_workflow.py",
              ROOT / "scripts/check_tracking_metrics.py", ROOT / "config/account-later-valuations.json"]
    return dict(
        files={str(p.relative_to(ROOT)): sha(p) for p in paths},
        python=sys.version,
        packages={name: version(name) for name in ("numpy", "pandas", "exchange-calendars")},
    )


@contextmanager
def release_lock(primary):
    """Serializes cooperating operators, not arbitrary external database writers."""
    path = Path(primary).resolve(strict=True).with_suffix(".score-release.lock")
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another score release owns this primary database") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def readonly(path, *, diagnostics=False):
    conn = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    native = None
    try:
        if diagnostics:
            from .diagnostic_store import install

            native = install(conn)
        yield conn
    finally:
        conn.close()
        if native is not None:
            native.close()


def route_state(primary):
    with readonly(primary) as conn:
        result = {}
        for table in ("model_activation", "qqqm_model_activation", "observation_models"):
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone()
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() if exists else []
            result[table] = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
        return result


def resources(primary, destination, *, simultaneous_copies, extra_bytes, reserve_bytes):
    if not isinstance(simultaneous_copies, int) or simultaneous_copies < 1 or min(extra_bytes, reserve_bytes) < 0:
        raise ValueError("explicit positive copy count and nonnegative space budget required")
    with readonly(primary) as conn:
        size = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
    required = size * simultaneous_copies + extra_bytes + reserve_bytes
    free = shutil.disk_usage(destination).free
    if free < required:
        raise ValueError(f"insufficient disk: free={free}, required={required}")
    return dict(
        status="passed",
        database_bytes=size,
        required_bytes=required,
        free_bytes=free,
        simultaneous_copies=simultaneous_copies,
        extra_bytes=extra_bytes,
        reserve_bytes=reserve_bytes,
    )


def snapshot(primary, destination):
    """Consistent full SQLite backup; preserves financial and administrative rows."""
    destination = Path(destination).resolve()
    if destination.exists():
        raise ValueError("snapshot destination already exists")
    resources(primary, destination.parent, simultaneous_copies=1, extra_bytes=0, reserve_bytes=0)
    from .artifact_snapshots import snapshot as managed_snapshot

    managed = managed_snapshot(primary, destination, share_unchanged=True)
    return dict(
        status="passed",
        source=str(Path(primary).resolve()),
        snapshot=ref(destination),
        method="sqlite_backup_full",
        derivation=managed["derivation"],
        baseline_sha256=managed["baseline_sha256"],
        created_at=datetime.now(UTC).isoformat(),
    )


def qqqm_timing_route(identity):
    """Only the approved RD timing variant keeps the pre-existing QQQM observation route."""
    if identity.get("asset") != "QQQM":
        return False
    from .timing_candidates import identities
    expected = identities("QQQM")
    return all(identity.get(k) == expected[k] for k in ("model_version", "model_definition_id"))


def released_timing_route(identity):
    if identity.get("asset") != "BRK-B":
        return qqqm_timing_route(identity)
    from .timing_candidates import identities
    expected = identities("BRK-B")
    return all(identity.get(k) == expected[k] for k in ("model_version","model_definition_id"))


def product_identity(product, identity):
    from .tracking import FRICTIONS, STRATEGIES

    assets = [a for a in product["assets"] if a["symbol"] == identity["asset"]]
    if len(assets) != 1:
        raise ValueError("exactly one target asset required")
    a = assets[0]
    score, history, tracking = a["score"], a["score_history"], a["tracking"]
    if not (
        score["model_version"] == history["model_version"] == tracking["model_version"] == identity["model_version"]
        and score["explanation"]["model_definition_id"]
        == tracking["model_definition_id"]
        == identity["model_definition_id"]
        and tracking["tracking_id"] == identity["tracking_id"]
        and score["date"] == identity["target"]
        and history["points"][-1]["date"] == identity["target"]
        and score["status"] == "current"
    ):
        raise ValueError("product score/history/account identity or target differs")
    if identity["stage"] == "qualified-score":
        promotion = history.get("promotion_review")
        if promotion is not None:
            report = promotion.get("report") or {}
            if (promotion.get("model_version") != identity["model_version"]
                    or promotion.get("model_definition_id") != identity["model_definition_id"]
                    or promotion.get("asset") != identity["asset"] or report.get("decision") != "eligible"):
                raise ValueError("当前量化评分缺少同一版本的合格晋升报告")
        elif (history["diagnostics"].get("quality_v8") or history["diagnostics"].get("quality_v7") or history["diagnostics"].get("quality_v6") or history["diagnostics"].get("quality_v5", {})).get("status") != "passed":
            raise ValueError("current score quality not passed")
    elif identity["stage"] == "research-observation":
        expected = "research_observation" if released_timing_route(identity) else "research_observation_unqualified"
        if score.get("qualification") != expected:
            raise ValueError("原观察资格不符" if released_timing_route(identity) else "unqualified research stage must remain visible")
    else:
        raise ValueError("unknown release stage")
    scenarios = tracking.get("scenarios", [])
    combinations = {(strategy, cost) for strategy in STRATEGIES for cost in FRICTIONS}
    if len(scenarios) != len(combinations) or {(s["strategy"], s["friction"]) for s in scenarios} != combinations:
        raise ValueError("product lacks shared execution strategy/cost combinations")
    for scenario in scenarios:
        points = scenario.get("points") or []
        if (
            not points
            or points[-1].get("date") != identity["target"]
            or any(points[-1].get(k) != identity[k] for k in ("tracking_id", "model_version"))
        ):
            raise ValueError("product account is not advanced to the same version and target")
    effects = a.get('score_effects') or {}
    monitor = a.get('score_effect_monitor') or {}
    required = {'archive', 'daily_originals', 'month_end_signals', 'mature_outcomes'}
    checks = {c['field']: c for c in monitor.get('checks', [])}
    if (effects.get('status') != 'available' or not effects.get('archive_id')
            or effects.get('model_version') != identity['model_version']
            or not required <= checks.keys()):
        raise ValueError('product score-effect tracking is not initialized for this version')
    for field in required:
        check = checks[field]
        if check['status'] != 'pass' or any(check['actual'].get(k) != identity[k]
                                          for k in ('model_version', 'model_definition_id', 'tracking_id')):
            raise ValueError('product score-effect tracking has missing or mixed-version evidence: ' + field)
    return a


def _check_daily_history(panel, summary, history):
    dist = history['four_check_display']['daily_distribution']
    n, peak = dist['n'], dist['peak']
    bands = [('low', '低于 4 分', '低于4分'), ('mid', '4–6 分', '在4–6分'), ('high', '高于 6 分', '高于6分')]
    if history.get('promotion_review') is not None:
        from .score_history_evidence import daily_distribution
        actual = daily_distribution(history['points'])
        if (not actual['n'] or actual['invalid_n'] or len(history['points']) != actual['n'] + actual['missing_n']
                or any(dist.get(key) != value for key, value in actual.items())):
            raise ValueError('daily score distribution invalid, duplicated or different from the curve')
        views = history['four_check_display']
        for window, stats in (('full', dist), ('recent', views['recent_daily_distribution'])):
            for key, _, _ in bands:
                cell = panel.select_one(f'.promotion-bands td[data-window="{window}"][data-band="{key}"]')
                label = f'{stats[key]:,} 天 · {stats[key]/stats["n"]:.1%}' if stats['n'] else '0 天 · —'
                expected = [label, f'覆盖 {stats["months"][key]} 个月']
                if not cell or list(cell.stripped_strings) != expected:
                    raise ValueError('displayed daily score counts or months differ from the native curve')
    else:
        key, _, short = max(bands, key=lambda band: dist[band[0]])
        fact = summary.select_one('.history-distribution-summary b')
        if not fact or fact.get_text(strip=True) != f'{100*dist[key]/n:.0f}% {short}':
            raise ValueError('displayed daily distribution summary differs from the score days')
        band_rows = panel.select('.history-bands > li')
        rows = [tuple(row.stripped_strings) for row in band_rows]
        expected_bands = [(label, f'{dist[key]:,} 天', f'{100*dist[key]/n:.1f}%') for key, label, _ in bands]
        distribution = panel.select_one('.history-distribution')
        peak_fact = f'{peak["lo"]:.2f}–{peak["hi"]:.2f} 分，占 {100*peak["n"]/n:.1f}%'
        if (rows != expected_bands or not distribution or f'{n:,} 个有效评分日' not in distribution.get_text()
                or peak_fact not in distribution.get_text()):
            raise ValueError('displayed score bands or concentration differ from the score days')
        for row, (key, _, _) in zip(band_rows, bands, strict=True):
            bar = row.select_one('svg.history-bar > rect')
            if not bar or row.select_one('[style]') or bar.get('width') != f'{100*dist[key]/n:.4f}%':
                raise ValueError('score distribution bar differs from the daily share or uses blocked inline styles')
    points = history['points']
    data = panel.select_one('script.score-history-data')
    slider = panel.select_one('[data-score-history-point]')
    if (not data or json.loads(data.get_text()) != points or not slider or slider.get('min') != '0'
            or slider.get('max') != str(len(points)-1) or not panel.select_one('.history-chart svg')
            or not panel.select_one('.history-method')):
        raise ValueError('interactive daily curve differs from the dated score records')


def render_check(product, identity):
    from bs4 import BeautifulSoup

    from .presentation import render_product
    from .score_check_display import validate_acceptance_visibility, validate_saved_review_display
    from .score_history_standard import standard

    asset = product_identity(product, identity)
    history = asset['score_history']
    review = history.get('promotion_review')
    if not review or (identity["stage"] == "research-observation" and not review.get("report")):
        validate_saved_review_display(history)
    html = render_product(product, symbol=identity["asset"], tracking_view=identity["asset"])
    panel = BeautifulSoup(html, 'html.parser').select_one('details.score-history.history-quality')
    if not panel or panel.has_attr('open'):
        raise ValueError('actual renderer must expose the collapsed score history and quality panel')
    summary = panel.select_one(':scope > summary')
    if review:
        from .score_promotion_display import FIELDS, check_label

        report = review.get('report')
        expected = []
        if report:
            expected = [f'{name}：{check_label(report["checks"][key]["status"])}' for key, name in FIELDS[:3]]
            for key, name in FIELDS:
                row = panel.select_one(f'[data-promotion-check="{key}"]')
                check = report['checks'][key]
                if (not row or row.dt is None or row.b is None or row.dd is None or row.dt.get_text(strip=True) != name
                        or row.b.get_text(strip=True) != check_label(check['status'], explain=True)
                        or check['detail'] not in row.dd.get_text()):
                    raise ValueError('promotion report display differs from the registered review')
        elif identity['stage'] == 'qualified-score':
            raise ValueError('qualified score requires a same-version promotion report')
    else:
        ratings = history['four_check_display']['ratings']
        expected = [f"{name}：{ratings[name]['status']}" for name in standard()['economic_ratings']]
    actual = [tag['aria-label'] for tag in summary.select('.history-check[aria-label]')] if summary else None
    if actual != expected:
        raise ValueError('collapsed quality badges differ from the version-bound report')
    validate_acceptance_visibility(history, str(summary))
    _check_daily_history(panel, summary, history)
    label = "研究观察模型" if released_timing_route(identity) else "未通过正式准入"
    if identity["stage"] == "research-observation" and label not in html:
        raise ValueError("actual renderer does not expose active quality/stage")
    if identity["stage"] == "qualified-score" and "旧版审核" in panel.get_text():
        raise ValueError("legacy diagnostics override current quality in actual history renderer")
    return html


def checkpoint(directory, name, inputs, run):
    """Reuse a completed step only when all bound inputs and outputs still match."""
    path = Path(directory) / (name + ".receipt.json")
    if path.exists():
        prior = read(path)
        if prior["inputs"] != inputs:
            raise ValueError("checkpoint inputs changed; use a new preparation directory: " + name)
        for item in prior["outputs"].values():
            check_ref(item)
        return prior
    outputs = run()
    receipt = dict(step=name, inputs=inputs, outputs={k: ref(v) for k, v in outputs.items()})
    write_new(path, receipt)
    return receipt


def validate_inputs(spec):
    """Bind all adapter-provided inputs, not just the primary preview file."""
    for item in spec.get("isolated_dependencies", []):
        check_ref(item)
    route = spec["route"]
    if "prepared_db" in route:
        check_ref(route["prepared_db"])
    elif "bundle" in route:
        folder = Path(route["bundle"]).resolve(strict=True)
        actual = {str(p.relative_to(folder)): sha(p) for p in folder.rglob("*") if p.is_file()}
        if actual != route["bundle_files"] or not actual:
            raise ValueError("route bundle changed or incomplete")
    else:
        raise ValueError("prepared database or frozen bundle required")
    for item in spec.get("preconditions", []):
        check_ref(item)
    for name in ("old_rows", "new_rows"):
        check_ref(spec["change"][name])


def validate_isolation(spec):
    from .x0599_runtime import model_path

    isolated = check_ref(spec["isolated_db"])
    primary = Path(spec["primary_db"]).resolve(strict=True)
    if primary.samefile(isolated):
        raise ValueError("preview must use an isolated database, not primary")
    if spec["identity"]["asset"] != "QQQM":
        companion = model_path(isolated, spec["identity"]["asset"]).resolve(strict=True)
        production = model_path(primary, spec["identity"]["asset"])
        declared = [check_ref(item) for item in spec.get("isolated_dependencies", [])]
        if companion not in declared or (production.exists() and production.samefile(companion)):
            raise ValueError("preview companion must be isolated and hash-bound")
    return isolated


def validate_evidence(spec, identity):
    checked_refs = {k: ref(check_ref(v)) for k, v in spec["evidence"].items()}
    for key in ("continuation", "browser", "backup"):
        proof = read(check_ref(checked_refs[key]))
        if proof.get("status") != "passed":
            raise ValueError("pre-switch evidence not passed: " + key)
        if key != "backup" and proof.get("identity") != identity:
            raise ValueError("pre-switch evidence identity differs: " + key)
        if key != "backup" and proof.get("implementation") != implementation():
            raise ValueError("pre-switch evidence used different code/contracts: " + key)
        if key == "browser":
            if proof.get("environment") != "isolated" or proof.get("isolated_db") != spec["isolated_db"]:
                raise ValueError("browser inspection must bind the actual isolated database")
            if not proof.get("screenshots") or not proof.get("interactions") or not proof.get("default_layout_checked"):
                raise ValueError("browser screenshots, interactions and default layout required")
        artifacts = proof.get("artifacts") or proof.get("screenshots")
        if key == "backup":
            if (
                proof.get("source") != str(Path(spec["primary_db"]).resolve())
                or proof.get("method") != "sqlite_backup_full"
            ):
                raise ValueError("primary consistent backup required")
            artifacts = [proof["snapshot"]]
        if not artifacts:
            raise ValueError("proof must reference substantive artifacts: " + key)
        for item in artifacts:
            check_ref(item)
    return checked_refs


def promotion_evidence(primary, spec, package, factor_inputs, *, applying=False):
    """Engineering preparation is independent of the user's eventual decision to release."""
    identity = spec["identity"]
    timing_only = package.get("upgrade_mode") == "timing"
    if timing_only and identity["stage"] != "research-observation":
        raise ValueError("仅时效切换必须维持研究观察资格")
    if identity["stage"] != "qualified-score" and not timing_only:
        return None
    from .score_promotion_report import IDENTITY as REPORT_IDENTITY
    from .score_promotion_report import ledger_path, validate_package

    if any(package.get(k) != identity[k] for k in REPORT_IDENTITY):
        raise ValueError("工作单与晋升报告候选身份不符")
    report = validate_package(package, ledger_path(primary), require_approval=applying)
    if timing_only and (report["timing_policy"]["stage"] == "released_observation") != released_timing_route(identity):
        raise ValueError("审批阶段与实际观察路由不符")
    if timing_only != (report["decision"] == "timing_eligible"):
        raise ValueError("报告资格与工作单不符")
    if report["as_of"] > identity["target"]:
        raise ValueError("晋升报告使用了目标交易日之后的记录")
    if not factor_inputs or any(factor_inputs.get(k) != report["factor_qualification"].get(k)
                                for k in ("asset", "use", "fields")):
        raise ValueError("研究冻结的因子 L2 准入与隔离产品使用的因子不符")
    before, after = (spec["change"][which]["execution_rules"] for which in ("before", "after"))
    if before != after and report.get("strategy_scope") != "activate_strategy":
        raise ValueError("仓位执行规则改变，须另验未参与选型的独立策略记录")
    if report.get("strategy_scope") == "activate_strategy":
        _verify_strategy_execution(spec, package, report)
    _verify_predecessor(primary, report, market=package["market"])
    native = report["sources"]["native_backtest"]
    if not isinstance(native, dict) or native.get("subject") != identity["asset"]:
        raise ValueError("正式晋升须绑定可逐日核验的标的自身评分文件")
    return {"report_id": report["report_id"], "standard_id": report["standard_id"], "as_of": report["as_of"],
            "factor_registration_required": True,
            "native_scores": {k: native[k] for k in ("path", "sha256")}}


def _verify_projection_report(product, identity, promotion):
    """Compare the unrounded score history consumed by the page to the reported evaluation window."""
    assets = [a for a in product["assets"] if a["symbol"] == identity["asset"]]
    if len(assets) != 1:
        raise ValueError("隔离预览缺少同一标的")
    history = assets[0]["score_history"]
    review = history.get("promotion_review") or {}
    if ((review.get("report") or {}).get("report_id") != promotion["report_id"]
            or any(review.get(k) != identity[k] for k in ("asset", "model_version", "model_definition_id"))):
        raise ValueError("隔离预览没有展示本次拟晋升的报告")
    verify_scored_history(history["points"], promotion["native_scores"], promotion["as_of"])


def verify_scored_history(points, native_ref, as_of):
    """Require the complete frozen native research window, including explicit missing values."""
    scores = {p["date"]: p["score"] for p in points}
    if len(scores) != len(points):
        raise ValueError("候选历史存在重复评分日")
    with check_ref(native_ref).open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    if not rows or rows[-1]["date"] != as_of:
        raise ValueError("晋升报告的原生逐日数据缺少截止日")
    for row in rows:
        day = row["date"]
        value = None if row["score"].strip().lower() in {"", "nan"} else float(row["score"])
        if day not in scores or scores[day] != value:
            raise ValueError(f"{day} 隔离候选逐日评分或缺分与晋升报告不同")


def _replayable_contract(meta, market):
    from .pipeline import digest
    from .tracking import execution_contract

    contract = meta.get("execution", {})
    return (meta.get("market", "US") == market and digest(contract) == digest(execution_contract(meta))
            and 0.0005 in contract["frictions"] and contract["weight"] == "0.5+0.05*score"
            and contract["budget"] == "previous month-end close NAV"
            and contract["price"] == "own adjusted open/close; frozen vintage share units")


def _verify_strategy_execution(spec, package, report):
    """Bind the fee, monthly execution and both weight functions to the isolated actual account."""
    from .pipeline import digest
    from .score_promotion_research import strategy_execution
    from .x0599_runtime import model_path

    identity = spec["identity"]
    market = package["market"]
    isolated = check_ref(spec["isolated_db"])
    db = isolated if identity["asset"] == "QQQM" else model_path(isolated, identity["asset"])
    with readonly(db) as c:
        row = c.execute("SELECT payload FROM tracking_versions WHERE id=?", (identity["tracking_id"],)).fetchone()
        if not row:
            raise ValueError("缺少待启用策略的真实隔离账户")
        meta = json.loads(row[0])
        evidence = c.execute("""SELECT DISTINCT strategy FROM tracking_accounts WHERE version=?
                             AND friction=0.0005""", (identity["tracking_id"],)).fetchall()
        if not {"model", "fixed75"} <= {v[0] for v in evidence}:
            raise ValueError("隔离账户缺少同版 5bp 动态策略与固定 75% 记录")
    if ((meta.get("symbol"), meta.get("model_version"), meta.get("model_definition_id"))
            != (identity["asset"], identity["model_version"], identity["model_definition_id"])
            or not _replayable_contract(meta, market)):
        raise ValueError("研究回放与待启用账户的仓位、市场、价格、费用或执行身份不同")
    expected = strategy_execution(market)
    if (report.get("strategy_execution") != expected or report.get("strategy_execution_id") != digest(expected)
            or spec["change"]["after"]["execution_rules"] != digest(expected)):
        raise ValueError("策略验证报告、工作单和真实账户的执行合同指纹不同")


def _verify_predecessor(primary, report, *, market):
    from .qqqm_models import active_activation
    from .x0599_runtime import model_path

    asset = report["asset"]
    actual = None
    with readonly(primary) as c:
        if asset == "QQQM":
            database = primary
            active = active_activation(c)
            table = c.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone()
            if table:
                row = (c.execute("SELECT payload FROM tracking_versions WHERE id=?", (active["tracking_id"],)).fetchone()
                       if active else c.execute("SELECT payload FROM tracking_versions ORDER BY rowid DESC LIMIT 1").fetchone())
                if row:
                    actual = json.loads(row[0])
            if active and not actual:
                raise ValueError("缺在用 QQQM 版本的既有账户身份")
        else:
            database = model_path(primary, asset)
            table = c.execute("SELECT 1 FROM sqlite_master WHERE name='observation_models'").fetchone()
            if not database.is_file() and table and c.execute(
                "SELECT 1 FROM observation_models WHERE symbol=?", (asset,)
            ).fetchone():
                raise ValueError("在用旧版的路由文件缺失")
            if database.is_file():
                with readonly(database) as companion:
                    raw = companion.execute("SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
                if not raw:
                    raise ValueError("已有路由缺少前版定义")
                actual = json.loads(raw[0])
    if actual is None:
        if report["upgrade_mode"] != "initial":
            raise ValueError("申请替换旧版但未找到在用旧版身份")
        return
    if report.get("strategy_scope") == "activate_strategy" and report["upgrade_mode"] != "initial":
        _verify_old_execution(database, report, market)
    current = (actual["model_version"], actual["model_definition_id"])
    if current != (report["model_version"], report["model_definition_id"]) and (
        report["upgrade_mode"] == "initial" or current != (report.get("prior_version"), report.get("prior_definition_id"))
    ):
        raise ValueError("在用模型与晋升报告的旧版对照不一致")


def _verify_old_execution(database, report, market):
    with readonly(database) as conn:
        row = conn.execute("""SELECT payload FROM tracking_versions WHERE json_extract(payload,'$.model_version')=?
            AND json_extract(payload,'$.model_definition_id')=? ORDER BY rowid DESC LIMIT 1""",
            (report["prior_version"],report["prior_definition_id"])).fetchone()
    if (not row or not _replayable_contract(json.loads(row[0]), market)
            or report.get("prior_strategy_execution_id") != report["strategy_execution_id"]):
        raise ValueError("对照旧策略真实账户的执行规则与研究回放不符")


def prepare(spec_path, directory):
    """Read actual isolated product, bind disclosures and operator evidence before apply."""
    from .product import read_product
    from .score_workflow_review import attribution

    spec_path, directory = Path(spec_path).resolve(strict=True), Path(directory).resolve()
    spec = read(spec_path)
    identity = {key: spec["identity"][key] for key in IDENTITY}
    if not all(identity.values()):
        raise ValueError("complete candidate identity required")
    directory.mkdir(parents=True, exist_ok=True)
    primary = Path(spec["primary_db"]).resolve(strict=True)
    isolated = validate_isolation(spec)
    validate_inputs(spec)
    from .score_launch import check_startup

    startup = check_startup(spec, now=datetime.fromisoformat(spec['as_of']))
    package = read(check_ref(spec["package"]))
    if any(package[k] != identity[k] for k in ("asset", "model_definition_id")):
        raise ValueError("package and work order identity differ")
    from .factor_candidate import release_evidence
    factor_inputs = release_evidence(identity, package, isolated, datetime.fromisoformat(spec["as_of"]))
    promotion = promotion_evidence(primary, spec, package, factor_inputs)
    dependencies = implementation()
    checked_refs = validate_evidence(spec, identity)
    for item in spec.get("preconditions", []):
        check_ref(item)
    change = spec["change"]
    old_rows, new_rows = check_ref(change["old_rows"]), check_ref(change["new_rows"])
    inputs = dict(spec=ref(spec_path), dependencies=dependencies, route_state=route_state(primary))

    def projection():
        product = read_product(
            isolated, datetime.fromisoformat(spec["as_of"]), asset_symbol=identity["asset"], include_overview=False,
            promotion_ledger=primary.with_name("score-promotions.sqlite") if promotion else None,
        )
        if promotion:
            _verify_projection_report(product, identity, promotion)
        html = render_check(product, identity)
        tracking = release_acceptance(primary, datetime.fromisoformat(spec["as_of"]), candidate=product, isolated=isolated)
        write_new(directory / "tracking-metrics.json", tracking)
        write_new(directory / "product.json", product)
        with (directory / "page.html").open("x") as handle:
            handle.write(html)
        return dict(product=directory / "product.json", html=directory / "page.html", tracking_metrics=directory / "tracking-metrics.json")

    with release_lock(primary):
        env = resources(primary, directory, **spec["space_budget"])
        projected = checkpoint(directory, "projection", inputs, projection)

        def disclose():
            value = attribution(change["before"], change["after"], old_rows, new_rows)
            write_new(directory / "attribution.json", value)
            return dict(attribution=directory / "attribution.json")

        disclosed = checkpoint(directory, "attribution", inputs, disclose)
        if dependencies != implementation() or inputs["route_state"] != route_state(primary):
            raise ValueError("implementation or active route changed during preparation")
        # Recheck that projection did not consume a moving isolated source.
        check_ref(spec["isolated_db"])
        validate_inputs(spec)
        receipt = dict(
            schema_version="score-release-readiness-v1",
            status="prepared",
            identity=identity,
            startup=startup,
            factor_inputs=factor_inputs,
            promotion=promotion,
            inputs=inputs,
            environment=env,
            evidence=checked_refs,
            projection=projected,
            attribution=disclosed,
            changes_live_state=False,
            scope="pre-switch engineering only; post-switch eight gates still required",
        )
        path = directory / "readiness.json"
        if path.exists():
            verify_ready(path, primary=primary, package=check_ref(spec["package"]), stage=identity["stage"])
        else:
            write_new(path, receipt)
        return ref(path)


def verify_ready(path, *, primary, package, stage, prepared=None, tracking_id=None, bundle=None, now=None, applying=False):
    receipt = read(path)
    if receipt.get("schema_version") != "score-release-readiness-v1" or receipt.get("status") != "prepared":
        raise ValueError("new release requires a prepared engineering receipt")
    spec = read(check_ref(receipt["inputs"]["spec"]))
    if (
        Path(spec["primary_db"]).resolve() != Path(primary).resolve()
        or check_ref(spec["package"]) != Path(package).resolve()
        or spec["identity"]["stage"] != stage
        or receipt["identity"] != spec["identity"]
    ):
        raise ValueError("readiness target/package/stage differs")
    if now is not None and (stage == "qualified-score" or read(package).get("upgrade_mode") == "timing"):
        from .market_clock import timing

        if receipt["identity"]["target"] != timing(now, read(package)["market"])["expected_session"]:
            raise ValueError("pre-switch evidence target is no longer the current market target")
    if receipt["inputs"]["dependencies"] != implementation() or receipt["inputs"]["route_state"] != route_state(
        primary
    ):
        raise ValueError("implementation or primary route changed; prepare again")
    isolated = validate_isolation(spec)
    validate_inputs(spec)
    from .factor_candidate import release_evidence
    factor_inputs = release_evidence(receipt["identity"], read(package), isolated, now or datetime.fromisoformat(spec['as_of']))
    previous_inputs = receipt.get("factor_inputs")
    if previous_inputs and factor_inputs:
        # A catalogue update for another asset leaves the per-rule fingerprints and frozen inputs intact.
        previous_inputs = {**previous_inputs, "version": factor_inputs["version"]}
    if previous_inputs != factor_inputs:
        raise ValueError("L2 资格或隔离候选输入已变更，需要重新承接验证")
    promotion = promotion_evidence(primary, spec, read(package), factor_inputs, applying=applying)
    if receipt.get("promotion") != promotion:
        raise ValueError("晋升报告已更改，请重新准备工作单")
    from .score_launch import check_startup

    startup = check_startup(spec, now=now or datetime.fromisoformat(spec['as_of']))
    if receipt.get('startup') != startup:
        raise ValueError('score/effect/account startup receipt missing or changed; prepare again')
    if prepared is not None and check_ref(spec["route"]["prepared_db"]) != Path(prepared).resolve():
        raise ValueError("prepared route database differs")
    if tracking_id is not None:
        if tracking_id != spec["identity"]["tracking_id"] or str(Path(bundle).resolve()) != spec["route"]["bundle"]:
            raise ValueError("route bundle/tracking differs")
    for item in spec.get("preconditions", []):
        check_ref(item)
    if receipt["evidence"] != validate_evidence(spec, receipt["identity"]):
        raise ValueError("readiness evidence differs from work order")
    for name in ("projection", "attribution"):
        if receipt[name]["inputs"] != receipt["inputs"]:
            raise ValueError("checkpoint identity differs")
        for item in receipt[name]["outputs"].values():
            check_ref(item)
    # Re-evaluate the bound actual projection with the same renderer, not a passed flag.
    outputs = receipt["projection"]["outputs"]
    product = read(check_ref(outputs["product"]))
    if promotion:
        _verify_projection_report(product, receipt["identity"], promotion)
    render_check(product, receipt["identity"])
    tracking = release_acceptance(primary, datetime.fromisoformat(spec["as_of"]), candidate=product,
                                  isolated=check_ref(spec["isolated_db"]))
    if tracking != read(check_ref(outputs["tracking_metrics"])):
        raise ValueError("six-asset tracking acceptance differs; prepare again")
    resources(primary, Path(path).parent, **spec["space_budget"])
    return receipt


def select_monitor(ticks, reports, identity, since):
    """Select an actual completed scheduled run; never synthesize a monitoring pass."""
    reports = {r["run_id"]: r for r in reports}
    for tick in ticks:
        if (
            tick.get("mode") != "scheduled"
            or tick.get("status") not in {"complete", "degraded"}
            or not tick.get("finished_at")
        ):
            continue
        if datetime.fromisoformat(tick["started_at"]) < datetime.fromisoformat(since):
            continue
        for item in tick["payload"].get("quality", []):
            report = reports.get(item.get("run_id"))
            if not report or report.get("scheduled") is not True or not report.get("finished_at"):
                continue
            if not (
                datetime.fromisoformat(tick["started_at"])
                <= datetime.fromisoformat(report["started_at"])
                <= datetime.fromisoformat(report["finished_at"])
                <= datetime.fromisoformat(tick["finished_at"])
            ):
                continue
            if identity.get("promotion_report_id"):
                from .score_promotion_report import ARCHIVED_STANDARDS, STANDARD
                rules = {s.replace("-", "_") for s in (*ARCHIVED_STANDARDS, STANDARD)}
            elif identity["stage"] == "qualified-score":
                rules = {"score_quality_v5", "score_quality_v6", "score_quality_v7", "score_quality_v8"}
            else:
                rules = {"research_observation_integrity"}
            checks = [
                q
                for q in report["checks"]
                if identity["asset"] in q.get("assets", [])
                and isinstance(q.get("actual"), dict)
                and all(
                    q["actual"].get(k) == identity[k] for k in ("model_version", "model_definition_id", "tracking_id")
                )
            ]
            if any(
                q["rule"] in rules
                and q["status"] == "pass"
                and q.get("evaluated_in_run") is True
                and q.get("target") == identity["target"]
                and (not identity.get("promotion_report_id")
                     or (q["actual"].get("quality") or {}).get("report_id") == identity["promotion_report_id"])
                for q in checks
            ):
                return dict(
                    status="collected",
                    tick=tick,
                    report=report,
                    checks=checks,
                    scope="scheduled evidence extraction; full release checker still required",
                )
    raise ValueError("no completed same-version same-target scheduled quality report")


def collect_monitor(primary, identity, since):
    if identity["stage"] == "research-observation" and not identity.get("promotion_report_id"):
        from .score_promotion_report import deployed_report_id
        pinned = deployed_report_id(identity["asset"], identity["model_version"], identity["model_definition_id"],
                                    identity.get("tracking_id"))
        if pinned:
            identity = {**identity, "promotion_report_id": pinned}
    if identity["stage"] == "qualified-score" and not identity.get("promotion_report_id"):
        from .score_promotion_report import IDENTITY as REPORT_IDENTITY
        from .score_promotion_report import deployed_report_id, latest_report, ledger_path
        keys = tuple(identity[k] for k in REPORT_IDENTITY)
        asset, version, definition = keys
        pinned = deployed_report_id(asset, version, definition, identity.get("tracking_id"))
        report = latest_report(ledger_path(primary), *keys, as_of=identity["target"], report_id=pinned)
        if pinned and (not report or not report["approval"] or report["report_kind"] != "formal_candidate"):
            raise ValueError("上线审批身份无法核验")
        if report and report["report_kind"] == "formal_candidate" and report["approval"]:
            identity = {**identity, "promotion_report_id":report["report_id"]}
    with readonly(primary, diagnostics=True) as conn:
        reports = [
            json.loads(row[0])
            for row in conn.execute("SELECT payload FROM quality_reports WHERE finished_at>=?", (since,))
        ]
        ticks = []
        for row in conn.execute(
            "SELECT * FROM runtime_ticks WHERE started_at>=? "
            "AND finished_at IS NOT NULL AND payload IS NOT NULL ORDER BY rowid DESC", (since,)
        ):
            tick = dict(row)
            tick["payload"] = json.loads(tick["payload"])
            tick["target"] = json.loads(tick["target"])
            ticks.append(tick)
    return select_monitor(ticks, reports, identity, since)

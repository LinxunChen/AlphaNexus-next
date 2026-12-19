"""Initialize and verify the two follow-ups before a new score route is applied.

Preparation works on a separate SQLite copy. It never repairs an active model,
resets an account, invents holding evidence, or fetches market data.
"""

import json
import math
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .pipeline import digest
from .score_release_workflow import check_ref, read, ref, resources, write_new
from .storage import assert_symbol, connection

STAGE = "research_observation_unqualified"


def inspect_runtime(path, identity, *, now):
    """Read real persisted components, including the shared effect monitor."""
    from .market_clock import timing
    from .score_admission import read_admission, score_eligible
    from .score_effect_monitor import inspect as inspect_effects
    from .score_effects import read_effects
    from .tracking import FRICTIONS, STRATEGIES

    with connection(Path(path), readonly=True) as conn:
        assert_symbol(conn, identity["asset"])
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {
            "score_records",
            "score_snapshots",
            "score_admissions",
            "tracking_versions",
            "tracking_accounts",
            "tracking_executions",
            "tracking_inputs",
            "score_effect_archives",
        }
        if not required <= tables:
            raise ValueError("评分上线缺少配套数据：" + ", ".join(sorted(required - tables)))
        row = conn.execute("SELECT id,payload FROM tracking_versions ORDER BY rowid DESC LIMIT 1").fetchone()
        if row is None:
            raise ValueError("策略跟踪尚未初始化")
        meta = json.loads(row["payload"])
        if identity["target"] != timing(now, meta["market"])["expected_session"]:
            raise ValueError("评分上线目标不是当前应完成的交易日")
        actual = dict(
            asset=meta["symbol"],
            model_version=meta["model_version"],
            model_definition_id=meta["model_definition_id"],
            tracking_id=row["id"],
        )
        if any(actual[k] != identity[k] for k in actual):
            raise ValueError("评分、效果与策略跟踪身份不一致")
        from .score_release_workflow import released_timing_route
        released = released_timing_route(identity)
        if released and (identity["stage"] != "research-observation" or meta.get("stage") not in (None, "released_observation")):
            raise ValueError("时效切换不得改变原跟踪资格")
        research = identity["stage"] == "research-observation" and not released
        if identity["stage"] not in {"qualified-score", "research-observation"} or research != (
            meta.get("stage") == STAGE
        ):
            raise ValueError("跟踪阶段与评分发布阶段不一致")
        meta.update(status="active", tracking_id=row["id"])
        originals = [
            dict(r)
            for r in conn.execute(
                "SELECT id,date,observed_at,snapshot_id,payload FROM score_records WHERE symbol=? AND model_version=? "
                "AND record_kind='original' ORDER BY rowid",
                (identity["asset"], identity["model_version"]),
            )
        ]
        for record in originals:
            record["payload"] = json.loads(record["payload"])
        current = [
            r
            for r in originals
            if r["date"] == r["payload"].get("date") == identity["target"]
            and r["payload"].get("symbol") == identity["asset"]
            and r["payload"].get("model_version") == identity["model_version"]
            and r["payload"].get("record_kind") == "original"
            and r["payload"].get("record_id") == r["id"]
            and r["payload"].get("model_definition_id") == identity["model_definition_id"]
            and datetime.fromisoformat(r["observed_at"]) <= now
        ]
        admitted = read_admission(conn, identity["target"], identity["model_version"], now=now)
        if not current or admitted is None or not score_eligible(conn, current[-1]["payload"], now=now):
            raise ValueError("缺少同版本、当期且准入有效的原始评分")
        snapshot = conn.execute(
            "SELECT payload FROM score_snapshots WHERE id=?", (current[-1]["payload"]["input_snapshot_id"],)
        ).fetchone()
        if snapshot is None:
            raise ValueError("原始评分缺少绑定的真实输入快照")
        snapshot = json.loads(snapshot[0])
        if (
            snapshot.get("kind") != "current_capture"
            or snapshot.get("symbol") != identity["asset"]
            or digest(snapshot) != current[-1]["payload"]["input_snapshot_id"]
        ):
            raise ValueError("原始评分输入身份或完整性不一致")
        if released:
            payload = current[-1]["payload"]
            if (payload.get("stage") not in (None, "released_observation") or payload.get("formal_promotion")
                    or payload.get("qualification", "research_observation") != "research_observation"):
                raise ValueError("时效切换不得改变原分资格")
        if research != (current[-1]["payload"].get("stage") == STAGE):
            raise ValueError("原始评分与跟踪阶段不一致")
        score = current[-1]["payload"].get("score")
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(score)
            or not 0 <= score <= 10
        ):
            raise ValueError("当期评分数值无效")
        accounts = [
            dict(r)
            for r in conn.execute(
                "SELECT friction,strategy,date,payload FROM tracking_accounts WHERE version=? AND rowid IN "
                "(SELECT max(rowid) FROM tracking_accounts WHERE version=? GROUP BY friction,strategy)",
                (row["id"], row["id"]),
            )
        ]
        expected = {(cost, strategy) for cost in FRICTIONS for strategy in STRATEGIES}
        if len(accounts) != len(expected) or {(a["friction"], a["strategy"]) for a in accounts} != expected:
            raise ValueError("策略跟踪缺少共享策略/费用账户")
        for account in accounts:
            point = json.loads(account["payload"])
            nav = point.get("nav")
            if (
                account["date"] != identity["target"]
                or point.get("date") != identity["target"]
                or point.get("tracking_id") != row["id"]
                or point.get("model_version") != identity["model_version"]
                or point.get("gap") is not None
                or point.get("cash_valid") is not True
                or point.get("execution_version") != meta["execution"]["version"]
                or isinstance(nav, bool)
                or not isinstance(nav, (int, float))
                or not math.isfinite(nav)
                or nav <= 0
            ):
                raise ValueError("策略账户未完成同版本当期估值，或存在缺口")
        executions = conn.execute(
            "SELECT payload FROM tracking_executions WHERE version=? AND rowid IN "
            "(SELECT max(rowid) FROM tracking_executions WHERE version=? GROUP BY friction,strategy)",
            (row["id"], row["id"]),
        )
        if any(json.loads(r[0]).get("status") == "skipped" for r in executions):
            raise ValueError("策略最近一次模拟执行存在跳过记录，不能宣告跟踪就绪")
        effects = read_effects(conn, meta, originals, now)
        if effects["status"] != "available":
            raise ValueError("评分效果未启动或档案失效：" + effects.get("reason", effects["status"]))
        monitor = inspect_effects(conn, meta, originals, now, projection=effects)
        required_checks = {"archive", "daily_originals", "month_end_signals", "mature_outcomes"}
        checked = {c["field"] for c in monitor["checks"] if c["status"] == "pass"}
        if not required_checks <= checked:
            raise ValueError("评分效果跟踪存在运行缺口：" + ", ".join(sorted(required_checks - checked)))
        return dict(
            status="ready",
            identity=identity,
            score_record_id=current[-1]["id"],
            effect_archive_id=effects["archive_id"],
            accounts=len(accounts),
            account_dates=sorted({a["date"] for a in accounts}),
            historical_support=effects["historical"]["status"],
            forward_support=effects["forward"]["status"],
            checks=sorted(checked & required_checks),
            changes_live_state=False,
        )


def check_startup(spec, *, now):
    """Both the real candidate and the isolated product must be complete."""
    from .x0599_runtime import model_path

    identity = spec["identity"]
    isolated = check_ref(spec["isolated_db"])
    preview = isolated if identity["asset"] == "QQQM" else model_path(isolated, identity["asset"])
    route = spec["route"]
    candidate = check_ref(route["prepared_db"]) if "prepared_db" in route else Path(spec["primary_db"])
    return dict(
        candidate=inspect_runtime(candidate, identity, now=now), isolated=inspect_runtime(preview, identity, now=now)
    )


def _effect_inputs(package_path):
    package = read(package_path)
    paths = {
        k: check_ref(dict(v, path=str((Path(package_path).parent / v["path"]).resolve())))
        for k, v in package.items()
        if k in {"rows", "standard", "support"}
    }
    if set(paths) != {"rows", "standard", "support"}:
        raise ValueError("评分效果缺少冻结收益、支持条件或共同标准")
    return paths


def _install_effects(path, package_path, identity, now):
    from .score_effects import install_archive

    package_path = Path(package_path)
    package = read(package_path)
    if (
        package.get("schema_version") != "score-launch-effects-v1"
        or any(package.get(k) != identity[k] for k in ("asset", "model_version", "model_definition_id"))
        or package.get("sample_identity") != dict(kind="native", subject=identity["asset"])
    ):
        raise ValueError("效果资料必须绑定同版本原生标的")
    paths = _effect_inputs(package_path)
    rows, standard, support = [read(paths[k]) for k in ("rows", "standard", "support")]
    source = package["source"]
    if type(source.get("native_mature_n")) is not int or source["native_mature_n"] != len(rows):
        raise ValueError("原生成熟样本数量与冻结资料不一致")
    if rows and any(
        type(r.get("training_applicable")) is not bool
        or type(r.get("training_n")) is not int
        or r["training_n"] < int(r["training_applicable"])
        for r in rows
    ):
        raise ValueError("须保留真实训练量或明确固定公式不适用")
    with connection(path) as conn:
        meta = json.loads(
            conn.execute("SELECT payload FROM tracking_versions WHERE id=?", (identity["tracking_id"],)).fetchone()[0]
        )
        scores = {p["date"]: p["score"] for p in meta.get("daily_scores", [])}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_history_archives'").fetchone():
            for r in conn.execute("SELECT payload FROM score_history_archives"):
                archive = json.loads(r[0])
                if archive.get("seed_identity") == meta["seed_identity"]:
                    scores.update({p["date"]: p["score"] for p in archive["points"]})
        if any(
            r["signal_date"] not in scores
            or scores[r["signal_date"]] is None
            or abs(scores[r["signal_date"]] - r["score"]) > 1e-12
            for r in rows
        ):
            raise ValueError("效果资料的历史评分与本版本冻结路径不一致")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_effect_archives'").fetchone():
            old = conn.execute(
                "SELECT payload FROM score_effect_archives WHERE tracking_id=?", (identity["tracking_id"],)
            ).fetchone()
            if old:
                value = json.loads(old[0])
                if any(
                    value[k] != v for k, v in dict(rows=rows, standard=standard, support=support, source=source).items()
                ):
                    raise ValueError("已有评分效果档案不同，禁止覆盖")
                return
        install_archive(conn, identity["tracking_id"], rows, standard, support, now, source)
    for key, path in paths.items():
        check_ref(dict(package[key], path=str(path)))


def initialize(plan_path, directory, *, primary, now=None):
    """Prepare one independent candidate, or resume its exact completed result."""
    from .score_history import initialize_history
    from .tracking import advance_tracking, initialize_tracking

    now = now or datetime.now(UTC)
    plan_path = Path(plan_path).resolve(strict=True)
    primary = Path(primary).resolve(strict=True)
    directory = Path(directory).resolve()
    plan = read(plan_path)
    if plan.get("schema_version") != "score-launch-startup-v1" or now.tzinfo is None:
        raise ValueError("须提供统一评分启动计划和带时区的时间")
    refs = {
        k: check_ref(dict(v, path=str((plan_path.parent / v["path"]).resolve())))
        for k, v in plan.items()
        if k in {"base_db", "seed", "effects", "tracking_snapshot"}
    }
    if "base_db" not in refs:
        raise ValueError("须提供已完成评分准入的候选基础库")
    directory.mkdir(parents=True, exist_ok=True)
    destination, receipt_path = directory / "prepared.sqlite", directory / "startup.json"
    with connection(primary, readonly=True) as conn:
        active = {primary}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_models'").fetchone():
            active.update(Path(r[0]).resolve() for r in conn.execute("SELECT path FROM observation_models"))
    if destination in active or destination == refs["base_db"]:
        raise ValueError("启动准备不得修改主库、活动观察库或基础库")
    bound = dict(plan=ref(plan_path), inputs={k: ref(p) for k, p in refs.items()})
    if "effects" in refs:
        bound["effect_inputs"] = {k: ref(p) for k, p in _effect_inputs(refs["effects"]).items()}
    if receipt_path.exists():
        saved = read(receipt_path)
        if saved["inputs"] != bound or check_ref(saved["database"]) != destination:
            raise ValueError("启动输入或准备库已改变，请保留旧版并使用新目录")
        inspect_runtime(destination, saved["identity"], now=now)
        return saved
    if destination.exists():
        raise ValueError("准备库已存在且缺少完成回执，禁止覆盖")
    resources(refs["base_db"], directory, **plan["space_budget"])
    staging = directory / ("incomplete-" + str(uuid.uuid4()) + ".sqlite")
    with (
        closing(sqlite3.connect(refs["base_db"].as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(staging)) as dst,
    ):
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("候选副本完整性检查失败")
    identity = dict(plan["identity"])
    if "seed" in refs:
        seed = read(refs["seed"])
        from .score_effects import effect_context

        effect_context(seed)
        if any(
            seed[k] != identity[v]
            for k, v in [
                ("symbol", "asset"),
                ("model_version", "model_version"),
                ("model_definition_id", "model_definition_id"),
            ]
        ):
            raise ValueError("账户种子与评分版本不一致")
        result = initialize_tracking(staging, seed, now, tracking_version=seed["model_version"])
        if result["status"] not in {"initialized", "already_initialized"}:
            raise ValueError("模拟账户初始化未完成")
    with connection(staging, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone():
            raise ValueError("策略账户尚未准备；须提供冻结账户种子")
        row = conn.execute("SELECT id FROM tracking_versions ORDER BY rowid DESC LIMIT 1").fetchone()
        if not row or identity.get("tracking_id", row[0]) != row[0]:
            raise ValueError("策略账户尚未准备或跟踪版本不一致")
        identity["tracking_id"] = row[0]
    initialize_history(staging, now)
    if "tracking_snapshot" in refs:
        snapshot = read(refs["tracking_snapshot"])

        class Capture:
            def fetch(self, start, end):
                return snapshot

        result = advance_tracking(
            staging,
            Capture(),
            now,
            symbol=identity["asset"],
            model_version=identity["model_version"],
            model_definition_id=identity["model_definition_id"],
            scheduled=False,
        )
        if result["status"] not in {"complete", "already_recorded"}:
            raise ValueError("当期模拟账户未完成：" + str(result))
    if "effects" in refs:
        _install_effects(staging, refs["effects"], identity, now)
    checked = inspect_runtime(staging, identity, now=now)
    if read(plan_path) != plan:
        raise ValueError("启动期间计划发生变化")
    for key, p in refs.items():
        check_ref(dict(plan[key], path=str(p)))
    for item in bound.get("effect_inputs", {}).values():
        check_ref(item)
    with closing(sqlite3.connect(staging)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
    # Single directory entry: a partial initialization never becomes the candidate.
    # hard-link creation refuses to replace a concurrently created destination.
    destination.hardlink_to(staging)
    staging.unlink()
    receipt = dict(
        schema_version="score-launch-startup-receipt-v1",
        status="ready",
        identity=identity,
        inputs=bound,
        database=ref(destination),
        components=checked,
        changes_live_state=False,
        initialized_at=now.isoformat(),
    )
    write_new(receipt_path, receipt)
    return receipt

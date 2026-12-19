"""Immutable one-year promotion reports and separately recorded user release decisions."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

STANDARD = "score-promotion-v4"
ARCHIVED_STANDARDS = {"score-promotion-v3"}
PACKAGE = "score-release-preflight-v2"
APPROVAL = "score-promotion-approval-v1"
CONTRACTS = Path(__file__).resolve().parents[2] / "research" / "contracts"
CHECKS = ("rank", "value", "distribution", "strategy", "upgrade")
IDENTITY = ("asset", "model_version", "model_definition_id")
DEFAULT_DB = Path(__file__).resolve().parents[2] / "data" / "runtime.sqlite"


def ledger_path(primary=None):
    return Path(primary or DEFAULT_DB).resolve().with_name("score-promotions.sqlite")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(payload):
    return hashlib.sha256(payload.encode()).hexdigest()


def _utc(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("审批时间须含时区")
    return parsed.astimezone(UTC)


def _decision(report, *, archived=False):
    standard_id = report.get("standard_id")
    if (standard_id != STANDARD and not (archived and standard_id in ARCHIVED_STANDARDS)) or not all(
        _text(report.get(k)) for k in IDENTITY
    ):
        raise ValueError("晋升报告缺少正确的规范、标的或同版身份")
    if date.fromisoformat(report["as_of"]).isoformat() != report["as_of"]:
        raise ValueError("报告截止日期无效")
    if report.get("report_kind") not in {"retrospective", "formal_candidate"}:
        raise ValueError("必须明确在用版重评或事前登记的正式候选")
    mode = report.get("upgrade_mode")
    if mode == "timing":
        policy = report.get("timing_policy", {})
        stage = "research_observation_unqualified"
        limited = policy.get("id") == "score-timing-review-20261215"
        if limited:
            from .score_timing_review import RULE
            from .timing_candidates import VERSIONS, identities

            asset = report["asset"]
            # The rejected first review remains readable only as its original immutable report.
            initial = (archived and asset == "159209" and report["model_version"] == "159209-PCDD-RESEARCH-OBS-v2"
                       and _digest(_json(report)) == "9b73f49c5ba76206390557d908e01b318c6008a78aa3b5a93405371290922f1a")
            if (asset not in VERSIONS or policy.get("rules") != RULE
                    or policy.get("seen_before_registration") is not True
                    or policy.get("live_receipts_required") is not True
                    or (not initial and any(report.get(k) != v for k, v in identities(asset).items()))):
                raise ValueError("本轮容差只适用登记过的取值时点和原版身份")
            if asset in ("QQQM", "BRK-B"):
                stage = "released_observation"
        if ((not limited and policy.get("id") != "score-timing-promotion-v1") or policy.get("scope") != "same_qualification_only"
                or policy.get("stage") != stage
                or report.get("strategy_scope") != "score_only" or report["report_kind"] != "formal_candidate"
                or not report.get("prior_definition_id") or not report.get("prior_version")
                or set(report.get("absolute_checks", {})) != {"rank","value","distribution"}):
            raise ValueError("仅限已登记的同资格时效切换，不能改变模型或策略资格")
    elif mode not in {"initial", "algorithm", "mapping"}:
        raise ValueError("缺少首版、替换算法或映射的声明")
    sources = report.get("sources", {})
    for k in ("native_backtest", "index_backtest", "live_observation"):
        source = sources.get(k)
        if not (
            _text(source) or isinstance(source, dict) and _text(source.get("path")) and _text(source.get("sha256"))
        ):
            raise ValueError("晋升报告缺少来源或缺口说明：" + k)
    checks = report.get("checks", {})
    if set(checks) != set(CHECKS):
        raise ValueError("晋升报告须具备完整五项对照")
    passed = True
    for key in CHECKS:
        row = checks[key]
        status = row.get("status")
        if status not in {"passed", "failed", "insufficient", "unverified", "not_applicable"} or not _text(
            row.get("detail")
        ):
            raise ValueError("晋升报告缺少明确结论与说明：" + key)
        exempt = key == "upgrade" and mode == "initial"
        if (status == "not_applicable") != exempt:
            raise ValueError("仅首版可免新旧对照")
        passed &= status == "passed" or exempt
    scope = report.get("strategy_scope", "score_only")
    if scope == "activate_strategy":
        passed &= (report.get("strategy_validation") or {}).get("status") == "passed"
    elif scope != "score_only":
        raise ValueError("未知的策略适用范围")
    if mode == "timing" and passed:
        return "timing_eligible"
    return "eligible" if passed else "ineligible"


@contextmanager
def _connect(database, *, write=False):
    from .storage import restore_scope
    path = Path(database)
    restore_scope(path, writing=write)
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10)
    else:
        conn = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""CREATE TABLE IF NOT EXISTS score_promotion_standards(
                    standard_id TEXT PRIMARY KEY, markdown TEXT NOT NULL, markdown_sha256 TEXT NOT NULL,
                    rules_json TEXT NOT NULL, rules_sha256 TEXT NOT NULL)""")
                conn.execute("""CREATE TABLE IF NOT EXISTS score_promotion_reports(
                    report_id TEXT PRIMARY KEY, asset TEXT NOT NULL, model_version TEXT NOT NULL,
                    definition TEXT NOT NULL, as_of TEXT NOT NULL, filed_at TEXT NOT NULL, payload TEXT NOT NULL,
                    standard_id TEXT NOT NULL REFERENCES score_promotion_standards(standard_id))""")
                cols = {r[1] for r in conn.execute("PRAGMA table_info(score_promotion_reports)")}
                if "standard_id" not in cols:
                    prior_ids = conn.execute("SELECT DISTINCT json_extract(payload,'$.standard_id') FROM score_promotion_reports")
                    for (prior_id,) in prior_ids:
                        _standard(conn, prior_id, install=True)
                    conn.execute(
                        "ALTER TABLE score_promotion_reports ADD COLUMN standard_id TEXT REFERENCES score_promotion_standards(standard_id)"
                    )
                    conn.execute("UPDATE score_promotion_reports SET standard_id=json_extract(payload,'$.standard_id')")
                conn.execute("""CREATE INDEX IF NOT EXISTS score_promotion_identity
                    ON score_promotion_reports(asset, model_version, definition, as_of)""")
                conn.execute("""CREATE TABLE IF NOT EXISTS score_promotion_approvals(
                    report_id TEXT PRIMARY KEY, authorization TEXT NOT NULL, authorization_sha256 TEXT NOT NULL)""")
            yield conn
    finally:
        conn.close()


def _standard(c, standard_id=STANDARD, *, install=False):
    if standard_id != STANDARD and standard_id not in ARCHIVED_STANDARDS:
        raise ValueError("未知的晋升规范")
    if install:
        md = (CONTRACTS / f"{standard_id}.md").read_text()
        rules = (CONTRACTS / f"{standard_id}.json").read_text()
        if json.loads(rules)["standard_id"] != standard_id:
            raise ValueError("规范内容和版本标识不符")
        c.execute(
            "INSERT OR IGNORE INTO score_promotion_standards VALUES(?,?,?,?,?)",
            (standard_id, md, _digest(md), rules, _digest(rules)),
        )
    row = c.execute("SELECT * FROM score_promotion_standards WHERE standard_id=?", (standard_id,)).fetchone()
    if (
        not row
        or _digest(row["markdown"]) != row["markdown_sha256"]
        or _digest(row["rules_json"]) != row["rules_sha256"]
        or install
        and (row["markdown"] != md or row["rules_json"] != rules)
    ):
        raise ValueError("共同规范正文或规则已改变，须发布新规范版本")
    return dict(row)


def verify_ledger(database):
    """Validate every archived standard, report and approval, including unreferenced rows."""
    with _connect(database) as conn:
        for (sid,) in conn.execute("SELECT standard_id FROM score_promotion_standards"):
            _standard(conn, sid)
        if conn.execute("""SELECT 1 FROM score_promotion_approvals a LEFT JOIN score_promotion_reports r
                           USING(report_id) WHERE r.report_id IS NULL LIMIT 1""").fetchone():
            raise ValueError("晋升台账包含无对应报告的审批")
        for row in conn.execute("SELECT * FROM score_promotion_reports"):
            _unpack(conn, row)


def load_standard(database):
    with _connect(database) as c:
        return _standard(c)


def save_report(database, report):
    if any(k in report for k in ("decision", "report_id", "approval", "filed_at", "timing_exception", "original_decision")):
        raise ValueError("报告结论由五项判定生成，批准单独登记")
    _decision(report)
    payload = _json(report)
    rid = _digest(payload)
    with _connect(database, write=True) as c:
        _standard(c, install=True)
        c.execute(
            "INSERT OR IGNORE INTO score_promotion_reports VALUES(?,?,?,?,?,?,?,?)",
            (rid, *(report[k] for k in IDENTITY), report["as_of"], datetime.now(UTC).isoformat(), payload, STANDARD),
        )
        if c.execute("SELECT payload FROM score_promotion_reports WHERE report_id=?", (rid,)).fetchone()[0] != payload:
            raise ValueError("晋升报告归档内容发生变化")
    return rid


def _unpack(c, row, *, known_at=None):
    if row is None:
        return None
    raw = row["payload"]
    r = json.loads(raw)
    # Early ledgers had only the standard ID inside the report. Verify the
    # archived contract whenever that ledger has a standards table.
    if "standard_id" in row.keys() or c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='score_promotion_standards'"
    ).fetchone():
        _standard(c, r.get("standard_id"))
    if (
        ("standard_id" in row.keys() and row["standard_id"] != r["standard_id"])
        or _digest(raw) != row["report_id"]
        or [r[k] for k in IDENTITY] != [row["asset"], row["model_version"], row["definition"]]
        or r["as_of"] != row["as_of"]
    ):
        raise ValueError("晋升报告内容或索引指纹不匹配")
    record = c.execute("SELECT * FROM score_promotion_approvals WHERE report_id=?", (row["report_id"],)).fetchone()
    approval = None
    if record:
        if _digest(record["authorization"]) != record["authorization_sha256"]:
            raise ValueError("用户批准原始回执与归档指纹不匹配")
        approval = json.loads(record["authorization"])
        _validate_approval(r, row["report_id"], row["filed_at"], approval)
        if known_at is not None and _utc(approval["approved_at"]) > known_at:
            approval = None
    result = dict(r, decision=_decision(r, archived=True), report_id=row["report_id"], filed_at=row["filed_at"], approval=approval)
    if approval and "timing_exception" in approval:
        from .timing_consent import apply_consent
        return apply_consent(result, approval)
    return result


def deployed_report_id(asset, version, definition, tracking_id, *, root=None, required=False):
    """Only the signed deployment may pin an approval. Research queries still use latest_report."""
    from .runtime_evidence import in_project

    root = Path(root or Path(__file__).resolve().parents[2])
    path = root / "research/assets" / ("QQQ" if asset == "QQQM" else asset) / "deployment.json"
    deployment = json.loads(path.read_bytes()) if path.is_file() else {}
    if deployment.get("model_version") != version or not deployment.get("promotion_report_id"):
        if required:
            raise ValueError("缺少同版本上线审批绑定")
        return None
    identity = dict(asset=asset, model_version=version, model_definition_id=definition, tracking_id=tracking_id)
    if not tracking_id or any(deployment.get(k) != v for k, v in identity.items()):
        raise ValueError("晋升报告与在用模型或账户不一致")
    reference = deployment["release_evidence"]
    evidence = (root / reference["path"]).resolve(strict=True)
    if not in_project(evidence, root):
        raise ValueError("晋升凭证超出项目范围")
    raw = evidence.read_bytes()
    manifest = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != reference["sha256"]
            or manifest.get("schema_version") != "score-observation-release-v8"
            or any(manifest.get(k) != v for k, v in identity.items())
            or manifest.get("promotion_report_id") != deployment["promotion_report_id"]):
        raise ValueError("原上线验收与报告绑定不符")
    return deployment["promotion_report_id"]


def latest_report(database, asset, model_version, model_definition_id, *, as_of=None, known_at=None, report_id=None):
    if not Path(database).is_file():
        return None
    if known_at is not None and known_at.tzinfo is None:
        raise ValueError("历史回看时点须含时区")
    with _connect(database) as c:
        row = c.execute(
            """SELECT * FROM score_promotion_reports WHERE asset=? AND model_version=?
            AND definition=? AND as_of<=? AND filed_at<=? AND (? IS NULL OR report_id=?)
            ORDER BY as_of DESC, rowid DESC LIMIT 1""",
            (
                asset,
                model_version,
                model_definition_id,
                str(as_of or "9999-12-31"),
                known_at.astimezone(UTC).isoformat() if known_at else "9999-12-31T23:59:59+00:00",
                report_id, report_id,
            ),
        ).fetchone()
        return _unpack(c, row, known_at=known_at)


def get_report(database, report_id):
    if not Path(database).is_file():
        return None
    with _connect(database) as c:
        return _unpack(c, c.execute("SELECT * FROM score_promotion_reports WHERE report_id=?", (report_id,)).fetchone())


@contextmanager
def hold_approved_decision(database):
    """Serialize activation against report/approval changes for the same local ledger."""
    path = Path(database).resolve(strict=True)
    with _connect(path, write=True):
        yield


def candidate_package(database, report_id):
    from .score_promotion_research import _study
    from .score_release_workflow import check_ref

    report = get_report(database, report_id)
    if not report or report["report_kind"] != "formal_candidate":
        raise ValueError("缺少正式候选报告")
    if report["standard_id"] != STANDARD:
        raise ValueError("历史规范报告保留原判定，新晋升须使用现行规范重新评审")
    if report["upgrade_mode"] == "timing":
        return dict(schema_version=PACKAGE, promotion_report_id=report_id, market=report["market"],
                    factor_inputs=report["factor_inputs"], upgrade_mode="timing",
                    **{k: report[k] for k in IDENTITY})
    _, _, study = _study(check_ref(report["source_plan"]))
    return dict(
        schema_version=PACKAGE,
        promotion_report_id=report_id,
        market=study["market"],
        factor_inputs=study["factor_inputs"],
        **{k: report[k] for k in IDENTITY},
    )


def _validate_approval(report, rid, filed_at, auth):
    if (
        auth.get("schema_version") != APPROVAL
        or auth.get("role") != "user"
        or auth.get("decision") != "approve_release"
        or auth.get("report_id") != rid
        or any(auth.get(k) != report[k] for k in IDENTITY)
        or not _text(auth.get("user_reference"))
        or not _text(auth.get("statement"))
    ):
        raise ValueError("需要用户对该标的、版本和报告的明确上线批准及原始授权引用")
    if (report.get("replacement") or {}).get("exception_review"):
        from .gold_treasury_consent import review_time

        # The user reviewed the archived five-column document before the ledger transcription.
        filed_at = review_time(report, rid, auth)
    if not (_utc(filed_at) <= _utc(auth["approved_at"]) <= datetime.now(UTC)):
        raise ValueError("用户批准必须在报告归档后，且不得填写未来日期")


def record_approval(database, rid, authorization):
    if not Path(database).is_file():
        raise ValueError("必须先归档晋升报告")
    with _connect(database, write=True) as c:
        row = c.execute("SELECT * FROM score_promotion_reports WHERE report_id=?", (rid,)).fetchone()
        report = _unpack(c, row)
        if report and report["approval"] is None and "timing_exception" in authorization:
            from .timing_consent import apply_consent
            _validate_approval(report, rid, row["filed_at"], authorization)
            report = apply_consent(report, authorization)
        if not report or report["report_kind"] != "formal_candidate" or report["decision"] not in {"eligible","timing_eligible"}:
            raise ValueError("只有符合晋升标准的正式候选报告可申请用户批准")
        current = c.execute(
            """SELECT report_id FROM score_promotion_reports WHERE asset=? AND model_version=?
            AND definition=? ORDER BY as_of DESC,rowid DESC LIMIT 1""",
            tuple(report[k] for k in IDENTITY),
        ).fetchone()[0]
        if rid != current:
            raise ValueError("须向用户呈交该版本最新报告")
        package = candidate_package(database, rid)
        if report.get("timing_exception") and not report["approval"]:
            _verify_report(package, database, report)
        else:
            validate_package(package, database)
        _validate_approval(report, rid, row["filed_at"], authorization)
        if report["approval"] is not None and report["approval"] != authorization:
            raise ValueError("同一报告已保留不同授权原件")
        data = _json(authorization)
        c.execute("INSERT OR IGNORE INTO score_promotion_approvals VALUES(?,?,?)", (rid, data, _digest(data)))
        return {
            "report_id": rid,
            "approved_at": authorization["approved_at"],
            "user_reference": authorization["user_reference"],
        }


def validate_package(package, database, *, require_approval=False):
    """Reopen original research evidence and recompute against the exact published report."""
    if package.get("schema_version") != PACKAGE or not _text(package.get("promotion_report_id")):
        raise ValueError("正式晋升须引用新版预检包和已呈交的晋升报告")
    report = latest_report(database, *(package[k] for k in IDENTITY))
    if (
        not report
        or report["standard_id"] != STANDARD
        or report["report_id"] != package["promotion_report_id"]
        or report["decision"] not in {"eligible","timing_eligible"}
        or report["report_kind"] != "formal_candidate"
    ):
        raise ValueError("报告不存在、已被更新、身份不同或未满足正式晋升要求")
    if require_approval and not report["approval"]:
        raise ValueError("用户尚未对本版晋升报告作出明确上线批准")
    return _verify_report(package, database, report)


def _verify_report(package, database, report):
    from .score_promotion_research import build_report
    from .score_release_workflow import check_ref

    standard = load_standard(database)
    if (
        standard["markdown"] != (CONTRACTS / f"{STANDARD}.md").read_text()
        or standard["rules_json"] != (CONTRACTS / f"{STANDARD}.json").read_text()
    ):
        raise ValueError("当前工程规范与报告冻结的规范内容不一致")
    expected_package = candidate_package(database, report["report_id"])
    if any(package.get(key) != value for key, value in expected_package.items()):
        raise ValueError("正式预检包与获审报告中的市场、模型或因子登记不同")
    if report["upgrade_mode"] == "timing":
        if report["timing_policy"]["id"] == "score-timing-review-20261215":
            from .timing_archive import replay
            calculated = replay(report)
        else:
            from .score_timing_research import build_timing_report
            calculated = build_timing_report(check_ref(report["source_plan"]))
    else:
        if package.get("upgrade_mode") == "timing":
            raise ValueError("常规报告不能申请时效切换")
        calculated = build_report(check_ref(report["source_plan"]))
    if _digest(_json(calculated)) != report["report_id"]:
        raise ValueError("晋升报告与研究登记、因子资格、原生逐日复算或策略证据不一致")
    return report

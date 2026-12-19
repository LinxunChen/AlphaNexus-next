"""Fresh installations of the published methods. Never upgrade existing accounts here."""

import hashlib
import json
import math
import os
from datetime import UTC, datetime
from pathlib import Path

from .pipeline import digest
from .storage import connection, initialize

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
PRIMARY = DATA / "runtime.sqlite"
LOCAL = DATA / "personal"
BUNDLE = LOCAL / "qqqm"
METHODS = ROOT / "config/methods"
SYMBOLS = {"QQQM", "BRK-B", "518850", "563020", "159361", "159209"}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified(symbol):
    """Check the distribution identity, then the deployed implementation, definition and stage."""
    from .method_identity import EXPECTED
    from .observation_models import model_for_version
    from .qqqm_models import for_version

    index = METHODS / "index.json"
    if sha(index) != EXPECTED:
        raise ValueError("模型清单已变化")
    release = json.loads(index.read_bytes())
    if set(release["methods"]) != SYMBOLS or sha(METHODS.parent / "factor-library/versions.json") != release["catalog"]:
        raise ValueError("模型或因子库版本不匹配")
    proof = METHODS / ("admission.json" if symbol == "QQQM" else symbol + ".json")
    if sha(proof) != release["methods"][symbol]:
        raise ValueError("模型核验摘要已变化")
    row = json.loads(proof.read_bytes())
    if row["symbol"] != symbol or row["scope"] != "method_only" or not row["implementation"]:
        raise ValueError("模型标识不匹配")
    for name, expected in row["implementation"].items():
        if sha(ROOT / name) != expected:
            raise ValueError(f"{symbol} 实现已变化，需重新核验 {name}")
    if symbol == "QQQM":
        definition = for_version(row["model_version"], strict=True).algorithm_definition()
        if row["research_checks_passed"] is not True:
            raise ValueError("缺少方法验收")
    else:
        model = model_for_version(row["model_version"])
        definition = model.definition()
        if model.SYMBOL != symbol or row["status"] != "passed":
            raise ValueError("模型与一致性验收不匹配")
    if digest(definition) != row["model_definition_id"]:
        raise ValueError("模型定义已变化")
    return row


def admission(path):
    if path.resolve() != (BUNDLE / "admission.json").resolve() or sha(path) != sha(METHODS / "admission.json"):
        raise ValueError("个人模型目录或方法标识不符")
    return verified("QQQM")


def write_new(path, data):
    """Publish complete files without replacing any existing path, including dangling links."""
    from tempfile import NamedTemporaryFile

    if path.resolve() != path:
        raise ValueError("拒绝写入链接路径")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(data if isinstance(data, bytes) else (json.dumps(data, indent=2) + "\n").encode())
        temp.flush()
        os.link(temp.name, path)


def prepare_resources():
    from .brkb_calibrated_model import BUNDLE, SOURCE_BUNDLE

    index = json.loads((METHODS / "index.json").read_bytes())
    for name, folder in (
        ("calibration.json", BUNDLE),
        ("financial-history.json", SOURCE_BUNDLE),
        ("financial-history-manifest.json", SOURCE_BUNDLE),
    ):
        src = METHODS / name
        dest = folder / name
        if sha(src) != index["resources"][name] or dest.resolve() != dest:
            raise ValueError("方法文件路径或摘要异常")
        if dest.exists():
            if sha(dest) != sha(src):
                raise ValueError("本地方法文件已存在且不同，请核对安装目录")
        else:
            write_new(dest, src.read_bytes())


def empty_research():
    assets = ROOT / "research/assets"
    for row in json.loads((assets / "index.json").read_bytes())["assets"]:
        name = row["research_asset"]
        directory = assets / name
        if not name or directory.parent != assets or directory.resolve() != directory:
            raise ValueError("研究目录不合法")
        write_new(
            directory / "current.json", dict(asset=name, research_status="configuration_required", live_model=None)
        )
        write_new(directory / "CURRENT.md", f"# {name} 研究记录\n\n尚未建立本机实验。\n".encode())
        write_new(directory / "structures.json", {})
        for filename in ("lessons.jsonl", "experiments.jsonl"):
            write_new(directory / filename, b"")


def seed_workspace():
    """Install shareable starting files without replacing local research or evidence."""
    from .method_identity import DEFAULTS_SHA256

    base = METHODS / "defaults"
    index = METHODS / "defaults.json"
    if sha(index) != DEFAULTS_SHA256:
        raise ValueError("初始化文件清单已变化")
    pending = []
    for name, expected in json.loads(index.read_bytes()).items():
        rel = Path(name)
        source, dest = base / rel, ROOT / rel
        if (rel.is_absolute() or ".." in rel.parts or rel.parts[0] not in {"config", "research"}
                or source.resolve() != source or dest.resolve() != dest or sha(source) != expected):
            raise ValueError("初始化文件路径或摘要异常")
        if os.path.lexists(dest):
            if sha(dest) != expected:
                raise ValueError(f"保留已有本机资料，拒绝覆盖 {name}")
        else:
            pending.append((dest, source))
    for dest, source in pending:
        write_new(dest, source.read_bytes())


def create():
    from tempfile import TemporaryDirectory

    from .dashboard_store import SCHEMA as DASHBOARD_SCHEMA
    from .gold_dollar_basket_ecb import default_store
    from .scoring import SCORE_SCHEMA
    from .x0599_runtime import SCHEMA, activation_valid

    if any((DATA / s).is_symlink() for s in ("private", "private/secrets.json", "local-artifacts")):
        raise ValueError("拒绝通过链接写入其他工作区")
    if DATA.is_symlink() or any(os.path.lexists(p) for p in (PRIMARY, DATA / "runtime-settings.json", LOCAL)):
        raise ValueError("已存在运行目录或设置，拒绝覆盖。请使用 check")
    if DATA.exists() and any(p.name not in {"private", "local-artifacts"} for p in DATA.iterdir()):
        raise ValueError("已有运行文件，拒绝合并")
    from .method_identity import EXPECTED

    if sha(METHODS / "index.json") != EXPECTED:
        raise ValueError("模型清单已变化")
    receipts = default_store(PRIMARY) / "receipts"
    if receipts.resolve() != receipts or receipts.exists():
        raise ValueError("拒绝覆盖已存在的黄金收件目录或链接")
    seed_workspace()
    prepare_resources()
    methods = {s: verified(s) for s in sorted(SYMBOLS)}
    stamp = datetime.now(UTC).isoformat()
    DATA.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=DATA) as tmp:
        folder = Path(tmp)
        primary = folder / "runtime.sqlite"
        initialize(primary)
        with connection(primary) as db:
            db.executescript(SCORE_SCHEMA)
            for statement in DASHBOARD_SCHEMA:
                db.execute(statement)
            db.execute(
                "CREATE TABLE qqqm_model_activation(id TEXT PRIMARY KEY,activated_at TEXT NOT NULL,payload TEXT NOT NULL)"
            )
            db.execute("CREATE TABLE observation_models(symbol TEXT PRIMARY KEY,path TEXT NOT NULL)")
            db.execute(
                "CREATE TABLE observation_model_history(symbol TEXT NOT NULL,path TEXT NOT NULL,registered_at TEXT NOT NULL,PRIMARY KEY(symbol,path))"
            )
            for symbol, method in methods.items():
                if symbol == "QQQM":
                    write_new(folder / "qqqm/admission.json", (METHODS / "admission.json").read_bytes())
                    write_new(
                        folder / "qqqm/manifest.json",
                        dict(
                            implementation_files=method["implementation"],
                            source="personal",
                            historical_pit="unverified",
                        ),
                    )
                    q = dict(
                        activated_at=stamp,
                        model_version=method["model_version"],
                        tracking_id=None,
                        model_definition_id=method["model_definition_id"],
                        bundle=str(BUNDLE),
                        reason="personal_initialization",
                    )
                    q["id"] = digest(q)
                    db.execute("INSERT INTO qqqm_model_activation VALUES (?,?,?)", (q["id"], stamp, json.dumps(q)))
                    continue
                dest = folder / (symbol + ".sqlite")
                initialize(dest, symbol=symbol)
                proof = METHODS / (symbol + ".json")
                code = {Path(k).name: v for k, v in method["implementation"].items()}
                entry = dict(
                    method,
                    activated_at=stamp,
                    code_sha256=code,
                    parity_path=str(proof),
                    parity_sha256=sha(proof),
                    research_package=str(proof),
                    research_package_sha256=sha(proof),
                )
                with connection(dest) as conn:
                    conn.executescript(SCORE_SCHEMA + SCHEMA)
                    if symbol == "518850":
                        from . import personal_gold

                        personal_gold.install(conn, entry)
                    conn.execute(
                        "INSERT INTO model_activation VALUES (?,?,?)", (digest(entry), stamp, json.dumps(entry))
                    )
                    activation_valid(conn)
                path = str(LOCAL / dest.name)
                db.execute("INSERT INTO observation_models VALUES (?,?)", (symbol, path))
                db.execute("INSERT INTO observation_model_history VALUES (?,?,?)", (symbol, path, stamp))
        # Only publish closed databases. Settings are the final readiness marker.
        for f in folder.glob("*.sqlite"):
            with connection(f) as conn:
                if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise ValueError("新库检查点未完成")
        # The worker only schedules the ECB receiver for an explicitly initialized store.
        receipts.mkdir(mode=0o700, parents=True)
        empty_research()
        LOCAL.mkdir(mode=0o700)
        for f in folder.glob("*.sqlite"):
            if f != primary:
                os.link(f, LOCAL / f.name)
        (folder / "qqqm").rename(BUNDLE)
        write_new(LOCAL / "installed.json", dict(created_at=stamp, primary=str(PRIMARY)))
        os.link(primary, PRIMARY)
        write_new(
            DATA / "runtime-settings.json",
            dict(lixinger_secrets_file="private/secrets.json", qqqm_observation_bundle="data/personal/qqqm"),
        )


def account_seed(method, day, price, snapshot):
    from .tracking import FRICTIONS, STRATEGIES

    price = float(price)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("首个计价日价格无效")
    symbol = method["symbol"]
    us = symbol in {"QQQM", "BRK-B"}
    scenarios = []
    for cost in FRICTIONS:
        for strategy in STRATEGIES:
            invested = 100.0 if strategy == "hold100" else 75.0
            point = dict(
                date=day,
                price=price,
                shares=invested / price,
                cash=100 - invested,
                nav=100.0,
                peak=100.0,
                decision_nav=100.0,
                cost_paid=0.0,
                drawdown=0.0,
                trades=[],
            )
            scenarios.append(dict(strategy=strategy, friction=cost, points=[point]))
    return dict(
        symbol=symbol,
        market="US" if us else "CN",
        currency="USD" if us else "CNY",
        cash_label="美元现金DFF参考" if us else "人民币现金Shibor3M参考",
        model_version=method["model_version"],
        model_definition_id=method["model_definition_id"],
        start=day,
        boundary=day,
        initial_capital=100.0,
        record_kind="personal_initial",
        price_anchor=dict(date=day, adj_close=price),
        scenarios=scenarios,
        daily_scores=[],
        research_views=[],
        initial_snapshot_id=snapshot,
        historical_pit="unverified",
        independent_evidence="unverified",
        formal_promotion=False,
    )


def initialize_accounts(path, seed, now):
    """Declare the empty history explicitly before the normal history reader starts."""
    from . import offline_settlement, score_history
    from .market_clock import calendar
    from .tracking import initialize_tracking

    if seed["symbol"] in offline_settlement.SYMBOLS and (
        calendar("US").next_session(seed["boundary"]).date().isoformat() >= offline_settlement.FIRST_SESSION
    ):
        seed = dict(seed, settlement_policy=offline_settlement.VERSION)
    archive = dict(
        symbol=seed["symbol"],
        model_version=seed["model_version"],
        seed_identity=digest(seed),
        source_snapshot_id=seed["initial_snapshot_id"],
        continuous_mapping=False,
        points=[],
        scope="personal_no_history",
        historical_pit="unverified",
        created_at=now.isoformat(),
    )
    with connection(path) as conn:
        conn.execute(score_history.SCHEMA)
        if not conn.execute(
            "SELECT 1 FROM score_history_archives WHERE json_extract(payload,'$.seed_identity')=?",
            (archive["seed_identity"],),
        ).fetchone():
            conn.execute(
                "INSERT INTO score_history_archives VALUES (?,?,?)",
                (digest(archive), now.isoformat(), json.dumps(archive)),
            )
    return initialize_tracking(path, seed, now, tracking_version="personal-v1")


def dividend_price(primary, day, secrets_file):
    """159209 uses index-only scoring. The account needs a separate ETF close."""
    from .market_clock import calendar
    from .observation_models import inputs_for
    from .source_admission import admit_tracking, recheck_all

    start = calendar("CN").previous_session(day).date().isoformat()
    tape = inputs_for(primary, symbol="159209", secrets_file=secrets_file).tracking(start, day)
    recheck_all(admit_tracking(tape))
    if tape["symbol"] != "159209" or tape["rows"][-1]["date"] != day or not tape["rows"][-1].get("close"):
        raise ValueError("等待当日 ETF 收盘价")
    return tape


def start_accounts(primary, now, *, secrets_file=None):
    """A first valuation is neither a fill nor a historical backtest."""
    from .notification_store import model_routes
    from .score_admission import admitted_original

    if Path(primary).resolve() != PRIMARY.resolve() or not (LOCAL / "installed.json").is_file():
        return {}
    result = {}
    for symbol, path in model_routes(primary).items():
        with connection(path, readonly=True) as conn:
            if (
                conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone()
                and conn.execute("SELECT 1 FROM tracking_versions LIMIT 1").fetchone()
            ):
                continue
            method = verified(symbol)
            version = method["model_version"]
            row = conn.execute(
                "SELECT date FROM score_records WHERE symbol=? AND model_version=? "
                "AND record_kind='original' ORDER BY date DESC LIMIT 1",
                (symbol, version),
            ).fetchone()
            record = row and admitted_original(conn, symbol, row[0], version, now)
            if not record or record["model_definition_id"] != method["model_definition_id"]:
                result[symbol] = "waiting_for_admitted_score"
                continue
            key = record["input_snapshot_id"]
            snap = json.loads(conn.execute("SELECT payload FROM score_snapshots WHERE id=?", (key,)).fetchone()[0])
            if digest(snap) != key:
                raise ValueError("首次计价与评分输入不匹配")
        day = row[0]
        if symbol == "159209" and not snap.get("prices"):
            if not secrets_file:
                result[symbol] = "waiting_for_worker_etf_close"
                continue
            try:
                tape = dividend_price(primary, day, secrets_file)
            except (OSError, ValueError, RuntimeError, KeyError):
                result[symbol] = "waiting_for_etf_close"
                continue
            now = datetime.now(UTC)
            seed = account_seed(method, day, tape["rows"][-1]["adj_close"], key)
            seed.update(history_inputs=tape, initial_price_id=digest(tape))
        else:
            if not snap.get("prices") or snap["prices"][-1]["date"] != day:
                result[symbol] = "waiting_for_price"
                continue
            seed = account_seed(method, day, snap["prices"][-1]["adj_close"], key)
        result[symbol] = initialize_accounts(path, seed, now)["status"]
    return result

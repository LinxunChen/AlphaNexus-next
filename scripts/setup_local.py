"""Independent setup. 'calendar' checks official notices. 'check' always stays offline."""

import argparse
import gzip
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_assistant import personal_install as app  # noqa: E402

SECRET = app.DATA / "private/secrets.json"
PREFIX = app.BUNDLE / "prefixes/DGS2.receipt.json"


def verify_install():
    from investment_assistant.notification_store import model_routes
    from investment_assistant.qqqm_models import active_activation
    from investment_assistant.x0599_runtime import activation_valid

    marker = json.loads((app.LOCAL / "installed.json").read_bytes())
    if marker["primary"] != str(app.PRIMARY) or app.DATA.is_symlink():
        raise ValueError("此运行目录不属于当前安装")
    routes = model_routes(app.PRIMARY)
    if set(routes) != app.SYMBOLS:
        raise ValueError("运行库路由不完整")
    result = {}
    for symbol, path in routes.items():
        if path != (app.PRIMARY if symbol == "QQQM" else app.LOCAL / (symbol + ".sqlite")) or path.is_symlink():
            raise ValueError("检测到其他安装或后续版本，请走正常发布检查")
        with app.connection(path, readonly=True) as db:
            method = app.verified(symbol)
            if symbol == "QQQM":
                active = active_activation(db)
                app.admission(Path(active["bundle"]) / "admission.json")
            else:
                active = activation_valid(db)
            if active["model_version"] != method["model_version"]:
                raise ValueError("在用版本已经变化")
            result[symbol] = dict(
                version=active["model_version"], scores=db.execute("SELECT COUNT(*) FROM score_records").fetchone()[0]
            )
    return result


def encode_pb(values):
    from investment_assistant import a500_pb_cycle_sources as pb
    from investment_assistant.market_clock import sessions

    grid = sessions(pb.model.PB_START, pb.SEED_END, "CN")
    if set(grid) != set(values) or None in values.values():
        raise ValueError("中证800历史交易日不完整")
    raw = ("date,pb.mcw\n" + "".join(f"{day},{values[day]:.17g}\n" for day in grid)).encode()
    if hashlib.sha256(raw).hexdigest() != pb.SEED_HASH:
        raise ValueError("供应商历史与模型冻结版本有差异，未采用。请用经授权的同版本历史或另行复核")
    return gzip.compress(raw, mtime=0)


def fetch_pb():
    from investment_assistant import a500_pb_cycle_sources as pb
    from investment_assistant.market_clock import sessions

    if pb.SEED.exists():
        pb.frozen_pb()
        return
    provider = pb.PBSource(app.LOCAL / "pb", SECRET)
    days = sessions(pb.model.PB_START, pb.SEED_END, "CN")
    values = {}
    for i in range(0, len(days), 240):
        part = days[i : i + 240]
        rows, _ = pb.batch(
            provider, dict(stockCodes=["000906"], metricsList=["pb.mcw"], startDate=part[0], endDate=part[-1])
        )
        values.update(pb.parse_rows(rows, part[0], part[-1], set(part)))
    app.write_new(pb.SEED, encode_pb(values))


def encode_index(calendar, rows):
    from investment_assistant import dividend_quality_model as model

    cols = calendar["columns"]
    if not rows or any(not set(cols) <= set(row) for row in rows):
        raise ValueError("中证全收益指数返回结构不完整")
    rows = [{k: row[k] for k in cols} for row in sorted(rows, key=lambda r: str(r["tradeDate"]))]
    value = dict(
        schema_version=calendar["schema_version"],
        index_subject=calendar["index_subject"],
        index_start=calendar["index_start"],
        index_rows=rows,
        release_events=calendar["release_events"],
        sources=calendar["sources"],
    )
    raw = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if hashlib.sha256(raw).hexdigest() != model.PREFIX_SHA256:
        raise ValueError("中证全收益指数与冻结版本不符，未采用")
    return raw


def fetch_index():
    from investment_assistant import dividend_quality_model as model
    from investment_assistant.dividend_index import DividendIndex
    from investment_assistant.market_clock import sessions

    if model.SOURCE_BUNDLE.exists():
        if app.sha(model.SOURCE_BUNDLE) != model.PREFIX_SHA256:
            raise ValueError("中证全收益指数历史已变化")
        return
    calendar = json.loads((app.METHODS / "index-calendar.json").read_bytes())
    days = sessions(calendar["index_start"], calendar["end"], "CN")
    rows = []
    for i in range(0, len(days), 220):
        part = days[i : i + 220]
        data = DividendIndex.query(part[0], part[-1])
        DividendIndex._rows(dict(index_code=DividendIndex.code, start=part[0], target=part[-1], response=data), part)
        rows.extend(data["data"])
    app.write_new(model.SOURCE_BUNDLE, encode_index(calendar, rows))


def check_prefix():
    if not PREFIX.exists():
        return False
    if json.loads((app.BUNDLE / "prefixes/receipt.json").read_bytes())["prefix_sha256"] != app.sha(PREFIX):
        raise ValueError("本机利率前缀指纹不符")
    return True


def fetch_rates():
    from investment_assistant.source_inputs import capture_fred_evidenced

    if check_prefix():
        return
    _, receipt = capture_fred_evidenced("DGS2", app.LOCAL / "fred-failures")
    if not any(v["value"] is not None for v in receipt["observations"]):
        raise ValueError("DGS2 数据为空")
    app.write_new(PREFIX, receipt)
    app.write_new(
        app.BUNDLE / "prefixes/receipt.json",
        dict(
            prefix_sha256=app.sha(PREFIX), source="FRED", fetched_at=receipt["fetched_at"], historical_pit="unverified"
        ),
    )


def initialize_auxiliary():
    """Sidecar research roles have profiles but no score route or inherited experiments."""
    folder = ROOT / "research/assets"
    index = json.loads((folder / "index.json").read_bytes())
    for row in index.get("auxiliary", []):
        name = row["research_asset"]
        path = folder / name / "current.json"
        if (
            not name
            or path.parent.parent != folder
            or path.resolve() != path
            or path != ROOT / row["current"]
            or not (path.parent / "profile.json").is_file()
        ):
            raise ValueError("拒绝无效的辅助研究目录")
        if not path.exists():
            app.write_new(path, dict(asset=name, research_status="configuration_required", live_model=None))
        elif json.loads(path.read_bytes()).get("asset") != name:
            raise ValueError("已有辅助研究标识不符")


def existing_install(action, calendars):
    """An upgrade binds a verified code revision, never reinitializes the ledgers."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from check_runtime_bindings import check
    from investment_assistant.method_identity import EXPECTED
    from investment_assistant.notification_store import model_routes

    if action not in {"check", "upgrade"}:
        raise ValueError("已有运行库，请先执行 check，禁止以新安装方式写入")
    if not app.PRIMARY.is_file():
        raise ValueError("缺少已有运行库")
    personal = (app.LOCAL / "installed.json").is_file()
    if not personal and os.path.lexists(app.LOCAL):
        raise ValueError("个人安装标记缺失，拒绝按已有发布库接续")
    verified = check(app.PRIMARY, all_source_methods=True)["models"]
    if set(verified) != app.SYMBOLS:
        raise ValueError("已有模型路由不完整")
    models = {}
    for symbol, path in model_routes(app.PRIMARY).items():
        with app.connection(path, readonly=True) as db:
            count = db.execute("SELECT COUNT(*) FROM score_records").fetchone()[0]
            models[symbol] = dict(version=verified[symbol], scores=count)
    if personal and verify_install() != models:
        raise ValueError("本机安装与在用版本不一致")
    receipt = dict(workspace="personal" if personal else "managed", methods=EXPECTED, versions=verified)
    if action == "upgrade":
        if personal:
            initialize_auxiliary()
        path = app.DATA / "local-artifacts" / "upgrades" / (EXPECTED + ".json")
        if path.resolve() != path:
            raise ValueError("拒绝链接到其他安装目录")
        if not path.exists():
            app.write_new(path, receipt)
        elif json.loads(path.read_bytes()) != receipt:
            raise ValueError("本机升级回执与当前模型不同，需单独核验")
    return dict(**receipt, models=models, calendars=calendars.status(), verification="offline_only")


def doctor(result, keys, settings):
    """Only report local evidence. Never invoke a credential provider or an external service."""
    import shutil

    from investment_assistant import personal_services as services
    from investment_assistant import tushare_gateway as gateway

    def present(value):
        return isinstance(value, str) and bool(value.strip())

    def supplied(name, env):
        return present(keys.get(name)) or present(os.environ.get(env))

    print("本机离线自检 · 未联网、未登录、未发消息")
    print("量化评分 · 已核验", len(result["models"]), "个模型")
    for symbol, model in sorted(result["models"].items()):
        print(f"  {symbol}  {model['version']}  {model['scores']} 条评分")
    for name, key, env in [
        ("理杏仁", "lixinger_api_token", "LIXINGER_API_TOKEN"),
        ("Tushare", "tushare_api_token", "TUSHARE_API_TOKEN"),
        ("FRED 备用", "fred_api_key", "FRED_API_KEY"),
    ]:
        print(name, "· 已填写，权限待验证" if supplied(key, env) else f"· 未填写 api_keys.{key}")
    print("Tushare 网关 ·", "已指定" if gateway.configured(ROOT) else "未指定，请先执行 gateway --endpoint")
    for name, key in [("利率", "rates"), ("指数", "index"), ("市净率", "pb"), ("黄金", "gold")]:
        ready = result[key] if key != "gold" else result[key]["status"] in {"ready", "not_required"}
        print(f"{name}历史 ·", "已就绪" if ready else f"请执行 fetch --source {key}")
    cal = result["calendars"]
    print("日历覆盖 ·", json.dumps(cal["through"], ensure_ascii=False))
    if cal.get("errors") or cal.get("review") or cal.get("cn_2027_provisional"):
        print("日历 · 有更新失败、待公告或临时安排，请通过 check 核对年度")
    print("美股数据 · Tiingo 钥匙串与富途 OpenD 需本人接入，未读取钥匙串或验证行情权限")
    print("AI评分 ·", "找到 Codex，需确认登录与额度" if shutil.which("codex") else "未在 PATH 找到 Codex")
    print("消息推送 ·", "已填写，送达待验证" if present(settings.get("pushplus_token")) else "未配置 pushplus_token")
    try:
        current = services.binding(app.PRIMARY)
    except (OSError, ValueError, KeyError, TypeError):
        print("持续运行 · 请在同一目录启动 serve 和 worker，等待心跳后复查")
    else:
        print(f"持续运行 · 网页端口 {current['port']}，后台心跳正常，代码一致")
    active = services.activation(app.PRIMARY)
    if active and active["release"] == services.identity():
        print(f"周检和自动研究 · 已登记，首周 {active['first_review']}，实际调度与交付请核对回执")
    else:
        print("周检和自动研究 · 尚未启用或版本已变化，见 docs/autonomous-research.md")
    print("季度研究 · 另用 scripts/run_static_research.py --help 核对流程，需自己的数据与目标比例")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["init", "check", "upgrade", "fetch", "accounts", "tiingo", "calendar", "doctor", "gateway"]
    )
    parser.add_argument("--endpoint", help="本人授权的 Tushare HTTPS 网关根地址，不含令牌")
    parser.add_argument("--accept-methods", action="store_true")
    parser.add_argument("--source", choices=["rates", "pb", "index", "gold", "all"], default="all")
    args = parser.parse_args()
    if not (app.METHODS / "index.json").is_file():
        parser.error("仅用于全新安装，现有工作区不受支持")
    from investment_assistant import market_publications as calendars

    if args.action == "gateway":
        from investment_assistant.tushare_gateway import select

        if not args.endpoint:
            parser.error("请使用 --endpoint 指定本人授权的 HTTPS 网关，不要传入令牌")
        select(args.endpoint)
        print("已核对本机网关，尚未发送请求")
        return
    if args.endpoint is not None:
        parser.error("--endpoint 仅用于 gateway")
    if args.action == "calendar":
        calendars.refresh(force=True)
        print(json.dumps(calendars.status(), ensure_ascii=False, indent=2))
        return
    marker = app.LOCAL / "installed.json"
    if args.action == "doctor" and not marker.is_file():
        if not app.PRIMARY.is_file():
            parser.error("尚未安装，请先阅读 README 后使用 init --accept-methods")
        print(json.dumps(existing_install("check", calendars), ensure_ascii=False, indent=2))
        return
    if args.action == "upgrade" or (app.PRIMARY.is_file() and not marker.is_file()):
        print(json.dumps(existing_install(args.action, calendars), ensure_ascii=False, indent=2))
        return
    fetched_calendar = False
    if args.action == "init":
        if not args.accept_methods:
            parser.error("请先阅读 README，确认采用随附方法后追加 --accept-methods")
        from investment_assistant.personal_gold import first_session

        if not app.PRIMARY.exists():
            try:
                first_session(datetime.now(UTC))
            except ValueError as exc:
                if "日历待更新" not in str(exc):
                    raise
                calendars.refresh(force=True)
                fetched_calendar = True
                first_session(datetime.now(UTC))
        app.create()
        initialize_auxiliary()
        if not SECRET.exists():
            app.write_new(SECRET, dict(api_keys=dict(lixinger_api_token="", tushare_api_token="", fred_api_key="")))
    result = dict(models=verify_install())
    from investment_assistant import a500_pb_cycle_sources as pb
    from investment_assistant import personal_gold

    if args.action == "fetch" and args.source == "all":
        calendars.refresh()
    result["calendars"] = calendars.status()
    result["gold"] = personal_gold.setup(
        app.LOCAL / "518850.sqlite", fetch=args.action == "fetch" and args.source in {"gold", "all"}
    )

    if args.action == "tiingo":
        from getpass import getpass

        from investment_assistant.tiingo_prices import Token

        if not sys.stdin.isatty():
            parser.error("请从本机交互式终端录入")
        Token().save({"token": getpass("Tiingo token: ").strip()}, create_only=True)
    if args.action == "fetch":
        if args.source in {"rates", "all"}:
            fetch_rates()
        if args.source in {"index", "all"}:
            fetch_index()
        if args.source in {"pb", "all"}:
            fetch_pb()
    if args.action == "accounts":
        result["accounts"] = app.start_accounts(app.PRIMARY, datetime.now(UTC))
    if SECRET.resolve() != SECRET:
        raise ValueError("拒绝读取链接凭据")
    settings = json.loads(SECRET.read_bytes()) if SECRET.is_file() else {}
    keys = settings.get("api_keys", {}) if isinstance(settings, dict) else None
    if not isinstance(keys, dict):
        raise ValueError("本机 secrets.json 请检查 api_keys 结构")
    from investment_assistant import dividend_quality_model as model

    result.update(
        index=model.SOURCE_BUNDLE.exists() and app.sha(model.SOURCE_BUNDLE) == model.PREFIX_SHA256,
        missing_keys=[k for k in ("lixinger_api_token", "tushare_api_token") if not keys.get(k)],
        rates=check_prefix(),
        pb=pb.SEED.is_file() and bool(pb.frozen_pb()),
        verification="local_evidence" if args.action == "fetch" or fetched_calendar else "offline_only",
    )
    if args.action == "doctor":
        doctor(result, keys, settings)
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        message = type(exc).__name__
        if type(exc) is ValueError and str(exc).startswith(
            ("已存在", "模型", "中证", "供应商", "本机", "检测到", "拒绝", "黄金", "财政部", "ECB", "TARGET")
        ):
            message = str(exc)
        raise SystemExit(f"安装检查未完成，未输出凭据。{message}") from None

"""核验单标的富途早班报价。reference 封存主上市所原文，review 离线生成待发布配置。"""

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from decimal import InvalidOperation
from pathlib import Path
from urllib.request import Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_assistant.futu_client import NoRedirect
from investment_assistant.futu_quote_fallback import (
    PURPOSE, deadline_for, official_close_matches, official_endpoint, verified_exchange_receipt, verified_quote,
)
from investment_assistant.futu_us_prices import CODES
from investment_assistant.market_clock import session_close_at

GUIDE = """在项目根目录执行，以 QQQM 为例。BRK-B 单独运行。每次使用新的输出目录。

  .venv/bin/python scripts/review_futu_quote_admission.py reference --symbol QQQM --out data/local-artifacts/qqqm-close-ref
  .venv/bin/python scripts/review_futu_quote_admission.py review --symbol QQQM --reference data/local-artifacts/qqqm-close-ref --out data/local-artifacts/qqqm-close-review

reference 只在正式早班回执存在且通过核验后请求上市所一次。若当日终值尚未出现，保留本次原文，待发布后用新目录重取。
review 可在后续日期重复运行，退出码 0 表示生成单标的候选和核验记录，2 表示尚未通过。原配置继续有效。
发布前核对原配置 SHA 与目标字段。若在后续窗口发布，review 加 --effective-at 并指定未来有时区的生效时刻；错过该时刻时重新验收。保留原文与回执。
"""


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def write_json(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("时间缺少时区")
    return result


def read_sample(root, symbol, now):
    directory = root / "data/futu-morning-samples"
    raw = (directory / (symbol + ".json")).read_bytes()
    receipt = json.loads(raw)
    if receipt.get("purpose") != "qualification" or receipt.get("state") != "observed":
        raise ValueError("缺少通过采集校验的早班原始回执")
    day = receipt["session"]
    quote = verified_quote(receipt, symbol, day, directory)
    received = timestamp(quote["collected_at"])
    close = session_close_at(day, "US")
    if not (close <= timestamp(receipt["started_at"]) <= timestamp(receipt["capture"]["request_started_at"])
            <= received == timestamp(receipt["captured_at"]) <= timestamp(receipt["completed_at"]) <= now
            and received < deadline_for(day) == timestamp(receipt["deadline"])):
        raise ValueError("早班采集与收件时刻未通过校验")
    return quote, sha(raw)


def reference(symbol, sample, out, *, opener=None, clock=lambda: datetime.now(UTC)):
    target = sample["date"]
    url = official_endpoint(symbol, target)
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0",
                                    "Referer": "https://www.nyse.com/" if symbol == "BRK-B" else "https://www.nasdaq.com/"})
    started = clock()
    with (opener or build_opener(NoRedirect()).open)(request, timeout=20) as response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError("上市所端点或 HTTP 状态不符")
        raw = response.read(4 * 1024 * 1024 + 1)
        received = clock()
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("上市所响应超过 4 MiB")
    content = json.loads(raw)
    evidence = {"version": 1, "symbol": symbol, "session": target, "url": url, "http": 200,
                "request_started_at": started.isoformat(), "received_at": received.isoformat(),
                "raw_sha256": sha(raw), "raw_file": "exchange.json"}
    with (out / "exchange.json").open("xb") as stream:
        stream.write(raw)
    write_json(out / "reference.json", evidence)
    if not official_close_matches(symbol, target, sample["close"], content):
        raise ValueError("上市所当日终值缺失，或证券身份、价格不一致")
    return {"status": "reference_saved", "symbol": symbol, "session": target,
            "reference_receipt_sha256": sha((out/"reference.json").read_bytes()), "exchange_raw_sha256": sha(raw),
            "exchange_received_at": received.isoformat()}


def review(root, symbol, sample, sample_sha, ref, out, now, *, effective=None):
    record = (ref / "reference.json").read_bytes()
    receipt = json.loads(record)
    day = sample["date"]
    raw_path = ref / "exchange.json"
    raw = raw_path.read_bytes()
    sealed = json.loads((ref/"review.json").read_bytes())
    if (sealed.get("status") != "reference_saved" or sealed["symbol"] != symbol or sealed["session"] != day
            or sealed["reference_receipt_sha256"] != sha(record) or sealed["exchange_raw_sha256"] != sha(raw)
            or sealed["exchange_received_at"] != receipt["received_at"]):
        raise ValueError("上市所采集记录与原始回执或原文不匹配")
    if not verified_exchange_receipt(receipt, symbol, day, sha(raw), now):
        raise ValueError("上市所回执的来源、交易日、实际时刻或原文哈希不符")
    if not official_close_matches(symbol, day, sample["close"], json.loads(raw)):
        raise ValueError("上市所当日终值缺失，或证券身份、价格不一致")
    config_path = root / "config/futu-us-quote-admission.json"
    baseline = config_path.read_bytes()
    register = json.loads(baseline)
    scope = register["assets"][symbol]
    previous = scope[PURPOSE]
    if (register["version"] != "futu-us-quote-admission-v1" or scope["history_kline_access"] != "verified"
            or previous.get("status") != "not_admitted"):
        raise ValueError("当前资格登记不支持此次单标的待验证转准入")
    effective = timestamp(effective) if effective else now
    if effective < now:
        raise ValueError("候选生效时间早于实际核验时间")
    rule = {"status": "admitted", "effective_at": effective.isoformat(), "morning_sample_sha256": sample_sha,
            "exchange_raw_path": str(raw_path.relative_to(root)), "exchange_raw_sha256": sha(raw),
            "exchange_receipt_path": str((ref / "reference.json").relative_to(root)), "exchange_receipt_sha256": sha(record)}
    scope[PURPOSE] = rule
    candidate = out / "futu-us-quote-admission.candidate.json"
    write_json(candidate, register)
    return {"status": "candidate_ready", "symbol": symbol, "session": day, "purpose": PURPOSE,
            "currency": "USD", "unadjusted_close": sample["close"], "captured_at": sample["collected_at"],
            "futu_raw_sha256": sample["revision"], "exchange_received_at": receipt["received_at"],
            "verified_at": now.isoformat(), "base_config_sha256": sha(baseline),
            "candidate_sha256": sha(candidate.read_bytes()), "changed_field": f"assets.{symbol}.{PURPOSE}",
            "previous": previous, "candidate": rule}


def execute(args, root=ROOT, *, opener=None, clock=lambda: datetime.now(UTC)):
    artifacts = (root / "data/local-artifacts").resolve()
    out = args.out.resolve()
    if not out.is_relative_to(artifacts) or out == artifacts:
        raise ValueError("输出目录必须位于 data/local-artifacts 下")
    out.mkdir(parents=True, exist_ok=False)
    try:
        now = clock()
        sample, sample_sha = read_sample(root, args.symbol, now)
        if args.command == "reference":
            result = reference(args.symbol, sample, out, opener=opener, clock=clock)
        else:
            ref = args.reference.resolve()
            if not ref.is_relative_to(artifacts):
                raise ValueError("上市所回执必须位于 data/local-artifacts 下")
            result = review(root, args.symbol, sample, sample_sha, ref, out, now,
                            effective=getattr(args, "effective_at", None))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, InvalidOperation) as exc:
        message = (f"证据文件缺失 {Path(exc.filename).name}" if isinstance(exc, FileNotFoundError)
                   else str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        result = {"status": "not_ready", "symbol": args.symbol, "checked_at": clock().isoformat(),
                  "reason": message}
        http_status = getattr(exc, "code", None)
        if type(http_status) is int and 100 <= http_status <= 599:
            result["http_status"] = http_status
    write_json(out / "review.json", result)
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result["status"] == "not_ready" else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=GUIDE, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("reference", "review"):
        sub = commands.add_parser(name)
        sub.add_argument("--symbol", required=True, choices=tuple(CODES))
        sub.add_argument("--out", required=True, type=Path)
        if name == "review":
            sub.add_argument("--reference", required=True, type=Path)
            sub.add_argument("--effective-at", help="可选的未来生效时间，ISO 8601，含时区")
    try:
        return execute(parser.parse_args())
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    sys.exit(main())

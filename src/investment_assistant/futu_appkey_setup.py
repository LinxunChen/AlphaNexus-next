"""Prepare the public key, then verify a quote-only AppKey before enabling it."""

import argparse
import fcntl
import getpass
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, date, datetime
from math import isfinite

from .futu_appkey_store import ACTIVE_NAME, DIRECTORY, AppKeyRegistration, QuoteAppKey, SigningKey, enabled, fingerprint
from .source_errors import SourceReadError

PUBLIC_NAME = "futu-appkey-public.pem"


class SetupError(RuntimeError):
    """A configuration message authored locally, safe to show on the terminal."""


@contextmanager
def _setup_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "futu-appkey-setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def prepare(directory, signing_key, registration):
    path = directory / PUBLIC_NAME
    with _setup_lock(directory):
        registered = registration.optional()
        pem = signing_key.public_pem(create=registered is None and not path.exists())
        if registered and registered["public_sha256"] != fingerprint(pem):
            raise SetupError("已有启用记录与本机公钥不同，请检查钥匙串")
        if path.exists():
            if path.read_bytes() != pem.encode("ascii"):
                raise SetupError("已有公钥文件与钥匙串不同，请核对文件")
        else:
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".pem") as public:
                public.write(pem.encode("ascii"))
                public.flush()
                os.link(public.name, path)
        return path


def _verify(candidate, target):
    from .futu_client import FutuClient

    client = FutuClient(appkey=candidate)
    pb = client.fetch(target)
    latest = pb["observations"][-1]
    statistic = pb.get("provider_percentiles", {}).get("10", {})
    if (pb.get("source") != "futu" or latest["date"] != target or
            statistic.get("date") != target or statistic.get("value") is None):
        raise SetupError("富途未提供目标交易日的市净率和十年分位，保留现有授权。请稍后再次核验。")
    snapshot_dates = {}
    for code in ("SH.563020", "SH.518850", "SZ.159361", "SZ.159209"):
        quote = client.fund_snapshot(code.split(".")[1])
        rows = quote.get("data", {}).get("snapshot_list", [])
        if (quote.get("ret_code") != 0 or len(rows) != 1 or rows[0].get("code") != code or
                rows[0].get("trust_valid") is not True):
            raise SetupError(f"富途未返回 {code} 的基金快照")
        row = rows[0]
        for field in ("update_time", "open_price", "prev_close_price"):
            value = row.get(field)
            if type(value) not in (int, float) or not isfinite(value) or value <= 0:
                raise SetupError(f"富途 {code} 快照缺少有效的 {field}")
        snapshot_dates[code] = date.fromisoformat(row["data_date"]).isoformat()
    return {"date": target, "pb": latest["value"], "percentile_10y": statistic["value"],
            "fund_snapshot_dates": snapshot_dates}


def activate(directory, signing_key, registration, app_key, target):
    if not (app_key.isascii() and app_key.isprintable() and 1 <= len(app_key) <= 512
            and not any(c.isspace() for c in app_key)):
        raise SetupError("AppKey ID 格式无效")
    with _setup_lock(directory):
        was_enabled = enabled(directory)
        pem = signing_key.public_pem()
        path = directory / PUBLIC_NAME
        if not path.exists() or path.read_bytes() != pem.encode("ascii"):
            raise SetupError("请先执行 prepare 并用对应公钥配置富途 AppKey")
        candidate = {"app_key": app_key, "public_sha256": fingerprint(pem)}
        current = registration.optional()
        if current is not None and current != candidate:
            raise SetupError("钥匙串已有另一项已启用的 AppKey，无法覆盖")
        receipt = _verify(QuoteAppKey(app_key, signing_key), target)
        if current is None:
            registration.save(candidate, create_only=True)
        if not was_enabled:
            (directory / ACTIVE_NAME).touch(exist_ok=False)
        return receipt


def _prompt(gui):
    prompt = "请确认富途控制台仅开通行情读取权限，再输入 AppKey ID。"
    if gui:
        script = ('text returned of (display dialog "' + prompt + '" default answer "" '
                  'with hidden answer buttons {"取消", "核验"} default button "核验" cancel button "取消" '
                  'with title "AlphaNexus · 富途行情")')
        result = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True)
        if result.returncode:
            raise SetupError("未收到本机 AppKey 配置确认")
        return result.stdout.rstrip("\r\n")
    if sys.stdin.isatty():
        return getpass.getpass(prompt + "\n")
    raise SetupError("请在本机终端运行，或使用 activate --gui 在本机输入")


def main():
    parser = argparse.ArgumentParser(description="准备并绑定富途只读行情 AppKey")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="导出本机签名公钥，重复运行复用已有公钥")
    bind = commands.add_parser("activate", help="核验伯克希尔估值和四只基金快照后启用")
    bind.add_argument("--gui", action="store_true", help="在本机隐藏输入框填写 AppKey ID")
    args = parser.parse_args()
    try:
        signing_key = SigningKey()
        registration = AppKeyRegistration()
        if args.command == "prepare":
            print(prepare(DIRECTORY, signing_key, registration))
            return
        from .market_clock import timing

        app_key = _prompt(args.gui)
        target = timing(datetime.now(UTC), "US")["expected_session"]
        print(json.dumps(activate(DIRECTORY, signing_key, registration, app_key, target), ensure_ascii=False))
    except SourceReadError as exc:
        fields = ("stage", "classification", "osstatus", "http_status", "provider_code")
        print(json.dumps({k: exc.evidence[k] for k in fields if k in exc.evidence}, ensure_ascii=False),
              file=sys.stderr)
        raise SystemExit(1) from None
    except SetupError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
        raise SystemExit("富途 AppKey 配置未完成。请核对本机钥匙串、公钥、只读权限及行情状态。") from None

"""Bind both Tushare adapters to one explicitly selected HTTPS origin per installation."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = ROOT / "data/private/tushare.json"
LEGACY = "https://minitick.top/"


def normalize(value):
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    if (
        not isinstance(value, str)
        or len(value) > 262
        or not re.fullmatch(rf"https://(?:{label}\.)+[A-Za-z]{{2,63}}/?", value)
    ):
        raise ValueError("拒绝非 HTTPS 域名，地址不能含路径、用户、令牌或参数")
    return value.lower().rstrip("/") + "/"


def configured(root):
    data = root / "data"
    path = data / "private/tushare.json"
    if (root / "release-id.json").is_file():
        return LEGACY
    if (data / "runtime.sqlite").is_file() and not (data / "personal").exists():
        return LEGACY
    if path.resolve() != path:
        raise ValueError("拒绝网关配置链接")
    if not path.exists():
        return ""
    record = json.loads(path.read_bytes())
    if not isinstance(record, dict) or set(record) != {"endpoint"}:
        raise ValueError("拒绝无效网关配置")
    return normalize(record["endpoint"])


def select(endpoint):
    from . import personal_services as services
    from .personal_install import write_new

    if not services.installed(services.PRIMARY):
        raise ValueError("本机独立安装完成后才可指定网关")
    value = normalize(endpoint)
    if configured(ROOT) == value:
        return
    if SETTINGS.exists():
        raise ValueError("已存在其他网关，禁止替换既有数据来源")
    if any(services.session(role) for role in ("web", "worker")):
        raise ValueError("拒绝运行中切换网关，请先关闭网页和后台")
    write_new(SETTINGS, {"endpoint": value})


TUSHARE_ENDPOINT = configured(ROOT)

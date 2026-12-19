"""Bounded public Tencent opening quotes for explicitly admitted CN ETFs."""

import math
from datetime import datetime
from urllib.request import urlopen
from zoneinfo import ZoneInfo


def parse_etf_quote(raw, symbol):
    if symbol not in {"563020", "159361", "159209", "518850"}:
        raise ValueError("未准入的备用行情标的")
    code = ("sh" if symbol.startswith("5") else "sz") + symbol
    text = raw.decode("gbk").strip()
    prefix = 'v_' + code + '="'
    if not text.startswith(prefix) or not text.endswith('";'):
        raise ValueError("ETF开盘行情响应身份不符")
    fields = text[len(prefix) : -2].split("~")
    if len(fields) < 35 or fields[2] != symbol:
        raise ValueError("ETF开盘行情代码/字段缺失")
    stamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    opened, previous, volume = (float(fields[i]) for i in (5, 4, 6))
    if not all(math.isfinite(v) for v in (opened, previous, volume)) or min(opened, previous) <= 0 or volume < 0:
        raise ValueError("ETF开盘行情数值无效")
    return {
        "ret_code": 0,
        "source": "https://qt.gtimg.cn/q=" + code,
        "data": {
            "snapshot_list": [
                {
                    "code": ("SH." if symbol.startswith("5") else "SZ.") + symbol,
                    "name": fields[1],
                    "data_date": stamp.date().isoformat(),
                    "update_time": int(stamp.timestamp() * 1000),
                    "open_price": opened,
                    "prev_close_price": previous,
                    "trust_valid": True,
                    "suspension": volume <= 0,
                }
            ]
        },
    }


def etf_open_quote(symbol):
    if symbol not in {"563020", "159361", "159209", "518850"}:
        raise ValueError("未准入的备用行情标的")
    url = "https://qt.gtimg.cn/q=" + ("sh" if symbol.startswith("5") else "sz") + symbol
    with urlopen(url, timeout=10) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("ETF开盘行情响应超限")
    quote = parse_etf_quote(raw, symbol)
    quote["raw_response"] = raw.decode("gbk")
    return quote


def parse_gold_quote(raw):
    return parse_etf_quote(raw, "518850")


def gold_open_quote():
    return etf_open_quote("518850")

"""Current research price inputs backed by Tiingo's retained daily responses."""
import hashlib
import json
from pathlib import Path

from .tiingo_prices import LISTINGS, TiingoPrices, persist, verify

DEFAULT_CAPTURES = Path("data/research/tiingo")
FRED_SERIES = ("DGS1MO", "DGS2", "DGS5", "T10YIE", "DFF")
# Research files keep the full listing. Each algorithm applies its own registered warmup.
RESEARCH_START = {symbol: LISTINGS[symbol][1] for symbol in ("QQQ", "QQQM")}


def price_capture(symbol, start, end, *, offline):
    prices = TiingoPrices(symbol=symbol, include_open=True)
    rows = prices.read_history(start, end) if offline else prices.fetch(start, end, retained=True)
    receipt = prices.source_receipt
    if receipt is None:
        raise ValueError("缺少 Tiingo 行情回执")
    payload = dict(symbol=symbol, currency="USD", source=prices.name, source_version=prices.version,
                   source_receipt=receipt, collected_at=receipt["prices"]["received_at"],
                   source_available_at=None, rows=rows)
    verify(payload)
    return payload


def read_price(captures, symbol):
    path = captures / (symbol + ".json")
    payload = json.loads(path.read_bytes())
    if (payload.get("symbol"), payload.get("currency"), payload.get("source")) != (symbol, "USD", "tiingo"):
        raise ValueError(f"{symbol} requires a Tiingo research price capture")
    if payload.get("source_version") != TiingoPrices.version:
        raise ValueError(f"{symbol} unexpected Tiingo price version")
    if not payload.get("rows") or payload["rows"][0]["date"] > RESEARCH_START[symbol]:
        raise ValueError(f"{symbol} research warmup history is incomplete")
    if any(any(r.get(field) is None for field in ("open", "adj_open", "close", "adj_close", "dividend", "split"))
           for r in payload["rows"]):
        raise ValueError(f"{symbol} incomplete native daily price fields")
    verify(payload)
    return payload


def valuation_paths(captures):
    legacy = captures / "valuation.json"
    return ([legacy] if legacy.is_file() else []) + sorted((captures / "valuation-captures").glob("*.json"))


def retain_valuation(directory, raw):
    capture = json.loads(raw)
    if (capture.get("symbol"), capture.get("source"), capture.get("source_version")) != (
        ".NDX", "lixinger", "us/index/fundamental;mcw-v1"
    ) or not capture.get("rows"):
        raise ValueError("unexpected valuation source or series")
    digest = hashlib.sha256(raw).hexdigest()
    persist(directory / "valuation-captures" / (digest + ".json"), raw)

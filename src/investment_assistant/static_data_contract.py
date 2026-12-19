"""Approved static universe; independent of the six product assets."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "research/static-allocation-v16/portfolio_strategies.json"
START = "2019-12-19"
MACRO_START = "2019-11-01"


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def contract():
    config = json.loads(CONFIG.read_text())
    components = config["strategies"]["core_cny_multi_asset"]["components"]
    assets = {}
    for component in components:
        for item in [component, *([component["historical_proxy"]] if component.get("historical_proxy") else [])]:
            symbol = item["symbol"]
            # Preserve the original native/proxy handover, with all sources
            # starting no later than their first required valuation session.
            starts = {"515180": "2019-12-20", "563020": "2023-12-14", "159209": "2025-03-25", "159361": "2024-11-19"}
            assets[symbol] = {
                "symbol": symbol,
                "market": item["market"],
                "currency": item["currency"],
                "start": starts.get(symbol, START),
                "source": "tiingo" if item["market"] == "US" else "tushare_cn_fund_market",
            }
    series = [
        {"key": "usd_cny_spot", "id": "DEXCHUS", "market": "US", "source": "fred", "unit": "CNY_per_USD"},
        {"key": "us_sofr", "id": "SOFR", "market": "US", "source": "fred", "unit": "percent"},
        {"key": "cn_shibor_3m", "id": "3m", "market": "CN", "source": "tushare", "unit": "percent"},
    ]
    return {
        "schema": "independent-static-data-v1",
        "assets": sorted(assets.values(), key=lambda a: a["symbol"]),
        "series": series,
        "config": config,
        "macro_start": MACRO_START,
        "macro_visibility": "legacy-compatible observation-date release marker; effective strictly next valuation date; historical PIT unverified",
        "price_tolerance": {"significant_digits": 6, "relative": 1e-5, "absolute": 1e-6},
    }

"""Asset identities and independent display membership; no scoring factors."""

from typing import Any

from .cfets_usdcny import KEY as CFETS_KEY

TIINGO_FX_KEY = "TIINGO_USDCNY_DAILY"

LIXINGER_INDEX_FIELDS = {
    "ndx_pe": "pe_ttm.mcw", "ndx_pb": "pb.mcw", "h30269_dy": "dyr.mcw",
    "h30269_pb": "pb.mcw", "932315_dy": "dyr.mcw", "932315_pb": "pb.mcw",
    "a500_pe": "pe_ttm.mcw", "a500_pb": "pb.mcw",
}

ASSETS: list[dict[str, Any]] = [
    {"symbol": "QQQM", "name": "纳斯达克100 ETF", "display_name": "QQQM", "market": "US", "currency": "USD", "history_start": "2020-10-13"},
    {"symbol": "BRK-B", "name": "伯克希尔 B 股", "display_name": "BRK-B", "market": "US", "currency": "USD", "history_start": "1996-05-09", "identity_sources": ["https://www.berkshirehathaway.com/compab.pdf"]},
    {"symbol": "563020", "name": "易方达红利低波ETF", "display_name": "易方达红利低波ETF（563020）", "market": "CN", "currency": "CNY", "history_start": "2023-12-14", "index": "H30269", "index_name": "中证红利低波动指数", "identity_sources": ["https://www.sse.com.cn/assortment/fund/list/etfinfo/basic/index.shtml?FUNDID=563020"]},
    {"symbol": "159209", "name": "招商红利质量ETF", "display_name": "招商红利质量ETF（159209）", "market": "CN", "currency": "CNY", "history_start": "2025-03-25", "index": "932315", "index_name": "中证全指红利质量指数", "identity_sources": ["https://www.cmfchina.com/web/fundDetail/159209/index.html", "https://static.cmfchina.com/fundarticle/20250320/20014324126441.pdf"]},
    {"symbol": "159361", "name": "易方达中证A500ETF", "display_name": "易方达中证A500ETF（159361）", "market": "CN", "currency": "CNY", "history_start": "2024-11-19", "index": "000510", "index_name": "中证A500指数", "identity_sources": ["https://www.szse.cn/disclosure/notice/fund/t20241114_610485.html"]},
    {"symbol": "518850", "name": "华夏黄金ETF", "display_name": "华夏黄金ETF（518850）", "market": "CN", "currency": "CNY", "history_start": "2020-06-05", "index_name": "上海黄金交易所Au99.99现货黄金", "identity_sources": ["https://fund.chinaamc.com/fund/518850/index.shtml", "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2023-03-30/518850_20230330_UJUG.pdf"]},
]

DATASETS: dict[str, dict[str, Any]] = {
    "ndx_pe": {"subject": ".NDX", "unit": "times", "label": "PE · TTM", "group": "valuation", "assets": ["QQQM"], "market": "US", "publication_lag_sessions": 1},
    "ndx_pb": {"subject": ".NDX", "unit": "times", "label": "PB", "group": "valuation", "assets": ["QQQM"], "market": "US", "publication_lag_sessions": 1},
    "brkb_pb": {"subject": "BRK-B", "unit": "times", "label": "PB", "group": "valuation", "assets": ["BRK-B"], "market": "US"},
    "h30269_dy": {"subject": "H30269", "unit": "ratio", "label": "指数股息率 · 总市值加权", "group": "valuation", "assets": ["563020"], "market": "CN"},
    "h30269_pb": {"subject": "H30269", "unit": "times", "label": "PB", "group": "valuation", "assets": ["563020"], "market": "CN"},
    "932315_dy": {"subject": "932315", "unit": "ratio", "label": "指数股息率 · 总市值加权", "group": "valuation", "assets": ["159209"], "market": "CN"},
    "932315_pb": {"subject": "932315", "unit": "times", "label": "PB", "group": "valuation", "assets": ["159209"], "market": "CN"},
    "a500_pe": {"subject": "000510", "unit": "times", "label": "PE · TTM", "group": "valuation", "assets": ["159361"], "market": "CN"},
    "a500_pb": {"subject": "000510", "unit": "times", "label": "PB", "group": "valuation", "assets": ["159361"], "market": "CN"},
    "VXNCLS": {"subject": "VXNCLS", "unit": "points", "label": "VXN", "group": "sentiment", "assets": ["QQQM"], "market": "US", "calendar": "US"},
    "DFII10": {"subject": "DFII10", "unit": "percent", "label": "10年期实际利率", "group": "macro", "assets": ["QQQM", "518850"], "market": "US", "calendar": "US_FED"},
    "T10YIE": {"subject": "T10YIE", "unit": "percent", "label": "10年期通胀预期", "group": "macro", "assets": ["QQQM"], "market": "US", "calendar": "US_FED"},
    "BAMLH0A0HYM2": {"subject": "BAMLH0A0HYM2", "unit": "percent", "label": "高收益债信用利差", "group": "macro", "assets": ["QQQM"], "market": "US", "calendar": "US_FED"},
    "DX-Y.NYB": {"subject": "DX-Y.NYB", "unit": "points", "label": "ICE美元指数", "group": "macro", "assets": ["518850"], "market": "US", "calendar": "ICE_DXY_WEEKDAYS"},
    "CFETS_USDCNY_1630": {"subject": "USD/CNY", "unit": "CNY/USD", "label": "USD/CNY · 在岸16:30收盘", "group": "macro", "assets": ["518850"], "market": "CN", "calendar": "CN"},
    TIINGO_FX_KEY: {"subject": "USDCNY", "unit": "CNY/USD", "label": "USD/CNY · Tiingo 日度参考价", "group": "macro", "assets": ["518850"], "market": "US", "calendar": "TIINGO_FX_DAILY"},
    "DEXCHUS": {"subject": "DEXCHUS", "unit": "CNY/USD", "label": "USD/CNY · FRED纽约午间", "group": "macro", "assets": [], "market": "US", "calendar": "US_FED", "publication_lag_sessions": 5},
}
def gold_fx_membership(datasets, onshore_active, *, tiingo_active=False):
    current = TIINGO_FX_KEY if tiingo_active else CFETS_KEY if onshore_active else "DEXCHUS"
    for key in (TIINGO_FX_KEY, CFETS_KEY, "DEXCHUS"):
        datasets[key]["assets"] = ["518850"] if key == current else []


gold_fx_membership(DATASETS, False, tiingo_active=True)

for _contract in DATASETS.values():
    _contract["kind"] = "series"
    _contract["percentile_years"] = 10 if _contract["group"] == "valuation" else 5 if _contract["group"] == "sentiment" else None
    _contract["subject_name"] = {".NDX": "纳斯达克100指数", "BRK-B": "伯克希尔B股",
                                 "H30269": "中证红利低波动指数", "932315": "中证全指红利质量指数",
                                 "000510": "中证A500指数"}.get(_contract["subject"], _contract["subject"])
for _asset in ASSETS[1:]:
    DATASETS["price:" + _asset["symbol"]] = {"kind": "price", "symbol": _asset["symbol"], "subject": _asset["symbol"], "market": _asset["market"], "currency": _asset["currency"], "unit": _asset["currency"] + "/share", "assets": [_asset["symbol"]], "history_start": _asset["history_start"]}

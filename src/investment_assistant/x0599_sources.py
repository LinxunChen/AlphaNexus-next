"""Read-only configured providers, with immutable captures for X0599 daily inputs."""

import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

from .dashboard_sources import DashboardSources
from .futu_client import FutuClient
from .market_clock import calendar, timing
from .pipeline import digest
from .static_data_sources import ResearchSources


def personal_api_keys(secrets_file):
    path = Path(secrets_file) if secrets_file else Path(__file__).resolve().parents[2] / "data/private/secrets.json"
    keys = json.loads(path.read_bytes()).get("api_keys", {})
    if not isinstance(keys, dict):
        raise ValueError("本机 api_keys 配置无效")
    return {"tushare_api_token": keys.get("tushare_api_token", "")}


class _TushareCN(ResearchSources):
    """Reuse CN transport without changing the worker's Yahoo cache or proxy."""

    def __init__(self, settings):
        self.settings = settings
        self.requests = 0
        self.receipts: list[dict] = []

    def _tushare(self, api, params, fields):
        if api == "shibor":
            # Stay below the 2,000-row ceiling even if the provider includes weekends.
            start = date.fromisoformat(params["start_date"])
            end = date.fromisoformat(params["end_date"])
            if end < start:
                raise ValueError("Shibor 查询区间倒置")
            rows = {}
            while start <= end:
                stop = end if (end - start).days < 1800 else start + timedelta(days=1460)
                part = dict(params, start_date=start.strftime("%Y%m%d"), end_date=stop.strftime("%Y%m%d"))
                points = super()._tushare(api, part, fields)
                if not points or len(points) >= 2000:
                    raise ValueError("Shibor 分段为空或响应可能被截断")
                for row in points:
                    day = date.fromisoformat(row["date"])
                    if not start <= day <= stop or day in rows:
                        raise ValueError("Shibor 日期重复或超出分段")
                    rows[day] = row
                start = stop + timedelta(days=1)
            return [rows[day] for day in sorted(rows)]
        directory = getattr(self, 'price_request_state', None)
        if directory is None or api not in {'fund_daily', 'fund_adj'}:
            return super()._tushare(api, params, fields)
        from .cn_fund_history import fund_request
        return fund_request(self, directory, api, params, fields)


class X0599Inputs:
    def __init__(self, cache: Path, *, secrets_file=None, settings_file=None, futu_client=None, required_series=None,
                 symbol="563020", history_start="2023-12-14", cash_start="2023-06-01", price_cache=None, price_request_state=None):
        self.required_series = required_series if required_series is not None else {"dy", "cn10y", "cn1y", "cash"}
        if symbol not in {"563020","518850","159361","159209"}:
            raise ValueError("未准入CN模型标的")
        self.symbol,self.history_start,self.cash_start=symbol,history_start,cash_start
        self.price_request_state = price_request_state
        self.price_cache = price_cache
        self.cache = cache
        self.secrets_file = secrets_file
        self.settings_file = settings_file or Path(__file__).resolve().parents[2] / "data/private/static-research.json"
        self.snapshot: dict[str, Any] | None = None
        self.futu = futu_client or FutuClient()

    def provider_settings(self):
        # Explicit research overrides take precedence. Never copy credentials into a second file.
        if self.settings_file.is_file():
            return json.loads(self.settings_file.read_text())
        return personal_api_keys(self.secrets_file)

    def fund_prices(self, source, target):
        asset = {'symbol': self.symbol, 'market': 'CN', 'source': 'tushare_cn_fund_market'}
        if self.price_request_state is not None:
            self.price_request_state.mkdir(parents=True, exist_ok=True)
            source.price_request_state = self.price_request_state
            source.fund_request_start = getattr(source, 'requests', 0)
        if self.price_cache is None:
            return source.prices(asset, self.history_start, target)
        from .cn_fund_history import prices
        return prices(source, asset, self.history_start, target, self.price_cache)

    def fetch(self, target):
        settings = self.provider_settings()
        ts = _TushareCN(settings)
        lx = DashboardSources(self.cache, secrets_file=self.secrets_file)
        first = self.cash_start
        end = (date.fromisoformat(target) + timedelta(days=1)).isoformat()
        index = lx._lixinger(
            "cn/index/fundamental",
            {"stockCodes": ["H30269"], "startDate": first, "endDate": end, "metricsList": ["dyr.mcw"]},
        ) if "dy" in self.required_series else []
        if "dy" in self.required_series and (not index or any(r.get("stockCode") != "H30269" for r in index)):
            raise ValueError("H30269股息率身份/来源缺失")
        rates = lx._lixinger(
            "macro/national-debt",
            {"areaCode": "cn", "startDate": first, "endDate": end, "metricsList": ["tcm_y10", "tcm_y1"]},
        ) if {"cn10y", "cn1y"} & self.required_series else []
        if ({"cn10y", "cn1y"} & self.required_series) and (not rates or any(r.get("areaCode") != "cn" for r in rates)):
            raise ValueError("中国国债来源缺失")
        price = self.fund_prices(ts, target)
        source_errors = {}
        try:
            cash = ts._tushare(
                "shibor", {"start_date": first.replace("-", ""), "end_date": target.replace("-", "")}, "date,3m"
            )
        except (OSError, ValueError, RuntimeError):
            if self.symbol != "518850":
                raise
            cash = []
            source_errors["cash"] = "Shibor3M读取失败；现金未知，相关模拟账户暂停"

        stamp = datetime.now(UTC).isoformat()

        def series(rows, field, obj, unit, source):
            values: dict[str, Any] = {}
            for r in rows:
                day = date.fromisoformat(r["date"][:10]).isoformat()
                if day > target:
                    continue
                v = r.get(field)
                if day in values and values[day] != v:
                    raise ValueError("来源日期边界冲突")
                values[day] = v
            return {
                "object": obj,
                "unit": unit,
                "source": source,
                "source_version": {"dyr.mcw": "cn/index/fundamental;dyr.mcw;v1",
                                   "tcm_y10": "cn/debt;national-debt;tcm_y10;v1",
                                   "tcm_y1": "cn/debt;national-debt;tcm_y1;v1",
                                   "3m": "shibor.3m;percent;v1"}[field],
                "collected_at": stamp,
                "observations": [{"date": d, "value": v} for d, v in sorted(values.items())],
            }

        rows = [
            {
                "date": r["trade_date"],
                "open": r["open"],
                "close": r["close"],
                "adj_close": r["adj_close"],
                "adj_open": r["open"] * r["adj_close"] / r["close"],
            }
            for r in price["rows"]
            if r["trade_date"] <= target
        ]
        snap = {
            "kind": "current_capture",
            "requested_target": target,
            "symbol": self.symbol,
            "market": "CN",
            "source": "tushare_cn_fund_market",
            "source_version": price["version"],
            "collected_at": stamp,
            "prices": rows,
            "series": {
                "dy": series(index, "dyr.mcw", "H30269", "ratio", "lixinger"),
                "cn10y": series(rates, "tcm_y10", "CN10Y", "ratio", "lixinger"),
                "cn1y": series(rates, "tcm_y1", "CN1Y", "ratio", "lixinger"),
                "cash": series(cash, "3m", "cn_shibor_3m", "percent", "tushare"),
            },
            "historical_pit": "unverified",
            "source_available_at": None,
        }
        snap["series"] = {k: v for k, v in snap["series"].items() if k in self.required_series}
        if source_errors:
            snap["series"].pop("cash", None)
            snap["source_errors"] = source_errors
        if 'price_capture' in price:
            snap['price_capture'] = price['price_capture']
        raw = {"snapshot": snap, "index": index, "rates": rates, "tushare_receipts": ts.receipts}
        self.cache.mkdir(parents=True, exist_ok=True)
        path = self.cache / (digest(raw) + ".json")
        if not path.exists():
            with path.open("x") as f:
                json.dump(raw, f, ensure_ascii=False, allow_nan=False)
        snap["capture_path"] = str(path)
        self.snapshot = snap
        return snap

    def cash_capture(self, ts, target):
        rows = ts._tushare('shibor', {'start_date': self.cash_start.replace('-', ''),
                                      'end_date': target.replace('-', '')}, 'date,3m')
        try:
            observations = sorted([{'date': date.fromisoformat(row['date']).isoformat(), 'value': row['3m']}
                                   for row in rows], key=lambda row: row['date'])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('Shibor3M返回的日期或字段无效') from exc
        dates = [row['date'] for row in observations]
        if not dates or dates != sorted(set(dates)) or dates[-1] > target or dates[0] < self.cash_start:
            raise ValueError('Shibor3M返回的交易日期缺失、重复或越界')
        if any(type(row['value']) not in (int, float) or not math.isfinite(row['value']) for row in observations):
            raise ValueError('Shibor3M现金利率无效')
        return {'object': 'cn_shibor_3m', 'unit': 'percent', 'source': 'tushare',
                'source_version': 'shibor.3m;percent;v1', 'collected_at': datetime.now(UTC).isoformat(),
                'observations': observations}

    def market_capture(self, target):
        """Only own prices and CNY cash; no scoring fundamentals are called."""
        ts = _TushareCN(self.provider_settings())
        price = self.fund_prices(ts, target)
        cash = self.cash_capture(ts, target)
        stamp = datetime.now(UTC).isoformat()
        value: dict[str, Any] = {'symbol': self.symbol, 'market': 'CN', 'source': price['source'], 'source_version': price['version'],
                 'collected_at': stamp, 'prices': [{'date': r['trade_date'], 'open': r['open'], 'close': r['close'],
                 'adj_close': r['adj_close'], 'adj_open': r['open']*r['adj_close']/r['close']} for r in price['rows']],
                 'series': {'cash': cash}}
        if 'price_capture' in price:
            value['price_capture'] = price['price_capture']
        captured = {'snapshot': value, 'tushare_receipts': ts.receipts}
        self.cache.mkdir(parents=True, exist_ok=True)
        path = self.cache/(digest(captured)+'.json')
        if not path.exists():
            with path.open('x') as f:
                json.dump(captured, f, allow_nan=False)
        return value

    def tracking(self, start, end):
        now = datetime.now(UTC)
        closed = timing(now, "CN")["expected_session"]
        target = min(end, closed)
        snapshot = self.snapshot
        if snapshot is not None and snapshot.get('prices') and snapshot['prices'][-1]['date'] >= target:
            from .source_admission import SourceAdmissionError, admit, admit_tracking
            try:
                cash_rows = snapshot.get('series', {}).get('cash', {}).get('observations') or []
                if not cash_rows or any(row.get('value') is None for row in cash_rows):
                    # The same-day score can be valid without cash. Recheck only the missing
                    # account input after verifying the retained price identity.
                    admit('model-price/' + self.symbol, snapshot)
                    ts = _TushareCN(self.provider_settings())
                    cash = self.cash_capture(ts, target)
                    captured = {'target': target, 'cash': cash, 'tushare_receipts': ts.receipts}
                    self.cache.mkdir(parents=True, exist_ok=True)
                    file = self.cache / (digest(captured) + '.json')
                    if not file.exists():
                        file.write_text(json.dumps(captured, allow_nan=False))
                    cash = {**cash, 'capture_path': str(file)}
                    snapshot = {**snapshot, 'series': {**snapshot.get('series', {}), 'cash': cash}}
                admit_tracking({'symbol': self.symbol, 'market': 'CN', 'source': snapshot['source'],
                                'source_version': snapshot['source_version'], 'rows': snapshot['prices'],
                                'dff': snapshot['series']['cash']})
                self.snapshot = snapshot
            except (SourceAdmissionError, KeyError):
                snapshot = None  # Re-fetch the declared primary; never relabel an old cache.
        if snapshot is None or not snapshot.get('prices') or snapshot['prices'][-1]['date'] < target:
            snapshot = self.market_capture(target)
        if snapshot is None:
            raise ValueError("CN ETF跟踪输入尚未取得")
        if not snapshot.get("series", {}).get("cash", {}).get("observations"):
            raise ValueError("现金来源缺失；保留原账户，不填默认利率")
        result = {
            "symbol": self.symbol,
            "market": "CN",
            "source": snapshot["source"],
            "source_version": snapshot["source_version"],
            "collected_at": snapshot["collected_at"],
            "rows": snapshot["prices"],
            "dff": snapshot["series"]["cash"],
        }
        if end > closed:
            result["rows"] = list(result["rows"])
            try:
                bar, receipt = self.opening(end, snapshot, now)
                result["rows"].append(bar)
                result["opening_receipt"] = receipt
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                result["source_errors"] = ["CN ETF开盘输入未准入：" + str(exc)[:300]]
        result["collected_at"] = datetime.now(UTC).isoformat()
        return result

    def opening(self, target, snapshot, now):
        """Intraday raw open; carry the last verified unit only on non-action days.

        On a dividend day, wait for an independently verified daily factor rather
        than guessing an adjustment. The shared contract records a skipped fill.
        """
        started = monotonic()
        ts = _TushareCN(self.provider_settings())
        suffix = ".SH" if self.symbol.startswith("5") else ".SZ"
        dividends = ts._tushare("fund_div", {"ts_code": self.symbol+suffix}, "ts_code,ann_date,ex_date,div_cash")
        primary_failure = None
        try:
            quote = self.futu.fund_snapshot(self.symbol)
            bar = admitted_open(quote, dividends, snapshot, target,
                                now + timedelta(seconds=monotonic() - started), symbol=self.symbol,
                                allow_empty_dividend_history=self.symbol == "518850")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            # Availability and validation failures may use an independent quote;
            # shared dividend, time and unit checks remain mandatory.
            primary_failure = {"source": "futu", "error_type": type(exc).__name__}
            from .cn_open_quote import etf_open_quote
            quote = etf_open_quote(self.symbol)
            bar = admitted_open(quote, dividends, snapshot, target,
                                now + timedelta(seconds=monotonic() - started), symbol=self.symbol,
                                allow_empty_dividend_history=self.symbol == "518850")
        receipt = {"quote": quote, "primary_failure": primary_failure, "dividends": dividends, "receipts": ts.receipts,
                   "collected_at": datetime.now(UTC).isoformat(), "target": target}
        self.cache.mkdir(parents=True, exist_ok=True)
        path = self.cache / (digest(receipt) + ".json")
        if not path.exists():
            with path.open("x") as f:
                json.dump(receipt, f, ensure_ascii=False, allow_nan=False)
        return bar, {"path": str(path), "sha256": digest(receipt), "source": str(quote.get("source","futu"))+"+Tushare fund_div",
                     "symbol": self.symbol, "market": "CN", "unit": "CNY/share",
                     "source_version": "raw-open;prior-adjustment-anchor;fund-div-check;v1"}


def admitted_open(quote, dividends, snapshot, target, now, *, symbol="563020", allow_empty_dividend_history=False):
    data = quote.get("data", {}).get("snapshot_list", [])
    quote_prefix = "SH." if symbol.startswith("5") else "SZ."
    if quote.get("ret_code") != 0 or len(data) != 1 or data[0].get("code") != quote_prefix+symbol:
        raise ValueError("富途CN ETF行情身份无效")
    q = data[0]
    cal = calendar("CN")
    previous = cal.previous_session(target).date().isoformat()
    if q.get("data_date") != target or q.get("trust_valid") is not True or q.get("suspension") is True:
        raise ValueError("富途行情日期过期、类别不符或停牌")
    stamp = q.get("update_time")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
        raise ValueError("富途行情时间无效")
    updated = datetime.fromtimestamp(stamp / 1000, UTC)
    if updated > now + timedelta(seconds=5) or updated < cal.session_open(target).to_pydatetime() or now - updated > timedelta(seconds=60):
        raise ValueError("富途行情不在当前开盘时效内")
    if not isinstance(dividends, list) or (not dividends and not allow_empty_dividend_history):
        raise ValueError("基金分红记录缺失，无法核验当前复权单位")
    for r in dividends:
        if r.get("ts_code") != symbol+(".SH" if symbol.startswith("5") else ".SZ") or not r.get("ex_date"):
            raise ValueError("基金分红身份/除息日期无效")
        ex_date = date.fromisoformat(r["ex_date"]).isoformat()
        if previous < ex_date <= target:
            raise ValueError("除息日开盘复权未核验；保留仓位，不猜测复权因子")
    prior = next((r for r in snapshot["prices"] if r["date"] == previous), None)
    if not prior:
        raise ValueError("上一CN交易日价格缺失")
    for value in (q.get("open_price"), q.get("prev_close_price"), prior["close"], prior["adj_close"]):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError("开盘价/单位锚点无效")
    if abs(q["prev_close_price"] - prior["close"]) > 1e-8:
        raise ValueError("富途昨收与Tushare不一致，可能存在除权/份额变更")
    return {"date": target, "open": q["open_price"], "adj_open": q["open_price"] * prior["adj_close"] / prior["close"],
            "close": None, "adj_close": None}

"""Independent display sources; credentials never enter captures or errors."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import time
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, getproxies, urlopen

import yfinance as yf
from bs4 import BeautifulSoup

from .asset_catalog import ASSETS, DATASETS
from .asset_catalog import LIXINGER_INDEX_FIELDS as INDEX_FIELDS
from .cn_prices import fetch_cn_prices
from .market_clock import sessions
from .sec_xbrl import berkshire_instance
from .source_calendars import vxn_capture_grid
from .source_errors import SourceReadError, failure_detail, provider_rejection
from .source_inputs import capture_fred_evidenced, collect_fred_capture
from .source_release import collect_fred_release
from .storage import assert_symbol, connection
from .tushare_gateway import TUSHARE_ENDPOINT
from .yahoo_cooldown import YahooCooldown, YahooDeferred, state_directory

_dollar_http_context: ContextVar[tuple[Path, str, str] | None] = ContextVar("dollar_http_context", default=None)

MAX_BYTES = 8 * 1024 * 1024
SEC_PARSER_VERSION = "sec-parent-equity-period-end-class-ab-v3"
ASSET_BY_SYMBOL = {asset["symbol"]: asset for asset in ASSETS}
YAHOO_SYMBOLS = {"BRK-B": "BRK-B", "563020": "563020.SS", "159209": "159209.SZ",
                 "159361": "159361.SZ", "518850": "518850.SS"}


def _years_before(day: str, years: int) -> str:
    value = date.fromisoformat(day)
    try:
        return value.replace(year=value.year - years).isoformat()
    except ValueError:
        return value.replace(year=value.year - years, day=28).isoformat()


def _number(value: Any, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("source returned a nonfinite or invalid number")
    if positive and value <= 0:
        raise ValueError("source returned a nonpositive price or denominator")
    return float(value)


class _DollarRedirects(HTTPRedirectHandler):
    def __init__(self):
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).netloc != urlparse(req.full_url).netloc:
            raise ValueError("source redirected to a different host")
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None:
            self.hops += 1
        return request


def _lixinger_access_failure(exc: HTTPError) -> SourceReadError:
    evidence = dict(source="lixinger", http_status=exc.code, stage="http", classification="permission", retryable=False)
    label = "理杏仁拒绝访问"
    limit = 8192
    try:
        with exc:
            raw = exc.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
        if exc.headers.get("Content-Encoding", "").lower() == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
        payload = json.loads(raw)
        if isinstance(payload, dict):
            if type(payload.get("code")) is int:
                evidence["provider_code"] = payload["code"]
            message = str(payload.get("message") or payload.get("msg") or payload.get("error") or "").lower()
            if any(word in message for word in ("到期", "过期", "expired")):
                evidence["provider_reason"] = "expired"
                label += "，供应商提示已到期"
            elif any(word in message for word in ("撤销", "revoked")):
                evidence["provider_reason"] = "revoked"
                label += "，供应商提示授权已撤销"
            elif any(word in message for word in ("权限", "无权", "订阅", "permission", "subscription")):
                evidence["provider_reason"] = "entitlement"
                label += "，供应商提示此接口权限不足"
    except (OSError, EOFError, ValueError, TypeError):
        pass
    return SourceReadError(evidence, message=f"{label}（HTTP {exc.code}）")


def _http_bytes(url: str, *, body: dict | None = None, max_bytes: int = MAX_BYTES) -> bytes:
    """Bounded JSON and gzip decoding; never expose a credential-bearing URL."""
    sec = urlparse(url).hostname in {"www.sec.gov", "data.sec.gov"}
    headers = {"Accept-Encoding": "gzip", "User-Agent":
               os.getenv("SEC_USER_AGENT") or os.getenv("SEC_EDGAR_USER_AGENT")
               or "AlphaNexus research contact@example.com"
               if sec else "AlphaNexus-next personal research"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers)
    journal = _dollar_http_context.get() if urlparse(url).hostname == 'query1.finance.yahoo.com' else None
    redirects = _DollarRedirects() if journal else None
    open_request = build_opener(redirects).open if redirects else urlopen
    status = None
    server_deadline = None
    try:
        with open_request(request, timeout=30) as response:
            status = response.status if journal else None
            if urlparse(response.geturl()).netloc != urlparse(url).netloc:
                raise ValueError("source redirected to a different host")
            raw = response.read(max_bytes + 1)
            encoding = response.headers.get("Content-Encoding", "identity").lower()
        if len(raw) > max_bytes:
            raise ValueError("source response exceeds limit")
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError("decoded response exceeds limit")
        elif encoding != "identity":
            raise ValueError("unsupported source response encoding")
        return raw
    except Exception as exc:
        status = getattr(exc, "code", None) or status
        if isinstance(exc, HTTPError) and status in {401, 403} and urlparse(url).hostname == "open.lixinger.com":
            refusal = _lixinger_access_failure(exc)
            refusal.evidence['api'] = urlparse(url).path.removeprefix('/api/')
            raise refusal from None
        if status == 429 and urlparse(url).hostname == 'query1.finance.yahoo.com':
            from .yahoo_cooldown import retry_after_deadline
            server_deadline = retry_after_deadline(exc, datetime.now(UTC))
            raise  # The enclosing Yahoo cooldown converts this to a safe error.
        from .source_errors import SourceReadError, failure_detail
        evidence = failure_detail(exc)
        if urlparse(url).hostname == 'open.lixinger.com':
            evidence.update(source='lixinger',api=urlparse(url).path.removeprefix('/api/'))
        # Keep the original exception text/URL out of the retained chain.
        raise RuntimeError(f"source JSON acquisition failed ({type(exc).__name__}; HTTP {status})") from SourceReadError(evidence)
    finally:
        if journal and redirects is not None:
            from .yahoo_evidence import record_event
            record_event(*journal, "http", phase="1d", status=status, purpose="dollar_index",
                         server_retry_at=server_deadline.isoformat() if server_deadline else None, redirect_hops=redirects.hops)



def _http_json(url: str, *, body: dict | None = None, max_bytes: int = MAX_BYTES) -> Any:
    try:
        return json.loads(_http_bytes(url, body=body, max_bytes=max_bytes))
    except (ValueError, UnicodeDecodeError):
        from .source_errors import SourceReadError
        raise ValueError("source returned invalid JSON") from SourceReadError({
            'stage': 'decode', 'classification': 'invalid_json', 'retryable': False})


def berkshire_filing(raw: bytes, filing: dict) -> dict:
    """Read exact SEC dimensional share classes and parent equity, not EPS shares."""
    document = BeautifulSoup(raw, "html.parser")
    contexts = {item.get("id"): item for item in document.find_all("xbrli:context")}
    shares: dict[str, dict[str, float]] = {}
    equity: dict[str, float] = {}
    for fact in document.find_all("ix:nonfraction"):
        name = fact.get("name")
        if name not in {"us-gaap:CommonStockSharesOutstanding", "us-gaap:StockholdersEquity"}:
            continue
        context = contexts.get(fact.get("contextref"))
        if context is None:
            continue
        instant = context.find("xbrli:instant")
        identifier = context.find("xbrli:identifier")
        if instant is None or identifier is None or identifier.get_text(strip=True).lstrip("0") != "1067983":
            continue
        day = instant.get_text(strip=True)
        if day > filing["filed"]:
            raise ValueError("SEC fact period after filing")
        members = context.find_all("xbrldi:explicitmember")
        unit = document.find("xbrli:unit", id=str(fact.get("unitref", "")))
        measure_tag = unit.find("xbrli:measure") if unit else None
        measure = measure_tag.get_text(strip=True) if measure_tag else None
        if name == "us-gaap:StockholdersEquity" and (members or measure != "iso4217:USD"):
            continue
        if name == "us-gaap:CommonStockSharesOutstanding" and measure != "xbrli:shares":
            continue
        transformation = str(fact.get("format", "")).split(":")[-1].lower()
        if transformation not in {"", "num-dot-decimal", "numdotdecimal", "numcommadot"}:
            raise ValueError("unsupported SEC numeric transformation")
        if fact.get("xsi:nil") in {"true", "1"} or fact.get("sign") not in {None, "-"}:
            raise ValueError("invalid SEC nil/sign numeric fact")
        text = fact.get_text(strip=True).replace("\u00a0", "")
        if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", text):
            raise ValueError("invalid SEC decimal number")
        text = text.replace(",", "")
        scale = str(fact.get("scale", "0"))
        if not re.fullmatch(r"-?[0-9]{1,2}", scale) or not -12 <= int(scale) <= 12:
            raise ValueError("unsupported SEC numeric scale")
        value = float(text) * 10 ** int(scale)
        value *= -1 if fact.get("sign") == "-" else 1
        value = _number(value, positive=True)
        if name == "us-gaap:StockholdersEquity":
            if day in equity and equity[day] != value:
                raise ValueError("SEC conflicting consolidated parent equity")
            equity[day] = value
        if name == "us-gaap:CommonStockSharesOutstanding" and len(members) == 1:
            member = members[0]
            if member.get("dimension") != "us-gaap:StatementClassOfStockAxis":
                continue
            name = member.get_text(strip=True)
            if name not in {"us-gaap:CommonClassAMember", "us-gaap:CommonClassBMember"}:
                continue
            share_class = "A" if name.endswith("ClassAMember") else "B"
            existing = shares.setdefault(day, {})
            if share_class in existing and existing[share_class] != value:
                raise ValueError("SEC conflicting class share counts")
            existing[share_class] = value
    pairs = sorted(day for day, pair in shares.items() if set(pair) == {"A", "B"})
    if not pairs or not equity:
        raise ValueError("SEC filing lacks verified A/B share dimensions or consolidated parent equity")
    share_date, report_date = pairs[-1], max(equity)
    if report_date != filing["report_date"] or share_date != report_date:
        raise ValueError("SEC report/shares period identity mismatch")
    pair = shares[share_date]
    equivalent_b = pair["A"] * 1500 + pair["B"]
    return {**filing, "parser_version": SEC_PARSER_VERSION, "report_date": report_date, "share_date": share_date,
            "class_a_shares": pair["A"], "class_b_shares": pair["B"], "class_a_to_b": 1500,
            "equivalent_b_shares": equivalent_b, "parent_equity_usd": equity[report_date],
            "book_value_per_b_share": equity[report_date] / equivalent_b,
            "effective_date": (date.fromisoformat(filing["filed"]) + timedelta(days=1)).isoformat(),
            "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "calculation": "母公司股东权益 / (A股数量×1500+B股数量)；A/B股来自同一报告期末的明确股份类别上下文。"}


def _verified_filing_cache(report: dict, filing: dict) -> bool:
    if report.get("parser_version") != SEC_PARSER_VERSION or any(report.get(key) != filing[key] for key in filing):
        return False
    if report.get("share_date") != report.get("report_date") or report.get("class_a_to_b") != 1500:
        return False
    try:
        a, b, equity = (_number(report[key], positive=True) for key in ("class_a_shares", "class_b_shares", "parent_equity_usd"))
        return (report.get("equivalent_b_shares") == a * 1500 + b
                and report.get("book_value_per_b_share") == equity / (a * 1500 + b)
                and report.get("effective_date") == (date.fromisoformat(filing["filed"]) + timedelta(days=1)).isoformat()
                and bool(re.fullmatch(r"[0-9a-f]{64}", str(report.get("raw_sha256")))))
    except (KeyError, ValueError, TypeError):
        return False


def _cached_berkshire_filing(cache: Path, filing: dict) -> dict:
    """Immutable filing evidence and versioned parsing, including known gaps."""
    item_path = cache / (filing["accession"] + ".json")
    raw_path = cache / (filing["accession"] + ".html")
    cached = None
    try:
        cached = json.loads(item_path.read_text()) if item_path.exists() else None
    except (ValueError, OSError):
        pass
    raw = raw_path.read_bytes() if raw_path.exists() else None
    raw_matches = (raw is not None and isinstance(cached, dict)
                   and hashlib.sha256(raw).hexdigest() == cached.get("raw_sha256"))
    if raw_matches and isinstance(cached, dict):
        instance_path = cache / (filing["accession"] + ".xml")
        inline = b"ix:nonfraction" in raw.lower() if raw is not None else False
        instance_valid = inline
        if not inline and cached.get("instance_url") and instance_path.exists():
            instance_raw = instance_path.read_bytes()
            if hashlib.sha256(instance_raw).hexdigest() == cached.get("instance_raw_sha256"):
                try:
                    verified = berkshire_instance(instance_raw, filing, SEC_PARSER_VERSION)
                    instance_valid = all(cached.get(key) == verified[key] for key in (
                        "parent_equity_usd", "class_a_shares", "class_b_shares", "equivalent_b_shares", "book_value_per_b_share"))
                except ValueError:
                    instance_valid = False
        if _verified_filing_cache(cached, filing) and instance_valid:
            return cached
        if (cached.get("parser_version") == SEC_PARSER_VERSION and cached.get("status") == "unsupported"
                and all(cached.get(key) == value for key, value in filing.items())):
            raise ValueError("SEC filing has no supported period-end class facts")
    # A parsed cache without its matching official original cannot prove facts.
    if not raw_matches:
        raw = _http_bytes(filing["url"], max_bytes=32 * 1024 * 1024)
        raw_path.write_bytes(raw)
    assert raw is not None
    try:
        if b"ix:nonfraction" in raw.lower():
            report = berkshire_filing(raw, filing)
        else:
            base = filing["url"].rsplit("/", 1)[0] + "/"
            index = _http_json(base + "index.json")
            names = [item["name"] for item in index.get("directory", {}).get("item", [])
                     if re.fullmatch(r"[A-Za-z0-9.-]+\.xml", item.get("name", "")) and item["name"] != "FilingSummary.xml"]
            if len(names) != 1:
                raise ValueError("SEC instance directory is ambiguous")
            instance_url = base + names[0]
            instance_path = cache / (filing["accession"] + ".xml")
            instance_raw = instance_path.read_bytes() if (instance_path.exists() and isinstance(cached, dict)
                and cached.get("instance_url") == instance_url
                and hashlib.sha256(instance_path.read_bytes()).hexdigest() == cached.get("instance_raw_sha256")) else _http_bytes(instance_url)
            instance_path.write_bytes(instance_raw)
            report = berkshire_instance(instance_raw, filing, SEC_PARSER_VERSION)
            report.update(instance_url=instance_url, instance_raw_sha256=report["raw_sha256"],
                          raw_sha256=hashlib.sha256(raw).hexdigest())
    except ValueError:
        item_path.write_text(json.dumps({**filing, "parser_version": SEC_PARSER_VERSION,
                                        "status": "unsupported", "raw_sha256": hashlib.sha256(raw).hexdigest()}))
        raise
    item_path.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return report


class DashboardSources:
    """One display collection boundary, with no model or frozen-input imports."""

    # PB consumes BRK-B's own raw close, so the daily price publication must
    # precede dependent display metrics in the single-writer collection loop.
    datasets = {"CFETS_USDCNY_1630": DATASETS["CFETS_USDCNY_1630"], "price:BRK-B": DATASETS["price:BRK-B"],
                **{key: value for key, value in DATASETS.items() if key != "price:BRK-B"}}

    _reuse_cn_funds: bool
    def __init__(self, cache_dir: Path, secrets_file: Path | None = None, token: str | None = None,
                 price_db: Path | None = None, futu_client=None):
        self.cache_dir, self.secrets_file, self.token = Path(cache_dir), secrets_file, token
        self.price_db = price_db
        self.futu_client = futu_client
        self.yahoo_cooldown = YahooCooldown(price_db.parent / 'provider-state' if price_db else state_directory(cache_dir))
        self._share_history = False
        self._retained_price: tuple[str, str, str, tuple[Any, dict]] | None = None
        self._responses: dict[tuple, Any] = {}
        self._tushare_attempts: list[dict] = []

    def fetch_for_audit(self, key, target):
        """Add acquisition context outside the qualified normalization methods."""
        if getattr(self, '_reuse_cn_funds', False) and key.startswith('price:'):
            from copy import copy
            audit = copy(self)
            audit._reuse_cn_funds = False
            return audit.fetch_for_audit(key, target)
        start = len(self._tushare_attempts)
        try:
            return self.fetch(key, target)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            detail = failure_detail(exc)
            if len(self._tushare_attempts) > start:
                requests = self._tushare_attempts[start:]
                detail.update(dataset=key, target=target, requests=requests)
                if isinstance(exc, KeyError) and exc.args and exc.args[0] in {'ts_code', 'trade_date', 'close', 'adj_factor'}:
                    detail.update(source='tushare', stage='fields', classification='missing_field', field=exc.args[0])
                if detail.get('stage') == 'calendar' and key in self.datasets:
                    contract = ASSET_BY_SYMBOL.get(key.removeprefix('price:'))
                    if contract:
                        expected = set(sessions(contract['history_start'], target, 'CN'))
                        detail['coverage'] = {}
                        for api in ('fund_daily', 'fund_adj'):
                            seen = {d for r in requests if r['api'] == api for d in r.get('observed_dates', [])}
                            detail['coverage'][api] = {'expected_rows': len(expected), 'observed_rows': len(seen),
                                                       'missing_count': len(expected-seen), 'missing_sample': sorted(expected-seen)[:25],
                                                       'unexpected_count': len(seen-expected), 'unexpected_sample': sorted(seen-expected)[:25]}
                raise SourceReadError(detail) from None
            raise

    def for_scheduled_cn_funds(self):
        from copy import copy
        source = copy(self)
        source._reuse_cn_funds = True
        return source

    def for_shared_history(self):
        from copy import copy
        source = copy(self)
        source._share_history = True
        return source

    def for_retained_price(self, key, target, now):
        from copy import copy

        from .yahoo_history import DailyHistory
        if key != 'price:BRK-B':
            return None
        symbol = 'BRK-B'
        start = ASSET_BY_SYMBOL[symbol]['history_start']
        history = DailyHistory(self.yahoo_cooldown, self.cache_dir / 'yahoo-evidence')
        result = history.retained(symbol, start, target, now)
        if result is None:
            return None
        source = copy(self)
        source._retained_price = (symbol, start, target, result)
        return source

    def confirm_retained_price(self):
        from .yahoo_history import DailyHistory
        if self._retained_price is None:
            raise ValueError('缺少待核对的共享行情')
        symbol, start, target, (_, meta) = self._retained_price
        history = DailyHistory(self.yahoo_cooldown, self.cache_dir / 'yahoo-evidence')
        if not history.still_reusable(symbol, start, target, meta['capture_receipts'][0]['raw_sha256']):
            raise SourceReadError({'source': 'yahoo', 'stage': 'reconciliation',
                                   'classification': 'shared_capture_changed', 'retryable': False})

    def check_shared_ready(self, key, target):
        from .yahoo_history import DailyHistory
        if key == 'price:BRK-B':
            if not DailyHistory(self.yahoo_cooldown, self.cache_dir / 'yahoo-evidence').reusable(
                    'BRK-B', ASSET_BY_SYMBOL['BRK-B']['history_start'], target):
                self.yahoo_cooldown.check_core_ready('history:BRK-B')
            return
        self.check_ready(key)

    def check_ready(self, key):
        if key in {'price:BRK-B', 'DX-Y.NYB'}:
            self.yahoo_cooldown.check_ready()

    def fetch_release(self, key):
        return collect_fred_release(key)

    def _credential(self, key: str, env: str) -> str:
        value = self.token if key == "lixinger_api_token" else None
        value = value or os.getenv(env)
        if not value and self.secrets_file is not None:
            try:
                value = json.loads(self.secrets_file.read_text())["api_keys"][key]
            except (OSError, ValueError, TypeError, KeyError):
                raise RuntimeError("configured source credential unavailable") from None
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError("required source credential not configured")
        return value

    def fetch(self, key: str, target: str) -> dict:
        if key not in DATASETS:
            raise ValueError("undeclared display dataset")
        date.fromisoformat(target)
        if key.startswith("price:"):
            return self._prices(key, target)
        if key in INDEX_FIELDS:
            return self._index(key, target)
        if key == "brkb_pb":
            if self.futu_client is not None:
                raw = self.futu_client.fetch(target)
                if self.price_db is not None and raw.get('transport') == 'opend':
                    from .brk_close_precision import collect_if_active
                    return collect_if_active(self.price_db, raw, target)
                return raw
            return self._berkshire(target)
        if key == "TIINGO_USDCNY_DAILY":
            from .tiingo_fx import capture
            return capture(target)
        if key == "CFETS_USDCNY_1630":
            from .cfets_usdcny import capture as capture_cfets
            from .cfets_usdcny import enabled
            if not enabled():
                raise ValueError('交易中心在岸16:30收盘数据未获准自动采集')
            return capture_cfets(target, _http_bytes)
        if key == "DX-Y.NYB":
            return self._dollar(target)
        if key == "DFII10":
            return self._real_yield(target)
        if key == "VXNCLS":
            return self._vxn(target)
        return self._fred(key, target)

    def _metadata(self, key: str, *, source: str, version: str, url: str, definition: str,
                  terms: str, start: str, calendar: str) -> dict:
        contract = DATASETS[key]
        return {"kind": contract["kind"], "subject": contract["subject"], "unit": contract["unit"],
                "market": contract["market"], "source": source, "source_version": version,
                "source_url": url, "definition_url": definition, "terms": terms,
                "collected_at": datetime.now(UTC).isoformat(), "source_available_at": None,
                "history_start": start, "calendar": calendar,
                "historical_visibility": "current-vintage; historical PIT unverified"}

    def _lixinger(self, endpoint: str, params: dict) -> list[dict]:
        cache_key = (endpoint, json.dumps(params, sort_keys=True))
        if cache_key not in self._responses:
            payload = _http_json("https://open.lixinger.com/api/" + endpoint,
                                 body={**params, "token": self._credential("lixinger_api_token", "LIXINGER_API_TOKEN")})
            if not isinstance(payload, dict) or payload.get("code") != 1 or not isinstance(payload.get("data"), list):
                from .source_errors import SourceReadError, provider_rejection
                detail = provider_rejection(payload.get('code'), payload.get('message', '')) if isinstance(payload, dict) else {
                    'stage': 'decode', 'classification': 'invalid_json', 'retryable': False}
                raise RuntimeError("Lixinger rejected display source request") from SourceReadError({
                    **detail, 'source': 'lixinger', 'api': endpoint})
            self._responses[cache_key] = payload["data"]
        return self._responses[cache_key]

    def _index(self, key: str, target: str) -> dict:
        contract = DATASETS[key]
        subject = contract["subject"]
        # The latest source observation can lag the collection target; retain
        # boundary history for its own calendar-year window.
        start = (date.fromisoformat(_years_before(target, 10)) - timedelta(days=10)).isoformat()
        endpoint = contract["market"].lower() + "/index/fundamental"
        fields = sorted({INDEX_FIELDS[name] for name in INDEX_FIELDS if DATASETS[name]["subject"] == subject})
        source_rows = self._lixinger(endpoint, {"stockCodes": [subject], "startDate": start,
                                               "endDate": target, "metricsList": fields})
        observations = []
        for row in source_rows:
            if row.get("stockCode") != subject:
                raise ValueError("index valuation subject mismatch")
            value = row.get(INDEX_FIELDS[key])
            observations.append({"date": row["date"][:10], "value": None if value is None else _number(value)})
        observations.sort(key=lambda row: row["date"])
        if not observations:
            raise SourceReadError(dict(source='lixinger',api=endpoint,classification='empty_response',
                                       retryable=True),message='index valuation has no observations')
        result = self._metadata(key, source="lixinger", version=endpoint + ";" + INDEX_FIELDS[key] + ";v2-provider-percentiles",
                                url="https://open.lixinger.com/api/" + endpoint,
                                definition="https://www.lixinger.com/api/open-api/html-doc/" + endpoint,
                                terms="授权账户内部研究；遵守理杏仁数据服务约定。", start=observations[0]["date"],
                                calendar=contract["market"])
        result.update(observations=observations, requested_start=start, calculation="供应商总市值加权（mcw）；可靠供应商分位优先，本地经验分位独立核对。",
                      source_metric=INDEX_FIELDS[key], raw_response={"data": source_rows})
        current = next((row for row in reversed(observations) if row["value"] is not None), None)
        if current is not None:
            try:
                self._index_percentiles(result, key, endpoint, fields, current)
            except (ValueError, RuntimeError, OSError) as exc:
                # Optional supplier statistics cannot invalidate good raw levels
                # or interfere with the model's independent acquisition path.
                result["provider_percentile_error"] = str(exc)
        return result

    def _index_percentiles(self, result: dict, key: str, endpoint: str, fields: list[str], current: dict) -> None:
        metrics = sorted({*fields, *(f"{field.rsplit('.', 1)[0]}.y{years}.mcw.cvpos"
                                    for field in fields for years in (5, 10))})
        rows = self._lixinger(endpoint, {"stockCodes": [result["subject"]], "date": current["date"], "metricsList": metrics})
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise ValueError("供应商分位响应行格式不符")
        row = rows[0]
        day = row.get("date")
        if row.get("stockCode") != result["subject"] or not isinstance(day, str) or day[:10] != current["date"]:
            raise ValueError("供应商分位响应对象或日期不符")
        json.dumps(rows, allow_nan=False)
        level = _number(row.get(INDEX_FIELDS[key]))
        result["provider_percentile_response"] = {"data": rows}
        result["provider_percentiles"] = {}
        for years in (5, 10):
            metric = f"{INDEX_FIELDS[key].rsplit('.', 1)[0]}.y{years}.mcw.cvpos"
            raw = row.get(metric)
            try:
                raw = _number(raw)
                if not 0 <= raw <= 1:
                    raise ValueError("invalid supplier percentile ratio")
            except ValueError:
                raw = None
            result["provider_percentiles"][str(years)] = {
                "value": None if raw is None else raw * 100, "raw_value": raw,
                "source": "lixinger", "subject": result["subject"], "date": current["date"],
                "metric": metric, "window": f"y{years}", "current_value": level,
                "definition_url": result["definition_url"], "source_sample_count": None,
            }

    def _yahoo(self, symbol: str, start: str, target: str) -> tuple[Any, dict]:
        retained = getattr(self, '_retained_price', None)
        if retained is not None:
            if (symbol, start, target) != retained[:3]:
                raise ValueError('共享行情与仪表盘请求范围不一致')
            frame, meta = retained[3]
            self._yahoo_receipts = meta['capture_receipts']
            from .yahoo_evidence import record_event
            record_event(self.yahoo_cooldown.directory, symbol, target, 'reuse',
                         source_at=self._yahoo_receipts[0]['captured_at'])
            return frame, meta
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        yf.set_tz_cache_location(str(self.cache_dir.resolve()))
        self._yahoo_receipts = []
        try:
            # Match the old project's existing macOS proxy discovery. curl_cffi
            # does not automatically read system proxies in worker processes.
            proxy = getproxies().get("https") or getproxies().get("all")
            if proxy:
                yf.set_config(proxy=proxy)
            from .yahoo_history import DailyHistory
            frame, metadata = DailyHistory(self.yahoo_cooldown, self.cache_dir / 'yahoo-evidence').read(
                symbol, start, target, share=getattr(self, '_share_history', False),
                combined_start=getattr(self, 'combined_start', None), purpose=getattr(self, 'history_purpose', 'daily'))
            self._yahoo_receipts = metadata['capture_receipts']
            return frame, metadata
        except (YahooDeferred, SourceReadError):
            raise
        except Exception as exc:
            raise RuntimeError(f"Yahoo display acquisition failed ({type(exc).__name__}); chart_evidence=" +
                               ",".join(r["raw_sha256"] for r in getattr(self, "_yahoo_receipts", []))) from None

    def _tushare(self, api: str, params: dict, fields: str) -> dict:
        url = TUSHARE_ENDPOINT
        token = self._credential("tushare_api_token", "TUSHARE_API_TOKEN")
        body = {"api_name": api, "token": token, "params": params, "fields": fields}
        request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        evidence: dict[str, Any] = {'source': 'tushare', 'api': api,
                    'params': {key: params[key] for key in ('ts_code', 'start_date', 'end_date') if key in params},
                    'stage': 'transport'}
        evidence['started_at'] = datetime.now(UTC).isoformat()
        started = time.monotonic()
        self._tushare_attempts.append(evidence)
        try:
            # Connect directly to the configured Tushare gateway.
            with build_opener(ProxyHandler({})).open(request, timeout=25) as response:
                if urlparse(response.geturl()).netloc != urlparse(url).netloc:
                    raise SourceReadError({**evidence, 'stage': 'identity', 'classification': 'redirect', 'retryable': False})
                http_status = getattr(response, 'status', None)
                evidence['http_status'] = http_status if type(http_status) is int else None
                evidence['stage'] = 'read'
                raw = response.read(MAX_BYTES + 1)
            evidence.update(response_bytes=len(raw), response_sha256=hashlib.sha256(raw).hexdigest())
            if len(raw) > MAX_BYTES:
                raise SourceReadError({**evidence, 'classification': 'response_too_large', 'retryable': False})
            evidence['stage'] = 'json'
            payload = json.loads(raw)
        except SourceReadError:
            evidence.update(finished_at=datetime.now(UTC).isoformat(), elapsed_seconds=time.monotonic()-started)
            raise
        except Exception as exc:
            evidence.update(finished_at=datetime.now(UTC).isoformat(), elapsed_seconds=time.monotonic()-started)
            status = getattr(exc, 'code', None)
            status = status if type(status) is int else None
            raise SourceReadError({**evidence, 'error_type': type(exc).__name__,
                                   'http_status': status if type(status) is int else evidence.get('http_status'),
                                   'classification': 'rate_limit' if status == 429 else 'invalid_json' if evidence['stage'] == 'json' else 'transport',
                                   'retryable': status is None or status == 429 or status >= 500,
                                   **({'retry_after_seconds': 60} if status == 429 else {})}) from None
        evidence.update(finished_at=datetime.now(UTC).isoformat(), elapsed_seconds=time.monotonic()-started)
        provider_code = payload.get('code') if isinstance(payload, dict) else None
        evidence['provider_code'] = provider_code if type(provider_code) is int else None
        if not isinstance(payload, dict) or payload.get("code") != 0:
            evidence['stage'] = 'provider'
            rejection = provider_rejection(payload.get('code'), payload.get('msg')) if isinstance(payload, dict) else {
                'stage': 'provider', 'classification': 'invalid_structure', 'retryable': False}
            raise SourceReadError({**evidence, **rejection})
        if str(token).encode() in raw:
            raise SourceReadError({**evidence, 'stage':'response', 'classification':'credential_echo', 'retryable':False})
        evidence['stage'] = 'response'
        data = payload.get('data')
        if isinstance(data, dict) and isinstance(data.get('items'), list):
            evidence['response_rows'] = len(data['items'])
            fields = data.get('fields', [])
            if isinstance(fields, list) and 'trade_date' in fields:
                index = fields.index('trade_date')
                days = [str(row[index]) for row in data['items'][:2000] if isinstance(row, list) and len(row) > index]
                dates = []
                for day in days:
                    if re.fullmatch(r'\d{8}', day):
                        try:
                            dates.append(date.fromisoformat(day).isoformat())
                        except ValueError:
                            pass  # Diagnostic extraction cannot replace the qualified parser.
                evidence['observed_dates'] = dates
                evidence['unparsed_date_rows'] = len(days)-len(dates)
        return payload

    def _prices(self, key: str, target: str) -> dict:
        symbol = key.removeprefix("price:")
        asset = ASSET_BY_SYMBOL[symbol]
        start = asset["history_start"]
        if asset["market"] == "CN":
            if self.price_db is None:
                captured = fetch_cn_prices(asset, target, self._tushare)
            else:
                from .cn_display_history import fetch
                captured = fetch(asset, target, self._tushare, self.price_db.parent / 'provider-cache' / 'cn-fund-history',
                                 use_cache=getattr(self, '_reuse_cn_funds', False))
            result = self._metadata(key, source="tushare", version="fund_daily+fund_adj;target-normalized-qfq;v1",
                                    url="https://tushare.pro/document/2?doc_id=127", definition=asset["identity_sources"][0],
                                    terms="已授权Tushare账户内部研究；沿用旧项目采集配置。", start=start, calendar="CN")
            result.update(symbol=symbol, currency=asset["currency"], identity_sources=asset["identity_sources"], **captured)
            return result
        source_symbol = YAHOO_SYMBOLS[symbol]
        frame, identity = self._yahoo(source_symbol, start, target)
        if identity.get("currency") != asset["currency"] or "Adj Close" not in frame or "Close" not in frame:
            raise ValueError("Yahoo price currency or adjustment missing")
        rows = [{"date": stamp.date().isoformat(), "close": _number(row["Close"], positive=True),
                 "adj_close": _number(row["Adj Close"], positive=True), "source_available_at": None,
                 "dividend": _number(row.get("Dividends", 0)), "split": _number(row.get("Stock Splits", 0))}
                for stamp, row in frame.iterrows()]
        result = self._metadata(key, source="yfinance", version=f"yfinance-{yf.__version__};auto_adjust=false;repair=false",
                                url="https://finance.yahoo.com/quote/" + source_symbol + "/history/",
                                definition=asset["identity_sources"][0], terms="Yahoo Finance 数据仅供个人内部研究；不作为实时成交报价。",
                                start=start, calendar=asset["market"])
        result.update(symbol=symbol, currency=asset["currency"], rows=rows,
                      identity={name: identity.get(name) for name in ("symbol", "currency", "exchangeName", "instrumentType", "firstTradeDate")},
                      adjustment="同源未复权Close报价，Adj Close计算技术指标；不拼接指数或其他ETF。",
                      identity_sources=asset["identity_sources"],
                      source_receipt={"chart_captures": identity.get("capture_receipts", []),
                                      "acquisition": identity.get("acquisition", "fetch")})
        return result

    def _real_yield(self, target: str) -> dict:
        from .treasury_real_yield import collect, read_official
        return collect(read_official, self._fred, target, self.cache_dir / 'treasury-real-yield')

    def _vxn(self, target: str) -> dict:
        capture = self._fred("VXNCLS", target)
        capture["vxn_source_grid"] = vxn_capture_grid(capture)
        return capture

    def _fred(self, key: str, target: str) -> dict:
        raw, receipt = capture_fred_evidenced(key, self.cache_dir / "failures", collector=collect_fred_capture)
        start = (date.fromisoformat(_years_before(target, 10)) - timedelta(days=10)).isoformat()
        observations = [{"date": row["observation_date"], "value": row["value"]}
                        for row in receipt["observations"] if start <= row["observation_date"] <= target]
        observations += [{"date": day, "value": None} for day in receipt["missing_dates"] if start <= day <= target]
        observations.sort(key=lambda row: row["date"])
        if not observations:
            raise ValueError("official FRED series has no observations")
        terms = "FRED 官方日频来源，引用来源与系列编号；仅供内部研究。"
        if key == "BAMLH0A0HYM2":
            terms = "ICE经FRED许可提供，仅限内部使用；第三方发布需ICE书面许可；2026-04起官方仅保留滚动3年。"
        result = self._metadata(key, source="fred", version=receipt["receipt_version"], url=receipt["url"],
                                definition=receipt["definition_url"], terms=terms,
                                start=observations[0]["date"], calendar=DATASETS[key]["calendar"])
        result.update(observations=observations, requested_start=start, collected_at=receipt["fetched_at"],
                      raw_sha256=receipt["raw_sha256"], raw_bytes=len(raw),
                      source_missing_dates=[day for day in receipt["missing_dates"] if start <= day <= target],
                      source_receipt={name: receipt[name] for name in ("series_id", "request_started_at", "fetched_at", "receipt_sha256", "raw_sha256")})
        if 'transport' in receipt:
            result['source_receipt'] = receipt
        else:
            from .macro_source_originals import save_fred
            result['fred_original'] = save_fred(self.cache_dir, raw, receipt)
        result['release_evidence'] = collect_fred_release(key)
        if key == 'BAMLH0A0HYM2':
            # FRED series notes: from April 2026 only three years are retained.
            from zoneinfo import ZoneInfo
            captured = datetime.fromisoformat(receipt['fetched_at']).astimezone(ZoneInfo('America/Chicago')).date()
            if captured.isoformat() >= '2026-04-01':
                result['source_window'] = {
                    'kind': 'rolling', 'years': 3, 'as_of': captured.isoformat(),
                    'lower_bound_exclusive': _years_before(captured.isoformat(), 3),
                    'policy_url': 'https://fred.stlouisfed.org/series/BAMLH0A0HYM2',
                }
        return result

    def _dollar(self, target: str) -> dict:
        from urllib.parse import urlencode
        from zoneinfo import ZoneInfo

        start = _years_before(target, 10)
        params = {"period1": int(datetime.fromisoformat(start).replace(tzinfo=UTC).timestamp()),
                  "period2": int((datetime.fromisoformat(target).replace(tzinfo=UTC) + timedelta(days=1)).timestamp()),
                  "interval": "1d", "events": "history"}
        url = "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB?" + urlencode(params)
        with self.yahoo_cooldown.request(scope='chart:DX-Y.NYB') as attempt:
            token = _dollar_http_context.set((self.yahoo_cooldown.directory, "DX-Y.NYB", target))
            try:
                response = _http_json(url)
            finally:
                _dollar_http_context.reset(token)
            def chart_result(reply):
                chart = reply.get("chart", {})
                results = chart.get("result")
                if chart.get("error") or not isinstance(results, list) or len(results) != 1:
                    raise ValueError("Yahoo ICE dollar chart unavailable")
                identity = results[0].get("meta", {})
                if (identity.get("symbol") != "DX-Y.NYB" or identity.get("currency") != "USD"
                        or identity.get("exchangeTimezoneName") != "America/New_York"
                        or identity.get("instrumentType") not in (None, "INDEX")
                        or identity.get("dataGranularity") not in (None, "1d")):
                    raise ValueError("ICE dollar source identity mismatch")
                return results[0]
            result = chart_result(response)
            identity = result["meta"]
            closes = result["indicators"]["quote"][0]["close"]
            timezone = ZoneInfo(identity["exchangeTimezoneName"])
            from .source_calendars import dxy_bar_complete, dxy_verified_close, source_target
            captured = datetime.now(UTC)
            observations: list[dict[str, Any]] = [{"date": datetime.fromtimestamp(stamp, timezone).date().isoformat(),
                             "value": None if value is None else _number(value, positive=True)}
                            for stamp, value in zip(result["timestamp"], closes, strict=True)
                            if value is None or dxy_bar_complete(stamp, identity, captured)]
            from .source_calendars import completed_rows
            observations = completed_rows([row for row in observations if row['date'] >= start], 'ICE_DXY_WEEKDAYS', target)
            probe = None
            if (source_target(captured, "ICE_DXY_WEEKDAYS") == target
                    and dxy_verified_close(response, target, captured) is None):
                observations = [r for r in observations if r["date"] != target or r["value"] is None]
                # The long chart can still expose a cached intraday row after
                # close. Check one fixed short range within the existing lease.
                day = datetime.fromisoformat(target).replace(tzinfo=UTC)
                short_params = {**params, "period1": int((day - timedelta(days=2)).timestamp()),
                                "period2": int((day + timedelta(days=2)).timestamp())}
                short_url = "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB?" + urlencode(short_params)
                token = _dollar_http_context.set((self.yahoo_cooldown.directory, "DX-Y.NYB", target))
                try:
                    short = _http_json(short_url)
                finally:
                    _dollar_http_context.reset(token)
                captured = datetime.now(UTC)
                chart_result(short)
                probe = {"target": target, "url": short_url, "raw_response": short}
                close = dxy_verified_close(short, target, captured)
                if close is not None:
                    observations = [r for r in observations if r["date"] != target]
                    observations.append({"date": target, "value": close})
            if not observations:
                raise ValueError("ICE dollar index has no observations")
            metadata = self._metadata("DX-Y.NYB", source="yahoo-chart", version="chart-v8;ICE-DXY-close-v1",
                                      url="https://finance.yahoo.com/quote/DX-Y.NYB/history/",
                                      definition="https://www.ice.com/products/194/US-Dollar-Index-Futures",
                                      terms="ICE美元指数经Yahoo提供，仅供个人内部研究；非美联储广义贸易加权美元指数。",
                                      start=observations[0]["date"], calendar="ICE_DXY_WEEKDAYS")
            metadata.update(observations=observations, requested_start=start, raw_response=response,
                            calculation="Yahoo同一ICE美元指数原始日收盘点位；工作日网格保守核验，任何缺值均不假定例行休市，不跨缺口计算20期。完整历史休市日历尚未完全核验。",
                            identity={name: identity.get(name) for name in ("symbol", "currency", "exchangeName", "instrumentType", "exchangeTimezoneName")})
            if probe is not None:
                metadata["dxy_close_probe"] = probe
            if (all(row['value'] is not None for row in observations)
                    and [r['date'] for r in observations] == sorted({r['date'] for r in observations})
                    and observations[-1]['date'] == target):
                attempt.confirm_recovery()
            return metadata

    def _stored_berkshire_prices(self, start: str, target: str) -> tuple[list[dict], dict] | None:
        if self.price_db is None:
            return None
        try:
            with connection(self.price_db, readonly=True) as conn:
                assert_symbol(conn, "QQQM")
                row = conn.execute("""SELECT p.payload,p.revision,p.run_id,r.target,r.status
                                      FROM dashboard_publications p JOIN runs r ON r.id=p.run_id
                                      WHERE p.key='price:BRK-B' ORDER BY p.id DESC LIMIT 1""").fetchone()
                latest_run = conn.execute("""SELECT r.id,r.status FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
                                             WHERE d.key='price:BRK-B' ORDER BY d.rowid DESC LIMIT 1""").fetchone()
            if row is None or latest_run is None or latest_run["status"] != "complete" or latest_run["id"] != row["run_id"]:
                return None
            payload = json.loads(row["payload"])
            required = {"key": "price:BRK-B", "kind": "price", "symbol": "BRK-B", "subject": "BRK-B",
                        "currency": "USD", "unit": "USD/share", "market": "US", "calendar": "US",
                        "source": "yfinance", "target": target, "quality": "complete",
                        "history_start": ASSET_BY_SYMBOL["BRK-B"]["history_start"]}
            if any(payload.get(key) != value for key, value in required.items()):
                return None
            if row["status"] != "complete" or row["target"] != target or payload.get("run_id") != row["run_id"]:
                return None
            if payload.get("identity", {}).get("symbol") != "BRK-B" or payload.get("identity", {}).get("currency") != "USD":
                return None
            added = {"key", "target", "run_id", "revision", "previous_revision", "published_at", "coverage", "quality",
                     "collected_at", "source_available_at", "revision_assessment", "source_admission"}
            original = {key: value for key, value in payload.items() if key not in added}
            revision = hashlib.sha256(json.dumps(original, sort_keys=True, allow_nan=False).encode()).hexdigest()
            if payload.get("revision") != revision or row["revision"] != revision:
                return None
            from .source_admission import admit
            admit("dashboard/price:BRK-B", payload)
            rows = [{"date": item["date"], "close": _number(item["close"], positive=True)}
                    for item in payload["rows"] if start <= item["date"] <= target]
            if [item["date"] for item in rows] != sessions(start, target, "US"):
                return None
            evidence = {key: payload.get(key) for key in ("key", "revision", "source", "source_version", "source_url",
                                                         "collected_at", "source_available_at", "target")}
            evidence.update(origin="committed-price-publication",
                            rows_sha256=hashlib.sha256(json.dumps(rows, sort_keys=True, allow_nan=False).encode()).hexdigest())
            return rows, evidence
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return None

    def _berkshire_prices(self, start: str, target: str) -> tuple[list[dict], dict]:
        stored = self._stored_berkshire_prices(start, target)
        if stored is not None:
            return stored
        frame, identity = self._yahoo("BRK-B", start, target)
        if identity.get("currency") != "USD":
            raise ValueError("BRK-B PB price currency mismatch")
        rows = [{"date": stamp.date().isoformat(), "close": _number(price["Close"], positive=True)}
                for stamp, price in frame.iterrows()]
        if [item["date"] for item in rows] != sessions(start, target, "US"):
            raise ValueError("BRK-B PB price window is incomplete or not current")
        evidence = {"origin": "fresh-yahoo-close", "source": "yfinance", "source_version": yf.__version__,
                    "source_url": "https://finance.yahoo.com/quote/BRK-B/history/", "target": target,
                    "collected_at": datetime.now(UTC).isoformat(), "source_available_at": None,
                    "rows_sha256": hashlib.sha256(json.dumps(rows, sort_keys=True, allow_nan=False).encode()).hexdigest()}
        return rows, evidence

    def _berkshire(self, target: str) -> dict:
        start = _years_before(target, 10)
        filing_start = (date.fromisoformat(start) - timedelta(days=180)).isoformat()
        submissions_url = "https://data.sec.gov/submissions/CIK0001067983.json"
        submissions = _http_json(submissions_url)
        if str(submissions.get("cik")).lstrip("0") != "1067983" or "BRK-B" not in submissions.get("tickers", []):
            raise ValueError("SEC company identity mismatch")
        pages = [submissions["filings"]["recent"]]
        for page in submissions["filings"]["files"]:
            if page["filingTo"] >= filing_start:
                pages.append(_http_json("https://data.sec.gov/submissions/" + page["name"]))
        filings = {}
        for page in pages:
            for index, form in enumerate(page["form"]):
                filed = page["filingDate"][index]
                if form not in {"10-Q", "10-K", "10-Q/A", "10-K/A"} or not filing_start <= filed <= target:
                    continue
                accession = page["accessionNumber"][index]
                filing_url = ("https://www.sec.gov/Archives/edgar/data/1067983/" + accession.replace("-", "")
                              + "/" + page["primaryDocument"][index])
                filings[accession] = {"accession": accession, "filed": filed, "form": form,
                                      "report_date": page["reportDate"][index], "url": filing_url}
        reports, unavailable = [], []
        cache = self.cache_dir / "sec-filings"
        cache.mkdir(parents=True, exist_ok=True)
        if not filings:
            raise ValueError("no SEC annual or quarterly filings in requested window")
        ordered = sorted(filings.values(), key=lambda row: (row["filed"], row["report_date"], row["accession"]), reverse=True)
        newest = ordered[0]
        # Legacy instance XML preserves dimensional period-end facts. Verify
        # current operating data first so an outage does not fetch 40 filings.
        for filing in ordered:
            try:
                reports.append(_cached_berkshire_filing(cache, filing))
            except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
                if filing["accession"] == newest["accession"]:
                    raise ValueError("latest SEC filing not verified; current BRK-B PB unavailable") from None
                unavailable.append({**filing, "reason": type(exc).__name__})
        reports.sort(key=lambda row: (row["filed"], row["report_date"], row["accession"]))
        prices, price_dependency = self._berkshire_prices(start, target)
        timeline = sorted([*reports, *[{**row, "effective_date": (date.fromisoformat(row["filed"]) + timedelta(days=1)).isoformat()}
                                      for row in unavailable]], key=lambda row: (row["effective_date"], row["report_date"]))
        observations = []
        position = 0
        active = None
        for price in prices:
            day = price["date"]
            while position < len(timeline) and timeline[position]["effective_date"] <= day:
                active = timeline[position]
                position += 1
            if active is None:
                continue
            # Stale reports cannot become indefinitely current operating data.
            valid = "book_value_per_b_share" in active and (date.fromisoformat(day) - date.fromisoformat(active["report_date"])).days <= 180
            observations.append({"date": day, "value": price["close"] / active["book_value_per_b_share"] if valid else None,
                                 "filing_accession": active["accession"], "report_date": active["report_date"]})
        if not observations:
            raise ValueError("no overlapping BRK-B price and filed book-value observations")
        result = self._metadata("brkb_pb", source="sec_edgar+yfinance", version=SEC_PARSER_VERSION,
                                url=submissions_url, definition="https://www.berkshirehathaway.com/compab.pdf",
                                terms="SEC公开披露及Yahoo自身收盘价，限内部研究；历史当前可见版本，不宣称完整PIT。",
                                start=observations[0]["date"], calendar="US")
        result.update(observations=observations, requested_start=start, reports=reports, unavailable_filings=unavailable,
                      calculation="PB=当日BRK-B未复权收盘价 / 最近已披露母公司权益对应的B股账面价值；披露次日保守生效，超过180日财报停止延续。",
                      operating_details=reports[-1], price_dependency=price_dependency)
        return result

"""Authenticated, receipt-backed Tiingo EOD bars for the US research universe."""
import fcntl
import gzip
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .credential_store import KeychainGrant
from .market_clock import calendar, sessions
from .source_errors import SourceReadError
from .yahoo_cooldown import retry_after_deadline

BASE = "https://api.tiingo.com/tiingo/daily/"
LISTINGS = {
    "AAPL": ("NASDAQ", "1980-12-12"), "AMZN": ("NASDAQ", "1997-05-15"),
    "AVGO": ("NASDAQ", "2009-08-06"), "BRK-B": ("NYSE", "1996-05-09"),
    "EMXC": ("NASDAQ", "2017-07-26"), "GOOG": ("NASDAQ", "2014-03-27"),
    "IEFA": ("BATS", "2012-10-24"), "META": ("NASDAQ", "2012-05-18"),
    "MSFT": ("NASDAQ", "1986-03-13"), "MU": ("NASDAQ", "1989-05-16"),
    "NVDA": ("NASDAQ", "1999-01-22"), "QQQ": ("NASDAQ", "1999-03-10"),
    "QQQM": ("NASDAQ", "2020-10-13"), "VOO": ("NYSE", "2010-09-09"),
}
VERSION = "tiingo-eod-v1;split-normalized-ohlc;dividend-and-split-adjusted"
CACHE = Path(__file__).resolve().parents[2] / "data/tiingo-eod-cache"


# Confirmed by querying each window separately. A real later backfill is accepted.
KNOWN_MISSING = {"AAPL": {"1981-08-10", "1983-09-23"}}


class HistoryUnavailable(LookupError):
    """No retained Tiingo capture covers the requested interval."""


@lru_cache(maxsize=1)
def _early_calendar(end):
    import exchange_calendars as xcals
    return xcals.get_calendar("XNYS", start="1979-01-01", end=end)


def trading_dates(start, end):
    if start > end:
        return []
    if start < "1990-01-01":
        from .market_clock import us_end
        return _early_calendar(us_end()).sessions_in_range(start, end).strftime("%Y-%m-%d").tolist()
    return sessions(start, end)


def _coverage(symbol, dates, start, end):
    expected = trading_dates(start, end)
    missing = set(expected).difference(dates)
    if missing - KNOWN_MISSING.get(symbol, set()) or dates != [day for day in expected if day not in missing]:
        raise failure("incomplete_calendar", symbol=symbol, target=end)
    return sorted(missing)


def history_url(symbol, target):
    date.fromisoformat(target)
    return BASE + symbol + "/prices?startDate=" + LISTINGS[symbol][1] + "&endDate=" + target + "&resampleFreq=daily"



class Token(KeychainGrant):
    service = "org.alphanexus-next.tiingo.eod"
    account = "parallel-observation"
    fields = ("token",)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def persist(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(raw)
        temp = Path(stream.name)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def failure(kind, **detail):
    return SourceReadError(dict(source="tiingo", classification=kind, retryable=kind not in {"identity_mismatch", "permission"},
                                immediate_retry=False, **detail))


def request(cache, url):
    if not url.startswith(BASE):
        raise ValueError("unexpected Tiingo endpoint")
    now = datetime.now(UTC)
    wait = cache / "retry-after.json"
    if wait.exists() and now < datetime.fromisoformat(json.loads(wait.read_bytes())["until"]):
        raise failure("provider_wait", retry_at=json.loads(wait.read_bytes())["until"])
    try:
        token = Token().load()["token"]
    except (SourceReadError, RuntimeError) as exc:
        raise failure("credential_unavailable", stage="keychain",
                      credential_state=getattr(exc, "evidence", {}).get("credential_state", "unavailable")) from None
    api = 'tiingo/daily/prices' if url.split('?')[0].endswith('/prices') else 'tiingo/daily/metadata'
    req = Request(url, headers={"Authorization": "Token " + token, "Accept": "application/json",
                                "User-Agent": "AlphaNexus EOD research"})
    try:
        with build_opener(NoRedirect()).open(req, timeout=15) as response:
            if response.status != 200 or response.geturl() != url:
                raise failure("unexpected_response")
            raw = response.read(12_000_001)
    except HTTPError as exc:
        with exc:
            status = exc.code
            if status in (429, 401, 403):
                until = retry_after_deadline(exc, now) or now + timedelta(hours=1 if status == 429 else 6)
                persist(wait, json.dumps({"until": until.isoformat(), "http": status}).encode())
            raise failure({429: "rate_limit", 401: "authentication", 403: "permission"}.get(status, "http_error"),
                          http_status=status, stage="http", api=api) from None
    except (OSError, URLError) as exc:
        raise failure("transport", stage="http", api=api, error_type=type(exc).__name__) from None
    if len(raw) > 12_000_000:
        raise failure("oversized")
    digest = hashlib.sha256(raw).hexdigest()
    path = cache / "objects" / (digest + ".gz")
    if not path.is_file():
        persist(path, gzip.compress(raw, compresslevel=3, mtime=0))
    return json.loads(raw), {"url": url, "http": 200, "raw_sha256": digest, "started_at": now.isoformat(),
                             "received_at": datetime.now(UTC).isoformat()}


def raw_response(cache, receipt):
    digest = receipt["raw_sha256"]
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("invalid Tiingo evidence hash")
    raw = gzip.decompress((cache / "objects" / (digest + ".gz")).read_bytes())
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Tiingo raw evidence changed")
    return json.loads(raw)


def rejected_receipt(cache, symbol, target, identity, prices, classification):
    """Index the original already saved by request(). Store no URL, headers, token or exception text."""
    if (symbol not in LISTINGS or not re.fullmatch(r'[a-z_]+', classification)
            or prices['url'] != history_url(symbol, target) or identity['url'] != BASE + symbol
            or prices['http'] != 200 or identity['http'] != 200):
        raise ValueError("invalid Tiingo rejected receipt identity")
    source_hash, identity_hash = prices['raw_sha256'], identity['raw_sha256']
    if not all(re.fullmatch(r'[0-9a-f]{64}', value) for value in (source_hash, identity_hash)):
        raise ValueError("invalid Tiingo rejected object")
    started = datetime.fromisoformat(prices['started_at'])
    received = datetime.fromisoformat(prices['received_at'])
    if started.utcoffset() is None or received.utcoffset() is None or not started <= received:
        raise ValueError("invalid Tiingo rejected receipt time")
    signature = hashlib.sha256(json.dumps([symbol,target,identity_hash,source_hash,classification]).encode()).hexdigest()
    with closing(sqlite3.connect(cache/'rejected-eod.sqlite3')) as db, db:
        page_size = db.execute('PRAGMA page_size').fetchone()[0]
        db.execute(f'PRAGMA max_page_count={16*1024*1024//page_size}')
        db.execute('CREATE TABLE IF NOT EXISTS events (id TEXT,source TEXT,version TEXT,symbol TEXT,target TEXT,'
                   'kind TEXT,identity_sha256 TEXT,prices_sha256 TEXT,started_at TEXT,received_at TEXT,'
                   'PRIMARY KEY(id,received_at))')
        db.execute('INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (signature,'tiingo',VERSION,symbol,target,classification,identity_hash,source_hash,
                    started.isoformat(),received.isoformat()))
    return signature


def identity(symbol, meta):
    if (meta.get("ticker"), meta.get("exchangeCode"), meta.get("startDate")) != (symbol, *LISTINGS[symbol]):
        raise failure("identity_mismatch", symbol=symbol)


def normalize(symbol, target, data):
    start = LISTINGS[symbol][1]
    if not isinstance(data, list) or not data or data[-1]["date"][:10] != target:
        raise failure("target_not_published", symbol=symbol, target=target)
    factor = 1.
    rows = []
    for raw in reversed(data):
        stamp = datetime.fromisoformat(raw["date"])
        if stamp.utcoffset() != timedelta() or stamp.time() != datetime.min.time():
            raise failure("invalid_session", symbol=symbol)
        for k in ("open", "high", "low", "close", "adjOpen", "adjHigh", "adjLow", "adjClose",
                  "splitFactor", "divCash", "volume", "adjVolume"):
            if k in {"open", "adjOpen"} and raw.get(k) is None:
                raise failure("opening_not_published", symbol=symbol, session=stamp.date().isoformat(), field=k)
            v = raw[k]
            if type(v) not in (int, float) or not math.isfinite(v) or (v < 0 if k in ("divCash","volume","adjVolume") else v <= 0):
                raise failure("invalid_field", symbol=symbol, field=k)
        rows.append(dict(date=stamp.date().isoformat(), open=raw["open"]/factor, close=raw["close"]/factor,
                         adj_open=raw["adjOpen"], adj_close=raw["adjClose"], dividend=raw["divCash"]/factor,
                         split=raw["splitFactor"] if raw["splitFactor"] != 1 else 0, source_available_at=None))
        factor *= raw["splitFactor"]
    rows.reverse()
    _coverage(symbol, [r["date"] for r in rows], start, target)
    latest = data[-1]
    if not latest["low"] <= min(latest["open"], latest["close"]) <= max(latest["open"], latest["close"]) <= latest["high"]:
        raise failure("invalid_target_range", symbol=symbol)
    return rows


class TiingoPrices:
    name = "tiingo"
    version = VERSION
    full_history = True

    def __init__(self, cache_dir=None, symbol="QQQM", *, include_open=False, evidence_dir=None):
        if symbol not in LISTINGS:
            raise ValueError("unsupported Tiingo price identity")
        self.symbol, self.include_open = symbol, include_open
        self.cache = Path(evidence_dir) if evidence_dir else CACHE
        self.source_receipt = None

    def _slice(self, meta_ev, receipt, values, start, end, through):
        symbol = self.symbol
        if meta_ev["url"] != BASE + symbol or receipt["url"] != history_url(symbol, through):
            raise ValueError("Tiingo capture does not belong to the requested listing")
        self.source_receipt = dict(provider="tiingo", symbol=symbol, start=LISTINGS[symbol][1], target=end,
                                   identity=meta_ev, prices=receipt, currency="USD", exchange=LISTINGS[symbol][0])
        if through != end:
            self.source_receipt["history_through"] = through
        if symbol in KNOWN_MISSING:
            available = {r["date"] for r in values}
            self.source_receipt["missing_sessions"] = sorted(
                d for d in KNOWN_MISSING[symbol] if LISTINGS[symbol][1] <= d <= through and d not in available)
        selected = [r for r in values if start <= r["date"] <= end]
        if not self.include_open:
            selected = [{k: v for k, v in r.items() if k not in {"open", "adj_open"}} for r in selected]
        return selected

    def read_history(self, start, end):
        """Read a verified local capture only; record its actual vintage when slicing an older period."""
        date.fromisoformat(start)
        date.fromisoformat(end)
        if start > end:
            raise ValueError("invalid Tiingo history range")
        symbol, cache = self.symbol, self.cache
        meta_path = cache / (symbol + "-identity.json")
        dated = cache / "sessions" / symbol / (end + ".json")
        latest = cache / (symbol + "-history.json")
        through = end
        if dated.is_file():
            receipt = json.loads(dated.read_bytes())
        elif latest.is_file():
            receipt = json.loads(latest.read_bytes())
            match = re.search(r"&endDate=(\d{4}-\d{2}-\d{2})&resampleFreq=daily$", receipt["url"])
            if not match:
                raise ValueError("invalid Tiingo history receipt URL")
            through = match[1]
            if through < end:
                raise HistoryUnavailable(f"{symbol} local history ends {through}, before {end}")
        else:
            raise HistoryUnavailable(f"{symbol} has no retained Tiingo history for {end}")
        meta_ev = json.loads(meta_path.read_bytes())
        identity(symbol, raw_response(cache, meta_ev))
        values = normalize(symbol, through, raw_response(cache, receipt))
        return self._slice(meta_ev, receipt, values, start, end, through)

    def fetch(self, start, end, *, retained=False):
        symbol, cache = self.symbol, self.cache
        cache.mkdir(exist_ok=True, parents=True)
        with (cache / "fetch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            meta_path = cache / (symbol + "-identity.json")
            if meta_path.exists():
                meta_ev = json.loads(meta_path.read_bytes())
                meta = raw_response(cache, meta_ev)
            else:
                meta, meta_ev = request(cache, BASE + symbol)
                identity(symbol, meta)
                persist(meta_path, json.dumps(meta_ev).encode())
            identity(symbol, meta)
            latest = cache / (symbol + "-history.json")
            saved = json.loads(latest.read_bytes()) if latest.exists() else None
            url = history_url(symbol, end)
            dated = cache / "sessions" / symbol / (end + ".json")
            if retained and dated.is_file():
                saved = json.loads(dated.read_bytes())
            now = datetime.now(UTC)
            if saved and saved["url"] == url and (retained or timedelta(0) <= now - datetime.fromisoformat(saved["received_at"]) < timedelta(seconds=90)):
                data, receipt = raw_response(cache, saved), saved
            else:
                data, receipt = request(cache, url)
            try:
                values = normalize(symbol, end, data)
            except (SourceReadError, ValueError, KeyError, IndexError, TypeError) as exc:
                kind = exc.evidence['classification'] if isinstance(exc, SourceReadError) else 'invalid_eod_payload'
                error = exc if isinstance(exc, SourceReadError) else failure(kind, symbol=symbol,target=end)
                try:
                    fingerprint = rejected_receipt(cache,symbol,end,meta_ev,receipt,kind)
                    error.evidence.update(rejected_receipt=fingerprint, response_sha256=receipt['raw_sha256'],
                                          received_at=receipt['received_at'],http_status=receipt['http'])
                except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as journal_error:
                    error.evidence.update(rejected_receipt_status='unavailable',journal_error=type(journal_error).__name__)
                raise error from None
            dated.parent.mkdir(parents=True, exist_ok=True)
            persist(dated, json.dumps(receipt).encode())
            # Historical research may finish after a live pull. Do not rewind the latest pointer.
            if not latest.exists() or json.loads(latest.read_bytes())["url"] <= url:
                persist(latest, json.dumps(receipt).encode())
            return self._slice(meta_ev, receipt, values, start, end, end)

    def opening(self, day):
        """Return today's actual Tiingo open only during this session; never use a later close."""
        now = datetime.now(UTC)
        cal = calendar("US")
        if not cal.is_session(day) or not cal.session_open(day).to_pydatetime() <= now < cal.session_close(day).to_pydatetime():
            return None, None
        url = BASE + self.symbol + "/prices?startDate=" + day + "&endDate=" + day + "&resampleFreq=daily"
        with (self.cache / "fetch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            raw, receipt = request(self.cache, url)
        if raw == []:
            return None, receipt
        if len(raw) != 1 or datetime.fromisoformat(raw[0]["date"]).astimezone(UTC).isoformat() != day+"T00:00:00+00:00":
            raise failure("unexpected_opening_session")
        for k in ("open","adjOpen"):
            v = raw[0].get(k)
            if type(v) not in (int,float) or not math.isfinite(v) or v <= 0:
                return None, receipt
        return dict(date=day, open=raw[0]["open"], adj_open=raw[0]["adjOpen"], close=None, adj_close=None), receipt


def verify(payload):
    """Reconstruct the values actually consumed from dated, hash-verified provider responses."""
    symbol = payload["symbol"]
    receipt = payload.get("source_receipt") or payload.get("price_receipt") or {}
    if "provider" not in receipt and "consumption" in receipt:
        raise ValueError("missing Tiingo evidence")
    day = receipt["target"]
    through = receipt.get("history_through", day)
    if (receipt["symbol"] != symbol or receipt["provider"] != "tiingo" or receipt["currency"] != "USD"
            or receipt["exchange"] != LISTINGS[symbol][0] or receipt["identity"]["url"] != BASE + symbol
            or through < day or receipt["prices"]["url"] != history_url(symbol, through)):
        raise ValueError("unexpected Tiingo evidence identity")
    identity(symbol, raw_response(CACHE, receipt["identity"]))
    expected = {r["date"]: r for r in normalize(symbol, through, raw_response(CACHE, receipt["prices"]))}
    rows = payload.get("rows", payload.get("prices"))
    missing = sorted(d for d in KNOWN_MISSING.get(symbol, set()) if d <= through and d not in expected)
    if receipt.get("missing_sessions", []) != missing:
        raise ValueError("Tiingo gap disclosure differs from raw history")
    if not rows or not (any(r["date"] == day for r in rows) or day in missing):
        raise ValueError("missing Tiingo target")
    dates = [r["date"] for r in rows]
    if dates != [d for d in trading_dates(dates[0], dates[-1]) if d not in missing]:
        raise ValueError("incomplete Tiingo consumed range")
    for r in rows:
        if r["date"] > day:
            opening = payload["opening_price_receipt"]
            if (opening["url"] != BASE + symbol + "/prices?startDate=" + r["date"] + "&endDate=" + r["date"] + "&resampleFreq=daily"
                    or r.get("close") is not None or r.get("adj_close") is not None):
                raise ValueError("unexpected Tiingo opening evidence")
            actual = raw_response(CACHE, opening)
            if (len(actual) != 1 or actual[0]["date"][:10] != r["date"] or r["open"] != actual[0]["open"]
                    or r["adj_open"] != actual[0]["adjOpen"]):
                raise ValueError("Tiingo opening price mismatch")
            continue
        original = expected[r["date"]]
        if any(r[k] != original[k] for k in ("close", "adj_close", "open", "adj_open", "split", "dividend") if k in r):
            raise ValueError("Tiingo raw price mismatch")
    return receipt["prices"]["raw_sha256"]


def approved_transition(previous, current):
    """Admit only the reviewed Yahoo to Tiingo overlap, with exact date and value fingerprints."""
    if (not previous or previous.get("source") != "yfinance" or current.get("source") != "tiingo"
            or previous.get("revision_assessment", {}).get("blocked")):
        return None
    plan = json.loads((Path(__file__).resolve().parents[2] / "config/tiingo-price-transition.json").read_bytes())
    entry = plan.get(current.get("symbol"))
    if not entry or previous.get("revision") != entry["previous_revision"]:
        return None
    rows = [r for r in current["rows"] if r["date"] <= entry["through"]]
    from .price_revisions import _row_hash
    if _row_hash(rows) != entry["new_price_hash"] or _row_hash(previous["rows"]) != entry["old_price_hash"]:
        return None
    return dict(classification="verified_source_transition", blocked=False, previous_revision=previous["revision"],
                overlap_end=entry["through"], overlap_sessions=len(rows), current_calculation_affected=True,
                reference_rows_hash=entry["old_price_hash"], accepted_rows_hash=entry["new_price_hash"],
                changed_dates=[a["date"] for a,b in zip(previous["rows"],rows,strict=True)
                               if (a["close"],a["adj_close"]) != (b["close"],b["adj_close"])],
                missing_dates=[], reason="已按同一交易日逐行核对 Yahoo 与 Tiingo 的全量历史；原始观察保留。")

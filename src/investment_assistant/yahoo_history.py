"""Share verified regular-session daily charts across consumers, keeping the original source receipt."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import yfinance as yf
from yfinance.scrapers.history import PriceHistory

from .market_clock import calendar, session_close_at, sessions
from .source_errors import SourceReadError
from .yahoo_cooldown import YahooAttempt, YahooDeferred, confirm_frame
from .yahoo_evidence import ChartSession, record_event


def end_exclusive(day):
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def validate_us_listing(meta, symbol):
    exchange, instrument = ("NYQ", "EQUITY") if symbol == "BRK-B" else ("NGM", "ETF")
    required = {"symbol": symbol, "currency": "USD", "exchangeName": exchange, "instrumentType": instrument,
                "dataGranularity": "1d", "exchangeTimezoneName": "America/New_York"}
    if any(meta.get(field) != value for field, value in required.items()):
        raise SourceReadError({"source": "yahoo", "stage": "identity", "symbol": symbol,
                               "classification": "daily_listing_identity_mismatch", "retryable": False, "immediate_retry": False})


def require_raw_adjustments(frame, result):
    """yfinance substitutes Close when the entire adjusted-price series is absent."""
    groups = result.get("indicators", {}).get("adjclose") or []
    values = groups[0].get("adjclose") if groups and isinstance(groups[0], dict) else None
    timestamps = result.get("timestamp") or []
    zone = ZoneInfo(result["meta"]["exchangeTimezoneName"])
    valid_dates = set()
    if isinstance(values, list) and len(values) == len(timestamps):
        for timestamp, value in zip(timestamps, values, strict=True):
            if type(value) in (float, int) and np.isfinite(value) and value > 0:
                valid_dates.add(datetime.fromtimestamp(timestamp, zone).date())
    if "Adj Close" in frame:
        absent = [day not in valid_dates for day in frame.index.date]
        if any(absent):
            frame = frame.copy()
            frame.loc[absent, "Adj Close"] = np.nan
    return frame


def replay_daily_chart(raw: bytes, symbol: str, start: str, end: str):
    """Run the pinned live price parser on one retained response with no network transport."""
    chart = json.loads(raw)
    body = chart["chart"]
    if body.get("error") or len(body["result"]) != 1:
        raise ValueError("Yahoo chart unavailable")
    meta = dict(body["result"][0]["meta"])
    validate_us_listing(meta, symbol)

    class RetainedResponse:
        def get(self, url, params, **kwargs):
            if not url.endswith("/v8/finance/chart/" + symbol) or params.get("interval") != "1d":
                raise ValueError("unexpected request during chart replay")
            return SimpleNamespace(text="{}", json=lambda: chart, status_code=200)

        cache_get = get

    transport = RetainedResponse()
    parser = PriceHistory(transport, symbol, meta["exchangeTimezoneName"], session=transport)
    frame = parser.history(
        start=start,
        end=end_exclusive(end),
        auto_adjust=False,
        actions=True,
        repair=False,
        rounding=False,
        timeout=25,
        raise_errors=True,
    )
    return require_raw_adjustments(frame.loc[slice(start, end)], body["result"][0]), meta


class DailyHistory:
    def __init__(self, gate, evidence_dir):
        self.gate = gate
        self.evidence_dir = Path(evidence_dir)
        self.index = gate.directory / "daily-chart-index.sqlite"

    def _db(self):
        self.index.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.index, timeout=5)
        db.execute("""CREATE TABLE IF NOT EXISTS captures(symbol TEXT, target TEXT, first_day TEXT,
            parser TEXT, captured_at TEXT, receipt TEXT, PRIMARY KEY(symbol,target,first_day,parser))""")
        db.execute("""CREATE TABLE IF NOT EXISTS conflicts(symbol TEXT, target TEXT, before_sha TEXT,
            after_sha TEXT, overlap_start TEXT, resolved_at TEXT, PRIMARY KEY(symbol,target,before_sha,after_sha))""")
        return db

    def _candidate(self, symbol, start, target):
        if not self.index.is_file():
            return None
        with closing(sqlite3.connect(self.index.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM conflicts WHERE symbol=? AND target=? AND resolved_at IS NULL LIMIT 1", (symbol, target)).fetchone():
                return None
            row = db.execute(
                """SELECT receipt FROM captures WHERE symbol=? AND target=? AND first_day<=?
                AND parser=? ORDER BY captured_at DESC LIMIT 1""",
                (
                    symbol,
                    target,
                    calendar("US").date_to_session(start, direction="next").date().isoformat(),
                    yf.__version__,
                ),
            ).fetchone()
        if row:
            receipt = json.loads(row[0])
            stamp = datetime.fromisoformat(receipt["captured_at"])
            if stamp <= datetime.now(UTC):
                return receipt
        return None

    @staticmethod
    def _read(receipt, symbol, start, target):
        path = Path(receipt["raw_path"])
        raw = path.read_bytes()
        fingerprint = hashlib.sha256(raw).hexdigest()
        if path.name != fingerprint + ".json" or fingerprint != receipt["raw_sha256"] or receipt["http_status"] != 200:
            raise ValueError("shared Yahoo evidence failed integrity check")
        frame, meta = replay_daily_chart(raw, symbol, start, target)
        if "Adj Close" not in frame or not np.isfinite(frame["Adj Close"]).all():
            raise ValueError("retained Yahoo adjusted prices are incomplete")
        return frame, meta

    def reusable(self, symbol, start, target):
        return self._candidate(symbol, start, target) is not None

    def retained(self, symbol, start, target, as_of):
        """Read a qualified full-range capture with no live HTTP fallback."""
        receipt = self._candidate(symbol, start, target)
        if not receipt:
            return None
        try:
            captured = datetime.fromisoformat(receipt['captured_at'])
            closed = session_close_at(target, 'US')
            if closed is None or not closed <= captured <= as_of:
                return None
            frame, meta = self._read(receipt, symbol, start, target)
            cols = ['Open', 'High', 'Low', 'Close', 'Adj Close', 'Volume', 'Dividends', 'Stock Splits']
            if list(frame.index.strftime('%Y-%m-%d')) != sessions(start, target):
                return None
            values = frame[cols].to_numpy()
            if not np.isfinite(values).all() or (values[:, :5] <= 0).any() or (values[:, 5:] < 0).any():
                return None
        except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError):
            return None
        return frame, {**meta, 'capture_receipts': [receipt], 'acquisition': 'reused'}

    def still_reusable(self, symbol, start, target, fingerprint):
        current = self._candidate(symbol, start, target)
        return current is not None and current['raw_sha256'] == fingerprint

    def remember(self, symbol, start, target, receipt, frame):
        """Only immutable, post-close, complete daily responses can supply another caller."""
        closed = session_close_at(target, "US")
        if (
            closed is None
            or receipt.get("interval") != "1d"
            or receipt.get("symbol") != symbol
            or datetime.fromisoformat(receipt["captured_at"]) < closed
        ):
            return
        cols = ["Open", "High", "Low", "Close", "Adj Close", "Volume", "Dividends", "Stock Splits"]
        if not set(cols) <= set(frame) or frame.empty:
            return
        if list(frame.index.strftime("%Y-%m-%d")) != sessions(start, target):
            return
        prices = frame[cols].to_numpy()
        if not np.isfinite(prices).all() or (prices[:, :5] <= 0).any() or (prices[:, 5:] < 0).any():
            return
        parsed, _ = self._read(receipt, symbol, start, target)
        if not parsed[cols].equals(frame[cols]):
            raise ValueError("shared Yahoo frame differs from retained daily response")
        price_and_actions = [col for col in cols if col != "Volume"]
        first = frame.index[0].date().isoformat()
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT first_day,receipt FROM captures WHERE symbol=? AND target=? AND parser=?""",
                (symbol, target, yf.__version__),
            ).fetchall()
            verified = []
            for other_start, saved in rows:
                previous = json.loads(saved)
                if previous["raw_sha256"] == receipt["raw_sha256"]:
                    verified.append(previous["raw_sha256"])
                    continue
                overlap = max(first, other_start)
                try:
                    old, _ = self._read(previous, symbol, overlap, target)
                except (OSError, ValueError, KeyError, SourceReadError):
                    record_event(self.gate.directory, symbol, target, "unusable_receipt")
                    continue
                # Later volume reports can grow after close while prices and corporate actions stay final.
                if not np.array_equal(old[price_and_actions].to_numpy(),
                                      frame.loc[overlap:target, price_and_actions].to_numpy()):
                    db.execute(
                        """INSERT INTO conflicts VALUES (?,?,?,?,?,NULL)
                           ON CONFLICT(symbol,target,before_sha,after_sha) DO UPDATE SET resolved_at=NULL""",
                        (symbol, target, previous["raw_sha256"], receipt["raw_sha256"], overlap),
                    )
                    break
                verified.append(previous["raw_sha256"])
            else:
                # Only a fresh confirmation of the original over the entire disputed range clears it.
                for sha in verified:
                    db.execute(
                        """UPDATE conflicts SET resolved_at=? WHERE symbol=? AND target=? AND before_sha=?
                           AND overlap_start>=? AND resolved_at IS NULL""",
                        (receipt["captured_at"], symbol, target, sha, first),
                    )
                if not db.execute(
                    "SELECT 1 FROM conflicts WHERE symbol=? AND target=? AND resolved_at IS NULL",
                    (symbol, target),
                ).fetchone():
                    db.execute(
                        "INSERT OR REPLACE INTO captures VALUES (?,?,?,?,?,?)",
                        (symbol, target, first, yf.__version__, receipt["captured_at"], json.dumps(receipt)),
                    )
                    return
        record_event(self.gate.directory, symbol, target, "conflicting_prices")
        raise SourceReadError({"source": "yahoo", "stage": "reconciliation", "symbol": symbol,
                               "classification": "conflicting_daily_prices", "retryable": False, "immediate_retry": False,
                               "raw_sha256": receipt["raw_sha256"]})

    def _reuse(self, symbol, start, target):
        receipt = self._candidate(symbol, start, target)
        if receipt:
            try:
                frame, meta = self._read(receipt, symbol, start, target)
            except (OSError, ValueError, KeyError, SourceReadError):
                record_event(self.gate.directory, symbol, target, "unusable_receipt")
                return None
            record_event(self.gate.directory, symbol, target, "reuse", source_at=receipt["captured_at"])
            return frame, {**meta, "capture_receipts": [receipt], "acquisition": "reused"}
        return None

    def read(self, symbol, start, target, *, share=False, combined_start=None, purpose="daily"):
        request_start = min(start, combined_start) if share and combined_start else start
        if share:
            hit = self._reuse(symbol, start, target)
            if hit is not None:
                return hit
        try:
            with self.gate.request(scope="history:" + symbol, core=share and purpose == "daily" and symbol in {"QQQM", "BRK-B"}) as attempt, ChartSession(self.evidence_dir) as capture:
                if share:
                    # Another consumer could have acquired the Yahoo lock just before us.
                    hit = self._reuse(symbol, start, target)
                    if hit is not None:
                        return hit
                capture.context = (self.gate.directory, symbol, target)
                capture.purpose = purpose
                capture.requested_start = request_start
                ticker = yf.Ticker(symbol, session=capture)
                registered_us_listing = symbol in {"QQQ", "QQQM", "BRK-B"}
                if registered_us_listing:
                    # Seed only this ticker so the pinned PriceHistory keeps its usual authenticated
                    # transport without a separate range=1d request to discover a known timezone.
                    ticker._tz = "America/New_York"
                parser = ticker._lazy_load_price_history()
                # Timezone discovery may itself have retained a 1d chart. Only receipts from
                # the following price query can confirm independent acquisition of this range.
                price_start = len(capture.receipts)
                capture.daily_metadata = None
                get = parser._data.get
                parser._data = SimpleNamespace(get=get, cache_get=get)
                frame = parser.history(
                    start=request_start,
                    end=end_exclusive(target),
                    auto_adjust=False,
                    actions=True,
                    repair=False,
                    rounding=False,
                    timeout=25,
                    raise_errors=True,
                )
                receipts = capture.receipts[price_start:]
                daily = next((r for r in reversed(receipts) if r["interval"] == "1d"
                              and r["symbol"] == symbol and r["http_status"] == 200), None)
                meta = capture.daily_metadata
                if daily is None or meta is None:
                    raise SourceReadError({"source": "yahoo", "stage": "capture", "symbol": symbol,
                                           "classification": "daily_chart_receipt_missing", "retryable": True,
                                           "immediate_retry": False})
                if registered_us_listing:
                    validate_us_listing(meta, symbol)
                if meta.get("symbol") != symbol:
                    raise ValueError("Yahoo daily source identity mismatch")
                frame = require_raw_adjustments(frame, capture.daily_result)
                if purpose != "static_research":
                    full_attempt = attempt if request_start == start else YahooAttempt()
                    confirm_frame(full_attempt, frame, meta, symbol, request_start, target)
                    if full_attempt.confirmed and symbol in {"QQQM", "BRK-B"}:
                        self.remember(symbol, request_start, target, daily, frame)
                    if request_start != start:
                        frame = frame.loc[start:target]
                        confirm_frame(attempt, frame, meta, symbol, start, target)
                    if attempt.confirmed and not full_attempt.confirmed and symbol in {"QQQM", "BRK-B"}:
                        self.remember(symbol, start, target, daily, frame)
                if purpose != "static_research" and meta.get("currency") == "USD":
                    current = frame.loc[target] if target in frame.index else {}
                    missing = [col for col in ("Close", "Adj Close") if col not in current
                               or not (np.isfinite(current[col]) and current[col] > 0)]
                    record_event(self.gate.directory, symbol, target, "missing_close" if missing else "valid_close",
                                 missing=missing, purpose=purpose, complete=attempt.confirmed)
                return frame, {**meta, "capture_receipts": receipts, "acquisition": "fetch"}
        except YahooDeferred as exc:
            record_event(
                self.gate.directory,
                symbol,
                target,
                "rate_limit" if exc.network_attempted else "deferred",
                retry_at=exc.retry_at,
                evidence=exc.limit_evidence, purpose=purpose,
            )
            raise

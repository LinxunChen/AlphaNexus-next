"""Admission and read-only projection of an independently reviewed US regular close."""

import hashlib
import json
import math
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from .futu_us_prices import CODES, NEW_YORK, SECURITIES, VERSION
from .market_clock import session_close_at

REGISTER = Path(__file__).resolve().parents[2] / "config/futu-us-quote-admission.json"
PURPOSE = "dashboard_quote_and_blind_snapshot"


def deadline_for(session):
    from .market_notifications import score_deadline
    return score_deadline("US", session)


def session_cutoff(session):
    return datetime.combine(date.fromisoformat(session) + timedelta(days=1), time.min, NEW_YORK)


def _verified_json(path, expected):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Evidence digest mismatch")
    return json.loads(data)


def verified_quote(receipt, symbol, session, directory):
    """Verify the stored single-day request, raw Futu bar and original observation time."""
    capture = receipt["capture"]
    stamp = datetime.fromisoformat(capture["collected_at"])
    closed_at = session_close_at(session, "US")
    if (receipt["symbol"] != symbol or receipt["session"] != session
            or capture["symbol"] != symbol or capture["requested_security"] != CODES[symbol]
            or capture["source"] != "futu" or capture["source_version"] != VERSION
            or capture["requested_start"] != session or capture["requested_end"] != session
            or capture["adjustment"] != "none" or capture["session_scope"] != "regular"
            or capture["market"] != "US" or capture["currency"] != "USD" or capture["unit"] != "USD/share"
            or capture["http_status"] != 200 or capture["provider_code"] != 0
            or stamp.utcoffset() is None or closed_at is None or stamp < closed_at):
        raise ValueError("Invalid Futu regular close receipt")
    fingerprint = capture["raw_sha256"]
    raw_path = Path(directory) / "raw" / (fingerprint + ".json")
    if len(fingerprint) != 64 or raw_path.resolve() != Path(capture["raw_path"]).resolve():
        raise ValueError("Unexpected Futu raw evidence path")
    raw = _verified_json(raw_path, fingerprint)
    bar, = raw["data"]["kline_list"]
    row, = capture["rows"]
    if (raw["ret_code"] != 0 or str(bar["date"]) != session.replace("-", "")
            or datetime.fromtimestamp(bar["time_key"]/1000, NEW_YORK).date().isoformat() != session
            or bar.get("code", CODES[symbol]) != CODES[symbol] or bar.get("currency", "USD") != "USD"
            or bar["name"] != SECURITIES[symbol][0] or row["date"] != session
            or row["close"] != bar["close"] or type(row["close"]) not in (int, float)
            or not math.isfinite(row["close"]) or row["close"] <= 0):
        raise ValueError("Invalid archived Futu regular close")
    return {"close": row["close"], "date": session, "unit": "USD/share", "change_percent": None,
            "change_basis": "富途仅提供本次未复权收盘价，单日复权涨幅暂缺",
            "source": "futu", "source_version": VERSION, "revision": fingerprint,
            "collected_at": stamp.isoformat(), "source_available_at": None}


def _admitted(symbol, now, directory):
    """A switch alone cannot admit a quote. Replay a pinned early sample against an independent close."""
    register = json.loads(REGISTER.read_text())
    rule = register["assets"][symbol][PURPOSE]
    if (register["version"] != "futu-us-quote-admission-v1" or rule["status"] != "admitted"
            or register["assets"][symbol]["history_kline_access"] != "verified"
            or datetime.fromisoformat(rule["effective_at"]) > now):
        return False
    early = _verified_json(directory / (symbol + ".json"), rule["morning_sample_sha256"])
    if early["state"] != "observed" or early["purpose"] != "qualification":
        return False
    sample = verified_quote(early, symbol, early["session"], directory)
    stamp = datetime.fromisoformat(sample["collected_at"])
    completed = datetime.fromisoformat(early["completed_at"])
    if (stamp >= deadline_for(early["session"]) or completed < stamp
            or completed > datetime.fromisoformat(rule["effective_at"])):
        return False
    root = REGISTER.parent.parent
    exchange_receipt = _verified_json(root / rule["exchange_receipt_path"], rule["exchange_receipt_sha256"])
    if not verified_exchange_receipt(exchange_receipt, symbol, sample["date"], rule["exchange_raw_sha256"],
                                     datetime.fromisoformat(rule["effective_at"])):
        return False
    exchange = _verified_json(root / rule["exchange_raw_path"], rule["exchange_raw_sha256"])
    return official_close_matches(symbol, sample["date"], sample["close"], exchange)


def official_endpoint(symbol, session):
    if symbol == "BRK-B":
        return "https://www.nyse.com/api/nyseservice/v1/quotes?symbol=BRK.B"
    return ("https://api.nasdaq.com/api/company/QQQM/historical-nocp?assetclass=etf&timeframe=d5"
            f"&fromdate={session}&todate={session}&limit=260")


def verified_exchange_receipt(receipt, symbol, session, digest, as_of):
    return (receipt["version"] == 1 and receipt["symbol"] == symbol and receipt["session"] == session
            and receipt["http"] == 200 and receipt["url"] == official_endpoint(symbol, session)
            and receipt["raw_file"] == "exchange.json" and receipt["raw_sha256"] == digest
            and (close := session_close_at(session, "US")) is not None and close <= datetime.fromisoformat(receipt["request_started_at"])
            <= datetime.fromisoformat(receipt["received_at"]) <= as_of)


def official_close_matches(symbol, session, close, raw):
    """Use the listing venue's dated closing-price history, including the security in its response."""
    price = Decimal(str(close))
    if symbol == "BRK-B":
        if (raw["quote"].get("exchg") != "NYSE" or raw["quote"].get("dispname") != "BRK.B"
                or raw["quoteHistory"].get("symbol") != "BRK.B"):
            return False
        prices = [r["close"] for r in raw["quoteHistory"]["historyList"] if r["date"] == session.replace("-", "/")]
        return len(prices) == 1 and Decimal(prices[0]) == price
    if symbol != "QQQM" or raw["status"]["rCode"] != 200 or raw["data"]["headers"]["price"] != "Nasdaq Closing Price":
        return False
    nocp = raw["data"]["nocp"]
    day = date.fromisoformat(session)
    prices = [r["price"] for r in nocp["nocpTable"] if datetime.strptime(r["date"], "%m/%d/%Y").date() == day]
    # The table lacks the ticker. The paired chart repeats the security and value on the same trading date.
    details = [r["z"]["details"] for r in nocp["nocpChart"]
               if datetime.fromtimestamp(r["x"], UTC).date() == day]
    return (len(prices) == 1 and prices[0].startswith("$") and Decimal(prices[0][1:]) == price
            and details == ["QQQM Close Price: " + prices[0]])


def admitted(symbol, now, directory):
    if symbol not in CODES:
        return False
    try:
        return _admitted(symbol, now, directory)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError, InvalidOperation):
        return False


def needs_quote(asset, day):
    old = asset.get("quote") or {}
    return bool(day and asset["symbol"] in CODES and asset["data_status"] == "stale"
                and old.get("source") == "yfinance" and old.get("date") and old["date"] < day)


def previous_change(asset, now):
    previous = asset["quote"]
    change = previous.get("change_percent")
    if type(change) not in (int, float) or not math.isfinite(change) or not asset.get("collected_at"):
        return {}
    try:
        visible = all(datetime.fromisoformat(stamp) <= now for stamp in
                      (asset["collected_at"], previous.get("source_available_at")) if stamp)
    except (ValueError, TypeError):
        return {}
    return ({"previous_change_percent": change, "previous_change_date": previous["date"],
             "previous_change_source": previous["source"]} if visible else {})


def apply_quote(asset, now, data_dir):
    """Both the visible dashboard and the blind snapshot read this same local projection."""
    day = asset["market_timing"].get("expected_session")
    symbol = asset["symbol"]
    if not needs_quote(asset, day):
        return
    directory = Path(data_dir) / "futu-morning-samples"
    if not admitted(symbol, now, directory):
        return
    for path in (directory / "quotes" / symbol / (day + ".json"), directory / (symbol + ".json")):
        try:
            receipt = json.loads(path.read_text())
            if receipt.get("state") != "observed" or receipt.get("session") != day:
                continue
            quote = verified_quote(receipt, symbol, day, directory)
            if datetime.fromisoformat(quote["collected_at"]) <= datetime.fromisoformat(receipt["completed_at"]) <= now:
                quote.update(previous_change(asset, now))
                asset.update(quote=quote, data_status="current", dashboard_status="degraded")
                return
        except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError):
            continue

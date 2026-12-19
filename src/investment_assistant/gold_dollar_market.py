"""Dated dollar readings for gold's dashboard and the commentary beside a sealed AI score."""

import csv
import json
import math
import sqlite3
import zipfile
import zlib
from datetime import datetime

from pypdf.errors import PyPdfError

from . import gold_dollar_basket_ecb as ecb
from .asset_catalog import DATASETS
from .dashboard_metrics import project_metric
from .gold_dollar_market_history import display_history, index_points
from .market_clock import calendar, session_on_or_before
from .source_calendars import source_target
from .storage import connection
from .time_presentation import date_label

ICE_KEY = "DX-Y.NYB"


def dashboard_ecb(primary, now):
    cn = calendar("CN")
    today = now.astimezone(cn.tz).date()
    try:
        session = session_on_or_before(cn, today.isoformat()).date().isoformat()
    except ValueError:
        return {"date": None, "change_percent": None}
    return read_ecb(primary, session, now, include_history=True)


def read_ecb(primary, session, as_of, *, include_history=False):
    try:
        store = ecb.default_store(primary)
        evidence = ecb.read_feature(store, session, as_of)
        if evidence["status"] == "available":
            result = {
                "date": evidence["latest"]["date"],
                "level": index_points(evidence["latest"]["log_level"]),
                "start_date": evidence["lookback"]["date"],
                "log_change": evidence["value"],
                "change_percent": 100 * math.expm1(evidence["value"]),
                "received_at": evidence["received_at"],
                "receipt_id": evidence["receipt_id"],
            }
            if include_history:
                try:
                    result.update(display_history(store, evidence))
                except (OSError, EOFError, ValueError, TypeError, KeyError, StopIteration, csv.Error, zipfile.BadZipFile, zlib.error):
                    result.update(trend=[], changes={}, day_points=None)
            return result
    except (OSError, EOFError, ValueError, KeyError, TypeError, IndexError, ArithmeticError, RuntimeError, PyPdfError, csv.Error, zipfile.BadZipFile, zlib.error):
        pass
    return {"date": None, "change_percent": None}


def _ice_close(primary, session, as_of):
    expected = source_target(as_of, "ICE_DXY_WEEKDAYS")
    empty = {"date": None, "value": None, "expected": expected}
    try:
        with connection(primary, readonly=True) as conn:
            rows = conn.execute(
                "SELECT id, published_at, payload FROM dashboard_publications WHERE key=? "
                "AND julianday(published_at)<=julianday(?) ORDER BY id DESC",
                (ICE_KEY, as_of.isoformat()),
            )
            for row in rows:
                published = datetime.fromisoformat(row["published_at"])
                if published > as_of:  # julianday rounds to milliseconds.
                    continue
                saved = json.loads(row["payload"])
                if (saved["published_at"] != row["published_at"] or datetime.fromisoformat(saved["collected_at"]) > published
                        or saved["subject"] != ICE_KEY or saved["source"] != "yahoo-chart"
                        or saved["source_version"] != "chart-v8;ICE-DXY-close-v1"):
                    return empty
                metric = project_metric(ICE_KEY, DATASETS[ICE_KEY], saved, None,
                                        {"read_at": as_of.isoformat(), "expected_session": session, "closed_session": session})
                if metric["value"] is None:
                    return empty
                daily = metric["changes"]["1"]
                return {"date": metric["date"], "value": metric["value"], "expected": expected,
                        "day_points": daily["value"] if daily["status"] == "available" else None,
                        "revision": saved["revision"], "publication_id": row["id"], "published_at": row["published_at"]}
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError, sqlite3.Error):
        pass
    return empty


def read_market(primary, session, as_of):
    """Saved beside the AI judgment for display. The model sees only its scoring snapshot."""
    return {"session": session, "as_of": as_of.isoformat(), "ice": _ice_close(primary, session, as_of),
            "ecb": read_ecb(primary, session, as_of)}


def ecb_text(basket, reference):
    amount = basket.get("change_percent")
    if amount is None or not basket.get("date"):
        return "ECB 60日涨跌待核"
    if basket.get("level") is not None:
        return f"ECB {date_label(basket['date'], reference)} 六币篮子 {basket['level']:.2f} 点（60日 {amount:+.2f}%）"
    return f"ECB 60日 {amount:+.2f}% · {date_label(basket['date'], reference)}"


def commentary_text(market):
    ice = market["ice"]
    reference = market["session"]
    if ice.get("value") is None or not ice.get("date"):
        close = "ICE 纽约收盘待核"
    else:
        close = f"ICE 纽约 {date_label(ice['date'], reference)} 收盘 {ice['value']:.2f} 点"
        if ice.get("day_points") is not None:
            close += f"（日变动 {ice['day_points']:+.2f} 点）"
        if ice["date"] != ice["expected"]:
            close += f"，{date_label(ice['expected'], reference)} 待核"
    return close + "；" + ecb_text(market["ecb"], reference)

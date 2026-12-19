"""Read-only comparisons for the US EOD shadow collector."""
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
from us_market_delivery import brief_rows, research_deadline, research_evidence, rows

from investment_assistant import brkb_calibrated_model as brk
from investment_assistant import qqqm_calibrated_model as qqq
from investment_assistant.dashboard_sources import _cached_berkshire_filing, _verified_filing_cache, _years_before
from investment_assistant.explanation import additive_explanation
from investment_assistant.futu_quote_fallback import deadline_for, official_close_matches
from investment_assistant.market_clock import sessions

STARTS = {"QQQM": "2020-10-13", "BRK-B": "1996-05-09"}
EXCHANGES = {"QQQM": "NASDAQ", "BRK-B": "NYSE"}
SEC = "https://data.sec.gov/submissions/CIK0001067983.json"


def validate_prices(symbol, day, body):
    if not isinstance(body, list) or not body or body[-1]["date"][:10] != day:
        raise ValueError("target_absent")
    bars = {}
    for row in body:
        stamp = datetime.fromisoformat(row["date"])
        if stamp.utcoffset() != timedelta() or stamp.time() != datetime.min.time():
            raise ValueError("invalid_session_label")
        for key in ("open", "high", "low", "close", "adjOpen", "adjHigh", "adjLow", "adjClose",
                    "splitFactor", "divCash", "volume", "adjVolume"):
            value = row[key]
            if (type(value) not in (float, int) or not math.isfinite(value)
                    or (value < 0 if key in ("divCash", "volume", "adjVolume") else value <= 0)):
                raise ValueError("invalid_field")
        bars[stamp.date().isoformat()] = row
    if len(bars) != len(body) or list(bars) != sessions(STARTS[symbol], day):
        raise ValueError("incomplete_calendar")
    last = bars[day]
    if not last["low"] <= min(last["open"], last["close"]) <= max(last["open"], last["close"]) <= last["high"]:
        raise ValueError("invalid_target_range")
    return bars


def venue_status(symbol, day, bar, response):
    if symbol == "BRK-B":
        history = response["quoteHistory"]
        if history.get("symbol") != "BRK.B" or response["quote"].get("exchg") != "NYSE":
            return "identity_unverified"
        listed = any(r["date"] == day.replace("-", "/") for r in history["historyList"])
    else:
        if response["status"]["rCode"] != 200 or not response.get("data"):
            return "venue_unavailable"
        table = response["data"]["nocp"]["nocpTable"] or []
        listed = any(r["date"] == date.fromisoformat(day).strftime("%m/%d/%Y") for r in table)
    if not listed:
        return "target_absent"
    return "matched" if official_close_matches(symbol, day, bar["close"], response) else "discrepancy"


def published_checks(data, symbol, day, bars=None):
    primary = data / "runtime.sqlite"
    model, path = ((qqq, primary) if symbol == "QQQM" else (brk, data / "brkb-x-cal-observation.sqlite"))
    table, condition = (("publications", "1") if symbol == "QQQM" else ("dashboard_publications", "key='price:BRK-B'"))
    quotes = rows(primary, f"""select published_at,json_extract(payload,'$.rows[#-1]') from {table}
        where {condition} and published_at>=? and json_extract(payload,'$.source')='tiingo'
        and json_extract(payload,'$.symbol')=? and json_extract(payload,'$.rows[#-1].date')=?
        and coalesce(json_extract(payload,'$.coverage.complete'),1)=1
        and coalesce(json_extract(payload,'$.revision_assessment.blocked'),0)=0 order by id""", (day, symbol, day))
    production_quote = {"state": "pending"}
    if quotes:
        row = json.loads(quotes[-1][1])
        production_quote = dict(state="awaiting_observation", first_published=quotes[0][0], close=row["close"])
        if bars:
            diff = bars[day]["close"] - row["close"]
            production_quote.update(state="matched" if abs(diff) <= .005 else "discrepancy", close_delta=diff,
                         adj_close_delta=bars[day]["adjClose"] - row["adj_close"])
    cutoff = deadline_for(day)
    judgments = rows(data / "runtime.sqlite.ai-observations.sqlite", """select enqueued_at,state,generated_at,
        json_extract(snapshot,'$.quote.source'),json_extract(snapshot,'$.quote.close') from judgments
        where symbol=? and session=? and json_extract(snapshot,'$.quote.date')=session
        and json_extract(snapshot,'$.symbol')=symbol and json_extract(snapshot,'$.session')=session
        and json_extract(snapshot,'$.currency')='USD' and json_extract(snapshot,'$.market')='US'
        order by enqueued_at""", (symbol, day))
    ai = {"state": "snapshot_pending"}
    if judgments:
        enqueued, state, generated, source, close = judgments[0]
        ai = dict(state=state, snapshot_by_0900=datetime.fromisoformat(enqueued) <= cutoff, snapshot_at=enqueued,
                  generated_at=generated, quote_source=source, snapshot_close=close)
    records = rows(path, """select r.id,r.payload,s.payload from score_records r join score_snapshots s on r.snapshot_id=s.id
        where r.symbol=? and r.model_version=? and r.date=? and r.record_kind='original'""", (symbol, model.VERSION, day))
    score = dict(state="original_pending", model=model.VERSION)
    if len(records) == 1:
        record, payload, snapshot = records[0]
        snap = json.loads(snapshot)
        original = json.loads(payload)["score"]
        evidence = [r[1:] for r in research_evidence(path, symbol, day, day) if r[1] == record]
        briefs = brief_rows(primary, day, day).get((symbol, day, "research"), [])
        on_time, first = research_deadline(evidence, briefs, cutoff)
        score = dict(state="tiingo_pending", model=model.VERSION, original=original, original_id=record,
                     first_visible=first, by_0900=on_time)
        if bars:
            control, candidate = replay_score(symbol, day, snap, bars)
            matched = abs(original - control) < 1e-10 and round(original, 2) == round(candidate, 2)
            score.update(state="matched" if matched else "discrepancy", control=control, tiingo=candidate)
    elif len(records) > 1:
        score["state"] = "ambiguous_original"
    prod = {"state": "pending"}
    if quotes:
        prod = dict(state="published", source="tiingo", first=quotes[0][0], close=json.loads(quotes[0][1])["close"],
                    by_0900=datetime.fromisoformat(quotes[0][0]) <= cutoff)
    return dict(production_quote=production_quote, production_tiingo=prod, production_ai=ai, research_score=score)


def model_prices(symbol, bars):
    prices = []
    factor = 1.0
    for d, r in reversed(bars.items()):
        if symbol == "BRK-B" and d < brk.HISTORY_START:
            break
        prices.append(dict(date=d, open=r["open"] / factor, close=r["close"] / factor, adj_open=r["adjOpen"],
                           adj_close=r["adjClose"], dividend=r["divCash"], split=r["splitFactor"] if r["splitFactor"] != 1 else 0))
        factor *= r["splitFactor"]
    return prices[::-1]


def calculate(symbol, day, snap):
    if symbol == "BRK-B":
        explanation = brk.calculate(snap, day)
    else:
        rates = {pd.Timestamp(r["date"]): r["value"] for r in snap["series"]["DGS2"]["observations"]}
        prices = {pd.Timestamp(p["date"]): p["adj_close"] for p in snap["prices"]}
        inputs = {"adj_close": pd.Series(prices, dtype=float), "DGS2": pd.Series(rates, dtype=float)}
        index = inputs["adj_close"].index
        mapped = qqq.map_inputs(inputs, index)
        if not all(math.isfinite(v) for v in mapped.loc[pd.Timestamp(day)]):
            raise ValueError("nonprice_inputs_stale")
        explanation = qqq.explain_factors(inputs, index, mapped, day)
    return additive_explanation({}, explanation)["score"]


def replay_score(symbol, day, snap, bars):
    prices = model_prices(symbol, bars)
    if [r["date"] for r in prices] != [r["date"] for r in snap["prices"]]:
        raise ValueError("different_model_calendar")
    return calculate(symbol, day, snap), calculate(symbol, day, dict(snap, prices=prices))


def shadow_score(data, path, symbol, day, bars):
    from investment_assistant.brkb_x_sources import BRKBInputs
    from investment_assistant.model_sources import NasdaqInputs
    from investment_assistant.source_inputs import capture_fred_evidenced
    provider = qqq if symbol == "QQQM" else brk
    db = data / ("runtime.sqlite" if symbol == "QQQM" else "brkb-x-cal-observation.sqlite")
    existing = rows(db, """select r.snapshot_id,json_extract(s.payload,'$.series') from score_records r
        join score_snapshots s on s.id=r.snapshot_id where r.record_kind='original' and r.date=?
        and r.symbol=? and r.model_version=?""", (day, symbol, provider.VERSION))
    if len(existing) == 1:
        origin, payload = existing[0]
        series = json.loads(payload)
    elif existing:
        raise ValueError("ambiguous_original")
    elif symbol == "QQQM":
        active = json.loads(rows(db, "select payload from qqqm_model_activation order by rowid desc limit 1")[0][0])
        if active["model_version"] != qqq.VERSION:
            raise ValueError("active_model_changed")
        series = NasdaqInputs(Path(active["bundle"]), path / "fred").fetch(day)["series"]
        origin = "fresh_fred_capture"
    else:
        path.mkdir(parents=True, exist_ok=True)
        collector = BRKBInputs(path / "berkshire", bundle=brk.SOURCE_BUNDLE)
        raw, receipt = capture_fred_evidenced("DFF", path / "failures")
        (path / "DFF.csv").write_bytes(raw)
        cash = dict(object="DFF", unit="percent", source="fred", source_version=receipt["receipt_version"],
                    collected_at=receipt["fetched_at"], receipt=receipt,
                    observations=[dict(date=v["observation_date"], value=v["value"]) for v in receipt["observations"]
                                  if "2003-12-01" <= v["observation_date"] <= day])
        series = dict(financials=collector._financials(day), cash=cash)
        origin = "fresh_sec_issuer_and_fred_capture"
    now = datetime.now(UTC)
    snap = dict(kind="current_capture", symbol=symbol, market="US", currency="USD", requested_target=day,
                prices=model_prices(symbol, bars), series=series, collected_at=now.isoformat())
    if symbol == "BRK-B":
        brk.validate_snapshot(snap, day, now)
    return dict(value=calculate(symbol, day, snap), nonprice_input=origin, model=provider.VERSION), series


def shadow_ai(data, symbol, day, bars, received, digest, now):
    from investment_assistant import brk_ai_inputs
    from investment_assistant.ai_observation_model import build_snapshot
    from investment_assistant.product import read_blind_dashboard_asset
    from investment_assistant.technical import indicators
    panel = read_blind_dashboard_asset(data / "runtime.sqlite", now, symbol)
    daily = [dict(date=d, adj_close=b["adjClose"]) for d, b in bars.items()]
    panel.update(revision=digest, collected_at=received, source_version="tiingo-eod-daily",
                 technical=indicators(daily, STARTS[symbol], symbol=symbol, market="US"),
                 quote=dict(date=day, close=bars[day]["close"], unit="USD/share", source="tiingo",
                            change_percent=(daily[-1]["adj_close"] / daily[-2]["adj_close"] - 1) * 100))
    for item in panel["technical"]:
        item.update(source="tiingo", source_version="tiingo-eod-daily", collected_at=received, revision=digest)
    decisions = None
    if brk_ai_inputs.active(symbol, day):
        decisions = brk_ai_inputs.resolve(data / "runtime.sqlite", day, now)
        if decisions[brk_ai_inputs.PB]["outcome"] != "used":
            raise ValueError(decisions[brk_ai_inputs.PB]["reason"])
    return build_snapshot(panel, day, now, brk_decisions=decisions)


def valuation(data, directory, day, bars, submissions):
    if str(submissions.get("cik")).lstrip("0") != "1067983" or "BRK-B" not in submissions.get("tickers", []):
        raise ValueError("sec_identity")
    # Published snapshot retains the verified historical filings, even if today's Yahoo run is late.
    source = data / "brkb-x-cal-observation.sqlite"
    result = rows(source, """select json_extract(s.payload,'$.series.financials.reports') from score_records r
        join score_snapshots s on r.snapshot_id=s.id where r.symbol='BRK-B' and r.record_kind='original'
        and r.date<=? order by r.date desc limit 1""", (day,))
    history = json.loads(result[0][0])
    start = _years_before(day, 10)
    floor = (date.fromisoformat(start) - timedelta(days=180)).isoformat()
    filings = {}
    fields = ("accession", "filed", "form", "report_date", "url")
    for r in history:
        if floor <= r["filed"] <= day:
            if not _verified_filing_cache(r, {k: r[k] for k in fields}):
                raise ValueError("sec_historical_evidence")
            filings[r["accession"]] = r
    recent = submissions["filings"]["recent"]
    if not filings or not min(recent["filingDate"]) <= max(r["filed"] for r in filings.values()):
        raise ValueError("sec_listing_gap")
    cache = directory / "sec-filings"
    cache.mkdir(exist_ok=True)
    for i, form in enumerate(recent["form"]):
        filed = recent["filingDate"][i]
        if form not in ("10-Q", "10-K", "10-Q/A", "10-K/A") or not floor <= filed <= day:
            continue
        accession = recent["accessionNumber"][i]
        url = ("https://www.sec.gov/Archives/edgar/data/1067983/" + accession.replace("-", "")
               + "/" + recent["primaryDocument"][i])
        meta = dict(accession=accession, filed=filed, form=form, report_date=recent["reportDate"][i], url=url)
        if accession not in filings or not _verified_filing_cache(filings[accession], meta):
            filings[accession] = _cached_berkshire_filing(cache, meta)
    timeline = sorted(filings.values(), key=lambda r: (r["effective_date"], r["report_date"], r["accession"]))
    days = [d for d in sessions(start, day) if d > start]
    values = []
    for d in days:
        active = max((r for r in timeline if r["effective_date"] <= d), key=lambda r: (r["report_date"], r["filed"], r["accession"]))
        if (date.fromisoformat(d) - date.fromisoformat(active["report_date"])).days > 180:
            raise ValueError("stale_filing")
        values.append(bars[d]["close"] / active["book_value_per_b_share"])
    return dict(state="verified", pb=values[-1], percentile_le=100 * sum(v <= values[-1] for v in values) / len(values),
                first_session=days[0], sessions=len(values), accession=active["accession"], filed=active["filed"],
                effective=active["effective_date"], bvps=active["book_value_per_b_share"], filing_sha256=active["raw_sha256"])

"""Read-only delivery audit for US close data, original scores, and Yahoo transport attempts."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.market_clock import session_close_at, sessions  # noqa: E402

BEIJING = ZoneInfo("Asia/Shanghai")
SYMBOLS = ("QQQM", "BRK-B")


def rows(path, statement, args=()):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(statement, args).fetchall()


def earlier(left, right):
    stamps = [v for v in (left, right) if v]
    return min(stamps, key=datetime.fromisoformat) if stamps else None


def brief_rows(primary, since, until):
    """Use scores frozen in an accepted US daily. Older briefs carried research only."""
    result = {}
    notice = Path(str(primary) + ".notifications.sqlite")
    for payload, in rows(notice, """SELECT payload FROM messages WHERE status='accepted'
            AND day BETWEEN ? AND ? AND coalesce(json_extract(payload,'$.kind'),'daily')='daily'
            ORDER BY rowid""", (since, (date.fromisoformat(until) + timedelta(days=2)).isoformat())):
        message = json.loads(payload)
        for batch in message.get("batches", []):
            day = batch.get("session")
            if batch.get("market") != "US" or not day or not since <= day <= until:
                continue
            packet = batch.get("evidence", {})
            for kind, key in (("research", "scores"), ("ai", "ai_scores")):
                for score in packet.get(key, ()):
                    if score.get("symbol") in SYMBOLS and score.get("target", day) == day:
                        result.setdefault((score["symbol"], day, kind), []).append(
                            (message.get("score_brief_as_of") or packet.get("checked_at"), score))
    return result


def research_evidence(path, symbol, since, until):
    # observed_at is assigned before save_score commits. A successful matching run
    # finishes after that commit. Match its record ID through the attempt in that run.
    tables = {r[0] for r in rows(path, "SELECT name FROM sqlite_schema WHERE type='table'")}
    if "score_records" not in tables:
        return []
    if not {"runs", "score_attempts"} <= tables:
        return rows(path, """SELECT date,id,observed_at,NULL FROM score_records
            WHERE symbol=? AND record_kind='original' AND date BETWEEN ? AND ?""", (symbol, since, until))
    return rows(path, """SELECT DISTINCT s.date,s.id,s.observed_at,r.finished_at FROM score_records s
        LEFT JOIN score_attempts a ON a.target=s.date AND a.status='complete'
            AND json_extract(a.payload,'$.record_id')=s.id
        LEFT JOIN runs r ON r.target=s.date AND r.status='complete'
            AND r.mode IN (CASE WHEN s.symbol='QQQM' THEN 'score-scheduled' ELSE s.model_version||'-scheduled' END,
                           CASE WHEN s.symbol='QQQM' THEN 'score-manual' ELSE s.model_version||'-manual' END)
            AND julianday(a.attempted_at) BETWEEN julianday(r.started_at) AND julianday(r.finished_at)
        WHERE s.symbol=? AND s.record_kind='original' AND s.date BETWEEN ? AND ?""", (symbol, since, until))


def research_deadline(records, briefs, cutoff):
    upper = lower = None
    ids = {r[0] for r in records}
    for _, observed, finished in records:
        lower, upper = earlier(lower, observed), earlier(upper, finished)
    missing_at_or_after = False
    for frozen, score in briefs:
        if frozen and score.get("status") == "current" and score.get("record_id") in ids:
            upper = earlier(upper, frozen)
        if frozen and score.get("status") == "missing" and datetime.fromisoformat(frozen) >= cutoff:
            missing_at_or_after = True
    if upper and datetime.fromisoformat(upper) <= cutoff:
        return True, upper
    if not lower or datetime.fromisoformat(lower) > cutoff or missing_at_or_after:
        return False, upper
    # The capture predates the deadline but its first durable proof follows it.
    return None, upper


def frozen_futu_prices(ai_db, since, until):
    """An immutable consumer snapshot can verify a historical display even after a register changes."""
    observed = {}
    for symbol, day, enqueued, captured in rows(ai_db, """SELECT symbol,session,enqueued_at,
        json_extract(snapshot,'$.quote.collected_at') FROM judgments
        WHERE symbol IN ('QQQM','BRK-B') AND session BETWEEN ? AND ? AND json_valid(snapshot)
        AND json_extract(snapshot,'$.symbol')=symbol AND json_extract(snapshot,'$.session')=session
        AND json_extract(snapshot,'$.market')='US' AND json_extract(snapshot,'$.currency')='USD'
        AND json_extract(snapshot,'$.quote.date')=session AND json_extract(snapshot,'$.quote.source')='futu'
        AND json_extract(snapshot,'$.quote.source_version')='futu-webapi-us-daily-v1'
        AND length(json_extract(snapshot,'$.quote.revision'))=64
        AND json_type(snapshot,'$.quote.close') IN ('real','integer') AND json_extract(snapshot,'$.quote.close')>0
        """, (since, until)):
        if captured and session_close_at(day, "US") <= datetime.fromisoformat(captured) <= datetime.fromisoformat(enqueued):
            observed[(symbol, day)] = earlier(observed.get((symbol, day)), enqueued)
    return observed


def fallback_price(primary, symbol, day, cutoff):
    """Recover a qualified private dashboard close only if its public projection really selects it."""
    directory = primary.parent / "futu-morning-samples"
    files = [directory / "quotes" / symbol / (day + ".json"), directory / (symbol + ".json")]
    if not any(path.is_file() for path in files):
        return None
    from investment_assistant import futu_quote_fallback as fallback
    if not fallback.admitted(symbol, cutoff, directory):
        return None
    table, condition = (("publications", "1") if symbol == "QQQM" else
                        ("dashboard_publications", "key='price:BRK-B'"))
    latest = rows(primary, f"""SELECT published_at,json_extract(payload,'$.source'),
        json_extract(payload,'$.rows[#-1].date'),json_extract(payload,'$.revision_assessment.blocked')
        FROM {table} WHERE {condition} AND julianday(published_at)<=julianday(?) ORDER BY id DESC LIMIT 1""",
        (cutoff.isoformat(),))
    if not latest:
        return None
    stamp, source, last, blocked = latest[0]
    asset = {"symbol": symbol, "market_timing": {"expected_session": day}, "data_status": "revision_blocked" if blocked else "stale",
             "quote": {"date": last, "source": source}}
    fallback.apply_quote(asset, cutoff, primary.parent)
    if asset["quote"].get("source") != "futu":
        return None
    rule = json.loads(fallback.REGISTER.read_text())["assets"][symbol][fallback.PURPOSE]
    for path in files:
        try:
            receipt = json.loads(path.read_text())
            if (receipt.get("state") == "observed" and receipt.get("session") == day
                    and receipt["capture"]["raw_sha256"] == asset["quote"]["revision"]
                    and datetime.fromisoformat(receipt["completed_at"]) <= cutoff):
                return max((stamp, rule["effective_at"], receipt["completed_at"]), key=datetime.fromisoformat)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue
    return None


def request_events(directory, since, audit):
    """Apply dated, append-only exclusions to the exact original line bytes; never edit the journal."""
    pattern = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl(?:\.corrections)?")
    dates = {match[1] for path in directory.glob("*.jsonl*") if (match := pattern.fullmatch(path.name))}
    for day in sorted(day for day in dates if day >= since):
        journal = directory / (day + ".jsonl")
        receipt = directory / (day + ".jsonl.corrections")
        exclusions = {}
        if receipt.is_file():
            audit[day] = entries = []
            with receipt.open("rb") as stream:
                for position, raw in enumerate(stream, 1):
                    entry = {"receipt_line": position, "receipt_sha256": hashlib.sha256(raw).hexdigest(),
                             "status": "invalid"}
                    entries.append(entry)
                    try:
                        item = json.loads(raw)
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if not isinstance(item, dict):
                        continue
                    number, digest, reason = (item.get(k) for k in ("line_number", "line_sha256", "reason"))
                    if (type(item.get("version")) is not int or item["version"] != 1
                            or item.get("action") != "exclude" or item.get("journal_date") != day
                            or type(number) is not int or number < 1 or not isinstance(digest, str)
                            or not re.fullmatch("[0-9a-f]{64}", digest) or not isinstance(reason, str) or not reason.strip()):
                        continue
                    entry.update(line_number=number, line_sha256=digest, reason=reason, status="unmatched")
                    key = (number, digest)
                    if key in exclusions:
                        entry.update(status="duplicate", original_receipt_line=exclusions[key]["receipt_line"])
                    else:
                        exclusions[key] = entry
        if not journal.is_file():
            continue
        with journal.open("rb") as stream:
            for number, raw in enumerate(stream, 1):
                if exclusions:
                    entry = exclusions.get((number, hashlib.sha256(raw).hexdigest()))
                    if entry is not None:
                        entry["status"] = "excluded"
                        continue
                yield json.loads(raw)


def report(primary, since, until, now):
    days = sessions(since, until)
    directory = primary.parent
    score_times = {symbol: {} for symbol in SYMBOLS}
    prices = {symbol: {} for symbol in SYMBOLS}
    ai = {symbol: {} for symbol in SYMBOLS}
    requests = {}
    http_details = {}
    policy_details = {}
    transport_counts = Counter()
    confirmed_limits = {}
    source_recovery = {}
    first_failure = {}
    recovered = {}
    ai_tracked = set()
    frozen_quotes = frozen_futu_prices(Path(str(primary) + ".ai-observations.sqlite"), since, until)
    briefs = brief_rows(primary, since, until)
    routes = {
        Path(r[0])
        for r in rows(
            primary,
            """SELECT path FROM observation_model_history WHERE symbol='BRK-B'
        UNION SELECT path FROM observation_models WHERE symbol='BRK-B'""",
        )
    }
    for symbol, files in (("QQQM", [primary]), ("BRK-B", routes)):
        for path in files:
            for day, identity, observed, finished in research_evidence(path, symbol, since, until):
                score_times[symbol].setdefault(day, []).append((identity, observed, finished))
    for symbol, table, condition in (
        ("QQQM", "publications", "1"),
        ("BRK-B", "dashboard_publications", "key='price:BRK-B'"),
    ):
        statement = f"""SELECT json_extract(payload,'$.rows[#-1].date') AS session,min(published_at)
            FROM {table} WHERE {condition} AND published_at>=? AND session BETWEEN ? AND ?
            AND coalesce(json_extract(payload,'$.revision_assessment.blocked'),0)=0
            AND coalesce(json_extract(payload,'$.coverage.complete'),1)=1 GROUP BY session"""
        prices[symbol].update(rows(primary, statement, (since, since, until)))
    for symbol, day, state, stamp, res in rows(
        Path(str(primary) + ".ai-observations.sqlite"),
        """SELECT symbol,session,state,generated_at,result FROM judgments WHERE session BETWEEN ? AND ?
            AND symbol IN ('QQQM','BRK-B')""",
        (since, until),
    ):
        ai_tracked.add((symbol, day))
        if state == "saved" and stamp and json.loads(res).get("score") is not None:
            ai[symbol][day] = stamp
    journal = directory / "provider-state" / "request-counts"
    coverage = journal / "started-at"
    start_time = datetime.fromisoformat(coverage.read_text().strip()) if coverage.exists() else None
    corrections = {}
    for event in request_events(journal, since, corrections):
        stamp = datetime.fromisoformat(event["at"])
        if stamp > now:
            continue
        hops = event.get("redirect_hops", 0)
        if event["kind"] == "http" and since <= stamp.date().isoformat() <= (
                date.fromisoformat(until) + timedelta(days=1)).isoformat():
            transport_counts[(event.get("purpose", "legacy"), event["phase"], event["status"])] += 1
            if hops:
                transport_counts[(event.get("purpose", "legacy"), "redirect", None)] += hops
        if event["symbol"] not in SYMBOLS or event["target"] not in days or event.get("purpose") == "static_research":
            continue
        count = requests.setdefault((event["symbol"], event["target"]), Counter())
        count[event["kind"]] += 1
        pair = (event["symbol"], event["target"])
        if event["kind"] == "http":
            detail = http_details.setdefault(pair, Counter())
            detail[(event["phase"], event["status"])] += 1
            if hops:
                detail[("redirect", None)] += hops
                count["http"] += hops
            if event["status"] == 429:
                confirmed_limits.setdefault(pair, stamp)
        if pair in confirmed_limits and event["kind"] == "valid_close" and event.get("complete") is True:
            source_recovery.setdefault(pair, (stamp - confirmed_limits[pair]).total_seconds())
        policy = policy_details.setdefault(pair, {"failures": Counter(), "last_wait_until": None})
        if event["kind"] == "http":
            status = event.get("status")
            if status in (401, 403, 429) or status is None or status >= 400:
                policy["failures"]["http_" + str(status) if status is not None else "transport"] += 1
        elif event["kind"] == "rate_limit":
            if event.get("evidence") != "http_429":
                policy["failures"][event.get("evidence") or "unspecified_limit"] += 1
            policy["last_wait_until"] = event.get("retry_at")
        elif event["kind"] == "missing_close":
            policy["failures"]["missing_close"] += 1
        if event["kind"] in {"rate_limit", "missing_close"}:
            first_failure.setdefault(pair, stamp)
        if pair in first_failure and event["kind"] in {"valid_close", "reuse"}:
            recovered.setdefault(pair, max(0, (stamp - first_failure[pair]).total_seconds()))
    output = {}
    for symbol in SYMBOLS:
        records = []
        for day in days:
            target = date.fromisoformat(day)
            cutoff = datetime.combine(target + timedelta(days=1), time(9), BEIJING)
            if cutoff > now:
                continue
            on_time, proof = research_deadline(score_times[symbol].get(day, []),
                                               briefs.get((symbol, day, "research"), ()), cutoff)
            native = prices[symbol].get(day)
            alternate = frozen_quotes.get((symbol, day))
            if not native or datetime.fromisoformat(native) > cutoff:
                alternate = earlier(alternate, fallback_price(primary, symbol, day, cutoff))
            ai_rows = briefs.get((symbol, day, "ai"), ())
            first_ai = ai[symbol].get(day)
            for frozen, score in ai_rows:
                if frozen and score.get("status") == "current" and score.get("score") in (3, 5, 7):
                    first_ai = earlier(first_ai, score.get("observed_at") or frozen)
            first = [earlier(native, alternate), proof, first_ai]
            count = requests.get((symbol, day), Counter())
            # Include totals only for sessions observed from before their regular market close.
            covered = start_time is not None and start_time <= session_close_at(day, "US")
            observed = [bool(t and datetime.fromisoformat(t) <= cutoff) for t in first]
            observed[1] = on_time
            if not first_ai and (symbol, day) not in ai_tracked and not any(score.get("status") == "missing" and frozen
                    and datetime.fromisoformat(frozen) >= cutoff for frozen, score in ai_rows):
                observed[2] = None
            records.append(
                dict(
                    session=day,
                    deadline=cutoff.isoformat(),
                    before_0900=dict(
                        zip(
                            ("price", "research", "ai"),
                            observed,
                            strict=True,
                        )
                    ),
                    price_source="futu" if alternate and first[0] == alternate else "yfinance" if native else None,
                    first_published=dict(zip(("price", "research", "ai"), first, strict=True)),
                    research_minutes_after_deadline=round(
                        max(0, (datetime.fromisoformat(first[1]) - cutoff).total_seconds()) / 60, 1
                    )
                    if first[1] and on_time is not None
                    else None,
                    yahoo_requests=dict(count) if covered else None,
                    observed_yahoo_events_from_enable=dict(count),
                    observed_http=[dict(phase=phase, status=status, requests=n)
                                   for (phase,status),n in http_details.get((symbol,day), {}).items()],
                    failures=dict(policy_details.get((symbol, day), {}).get("failures", {})),
                    first_429_to_complete_fetch_seconds=source_recovery.get((symbol, day)),
                    last_limit_retry_at=policy_details.get((symbol, day), {}).get("last_wait_until"),
                    first_price_recovery_seconds=recovered.get((symbol, day)),
                )
            )
        covered_records = [row["yahoo_requests"] for row in records if row["yahoo_requests"] is not None]
        totals = sum((Counter(row) for row in covered_records), Counter())
        valid_sessions = sum(bool(row.get("valid_close") or row.get("reuse")) for row in covered_records)
        output[symbol] = dict(
            transport=dict(fully_measured_sessions=len(covered_records), sessions_with_valid_close=valid_sessions,
                           physical_requests=totals["http"], reuses=totals["reuse"], limit_batches=totals["rate_limit"],
                           requests_per_valid_session=round(totals["http"]/valid_sessions, 2) if valid_sessions else None),
            sessions=len(records),
            available_by_0900={
                key: dict(
                    available=sum(row["before_0900"][key] is True for row in records),
                    observed=sum(row["before_0900"][key] is not None for row in records),
                )
                for key in ("price", "research", "ai")
            },
            daily=records,
        )
    return dict(as_of=now.isoformat(), http_measurement_start=start_time and start_time.isoformat(), assets=output,
                request_journal_corrections=corrections,
                observed_transport_by_utc_date=[dict(purpose=p, phase=k, status=status, requests=n)
                    for (p,k,status),n in transport_counts.items()],
                research_time_basis="First verified visibility from a matching completed run or delivered brief. "
                                    "Publication time and delay are upper bounds. A capture that crosses the "
                                    "deadline without decisive evidence is unobserved.",
                price_time_basis="Yahoo publication, archived Futu quote in a committed blind snapshot, or a verified "
                                 "dashboard Futu receipt under the per-symbol admission effective by the deadline.",
                ai_coverage_basis="An actual judgment or explicit score row from an accepted brief. "
                                  "An absent AI history alone cannot establish monitoring.")


def policy_window(primary, now):
    marker = primary.parent / "provider-state/request-counts/policy-v2-started-at"
    if not marker.exists():
        return {"status": "awaiting_worker", "required_sessions": 20}
    started = datetime.fromisoformat(marker.read_text().strip())
    first = started.astimezone(ZoneInfo("America/New_York")).date()
    candidates = sessions(first.isoformat(), (first + timedelta(days=60)).isoformat())
    window = [day for day in candidates if session_close_at(day, "US") >= started][:20]
    due = [day for day in window if datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(9), BEIJING) <= now]
    result = dict(status="complete" if len(due) == 20 else "observing", started_at=started.isoformat(),
                  required_sessions=20, elapsed_sessions=len(due), first_session=window[0], last_session=window[-1],
                  baseline_research={"first_session": "2026-10-26", "last_session": "2026-11-20",
                                     "QQQM": {"available": 15, "observed": 20},
                                     "BRK-B": {"available": 10, "observed": 20}})
    if due:
        result["delivery"] = report(primary, due[0], due[-1], now)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data/runtime.sqlite")
    interval = parser.add_mutually_exclusive_group(required=True)
    interval.add_argument("--since", type=date.fromisoformat)
    interval.add_argument("--policy-window", action="store_true", help="Observe the first 20 US closes after rollout")
    parser.add_argument("--until", type=date.fromisoformat, default=datetime.now(BEIJING).date())
    args = parser.parse_args()
    print(
        json.dumps(
            policy_window(args.db, datetime.now(UTC)) if args.policy_window else
            report(args.db, args.since.isoformat(), args.until.isoformat(), datetime.now(UTC)),
            indent=2,
            ensure_ascii=False,
        )
    )

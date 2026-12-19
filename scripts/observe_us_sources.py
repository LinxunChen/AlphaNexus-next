"""Bounded prospective Tiingo EOD observation, independent of the scoring worker."""
# ruff: noqa: E402 -- allow direct invocation from the project checkout.
import argparse
import fcntl
import gzip
import hashlib
import io
import json
import os
import plistlib
import pwd
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from tiingo_observation_checks import (
    EXCHANGES,
    SEC,
    STARTS,
    published_checks,
    shadow_ai,
    shadow_score,
    validate_prices,
    valuation,
    venue_status,
)

from investment_assistant.credential_store import KeychainGrant
from investment_assistant.futu_quote_fallback import deadline_for, official_endpoint
from investment_assistant.market_clock import session_close_at, sessions, timing
from investment_assistant.source_errors import SourceReadError
from investment_assistant.yahoo_cooldown import retry_after_deadline

DATA = (ROOT / "data/runtime.sqlite").resolve().parent
OUT = DATA / "local-artifacts/tiingo-eod-observation"
BJ = ZoneInfo("Asia/Shanghai")
NY = ZoneInfo("America/New_York")
SLOTS = ((6, 35), (7, 35), (8, 20), (8, 50), (9, 15), (12, 15), (18, 15))
LABEL = f"com.{pwd.getpwuid(os.getuid()).pw_name}.alphanexus-next.tiingo-observation"
BASE = "https://api.tiingo.com/tiingo/daily/"
SIZE = 12_000_000


class Token(KeychainGrant):
    service = "org.alphanexus-next.tiingo.eod"
    account = "parallel-observation"
    fields = ("token",)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def clock():
    return datetime.now(UTC)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    temp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def make_plan(now):
    local = now.astimezone(NY).date()
    days = sessions(local.isoformat(), (local + timedelta(days=55)).isoformat())
    dates = [d for d in days if session_close_at(d, "US") > now][:20]
    if len(dates) != 20:
        raise ValueError("calendar does not cover twenty sessions")
    return dict(enrolled=now.isoformat(), sessions=dates, deadline_timezone="Asia/Shanghai", deadline="09:00",
                pilot=timing(now)["closed_session"], schedule_bj=[f"{h:02d}:{m:02d}" for h, m in SLOTS],
                production_promotion="manual_review_only")


def phase(day, now):
    age = (now.astimezone(BJ).date() - date.fromisoformat(day)).days
    if now < session_close_at(day, "US") or not 1 <= age <= 4:
        return None
    local = now.astimezone(BJ)
    due = [(h, m) for h, m in SLOTS if (h, m) <= (local.hour, local.minute)]
    if not due:
        return None
    h, m = due[-1]
    if age == 1:
        return f"{h:02d}{m:02d}"
    return f"followup-{age}" if h >= 12 else None


def archive(folder, raw):
    digest = hashlib.sha256(raw).hexdigest()
    path = folder / "objects" / (digest + ".gz")
    if not path.exists():
        path.parent.mkdir(exist_ok=True, parents=True)
        temp = path.with_suffix(".tmp")
        temp.write_bytes(gzip.compress(raw, compresslevel=4, mtime=0))
        temp.replace(path)
    return digest


def body(folder, receipt):
    raw = gzip.decompress((folder / "objects" / (receipt["sha256"] + ".gz")).read_bytes())
    if hashlib.sha256(raw).hexdigest() != receipt["sha256"]:
        raise ValueError("archive_integrity")
    return json.loads(raw)


def fetch(folder, path, url, token=None):
    if path.exists():
        return read(path)
    start = clock()
    receipt = dict(url=url, started=start.isoformat(), state="interrupted")
    write(path, receipt)
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if token is not None:
        if not url.startswith(BASE):
            raise ValueError("credential_host")
        headers["Authorization"] = "Token " + token
    if url == SEC:
        headers["User-Agent"] = os.getenv("SEC_USER_AGENT") or "AlphaNexus research contact@example.com"
    try:
        request = Request(url, headers=headers)
        try:
            stream = build_opener(NoRedirect()).open(request, timeout=20)
        except HTTPError as exc:
            stream = exc
        with stream:
            receipt["http"] = stream.status
            if stream.status == 200:
                raw = stream.read(SIZE + 1)
                if len(raw) > SIZE:
                    raise ValueError("size")
                if stream.headers.get("Content-Encoding", "").lower() == "gzip":
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as incoming:
                        raw = incoming.read(SIZE + 1)
                if len(raw) > SIZE:
                    raise ValueError("size")
                json.loads(raw)
                receipt.update(state="received", sha256=archive(folder, raw))
            else:
                receipt["state"] = {429: "rate_limit", 401: "authentication", 403: "permission"}.get(stream.status, "http_error")
                if token and stream.status in (401, 403, 429):
                    now = clock()
                    until = retry_after_deadline(stream, now) or now + timedelta(hours=1 if stream.status == 429 else 6)
                    write(folder / "provider-wait.json", dict(until=until.isoformat(), http=stream.status))
    except Exception as exc:
        receipt.update(state="transport_or_decode_error", error=type(exc).__name__)
    receipt["received"] = clock().isoformat()
    write(path, receipt)
    return receipt


def needs_quote(section, slot):
    path = section / slot / "quote.json"
    if path.exists() and read(path)["state"] != "credential_unavailable":
        return False
    if slot in ("0635", "0735", "0820", "0850", "followup-3", "followup-4"):
        return not any(read(p)["state"] == "valid" for p in section.glob("*/quote.json"))
    return True


def quote(folder, day, symbol, section, slot, token):
    # Preserve the first early success and sample the correction window and D+2 independently.
    if not needs_quote(section, slot):
        return
    path = section / slot / "quote.json"
    if path.exists() and not (path.parent / "credential-failure.json").exists():
        write(path.parent / "credential-failure.json", read(path))
    wait = folder / "provider-wait.json"
    if wait.exists() and datetime.fromisoformat(read(wait)["until"]) > clock():
        write(path, dict(state="provider_cooldown", detail=read(wait), checked=clock().isoformat()))
        return
    if not token:
        write(path, dict(state="credential_unavailable", checked=clock().isoformat()))
        return
    base = BASE + symbol
    identity = folder / "identity" / (symbol + ".json")
    if not identity.exists():
        meta = fetch(folder, section / slot / "identity-request.json", base, token)
        if meta["state"] != "received":
            write(path, dict(state="identity_unavailable", detail=meta))
            return
        value = body(folder, meta)
        if value.get("ticker") != symbol or value.get("exchangeCode") != EXCHANGES[symbol] or value.get("startDate") != STARTS[symbol]:
            write(path, dict(state="identity_mismatch", detail=meta))
            return
        write(identity, meta)
    url = base + "/prices?startDate=" + STARTS[symbol] + "&endDate=" + day + "&resampleFreq=daily"
    receipt = fetch(folder, section / slot / "prices-request.json", url, token)
    if receipt["state"] == "received":
        try:
            bars = validate_prices(symbol, day, body(folder, receipt))
            receipt = dict(receipt, state="valid", target=bars[day], sessions=len(bars),
                           validated=clock().isoformat(), identity_sha256=read(identity)["sha256"])
        except (KeyError, ValueError, TypeError, IndexError) as exc:
            receipt = dict(receipt, state="invalid_prices", reason=str(exc)[:100])
    write(path, receipt)


def shadow_consumers(folder, day, symbol, section, slot, bars, receipt):
    """Timestamp completed work; an after-the-fact rerun cannot create morning evidence."""
    now = clock()
    day_one = now.astimezone(BJ).date() == date.fromisoformat(day) + timedelta(days=1)
    if not day_one:
        return
    market = timing(now)
    in_window = market["eligible"] and market["expected_session"] == day and now.astimezone(NY).date().isoformat() == day
    pilot = day == read(folder / "plan.json")["pilot"]
    for name in ("ai-snapshot", "research"):
        successes = [read(p) for p in section.glob("*/shadow-" + name + ".json")]
        if any(v.get("state") == "ready" for v in successes):
            continue
        dst = section / slot / ("shadow-" + name + ".json")
        if dst.exists() or (name == "ai-snapshot" and not (in_window or pilot)):
            continue
        checked = dict(state="interrupted", started=clock().isoformat(), quote_sha256=receipt["sha256"])
        write(dst, checked)
        try:
            if name == "ai-snapshot":
                packet = shadow_ai(DATA, symbol, day, bars, receipt["received"], receipt["sha256"], clock())
                checked.update(in_capture_window=in_window, metric_count=len(packet["metrics"]),
                               available_metrics=sum(v.get("value") is not None for v in packet["metrics"]))
            else:
                value, packet = shadow_score(DATA, section / slot / "nonprice-inputs", symbol, day, bars)
                checked.update(value)
            raw = json.dumps(packet, allow_nan=False, separators=(",", ":")).encode()
            checked.update(state="ready", input_sha256=archive(folder, raw))
        except Exception as exc:
            checked.update(state="input_or_calculation_error", error=type(exc).__name__)
            detail = getattr(exc, "evidence", {})
            checked["source_error"] = detail.get("classification") or detail.get("code")
        checked["finished"] = clock().isoformat()
        write(dst, checked)


def checks(folder, day, symbol, section, slot):
    good = [r for p in section.glob("*/quote.json") if (r := read(p)).get("state") == "valid"]
    receipt = max(good, key=lambda v: v["received"]) if good else None
    bars = validate_prices(symbol, day, body(folder, receipt)) if receipt else None
    path = section / slot
    if receipt:
        shadow_consumers(folder, day, symbol, section, slot, bars, receipt)
    compare = dict(quote_sha256=receipt["sha256"] if receipt else None)
    try:
        compare.update(published_checks(DATA, symbol, day, bars))
    except Exception as exc:
        compare["comparison_error"] = type(exc).__name__
    compare["checked"] = clock().isoformat()
    if not (path / "comparison.json").exists():
        write(path / "comparison.json", compare)
    if not receipt or slot in ("0635", "0735", "0820", "0850"):
        return
    venue = fetch(folder, path / "exchange-request.json", official_endpoint(symbol, day))
    state = venue["state"]
    if state == "received":
        try:
            state = venue_status(symbol, day, bars[day], body(folder, venue))
        except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
            state = "venue_schema_unverified"
    write(path / "venue.json", dict(state=state, source=venue, quote_sha256=receipt["sha256"]))
    if symbol == "BRK-B":
        filing = fetch(folder, path / "sec-request.json", SEC)
        value = dict(state=filing["state"])
        if filing["state"] == "received":
            try:
                value = valuation(DATA, folder, day, bars, body(folder, filing))
            except Exception as exc:
                value = dict(state="valuation_unverified", error=type(exc).__name__)
        write(path / "valuation.json", dict(value, quote_sha256=receipt["sha256"], sec=filing))


def summarize(folder, plan, now):
    report = dict(as_of=now.isoformat(), sessions=plan["sessions"], pilot={}, assets={}, promotion="manual_review_only")
    for symbol in STARTS:
        daily = {}
        for day in [plan["pilot"], *plan["sessions"]]:
            section = folder / day / symbol
            events = [read(p) for p in section.glob("*/quote.json")]
            good = sorted((e for e in events if e["state"] == "valid"), key=lambda e: e["received"])
            cutoff = deadline_for(day)
            state = "pending" if now <= cutoff else ("unavailable" if events else "not_observed")
            item = dict(state=state, attempts=len(events))
            if good:
                when = datetime.fromisoformat(good[0]["validated"])
                item.update(state="on_time" if when <= cutoff else "late", first_received=good[0]["received"],
                            first_validated=good[0]["validated"], close=good[-1]["target"]["close"],
                            changed_fields=sorted({k for a, b in zip(good, good[1:], strict=False)
                                                   for k in a["target"] if a["target"][k] != b["target"][k]}),
                            distinct_history_responses=len({r["sha256"] for r in good}))
                item["revisions"] = []
                for previous, current in zip(good, good[1:], strict=False):
                    delta = {k: [previous["target"][k], v] for k, v in current["target"].items()
                             if previous["target"][k] != v}
                    if delta:
                        item["revisions"].append(dict(observed_at=current["received"], changes=delta))
            item["checks"] = [dict(slot=p.parent.name, state=r["state"], http=r.get("http"),
                                   observed_at=r.get("received") or r.get("checked") or r.get("started"),
                                   reason=r.get("reason"), sha256=r.get("sha256"))
                              for p in sorted(section.glob("*/quote.json")) if (r := read(p))]
            for kind in ("ai-snapshot", "research"):
                receipts = [read(p) for p in section.glob("*/shadow-" + kind + ".json")]
                ready = sorted((r for r in receipts if r["state"] == "ready"), key=lambda r: r["finished"])
                if ready:
                    item["shadow_" + kind.replace("-", "_")] = dict(ready[0], by_0900=datetime.fromisoformat(ready[0]["finished"]) <= cutoff)
                elif receipts:
                    item["shadow_" + kind.replace("-", "_")] = max(receipts, key=lambda r: r["started"])
            for name in ("comparison", "venue", "valuation"):
                results = [read(p) for p in section.glob("*/" + name + ".json")]
                if results:
                    if name == "comparison":
                        item[name] = max(results, key=lambda v: v["checked"])
                        item["research_ever_discrepant"] = any(v.get("research_score", {}).get("state") == "discrepancy" for v in results)
                        item["production_quote_ever_discrepant"] = any(v.get("production_quote", {}).get("state") == "discrepancy" for v in results)
                    else:
                        key = "source" if name == "venue" else "sec"
                        item[name] = max(results, key=lambda v: v[key]["started"])
                        if name == "venue":
                            item["venue_ever_matched"] = any(r["state"] == "matched" for r in results)
                            item["venue_ever_discrepant"] = any(r["state"] == "discrepancy" for r in results)
            candidate = item.get("shadow_research", {})
            published = item.get("comparison", {}).get("research_score", {})
            if candidate.get("state") == "ready" and published.get("original") is not None:
                score, original = candidate["value"], published["original"]
                item["first_shadow_vs_original"] = dict(rounded_match=round(score, 2) == round(original, 2),
                                                         delta=score - original, shadow_finished=candidate["finished"],
                                                         original_visible=published.get("first_visible"))
            if day == plan["pilot"]:
                report["pilot"][symbol] = item
            else:
                daily[day] = item
        elapsed = [r for d, r in daily.items() if deadline_for(d) < now]
        report["assets"][symbol] = dict(on_time=sum(d["state"] == "on_time" for d in daily.values()),
                                        deadlines_elapsed=len(elapsed), daily=daily,
                                        shadow_research_by_0900=sum(r.get("shadow_research", {}).get("by_0900") is True for r in elapsed),
                                        shadow_snapshot_by_0900=sum(r.get("shadow_ai_snapshot", {}).get("by_0900") is True for r in elapsed),
                                        venue_matches=sum(bool(r.get("venue_ever_matched")) for r in elapsed))
    write(folder / "report.json", report)
    lines = ["# 美股早班行情验证", "",
             f"统计于北京时间 {now.astimezone(BJ):%Y-%m-%d %H:%M}。观察 {plan['sessions'][0]} 至 {plan['sessions'][-1]} 的 20 个美股交易日。",
             "每只标的分别记录北京时间次日 09:00 前完成日线校验、算出观察用研究分、生成观察用 AI 输入快照的次数。", "",
             "| 标的 | 已过截止时间 | 日线按时 | 研究分按时 | AI 快照按时 | 已与交易所对上 |",
             "|---|---:|---:|---:|---:|---:|"]
    for symbol, result in report["assets"].items():
        lines.append(f"| {symbol} | {result['deadlines_elapsed']} | {result['on_time']} | "
                     f"{result['shadow_research_by_0900']} | {result['shadow_snapshot_by_0900']} | {result['venue_matches']} |")
    lines.extend(["", f"单独试跑使用 {plan['pilot']} 行情。该日不计入上表。正式服务已切换 Tiingo；观察任务独立采集，交易所收盘价用于独立核对。",
                  "原始响应、取数时间、修订前后数值、正式评分和 AI 快照时间见[逐日明细](report.json)。", ""])
    target = folder / "progress.md"
    temp = target.with_suffix(".tmp")
    temp.write_text("\n".join(lines))
    temp.replace(target)
    return report


def run(folder, input_token=None, *, scheduled=False):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "collector.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        now = clock()
        plan_path = folder / "plan.json"
        if not plan_path.exists():
            write(plan_path, make_plan(now))
        plan = read(plan_path)
        work = []
        for day in [*reversed(plan["sessions"]), plan["pilot"]]:
            slot = phase(day, now)
            if slot:
                work.append((day, slot))
        if (now.astimezone(BJ).date() > date.fromisoformat(plan["sessions"][-1]) + timedelta(days=4)
                and (folder / "ended.json").exists()):
            return
        health = dict(invocation="launchd" if scheduled else "manual", pid=os.getpid(), started=now.isoformat())
        if work:
            commissioning = scheduled and now < session_close_at(plan["sessions"][0], "US") and any(
                not (folder / "launchd-readback" / (sym + ".json")).exists() for sym in STARTS)
            needs_auth = commissioning or any(needs_quote(folder / day / sym, slot) for day, slot in work for sym in STARTS)
            token = None
            health["credential"] = "no_new_authenticated_request_due"
            if needs_auth:
                try:
                    token = input_token or Token().load()["token"]
                    health["credential"] = "stdin" if input_token else "keychain_read"
                except (SourceReadError, RuntimeError) as exc:
                    health["credential"] = getattr(exc, "evidence", {}).get("credential_state", "unavailable")
            if commissioning and token:
                day = plan["pilot"]
                for symbol in STARTS:
                    proof = folder / "launchd-readback" / (symbol + ".json")
                    if not proof.exists() and not ((folder / "provider-wait.json").exists()
                            and datetime.fromisoformat(read(folder / "provider-wait.json")["until"]) > clock()):
                        received = fetch(folder, proof.with_name(symbol + "-request.json"),
                                         BASE + symbol + "/prices?startDate=" + day + "&endDate=" + day, token)
                        ok = False
                        if received["state"] == "received":
                            records = body(folder, received)
                            known = [read(p) for p in (folder / day / symbol).glob("*/quote.json")]
                            ok = isinstance(records, list) and len(records) == 1 and any(
                                r.get("state") == "valid" and r["target"] == records[0] for r in known)
                        write(proof, dict(verified_against_pilot=ok, request=received, pid=os.getpid()))
            # Acquire today's two prices first. Slow venue/SEC/comparison work follows both.
            for day, slot in work:
                for symbol in STARTS:
                    quote(folder, day, symbol, folder / day / symbol, slot, token)
            for day, slot in work:
                for symbol in STARTS:
                    checks(folder, day, symbol, folder / day / symbol, slot)
        summarize(folder, plan, clock())
        if now.astimezone(BJ).date() > date.fromisoformat(plan["sessions"][-1]) + timedelta(days=4):
            write(folder / "ended.json", dict(finished=clock().isoformat(), production_promotion="manual_review_only"))
        write(folder / "last-run.json", dict(health, finished=clock().isoformat()))


def install(token):
    if not token:
        raise SystemExit("token required via stdin")
    from manage_runtime import selected_release, service_python
    service_python(ROOT / ".venv")
    folder = Path.home() / "Library/LaunchAgents"
    plist = folder / (LABEL + ".plist")
    config = dict(Label=LABEL, WorkingDirectory=str(ROOT),
                  ProgramArguments=[str(ROOT / ".venv/bin/python"), str(Path(__file__).resolve()), "run", "--scheduled"],
                  RunAtLoad=True, StartCalendarInterval=[dict(Hour=h, Minute=m) for h, m in SLOTS],
                  StandardErrorPath=str(OUT / "agent-error.log"), ProcessType="Background")
    selected = selected_release(plist, LABEL, 'scripts/observe_us_sources.py', ['run', '--scheduled'])
    if selected is not None:
        config = selected
    if datetime.now().astimezone().utcoffset() != clock().astimezone(BJ).utcoffset():
        raise SystemExit("LaunchAgent schedule requires system time zone Asia/Shanghai")
    if plist.exists() and plistlib.loads(plist.read_bytes()) != config:
        raise SystemExit("existing LaunchAgent differs")
    grant = Token()
    try:
        saved = grant.load()["token"]
    except SourceReadError as exc:
        if exc.evidence.get("credential_state") != "not_found":
            raise
        grant.save({"token": token}, create_only=True)
        saved = grant.load()["token"]
    if saved != token:
        raise SystemExit("different Keychain item already exists")
    OUT.mkdir(exist_ok=True, parents=True)
    folder.mkdir(exist_ok=True, parents=True)
    if not plist.exists():
        with plist.open("xb") as handle:
            plistlib.dump(config, handle)
    domain = "gui/" + str(os.getuid())
    if subprocess.run(["launchctl", "print", domain + "/" + LABEL], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode != 0:
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    print("Independent observation agent installed", LABEL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "report", "install"))
    parser.add_argument("--token-stdin", action="store_true")
    parser.add_argument("--scheduled", action="store_true")
    parser.add_argument("--output", type=Path, default=OUT)
    args = parser.parse_args()
    token = sys.stdin.readline().strip() if args.token_stdin else None
    if args.token_stdin and (not token or not token.isascii() or not token.isalnum()):
        raise SystemExit("invalid token input")
    if args.command == "install":
        install(token)
    elif args.command == "run":
        run(args.output, token, scheduled=args.scheduled)
    else:
        report = read(args.output / "report.json")
        print(json.dumps(dict(as_of=report["as_of"], first=report["sessions"][0], last=report["sessions"][-1],
                              assets={s: {k: v for k, v in r.items() if k != "daily"} for s, r in report["assets"].items()})))


if __name__ == "__main__":
    main()

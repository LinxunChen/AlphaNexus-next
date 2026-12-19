"""Read-only acceptance for two completed business weeks and the first monthly handoff."""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from investment_assistant import research_cycle as cycle  # noqa: E402
from investment_assistant import research_ledger as l
from investment_assistant import weekly_watch
from investment_assistant.notification_store import state  # noqa: E402
from investment_assistant.pipeline import digest  # noqa: E402


def verified_handoff(db, result, expected, frozen, frozen_at):
    """An accepted partial report needs the exact, independently rechecked pre-plan supplement."""
    from investment_assistant import research_recovery

    if not frozen.get("verified"):
        return False
    if not frozen.get("supplement"):
        return bool(set(cycle.full_receipts(result, expected, accepted=True)).intersection(frozen["receipts"]))
    extra = research_recovery.recover(db, result, expected, frozen_at)
    return bool(
        extra
        and result["summaries"][0].get("state") == "accepted"
        and frozen["receipts"] == [extra["original"]]
        and cycle.fingerprint(extra) == frozen["supplement"]
    )


def check(home, db, now):
    if not (home / "enabled.json").is_file():
        return dict(status="not_enabled")
    start = datetime.fromisoformat(cycle.read(home / "enabled.json")["first"]).replace(tzinfo=l.LOCAL)
    if start.weekday() != 2:
        raise ValueError("首个观察周不是周三")
    month = start
    while month.day > 7:
        month += timedelta(days=7)
    result = {}
    panel_gaps = {}
    if not (home / "ledger.sqlite").exists():
        return dict(status="awaiting_first_run", first=start.date().isoformat())
    with l.ledger(home) as c:
        cycle.verify(c)
        for wed in sorted({start, start + timedelta(days=7), month}):
            day = wed.date().isoformat()
            plan = l.latest(c, "plan", day)
            if plan and not plan["rehearsal"]:
                missing = sorted(set(plan["assets"]) - set(plan["panels"]))
                if missing or plan.get("panel_errors"):
                    panel_gaps[day] = dict(received=len(plan["panels"]), missing=missing,
                                           errors=plan.get("panel_errors", {}))
            if now < wed + timedelta(days=3):
                result[day] = "waiting"
                continue
            run = l.latest(c, "run", day)
            ref = l.latest(c, "review", day)
            if (
                not run
                or not run.get("live")
                or not run.get("schedule")
                or run["schedule"]["automation"] != cycle.read(home / "schedule.json")["automation_id"]
                or run["state"] != "complete"
                or not plan
                or plan["rehearsal"]
                or not ref
                or l.latest(c, "gap", day)
                or not plan["quality"]["verified"]
                or not l.scheduled_at(day) - timedelta(minutes=15)
                <= datetime.fromisoformat(run["started"])
                <= l.scheduled_at(day) + timedelta(minutes=30)
            ):
                result[day] = "missing_or_interrupted"
                continue
            saved = cycle.read(cycle.checked(home, ref))
            tue = wed - timedelta(days=1) + timedelta(hours=10, minutes=30)
            quality = weekly_watch.inspect(db, db.parent / "codex-quality-reviews", now, due=tue)
            frozen_at = c.execute("SELECT at FROM latest WHERE category='plan' AND identity=?", (day,)).fetchone()[0]
            delivered = verified_handoff(
                db, quality, tue.date().isoformat(), plan["quality"], datetime.fromisoformat(frozen_at)
            )
            ok = (
                saved["plan"] == cycle.fingerprint(plan)
                and delivered
                and len(plan["panels"]) == 6
                and day not in panel_gaps
                and not saved.get("deferred")
            )
            result[day] = "verified" if ok else "review_evidence_gap"
        report = l.latest(c, "month", month.strftime("%Y-%m"))
        summary = "waiting"
        if report:
            raw = cycle.read(cycle.checked(home, report["file"]))
            following = (month + timedelta(days=6)).date().isoformat()
            if report["week"] != following or raw["summary"] != report["summary"]:
                raise ValueError("月报交接内容不符")
            if now >= month + timedelta(days=6, hours=15):
                evidence = weekly_watch.inspect(
                    db, db.parent / "codex-quality-reviews", now, due=month + timedelta(days=6, hours=10, minutes=30)
                )
                with state(db, readonly=True) as conn:
                    delivered = []
                    for row in evidence["summaries"]:
                        if row["state"] == "accepted" and row.get("verified_complete") and not evidence["errors"]:
                            data = json.loads(
                                conn.execute(
                                    "SELECT payload FROM messages WHERE id=?", (row["message_id"],)
                                ).fetchone()[0]
                            )
                            if (
                                report["summary"] in data["content"]
                                and digest([data["title"], data["content"]]) == data["render_sha256"]
                            ):
                                delivered.append(row["message_id"])
                    summary = "accepted" if len(delivered) == 1 else "delivery_gap"
        elif now >= month + timedelta(days=1):
            summary = "monthly_missing"
    ok = all(x == "verified" for x in result.values()) and summary == "accepted"
    return dict(status="receipts_verified" if ok else "incomplete", weeks=result, first_month=summary,
                panel_gaps=panel_gaps)


if __name__ == "__main__":
    print(json.dumps(check(cycle.HOME, cycle.DB, datetime.now(l.LOCAL)), ensure_ascii=False, indent=2))

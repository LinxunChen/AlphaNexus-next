"""Report the prospective five-day verification from natural runs. Read-only, never issues a qualification."""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from investment_assistant.a500_forward_review import cutoff_capture
from investment_assistant.a500_pb_cycle_sources import latest_policy
from investment_assistant.market_notifications import session_brief_time


def status(primary, now):
    rule = latest_policy()
    days = []
    for day in rule["sessions"]:
        cutoff = session_brief_time("CN", day)
        row = {"session": day, "deadline": cutoff.isoformat(), "state": "未到截止时间"}
        if now >= cutoff:
            proof = cutoff_capture(primary, {"target": day}, now)
            if proof and any(r.get("original_record_id") and r["policy"] == rule["schema"] for r in proof["arrivals"]):
                row.update(
                    state="已复算",
                    window=proof["covered_points"],
                    receipts=proof["arrivals"],
                    other_attempts=proof["other_attempts"],
                )
            else:
                row.update(state="截止前没有可复核的自然出分记录", other_attempts=(proof or {}).get("other_attempts", []))
        days.append(row)
    return dict(rule=rule["schema"], days=days, completed=sum(day["state"]=="已复算" for day in days),
                scoring="每次收件单独检查，合格即出分")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", required=True, type=Path)
    args = cli.parse_args()
    print(json.dumps(status(args.db.resolve(), datetime.now(UTC)), ensure_ascii=False, indent=2))

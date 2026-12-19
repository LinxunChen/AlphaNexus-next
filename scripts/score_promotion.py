"""Archive the user's approval and prepare a candidate under the current promotion standard."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.score_promotion_report import (  # noqa: E402
    candidate_package,
    ledger_path,
    record_approval,
    validate_package,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["approve", "package"])
    parser.add_argument("--ledger", type=Path, default=ledger_path())
    parser.add_argument("--report-id", required=True)
    parser.add_argument("--authorization", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "approve":
            if not args.authorization or args.output:
                parser.error("approve requires --authorization referencing the actual user decision")
            result = record_approval(args.ledger, args.report_id, json.loads(args.authorization.read_bytes()))
        else:
            if not args.output or args.authorization:
                parser.error("package requires --output")
            result = candidate_package(args.ledger, args.report_id)
            validate_package(result, args.ledger)
            from investment_assistant.score_release_workflow import write_new

            write_new(args.output, result)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()

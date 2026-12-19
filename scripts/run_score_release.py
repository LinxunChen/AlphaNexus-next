"""Read-only score gates, independent runtime preparation and explicit route apply."""

import argparse
import json
import sqlite3
import sys
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.score_release_gate import route_observation, route_qqqm, validate  # noqa: E402


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--package", type=Path)
    p.add_argument("--initialize-runtime", type=Path, help="frozen unified score/effect/account startup plan")
    p.add_argument("--output", type=Path, help="new independent preparation directory for --initialize-runtime")
    p.add_argument("--stage", choices=["qualified-score", "research-observation"], default="qualified-score")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--db", type=Path)
    p.add_argument("--prepared-db", type=Path)
    p.add_argument("--tracking-id")
    p.add_argument("--bundle", type=Path)
    p.add_argument("--reason")
    p.add_argument("--readiness", type=Path, help="hash-bound pre-switch engineering receipt; required for new apply")
    a = p.parse_args()
    try:
        timing_only = bool(a.package and a.package.is_file() and json.loads(a.package.read_bytes()).get("upgrade_mode") == "timing")
        if timing_only and a.stage != "research-observation":
            raise ValueError("时效切换须显式指定原有研究观察阶段")
        if a.apply and a.stage == "research-observation" and not timing_only:
            raise ValueError("研究观察只可隔离验证；线上切换须通过正式晋升并取得用户批准")
        if a.initialize_runtime:
            if (a.apply or not a.db or not a.output or a.package or a.prepared_db or a.readiness
                    or a.tracking_id or a.bundle or a.reason):
                raise ValueError("--initialize-runtime requires --db/--output and cannot apply a route")
            if json.loads(a.initialize_runtime.read_text())["identity"]["stage"] != a.stage:
                raise ValueError("startup plan and explicit release stage differ")
            from investment_assistant.score_launch import initialize

            result = initialize(a.initialize_runtime, a.output, primary=a.db)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if not a.package or a.output:
            raise ValueError("route checks require --package; --output belongs to runtime initialization")
        if a.apply and (not a.readiness or not a.db):
            raise ValueError("--apply requires explicit --db and --readiness; prepare engineering evidence first")
        from investment_assistant.score_release_workflow import release_lock

        with release_lock(a.db) if a.apply else nullcontext():
            result = execute(a, p)
    except (ValueError, KeyError, OSError, TypeError, sqlite3.Error) as e:
        print(json.dumps(dict(status="blocked", reason=str(e), changes_live_state=False), ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def execute(a, p):
    if a.stage == "research-observation" and json.loads(a.package.read_bytes()).get("upgrade_mode") != "timing":
        from investment_assistant.research_observation import validate_preflight

        result = validate_preflight(a.package, now=datetime.now(UTC))
    elif not a.apply:
        result = validate(a.package, primary=a.db)
    else:
        if not a.db:
            p.error("--apply requires the explicit primary --db")
        if a.prepared_db:
            result = route_observation(a.db, a.prepared_db, a.package, now=datetime.now(UTC), readiness=a.readiness)
        elif a.tracking_id and a.bundle and a.reason:
            result = route_qqqm(a.db, a.tracking_id, a.bundle, a.package, now=datetime.now(UTC), reason=a.reason, readiness=a.readiness)
        else:
            p.error("--apply needs prepared observation DB or QQQM tracking/bundle/reason")
    return result


if __name__ == "__main__":
    raise SystemExit(main())

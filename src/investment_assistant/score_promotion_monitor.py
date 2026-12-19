"""Compare a formally reviewed score with the actual current curve during a worker inspection."""

import math
import sqlite3

from .market_clock import sessions
from .score_promotion_report import STANDARD, deployed_report_id, latest_report, ledger_path


def inspect(audit, primary, asset, now):
    history = asset.get("score_history") or {}
    tracking = asset.get("tracking") or {}
    score = asset.get("score") or {}
    symbol = asset["symbol"]
    version = history.get("model_version")
    definition = (score.get("explanation") or {}).get("model_definition_id")
    target = (asset.get("market_timing") or {}).get("expected_session")
    if not all((version, definition, target)):
        return False
    ledger = ledger_path(primary)
    actual = dict(
        model_version=version,
        model_definition_id=definition,
        tracking_id=tracking.get("tracking_id"),
        archive_id=history.get("archive_id"),
        version_binding=False,
        current_coverage=False,
        end=None,
    )
    quality = dict(standard_id=STANDARD, status="unverified")
    try:
        pinned = deployed_report_id(symbol, version, definition, tracking.get("tracking_id"),
                                    required=score.get("qualification") == "qualified-score")
        report = latest_report(ledger, symbol, version, definition, as_of=target, known_at=now, report_id=pinned)
        if pinned and (not report or report["report_kind"] != "formal_candidate"):
            raise ValueError("原审批报告缺失或身份不符")
        if not report or report["report_kind"] != "formal_candidate":
            return False
        quality["standard_id"] = report["standard_id"]
        actual["version_binding"] = bool(
            actual["archive_id"]
            and actual["tracking_id"]
            and version == score.get("model_version") == tracking.get("model_version")
            and definition == tracking.get("model_definition_id")
        )
        points = history.get("points") or []
        actual["end"] = points[-1]["date"] if points else None
        expected = ("research_observation" if report.get("timing_policy", {}).get("stage") == "released_observation"
                    else "research_observation_unqualified")
        if report["decision"] == "timing_eligible" and score.get("qualification") != expected:
            raise ValueError("时效切换不能改变原有研究观察资格")
        if report["decision"] not in {"eligible","timing_eligible"} or not report.get("approval") or not actual["version_binding"]:
            raise ValueError("在用版本未能与已批准的同版晋升报告、评分及账户一致绑定")
        quality.update(report_id=report["report_id"], approved_at=report["approval"]["approved_at"])
        from .score_release_workflow import verify_scored_history

        verify_scored_history(points, report["sources"]["native_backtest"], report["as_of"])
        extra = [p for p in points if p["date"] > report["as_of"]]
        market = (report.get("strategy_execution") or {}).get("market")
        if market not in {"US", "CN"}:
            raise ValueError("晋升报告未标明标的自身市场")
        if not target:
            raise ValueError("缺少预期交易日")
        expected = [d for d in sessions(report["as_of"], target, market) if d > report["as_of"]]
        actual["current_coverage"] = bool(
            score.get("date") == actual["end"] == target
            and score.get("status") == "current"
            and points
            and points[-1].get("record_kind") == "original"
            and score.get("value") is not None
            and points[-1].get("score") == score["value"]
            and [p["date"] for p in extra] == expected
            and all(
                type(p.get("score")) in (int, float) and math.isfinite(p["score"]) and 0 <= p["score"] <= 10
                for p in extra
            )
        )
        if not actual["current_coverage"]:
            raise ValueError("晋升报告截止后的交易日日历、评分或当期原分未覆盖目标")
        quality["status"] = "passed"
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        quality.update(status="failed", reason=str(exc))
    actual["quality"] = quality
    audit.add(
        symbol,
        "score_history",
        quality["standard_id"].replace("-", "_"),
        "pass" if quality["status"] == "passed" else "action",
        actual,
        {"contract": quality["standard_id"], "required_status": "passed"},
        assets=[symbol],
        period=target,
        source=symbol + "量化评分",
        impact="晋升报告、已批准的评分历史和当期覆盖",
    )
    return True

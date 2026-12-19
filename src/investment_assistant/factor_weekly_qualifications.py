"""Independently reconcile L2 daily witnesses with the frozen uses and their deadlines."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from . import factor_catalog as catalog
from .factor_catalog_values import _open, weekly_evidence

PRIORITY = ("passed", "not_applicable", "insufficient", "failed", "unchecked")


def _issue(row, status, dimension, reason):
    current = row.get("dimensions") or {}
    dimensions = {d: current.get(d, "insufficient") for d in catalog.DIMENSIONS}
    dimensions[dimension] = status
    return {**row, "status": status, "dimensions": dimensions, "reason": reason}


def _futu_clock_evidence(db, day):
    """Disambiguate the old PB validator's combined time/value failure against that same receipt."""
    from .futu_opend import _normalize
    from .source_admission import _hash

    evidence = day["evidence"]
    with closing(_open(db)) as conn:
        ref = conn.execute("SELECT payload FROM dashboard_publications WHERE id=? AND key='brkb_pb' AND revision=?",
                           (evidence["publication_id"], day["revision"])).fetchone()
    if not ref:
        return None
    saved = json.loads(ref["payload"])
    if _hash({k: v for k, v in saved.items() if k != "source_admission"}) != evidence["payload_sha256"]:
        return None
    session, received = day["session"], catalog._timestamp(saved["collected_at"])
    vendor, receipt = saved["provider_response"], saved["source_receipt"]
    raw = dict(identity=vendor["identity"]["data"]["basic_list"], snapshot=vendor["snapshot"]["data"]["snapshot_list"],
               valuation={**vendor["valuation"]["data"], "valuation_type": "PB"})
    rebuilt = _normalize({**raw, "calls": receipt["calls"], "sdk_version": receipt["sdk_version"]}, session, received)
    quote, trend, latest = raw["snapshot"][0], raw["valuation"]["trend"], saved["observations"][-1]
    if (rebuilt["source_receipt"] != receipt or latest != rebuilt["observations"][-1]
            or not quote["pb_ratio"] == latest["value"] == trend["current_value"]
            or not latest["date"] == session == trend["historical_items"][-1]["time_str"]):
        return None
    quote_at = datetime.strptime(quote["update_time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("America/New_York"))
    closed = catalog._timestamp(receipt["observation_close_utc"])
    updated = catalog._timestamp(rebuilt["provider_updated_at"])
    if updated <= received and closed <= quote_at <= received and quote_at.date().isoformat() == session:
        return None
    return dict(pb=latest["value"], close=closed.isoformat(), quote_at=quote_at.isoformat(),
                valuation_updated_at=updated.isoformat(), received_at=received.isoformat())


def _check_day(day, rule, deadlines, db, clocks):
    if (db is not None and rule["asset"] == "BRK-B" and rule["source"] == "futu"
            and day.get("status") == "failed" and day.get("reason") == "富途已发布原值与目标日原件不符"):
        key = (day["session"], day.get("revision"))
        if key not in clocks:
            try:
                clocks[key] = _futu_clock_evidence(db, day)
            except (KeyError, TypeError, IndexError, OSError, ValueError, sqlite3.Error):
                clocks[key] = None
        if timing := clocks[key]:
            result = _issue(day, "failed", "timeliness", "富途原始数值一致，快照收盘或估值更新时间不满足旧资格的收件条件")
            result["dimensions"]["accuracy"] = "insufficient"
            return {**result, "clock_evidence": timing, "original_reason": day["reason"]}
    if day.get("status") not in {"passed", "failed", "insufficient", "unchecked"}:
        return _issue(day, "unchecked", "timeliness", "到期班次缺少有效的检查结论")
    if day.get("status") != "passed":
        return day
    expected = deadlines[rule["use"]]
    if day.get("cutoff") != expected:
        return _issue(day, "failed", "timeliness", "核验回执截止与冻结用途截止不符")
    if extended := day.get("conditional_deadline"):
        decision = day.get("conditional_receipt") or {}
        if (not decision.get("batch_id") or decision.get("until") != extended
                or deadlines.get("量化延时上限") != extended):
            return _issue(day, "failed", "timeliness", "延时回执未绑定当日准许的截止")
        expected = extended
    for dimension in catalog.DIMENSIONS:
        status = (day.get("dimensions") or {}).get(dimension)
        if status != "passed":
            return _issue(day, "failed" if status == "failed" else "insufficient", dimension,
                          "通过回执中有未达标的质量维度：" + dimension)
    if rule["use"] in {"量化评分", "备用"} and not rule.get("receipt_validator"):
        replay = day.get("recomputed") or {}
        if any(replay.get(k) is False for k in ("inputs_match", "factors_match", "score_matches")):
            return _issue(day, "failed", "reproducibility", "冻结原值、分项或总分与原分记录复算不符")
        if (any(replay.get(k) is not True for k in ("inputs_match", "factors_match", "score_matches"))
                or not all(day.get(k) for k in ("record_id", "snapshot_id", "admission_id", "collected_at"))):
            return _issue(day, "insufficient", "reproducibility", "缺少原分、准入回执或逐项输入复算证据")
    else:
        if not day.get("evidence") or not day.get("calculation_sha256"):
            return _issue(day, "insufficient", "reproducibility", "缺少来源原件或核算公式的回执")
        if rule["use"] == "AI评分" and not all(
            day.get(k) for k in ("value_sha256", "observation_date", "collected_at", "published_at")
        ):
            return _issue(day, "insufficient", "reproducibility", "缺少输入指纹、观察日或收件发布时刻")
    try:
        if any(catalog._timestamp(day[k]) > catalog._timestamp(expected)
               for k in ("collected_at", "published_at") if day.get(k)):
            return _issue(day, "failed", "timeliness", "来源采集或发布晚于实际允许的截止")
    except (TypeError, ValueError, AttributeError):
        return _issue(day, "insufficient", "timeliness", "采集或发布时刻不能验证")
    return day


def _check_sessions(row, rule, schedules, db, clocks):
    expected = {s["session"]: s["deadlines"] for s in schedules if rule["use"] in s["deadlines"]
                and catalog.active_qualification(rule, s["deadlines"][rule["use"]])}
    evidence = row.get("evidence") or {}
    actual = evidence.get("sessions") or []
    counts = Counter(day.get("session") for day in actual)
    missing = sorted(expected.keys() - counts.keys())
    checked = []
    for day in actual:
        session = day.get("session")
        if session not in expected or counts[session] != 1:
            checked.append(_issue(day, "failed", "timeliness", "存在多余或重复的资格核验交易日"))
        else:
            checked.append(_check_day(day, rule, expected[session], db, clocks))
    for session in missing:
        checked.append(_issue({"session": session, "cutoff": expected[session][rule["use"]]},
                              "unchecked", "timeliness", "到期交易日缺少该用途的逐日核验回执"))

    if not expected and not actual and row.get("status") == "passed":
        return _issue(row, "insufficient", "timeliness", "无到期交易日，缺少可支撑本周通过的证据")
    if expected and row.get("status") == "not_applicable":
        row = _issue(row, "failed", "timeliness", "本周存在到期交易日却标为不适用")
    if not checked:
        return row
    # A missed date must still count as unchecked when another date already failed.
    original_reasons = "；".join(dict.fromkeys(d["reason"] for d in actual if d["status"] != "passed"))
    clock_correction = any(d.get("clock_evidence") for d in checked) and row["reason"] == original_reasons
    old_dimensions = dict(row.get("dimensions", {}))
    if clock_correction:
        old_dimensions["accuracy"] = "insufficient"
    dimensions = {k: max([old_dimensions.get(k, "insufficient"),
                          *(x.get("dimensions", {}).get(k, "insufficient") for x in checked)], key=PRIORITY.index)
                  for k in catalog.DIMENSIONS}
    dimensions = {k: "insufficient" if v == "not_applicable" else v for k, v in dimensions.items()}
    status = max([row["status"], *(x["status"] for x in checked), *dimensions.values()], key=PRIORITY.index)
    if checked == actual and status == row["status"] and dimensions == row.get("dimensions"):
        return row
    reasons = [row["reason"]] if not clock_correction and row["status"] not in {"passed", "not_applicable"} else []
    reasons.extend(x["reason"] for x in checked if x["status"] != "passed")
    return {**row, "status": status, "dimensions": dimensions,
            "reason": "；".join(dict.fromkeys(reasons)) or "汇总回执有未达标的质量维度",
            "evidence": {**evidence, "sessions": checked}}


def _baseline_extension(rule, version, releases):
    """An appended signed review can augment the three original dimension witnesses."""
    baseline = rule.get("baseline_dimensions") or []
    if len(baseline) <= 3 or not all(isinstance(note, str) and note.strip() for note in baseline):
        return None
    attachment = next((name for name, ref in version["files"].items()
                       if rule.get("evidence") == "config/factor-library/" + ref["path"]
                       and rule.get("evidence_sha256") == ref["sha256"]), None)
    if not attachment or catalog.qualification_evidence_issue(version, rule):
        return None
    proof = catalog._part(version, attachment)
    prior = releases.get(proof.get("prior_release"))
    if (not prior or catalog._timestamp(prior["effective_from"]) >= catalog._timestamp(version["effective_from"])
            or rule["field"] not in proof.get("fields", [])
            or proof.get("effective_from") != rule.get("valid_from")):
        return None
    old = next((r for r in catalog._part(prior, "qualifications") if r["key"] == rule["key"]), None)
    identity = ("asset", "field", "use", "source", "source_version")
    if (not old or any(old[k] != rule[k] for k in identity)
            or baseline[:3] != old.get("baseline_dimensions") or catalog.qualification_evidence_issue(prior, old)):
        return None
    if not any(old.get("evidence") == "config/factor-library/" + ref["path"]
               and ref["sha256"] == old.get("evidence_sha256") for ref in proof.get("previous_evidence", [])):
        return None
    return {"prior_release": prior["id"], "baseline_sha256": old["evidence_sha256"],
            "supplement_sha256": rule["evidence_sha256"], "supplemental_evidence": baseline[3:]}


def audit_qualifications(frozen, rows, *, db=None):
    releases = {v["id"]: v for v in catalog.releases()}
    scope = {}
    clocks: dict = {}
    production_rules = defaultdict(list)
    replacements = {}
    for part in frozen.get("releases", []):
        version = releases[part["id"]]
        rules = catalog._part(version, "qualifications")
        by_qualification = defaultdict(list)
        for item in catalog._part(version, "catalog")["levels"]["L2"]:
            for variant in item["variants"]:
                by_qualification[variant.get("qualification_id")].append((item, variant))
        for rule in rules:
            scope[version["id"] + "/" + rule["key"]] = (rule, by_qualification[rule["key"]], part["sessions"])
            if rule.get("card"):
                production_rules[(version["id"], rule["asset"], rule["use"], rule["record_id"])].append(rule)
        extensions = {rule["key"]: proof for rule in rules if (proof := _baseline_extension(rule, version, releases))}
        if extensions and db is not None:
            # The legacy witness reader takes exactly three baseline slots. Verify the separate
            # signed supplement above, and run the same daily checks against the full rule universe.
            base_rules = [dict(r, baseline_dimensions=r["baseline_dimensions"][:3])
                          if r["key"] in extensions else r for r in rules]
            planned = [k for k in part["planned"]["L2"] if k in extensions]
            for item in weekly_evidence(db, version, base_rules, {**part, "planned": {"L2": planned}}, frozen["asof"]):
                key = item["id"]
                item["id"] = version["id"] + "/" + key
                item["evidence"]["baseline_extension"] = extensions[key]
                replacements[item["id"]] = item
    results = []
    for row in rows:
        row = replacements.get(row["id"], row)
        entry = scope.get(row["id"])
        if not entry:
            if row["status"] not in ("failed", "unchecked"):
                row = _issue(row, "insufficient", "accuracy", "缺少该目录版本的用途资格定义")
        else:
            rule, variants, sessions = entry
            if db is not None and rule.get("receipt_validator") in {"local_ecdf_v1", "sec_parent_equity_v1"}:
                from .research_standby import weekly
                row = weekly(db, releases[row["id"].split("/", 1)[0]], rule, sessions.get(rule["asset"], []),
                             catalog._timestamp(frozen["asof"]), row)
            if rule.get("dependency_type") == "underlying":
                binding = production_rules[(row["id"].split("/", 1)[0], rule["asset"], rule["use"], rule["record_id"])]
                row = {**row, "production_binding": {k: binding[0][k] for k in ("field", "source", "source_version")}
                       if len(binding) == 1 else None}
            matched = [(item, v) for item, v in variants
                       if item["id"] == rule["record_id"] and rule["asset"] in item["assets"]
                       and v.get("field") == rule["field"] and v.get("version") == rule["source_version"]
                       and rule["use"] in item["uses"] and v.get("uses", rule["use"]) == rule["use"]]
            if len(variants) != 1 or len(matched) != 1:
                row = _issue(row, "failed", "accuracy", "资格与目录的字段、标的、用途或来源版本无法唯一对应")
            if (rule["asset"] not in sessions or rule["use"] not in {"AI评分", "量化评分", "备用"}):
                row = _issue(row, "unchecked", "timeliness", "缺少该标的及用途的预期核验日历")
            else:
                row = _check_sessions(row, rule, sessions[rule["asset"]], db, clocks)
                version = releases[row["id"].split("/", 1)[0]]
                if "feature_timing" in version.get("files", {}):
                    from .feature_delivery import weekly_delivery
                    policy = catalog._part(version,"feature_timing")[rule["key"]]
                    row = dict(row,delivery=weekly_delivery(rule,policy,row))
        results.append(row)
    return results

"""Freeze expected production sessions first, then reconcile originals and frozen input evidence."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import ai_observation_store, brk_ai_inputs, factor_catalog, gold_ai_dollar
from .ai_observation_model import EFFORT, MODEL, _blind_packet, validate_judgment
from .asset_catalog import ASSETS
from .dividend_brief_schedule import index_close_brief_cutoff
from .factor_catalog import eligible_fields, load_catalog, releases
from .factor_model_registry import expected_fields, registrations
from .factor_production_blocks import audit_blocks
from .factor_production_inputs import ai_fields, assess_fields, instant, quant_fields, recompute_quant
from .factor_production_release import release_expectations
from .market_clock import session_close_at, sessions
from .market_notifications import (
    US_CATCHUP_FIRST_SESSION,
    US_READINESS_START,
    _index_close_wait_until,
    _us_catchup_wait,
    score_deadline,
)
from .notification_store import model_routes
from .notification_store import state as notification_state
from .notification_store import state_path as notification_db
from .pipeline import digest
from .storage import connection

RULES = Path(__file__).resolve().parents[2] / "config/factor-ai-legacy-production-v1.json"
LOCAL = ZoneInfo("Asia/Shanghai")
QUANT, AI = "量化评分", "AI评分"
READ_ERRORS = (sqlite3.Error, OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError)


def _at(value):
    if isinstance(value, str) and len(value) == 10:
        value = date.fromisoformat(value)
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime.combine(value, time(), LOCAL)
    return instant(value)


def _has(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _route_history(conn, symbol=None):
    queries = []
    if _has(conn, "observation_model_history"):
        queries.append("SELECT symbol,path,registered_at,0 AS formal,rowid AS seq FROM observation_model_history")
    if _has(conn, "score_factor_registrations"):
        queries.append("""SELECT asset AS symbol,json_extract(payload,'$.path') AS path,registered_at,1 AS formal,rowid AS seq
                          FROM score_factor_registrations WHERE asset!='QQQM'""")
    if not queries:
        return []
    query = "SELECT * FROM (" + " UNION ALL ".join(queries) + ")"
    if symbol is not None:
        query += " WHERE symbol=?"
    rows = conn.execute(query + " ORDER BY julianday(registered_at),formal,seq", (symbol,) if symbol else ()).fetchall()
    from .storage import isolated_route, restore_scope
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    scope = restore_scope(path) if path else None
    if scope:
        return [dict(row, path=isolated_route(scope, row["path"])) for row in rows]
    return rows


def registered_paths(primary, start, end):
    """Include retired registrations when they were active at any time in this interval."""
    current = model_routes(primary)
    paths = {"QQQM": {str(primary.resolve())}}
    with connection(primary, readonly=True) as conn:
        history, prior = set(), {}
        for row in _route_history(conn):
            history.add(row["symbol"])
            when = instant(row["registered_at"])
            if when <= start:
                prior[row["symbol"]] = row["path"]
            elif when <= end:
                paths.setdefault(row["symbol"], set()).add(str(Path(row["path"]).resolve()))
        for symbol, path in (prior | {s: p for s, p in current.items() if s not in history}).items():
            paths.setdefault(symbol, set()).add(str(Path(path).resolve()))
    return {symbol: sorted(values) for symbol, values in paths.items()}


def _paths(primary, start, end):
    return sorted({path for paths in registered_paths(primary, start, end).values() for path in paths})


def _active_route(primary, symbol, cutoff):
    path = model_routes(primary).get(symbol)
    if symbol != "QQQM":
        with connection(primary, readonly=True) as registry:
            history = _route_history(registry, symbol)
            if history:
                path = next((Path(r["path"]) for r in reversed(history) if instant(r["registered_at"]) <= cutoff), None)
    if not path or not path.is_file():
        return None
    with connection(path, readonly=True) as conn:
        table = "qqqm_model_activation" if symbol == "QQQM" else "model_activation"
        if not _has(conn, table):
            return None
        row = conn.execute(
            f"SELECT payload FROM {table} WHERE julianday(activated_at)<=julianday(?) ORDER BY julianday(activated_at) DESC,rowid DESC LIMIT 1",
            (cutoff.isoformat(),),
        ).fetchone()
        if not row:
            return None
        active = json.loads(row["payload"])
        if active.get("symbol", symbol) != symbol:
            raise ValueError("activation names another symbol")
        definition = active.get("model_definition_id")
        if not definition and active.get("tracking_id") and _has(conn, "tracking_versions"):
            tracked = conn.execute(
                "SELECT payload FROM tracking_versions WHERE id=? AND julianday(created_at)<=julianday(?)",
                (active["tracking_id"], cutoff.isoformat()),
            ).fetchone()
            facts = json.loads(tracked[0]) if tracked else {}
            if (facts.get("symbol"), facts.get("model_version")) == (symbol, active["model_version"]):
                definition = facts.get("model_definition_id")
        return dict(path=str(path.resolve()), model_version=active["model_version"], model_definition_id=definition)


def _close(day, market):
    close = session_close_at(day, market)
    if close is None:
        raise ValueError("交易日缺少交易所收盘时间")
    return close.isoformat()


def _qualifications(at, symbol, consumer, archive=None):
    keys = ("record_id", "field", "source", "source_version", "method", "subject", "card", "attribute", "window")
    result = []
    rules = factor_catalog.fields_in_version(archive, at, symbol, consumer) if archive else eligible_fields(at, symbol, consumer)
    for rule in rules:
        selected = keys + (("key", "asset", "use", "paired_qualification") if rule.get("paired_qualification") else ())
        result.append({k: rule[k] for k in selected if k in rule})
    return result


def _at_freeze(item, moment):
    # A change between the market close and deployment/briefing must not retroactively qualify the input.
    active = item.get("eligibility_history", [])
    if active:
        selected = next((r for r in reversed(active) if instant(r["from"]) <= moment), None)
        if not selected:
            return {**item, "catalog_version": None, "qualifications": []}
        return {**item, "catalog_version": selected["version"], "qualifications": selected["qualifications"]}
    return item


def _qualification_boundaries(earliest, end):
    # A field can expire, or its qualification can start, within the same catalogue version.
    changes = set()
    versions = releases()
    for i, version in enumerate(versions):
        start = factor_catalog._timestamp(version["effective_from"])
        next_start = factor_catalog._timestamp(versions[i + 1]["effective_from"]) if i + 1 < len(versions) else None
        if start > end or (next_start and next_start <= earliest):
            continue
        if start > earliest:
            changes.add(start)
        for rule in factor_catalog._part(version, "qualifications"):
            for key in ("valid_from", "valid_until", "evidence_expires_at"):
                if rule.get(key):
                    point = factor_catalog._timestamp(rule[key])
                    if earliest < point <= end and start <= point and (not next_start or point < next_start):
                        changes.add(point)
    return sorted(changes)


def _ai_identity(session):
    # Historical L3 expectations only. No call may be dispatched using an archived identity.
    if session < "2026-12-14":
        return "gpt-6.2-astra", "ultra"
    return MODEL, EFFORT


def _previous_original(db, slot, release, legacy):
    """Only expect a predecessor if the activated route actually recorded one before the switch."""
    when = instant(release["activated_at"])
    asset, day = slot["symbol"], slot["session"]
    if not instant(slot["calendar_close"]) < when <= instant(slot["due"]):
        return None
    before = when - timedelta(milliseconds=1)
    route = _active_route(db, asset, before)
    if not route or route == slot["route"]:
        return None
    with connection(Path(route["path"]), readonly=True) as conn:
        if not _has(conn, "score_records"):
            return None
        row = conn.execute(
            """SELECT id,observed_at FROM score_records WHERE symbol=? AND date=? AND model_version=?
               AND record_kind='original' ORDER BY rowid LIMIT 1""", (asset, day, route["model_version"])
        ).fetchone()
    if not row:
        return None
    observed = instant(row["observed_at"])
    if observed >= when or _active_route(db, asset, observed) != route:
        return None
    registered = next(iter(registrations(db, observed, symbol=asset, route=route)), None)
    return dict(slot, id=f"L3|切版前原分|{asset}|{day}|{row['id']}", purpose="predecessor",
                route=route, model_version=route["model_version"], predecessor_id=row["id"],
                switched_at=release["activated_at"], expected_fields=expected_fields(asset, route, legacy, registered))


def freeze_production(db, asof, catalog, *, start=None):
    """The manifest comes from exchange clocks, effective contracts and registrations only."""
    db, end = Path(db), _at(asof)
    start = _at(start) if start is not None else end - timedelta(days=7)
    if end <= start:
        raise ValueError("production window must have a positive duration")
    rules = json.loads(RULES.read_text())
    expected, schedules = [], {}
    for market in sorted({asset["market"] for asset in ASSETS}):
        floor = (start.astimezone(LOCAL).date() - timedelta(days=1)).isoformat()
        ceiling = end.astimezone(LOCAL).date().isoformat()
        schedules[market] = [
            day for day in sessions(floor, ceiling, market) if start < score_deadline(market, day) <= end
        ]
    for asset in ASSETS:
        symbol, market = asset["symbol"], asset["market"]
        for day in schedules[market]:
            cutoff = score_deadline(market, day)
            selection_error = None
            try:
                route = _active_route(db, symbol, cutoff.astimezone(UTC))
                registered = next(iter(registrations(db, cutoff, symbol=symbol, route=route)), None) if route else None
            except READ_ERRORS as exc:
                route, registered, selection_error = None, None, type(exc).__name__
            day_catalog = load_catalog(cutoff)
            ai_version, ai_effort = _ai_identity(day)
            for consumer in (QUANT, AI):
                version = (route or {}).get("model_version") if consumer == QUANT else ai_version
                if consumer == AI:
                    brk_close = brk_ai_inputs.active(symbol, day)
                    required = {"quote.close", *brk_ai_inputs.PAIR} if brk_close else {"quote.close"}
                    named = [
                        {"field": f, "role": "required" if f in required else "optional"}
                        for f in gold_ai_dollar.expected_fields(rules["ai"].get(symbol, []), symbol, cutoff)
                        if not (brk_close and f.startswith("brkb_pb.book:"))
                    ]
                    from .scoring_input_guard import active as guarded_inputs
                    if guarded_inputs(cutoff):
                        from .factor_ai_shadow import _policy_at
                        policy = _policy_at(cutoff)
                        named = [{"field": r["field"], "role": r["role"]}
                                 for r in policy["assets"][symbol]] if policy else []
                else:
                    named = expected_fields(symbol, route, rules["quant"], registered)
                allowed = _qualifications(cutoff, symbol, consumer)
                conditional = None
                if symbol == "159209" and consumer == QUANT and cutoff < index_close_brief_cutoff(day):
                    conditional = index_close_brief_cutoff(day)
                elif market == "US" and US_CATCHUP_FIRST_SESSION <= day < US_READINESS_START:
                    conditional = cutoff + timedelta(minutes=30)
                ident = f"L3|{consumer}|{symbol}|{day}"
                expected.append(
                    dict(
                        id=ident,
                        purpose="daily",
                        symbol=symbol,
                        session=day,
                        market=market,
                        consumer=consumer,
                        model_version=version,
                        route=route if consumer == QUANT else None,
                        route_lookup_error=selection_error if consumer == QUANT else None,
                        due=cutoff.isoformat(),
                        conditional_deadline=conditional.isoformat() if conditional else None,
                        calendar_close=_close(day, market),
                        model_effort=ai_effort if consumer == AI else None,
                        expected_fields=named,
                        field_rules_effective=cutoff >= instant(rules["applicable_from"]),
                        catalog_version=day_catalog.get("version"),
                        qualifications=allowed,
                    )
                )
    paths = _paths(db, start, end)
    formal = registrations(db, end, start=start)
    released = [dict(symbol=r["asset"], session=r["target"], activated_at=r["registered_at"], path=r["path"],
                     model_version=r["model_version"], model_definition_id=r["model_definition_id"], registration=r)
                for r in formal]
    released.extend(r for r in release_expectations(paths, start, end)
                    if not any((r["symbol"], r["model_version"], r["session"], r["path"]) ==
                               (f["asset"], f["model_version"], f["target"], f["path"]) for f in formal))
    for release in released:
        release_asset = next((a for a in ASSETS if a["symbol"] == release["symbol"]), None)
        if not release_asset:
            continue
        symbol, day, version = release["symbol"], release["session"], release["model_version"]
        existing = next((i for i in expected if i["consumer"] == QUANT and i["symbol"] == symbol
                         and i["session"] == day and i["model_version"] == version), None)
        if existing:
            if release.get("registration") and existing["purpose"] == "daily":
                old = _previous_original(db, existing, release, rules["quant"])
                if old:
                    expected.append(old)
                existing["release"] = release
            continue
        moment = instant(release["activated_at"])
        route = {k: release[k] for k in ("path", "model_version", "model_definition_id")}
        declared = expected_fields(symbol, route, rules["quant"], release.get("registration"))
        quals = _qualifications(moment, symbol, QUANT)
        expected.append(
            dict(
                id=f"L3|切版首分|{symbol}|{day}|{version}",
                purpose="release_acceptance",
                consumer=QUANT,
                symbol=symbol,
                session=day,
                market=release_asset["market"],
                model_version=version,
                route=route,
                route_lookup_error=None,
                model_effort=None,
                qualifications=quals,
                due=moment.isoformat(),
                conditional_deadline=None,
                release=release,
                calendar_close=_close(day, release_asset["market"]),
                field_rules_effective=moment >= instant(rules["applicable_from"]),
                catalog_version=load_catalog(moment)["version"],
                expected_fields=declared,
            )
        )
    changes = _qualification_boundaries(min((instant(i["calendar_close"]) for i in expected), default=start), end)
    for item in expected:
        close = instant(item["calendar_close"])
        moments = [t for t in changes if close < t <= end]
        if moments:
            item["eligibility_history"] = [
                {
                    "from": t.isoformat(),
                    "version": load_catalog(t).get("version"),
                    "qualifications": _qualifications(t, item["symbol"], item["consumer"]),
                }
                for t in [close, *moments]
            ]
    from .ai_input_coverage import pending_qualifications

    return dict(
        pending_ai_qualifications=pending_qualifications(end),
        start=start.isoformat(),
        asof=end.isoformat(),
        expected=expected,
        sessions=schedules,
        rules_version=rules["version"],
        rules_sha256=digest(rules),
        catalog_version=catalog.get("version"),
        routes=paths,
    )


def _result(item, status, reason, evidence):
    return {k: item[k] for k in ("id", "symbol", "session", "consumer", "model_version")} | {
        "key": item["id"],
        "purpose": item.get("purpose", "daily"),
        "level": "L3",
        "status": status,
        "reason": reason,
        "evidence": evidence,
    }


def _inspect_ai_input(primary, symbol, session, snapshot, metadata, enqueued_at):
    from .brk_pb_input_monitor import inspect_judgment

    frozen = instant(snapshot["as_of"])
    if gold_ai_dollar.active(symbol, frozen):
        return gold_ai_dollar.inspect_input(primary, session, snapshot, metadata, frozen)
    return inspect_judgment(primary, symbol, session, snapshot, metadata, enqueued_at)


def _omissions(snapshot, optional, input_check=None, qualification=None):
    metrics = {m["key"]: m for m in snapshot["metrics"]}
    fx = {"DEXCHUS", "CFETS_USDCNY_1630", "TIINGO_USDCNY_DAILY"}
    dropped = []
    for field in optional:
        if qualification and field in qualification.get("omitted", {}):
            dropped.append({"field": field, "reason": qualification["omitted"][field]})
            continue
        if input_check and input_check["field"] == field and input_check["status"] == "omitted":
            dropped.append({"field": field, "reason": input_check["reason"]})
            continue
        card, _, attr = field.partition(".")
        origin = metrics.get(card, {})
        if card in fx and card not in metrics and len(fx.intersection(metrics)) == 1:
            reason = "该笔冻结选择了另一条美元兑人民币来源"
        else:
            if attr.startswith("display_p"):
                origin = next(
                    (
                        window
                        for k in ("percentile", "other_window")
                        if (window := origin.get(k)) and str(window.get("years")) == attr.split("display_p")[1]
                    ),
                    {},
                )
            elif attr.startswith("change"):
                origin = origin.get("changes", {}).get(attr.removeprefix("change"), {})
            reason = origin.get("status")
            if reason in ("current", "available"):
                reason = None
        dropped.append({"field": field, "reason": reason})
    return dropped


def _paired_witnesses(primary, symbol, day, frozen_at, rules, fields):
    from .factor_catalog_values import read_ai_fields

    used = {f["field"] for f in fields}
    paired = [r for r in rules if r.get("paired_qualification") and r["field"] in used]
    return read_ai_fields(primary, symbol, day, frozen_at, paired) if paired else {}


def _field_checks(item, fields, evidence, failures, gaps, snapshot=None, pair_witnesses=None, input_check=None, qualification=None):
    known = {r["field"] for r in item["expected_fields"]}
    used = {r["field"] for r in fields}
    absent = sorted({r["field"] for r in item["expected_fields"] if r["role"] == "required"} - used)
    optional = sorted({r["field"] for r in item["expected_fields"] if r["role"] == "optional"} - used)
    bad, unknown = assess_fields(fields, item["qualifications"], bool(item["catalog_version"]), pair_witnesses, input_check)
    if input_check:
        evidence["production_input_check"] = input_check
        if input_check["status"] == "invalid":
            failures.append(input_check["reason"])
        elif input_check["status"] == "unverified":
            gaps.append(input_check["reason"])
    if pair_witnesses:
        evidence["paired_receipts"] = pair_witnesses
    expected_kind = {(r["field"], r.get("kind")) for r in item["expected_fields"] if r.get("kind")}
    seen_kind = {(f["field"], f["kind"]) for f in fields}
    mismatched = sorted(field for field, kind in expected_kind - seen_kind)
    extra = sorted(used - known)
    # Formal registrations distinguish equally named inputs from different suppliers or revisions.
    if any("qualification_id" in field for field in item["expected_fields"]):
        from .factor_candidate import input_difference
        absent, optional, extra = input_difference(item["expected_fields"], fields)
        evidence["registered_source_differences"] = dict(missing_required=absent, missing_optional=optional, extra=extra)
        absent, optional, extra = (sorted({entry[0] for entry in diff}) for diff in (absent, optional, extra))
    evidence.update(
        fields_seen=fields,
        missing_required=absent,
        missing_optional=optional,
        outside_field_contract=extra,
        unqualified=bad,
        qualification_unknown=unknown,
        catalog_version=item["catalog_version"],
    )
    if item["field_rules_effective"]:
        if extra:
            failures.append("出现清单外字段")
        if absent or mismatched:
            failures.append("缺少必需输入")
        if optional and snapshot is not None:
            dropped = _omissions(snapshot, optional, input_check, qualification)
            evidence["optional_omissions"] = dropped
            if any(r["reason"] is None for r in dropped):
                gaps.append("选配缺项未逐字段留存剔除原因")
    if bad:
        failures.append("实际输入超出当日 L2 资格")
    if unknown or not item["catalog_version"]:
        gaps.append("当时的 L2 资格或实际来源版本缺少依据")
    if any(f.get("value") is None for f in fields):
        gaps.append("存在无法还原的原始输入值")


def _finish(item, evidence, failures, gaps, *, passed_reason="已核对原始结果、冻结输入与当日资格"):
    status = "failed" if failures else "insufficient" if gaps else "passed"
    if gaps:
        evidence["evidence_gaps"] = gaps
    return _result(item, status, "；".join(failures + gaps) or passed_reason, evidence)


def _timing(item, evidence, stamp):
    when = instant(stamp)
    due = instant(item["due"])
    conditional = instant(item["conditional_deadline"])
    evidence.update(
        observed_at=stamp,
        due=item["due"],
        after_brief_time=when > due,
        conditional_deadline=item["conditional_deadline"],
    )
    if item.get("purpose") == "release_acceptance":
        evidence.update(after_brief_time=False, release=item["release"])
        if item["release"].get("registration"):
            return []  # The exact pre-switch original and snapshot are verified below.
        return ["切版原分早于模型启用"] if when < instant(item["release"]["activated_at"]) else []
    if when < instant(item["calendar_close"]):
        return ["生成时间早于交易日收盘"]
    if when > (conditional or due):
        return ["超过该交易日可用的最晚简报时间"]
    return []


def _wait_receipt(primary, item, observed_at):
    if not primary or not item["conditional_deadline"] or not notification_db(primary).is_file():
        return None
    with notification_state(primary, readonly=True) as conn:
        rows = conn.execute(
            "SELECT payload FROM batches WHERE market=? AND session=?", (item["market"], item["session"])
        ).fetchall()
    for row in rows:
        batch = json.loads(row["payload"])
        packet = batch.get("evidence") or {}
        checked = instant(packet.get("checked_at"))
        if not checked or not instant(item["due"]) <= checked <= instant(observed_at):
            continue
        if item["market"] == "CN":
            allowed = _index_close_wait_until(batch, checked)
        else:
            scores = {s["symbol"]: s for s in packet.get("ai_scores", [])}
            allowed = _us_catchup_wait(batch, checked, lambda scores=scores: scores)
        if allowed and instant(observed_at) <= allowed:
            return {
                "batch_id": batch["id"],
                "checked_at": checked.isoformat(),
                "until": allowed.isoformat(),
                "evidence_sha256": digest(packet),
            }
    return None


def _historical_pause(primary, snapshot, metadata, projected, checked, enqueued_at):
    """Early blocked cards kept provenance after removing the value. Only replay, never serve, this form."""
    from . import gold_ai_dollar as gold

    if (snapshot.get("symbol") != "518850" or checked.get("status") != "blocked"
            or checked.get("catalog_version") not in {"2026-12-08.gold-ice-ai-retired", "2026-12-10.brk-pb-precision"}
            or gold.FIELD in checked["used"] or projected == snapshot):
        return projected, checked
    recorded = metadata.get("factor_inputs", {}).get(gold.FIELD)
    decision = gold.load_decision(primary, snapshot["session"], instant(snapshot["as_of"]))
    if (not recorded or decision["outcome"] != "used" or recorded != dict(decision, frozen_at=enqueued_at)):
        return projected, checked
    empty = gold.metric(None)
    if projected["metrics"].count(empty) != 1:
        return projected, checked
    card = dict(gold.metric(decision), value=None, status="missing")
    restored = dict(projected, metrics=[card if m == empty else m for m in projected["metrics"]])
    if restored != snapshot:
        return projected, checked
    return restored, dict(checked, snapshot_sha256=digest(restored))


def _audit_ai(primary, item, end):

    evidence = {"fields_seen": [], "attempted": False, "outcome": "missing"}
    with ai_observation_store._db(primary) as conn:
        row = (
            conn.execute(
                "SELECT * FROM judgments WHERE symbol=? AND session=? AND julianday(enqueued_at)<=julianday(?)",
                (item["symbol"], item["session"], end.isoformat()),
            ).fetchone()
            if conn
            else None
        )
        check = None
        if row is None and conn and _has(conn, "input_qualification_checks"):
            check = conn.execute(
                """SELECT id,payload,checked_at FROM input_qualification_checks
                WHERE symbol=? AND session=? AND julianday(checked_at)<=julianday(?)
                ORDER BY julianday(checked_at) DESC,rowid DESC LIMIT 1""",
                (item["symbol"], item["session"], end.isoformat()),
            ).fetchone()
    if row is None:
        if check:
            receipt = json.loads(check["payload"])
            if (digest(receipt) != check["id"] or receipt.get("symbol") != item["symbol"]
                    or receipt.get("session") != item["session"] or receipt.get("checked_at") != check["checked_at"]):
                return _result(item, "failed", "入队前的用途资格回执不符", evidence)
            evidence["last_input_check"] = dict(id=check["id"], checked_at=check["checked_at"],
                status=receipt["proof"]["status"], missing_required=receipt["proof"].get("missing_required", []))
            return _result(item, "failed", "已有入队前资格检查，缺少该日最终原分或可验证的暂停记录", evidence)
        return _result(item, "failed", "应出 AI评分的交易日没有冻结输入或运行记录", evidence)
    snapshot, metadata = json.loads(row["snapshot"]), json.loads(row["metadata"])
    evidence.update(
        attempted=True,
        enqueued_at=row["enqueued_at"],
        frozen_at=snapshot.get("as_of"),
        snapshot_sha256=digest(snapshot),
        model=metadata.get("model"),
        effort=metadata.get("effort"),
        skill_version=metadata.get("skill_version"),
    )
    failures: list[str] = []
    gaps: list[str] = []
    if (
        snapshot.get("symbol"),
        snapshot.get("market"),
        snapshot.get("session"),
        snapshot.get("quote", {}).get("date"),
    ) != (item["symbol"], item["market"], item["session"], item["session"]):
        failures.append("冻结主体或行情日期不一致")
    if not metadata.get("skill_text") or hashlib.sha256(metadata["skill_text"].encode()).hexdigest() != metadata.get(
        "skill_version"
    ):
        failures.append("冻结的 AI 规则文本指纹不一致")
    if item["field_rules_effective"] and (metadata.get("model"), metadata.get("effort")) != (
        item["model_version"],
        item["model_effort"],
    ):
        failures.append("AI模型或推理配置不符合登记")
    frozen_at = instant(snapshot["as_of"])
    if frozen_at > instant(row["enqueued_at"]) or frozen_at < instant(item["calendar_close"]):
        failures.append("冻结时间与收盘或入队不一致")
    fields = ai_fields(snapshot)
    if any(
        (f["observation_date"] and f["observation_date"] > item["session"])
        or any(f.get(k) and instant(f[k]) > frozen_at for k in ("collected_at", "available_at", "published_at"))
        for f in fields
    ):
        failures.append("冻结输入使用了当时不可见的数据")
    from .scoring_input_guard import active as guarded_inputs
    from .scoring_input_guard import qualify_ai, require_ai
    qualification = metadata.get("input_qualification") if guarded_inputs(instant(row["enqueued_at"])) else None
    if guarded_inputs(instant(row["enqueued_at"])):
        try:
            if qualification and qualification.get("status") == "blocked":
                if (row["state"] != "failed" or row["attempts"] != 0
                        or row["result"] is not None or row["generated_at"] is not None):
                    raise ValueError("输入暂停回执与模型实际调用或回复状态不符")
                projected, checked = qualify_ai(primary, snapshot)
                projected, checked = _historical_pause(primary, snapshot, metadata, projected, checked, row["enqueued_at"])
                if (projected != snapshot or checked["status"] != "blocked"
                        or qualification.get("feature_timing") != checked.get("feature_timing")
                        or not checked["missing_required"]
                        or instant(qualification.get("checked_at")) != frozen_at
                        or instant(row["enqueued_at"]) < instant(item["due"])
                        or frozen_at != instant(item["due"])
                        or any(qualification.get(k) != checked[k] for k in
                               ("version", "consumer", "catalog_version", "input_contract", "rules_sha256",
                                "packet_sha256", "snapshot_sha256", "used", "missing_required", "evidence"))):
                    raise ValueError("暂停记录与当时必需输入资格不符")
                missing = checked["missing_required"]
                bound = dict(symbol=item["symbol"], session=item["session"], checked_at=row["enqueued_at"],
                             proof=qualification)
                check_id = digest(bound)
                with ai_observation_store._db(primary) as conn:
                    receipt = None
                    if _has(conn, "input_qualification_checks"):
                        receipt = conn.execute(
                            """SELECT payload FROM input_qualification_checks
                            WHERE id=? AND symbol=? AND session=? AND checked_at=?""",
                            (check_id, item["symbol"], item["session"], row["enqueued_at"]),
                        ).fetchone()
                if not receipt:
                    gaps.append("输入暂停缺少当次独立登记的资格检查回执")
                elif json.loads(receipt["payload"]) != bound:
                    failures.append("输入暂停与登记的资格检查回执内容不符")
                if brk_ai_inputs.active(item["symbol"], item["session"]):
                    from .brk_pb_input_monitor import inspect_blocked
                    review = inspect_blocked(primary, snapshot, metadata, instant(row["enqueued_at"]))
                    if review and review["status"] in {"invalid","unverified"}:
                        (failures if review["status"] == "invalid" else gaps).append(review["reason"])
                evidence.update(outcome="blocked", attempted=False, input_qualification=qualification,
                                missing_required=missing, qualification_check_id=check_id if receipt else None,
                                due=item["due"], delivery_proof="零次模型调用，缺少的必需输入：" + "、".join(missing))
                return _finish(item, evidence, failures, gaps, passed_reason="已按当时用途资格核实暂停；未出 AI评分")
            if row["state"] == "saved":
                require_ai(primary, snapshot, metadata)
                evidence["input_qualification"] = qualification
        except READ_ERRORS as exc:
            failures.append("生产输入资格回执无法复验：" + type(exc).__name__)
    model_packet = snapshot
    if row["attempts"] or row["state"] == "saved":
        try:
            if "model_input" in metadata or (metadata.get("model_input_version") and row["state"] == "saved"):
                from .ai_model_packet import verify
                model_packet = verify(snapshot, qualification or {}, metadata.get("model_input"))
                evidence["model_packet_sha256"] = digest(model_packet)
                fields = ai_fields(model_packet)
            else:
                _blind_packet(snapshot)
        except ValueError:
            failures.append("归档输入含有盲评投影不允许的数据")
    if row["state"] == "saved" and not row["attempts"]:
        failures.append("已有 AI 回复却缺少模型调用记录")
    if row["state"] != "saved" or not row["result"] or not row["generated_at"] or instant(row["generated_at"]) > end:
        fact = ai_observation_store.blocked_input_fact(primary, row)
        if fact:
            evidence.update(outcome="blocked", attempted=False, production_input_check=fact,
                            delivery_proof="必需估值输入核验后暂停，未调用模型")
            if fact["status"] == "blocked" and not failures:
                return _result(item, "passed", fact["reason"], evidence)
            if fact["status"] == "unverified":
                gaps.append(fact["reason"])
            elif fact["status"] != "blocked":
                failures.append(fact["reason"])
            return _finish(item, evidence, failures, gaps)
        state = row["state"] if row["state"] != "saved" else "pending"
        evidence.update(
            outcome=state,
            attempted=False if not row["attempts"] else None,
            frozen_fields=fields,
            last_error=row["last_error"] if row["state"] != "saved" else None,
            delivery_proof="截止时缺少模型收到输入的回执",
        )
        failures.append("到巡检截止时没有可验证的原始回复")
        return _finish(item, evidence, failures, gaps)
    at_freeze = _at_freeze(item, frozen_at)
    pair = _paired_witnesses(primary, item["symbol"], item["session"], frozen_at, at_freeze["qualifications"], fields)
    input_check = _inspect_ai_input(primary, item["symbol"], item["session"], snapshot, metadata, row["enqueued_at"])
    _field_checks(at_freeze, fields, evidence, failures, gaps, snapshot, pair, input_check, qualification)
    result = json.loads(row["result"])
    evidence.update(
        delivery_proof="冻结输入通过盲评投影且已保存对应结构化原始回复",
        outcome="scored" if result.get("score") is not None else "insufficient_basis",
        reply=result,
        result_sha256=digest(result),
        score=result.get("score"),
        evidence_ids=result.get("evidence_ids"),
        reference_scope="指标卡",
    )
    try:
        validate_judgment(result, model_packet)
    except ValueError:
        failures.append("原始回复或引用与该笔冻结输入不符")
    if instant(row["generated_at"]) < instant(row["enqueued_at"]):
        failures.append("AI回复早于入队")
    failures.extend(_timing(item, evidence, row["generated_at"]))
    if evidence["after_brief_time"] and not failures:
        proof = _wait_receipt(primary, item, evidence["observed_at"])
        if proof:
            evidence["wait_receipt"] = proof
        else:
            gaps.append("条件延时需由当日简报等待回执确认")
    return _finish(item, evidence, failures, gaps)


def _archived_catalog(record_id, admission, observed, checked_version):
    """Resolve a clock overlap only with an independently attested original and immutable catalogue."""
    selected = factor_catalog._release(observed)
    if not selected or selected["id"] == checked_version:
        return None
    latest = releases()[-1]
    if "quant_replay" not in latest["files"]:
        return None
    proof = factor_catalog._part(latest, "quant_replay")["receipts"].get(record_id)
    if not proof or (proof["admission_id"], proof["catalog"], proof["observed_at"]) != (
        admission.get("id"), checked_version, observed.isoformat()
    ):
        return None
    version = next((v for v in releases() if v["id"] == checked_version), None)
    if (not version or factor_catalog.fingerprint(version) != proof["catalog_hash"]
            or instant(version["effective_from"]) > observed or observed >= instant(proof["switch_started"])):
        return None
    return version


def _audit_quant(item, end, primary=None):
    evidence = {"fields_seen": [], "attempted": False, "outcome": "missing"}
    if not item["route"]:
        return _result(item, "insufficient", "无法确定截止时生效的量化模型", evidence)
    with connection(Path(item["route"]["path"]), readonly=True) as conn:
        row = (
            conn.execute(
                """SELECT * FROM score_records WHERE symbol=? AND date=? AND model_version=?
            AND record_kind='original' AND julianday(observed_at)<=julianday(?) ORDER BY rowid LIMIT 1""",
                (item["symbol"], item["session"], item["model_version"], end.isoformat()),
            ).fetchone()
            if _has(conn, "score_records")
            else None
        )
        blocks = audit_blocks(conn, item, end)
        evidence["blocks"] = blocks
        if row is None:
            if blocks:
                evidence.update(outcome="blocked", attempted=True)
                failed = [v for v in blocks if v["status"] == "failed"]
                gaps = [v for v in blocks if v["status"] == "insufficient"]
                if item.get("due"):
                    first = min(instant(v["checked_at"]) for v in blocks)
                    due = instant(item["due"])
                    timely = first <= due
                    if not timely and item.get("conditional_deadline") and first <= instant(item["conditional_deadline"]):
                        wait = _wait_receipt(primary, item, first)
                        if wait:
                            timely = True
                            evidence["wait_receipt"] = wait
                    evidence.update(first_blocked_at=first.isoformat(), block_recorded_by_deadline=timely)
                    if not timely and not failed:
                        return _result(item, "insufficient", "仅有截止后阻断回执，缺少截止时已暂停的运行依据", evidence)
                return _result(
                    item,
                    "failed" if failed else "insufficient" if gaps else "passed",
                    "发现错误阻断"
                    if failed
                    else "阻断原因仍缺独立证据"
                    if gaps
                    else "已从缺失的必需项与原始来源回执核实阻断",
                    evidence,
                )
            if _has(conn, "score_attempts"):
                attempts = [
                    json.loads(r[0])
                    for r in conn.execute(
                        "SELECT payload FROM score_attempts WHERE target=? AND julianday(attempted_at)<=julianday(?) ORDER BY id",
                        (item["session"], end.isoformat()),
                    )
                ]
                attempts = [a for a in attempts if a.get("model_version") == item["model_version"]]
                evidence.update(attempted=bool(attempts), last_attempt=attempts[-1] if attempts else None)
            return _result(item, "failed", "应出量化评分的交易日没有原分或有依据的阻断", evidence)
        record = json.loads(row["payload"])
        stored = conn.execute("SELECT * FROM score_snapshots WHERE id=?", (row["snapshot_id"],)).fetchone()
        proof = (
            conn.execute(
                """SELECT payload FROM score_admissions WHERE target=? AND model_version=?
            AND record_id=? AND snapshot_id=? AND julianday(checked_at)<=julianday(?) ORDER BY rowid LIMIT 1""",
                (item["session"], item["model_version"], row["id"], row["snapshot_id"], end.isoformat()),
            ).fetchone()
            if _has(conn, "score_admissions")
            else None
        )
    evidence.update(
        attempted=True,
        outcome="scored",
        record_id=row["id"],
        snapshot_id=row["snapshot_id"],
        score=record.get("score"),
    )
    failures, gaps = _timing(item, evidence, row["observed_at"]), []
    if any(b["status"] == "failed" for b in blocks):
        failures.append("当日存在错误阻断")
    if any(b["status"] == "insufficient" for b in blocks):
        gaps.append("当日部分阻断缺少独立回执验证")
    if not stored:
        return _result(item, "failed", "量化原分缺少关联冻结输入", evidence)
    snapshot = json.loads(stored["payload"])
    if item.get("purpose") == "predecessor" and (
        row["id"] != item["predecessor_id"] or instant(row["observed_at"]) >= instant(item["switched_at"])
        or _active_route(primary, item["symbol"], instant(row["observed_at"])) != item["route"]
    ):
        failures.append("切版前原分与当时的生效记录不符")
    registration = item.get("release", {}).get("registration")
    if registration and (factor_catalog.fingerprint(record) != registration["original_sha256"]
                         or factor_catalog.fingerprint(snapshot) != registration["snapshot_sha256"]):
        failures.append("切版首分与正式切换登记的原分或冻结输入不符")
    if (
        digest(snapshot) != row["snapshot_id"]
        or digest({k: v for k, v in record.items() if k != "record_id"}) != row["id"]
    ):
        failures.append("原分或输入指纹不符")
    if (
        (
            record.get("symbol"),
            record.get("date"),
            record.get("model_version"),
            record.get("record_id"),
            record.get("input_snapshot_id"),
            record.get("record_kind"),
        )
        != (item["symbol"], item["session"], item["model_version"], row["id"], row["snapshot_id"], "original")
        or (
            item["route"].get("model_definition_id")
            and record.get("model_definition_id") != item["route"]["model_definition_id"]
        )
        or (snapshot.get("symbol"), snapshot.get("requested_target"), snapshot.get("kind"))
        != (item["symbol"], item["session"], "current_capture")
    ):
        failures.append("原分与生效模型、标的、交易日或冻结输入不符")
    if not item["route"].get("model_definition_id"):
        gaps.append("当时模型定义指纹缺少登记")
    if instant(stored["collected_at"]) > instant(row["observed_at"]):
        failures.append("输入归档时间晚于原分")
    admission = json.loads(proof["payload"]) if proof else {}
    evidence["admission_id"] = admission.get("id")
    if not admission:
        gaps.append("缺少绑定该笔原分的准入回执")
    elif (
        admission.get("status") != "passed"
        or admission.get("record_id") != row["id"]
        or admission.get("snapshot_id") != row["snapshot_id"]
        or admission.get("target") != item["session"]
        or admission.get("model_version") != item["model_version"]
        or admission.get("id") != digest({k: v for k, v in admission.items() if k != "id"})
    ):
        failures.append("原分准入回执不符")
    else:
        evidence["admission_checked_at"] = admission["checked_at"]
        if instant(admission["checked_at"]) > instant(row["observed_at"]):
            gaps.append("原分生成当时缺少绑定该输入的准入回执")
    from .scoring_input_guard import active as guarded_inputs
    from .scoring_input_guard import quant_check
    archive = None
    if guarded_inputs(instant(row["observed_at"])):
        qualification = admission.get("input_qualification") or {}
        observed = instant(row["observed_at"])
        archive = _archived_catalog(row["id"], admission, observed, qualification.get("catalog_version"))
        checked = quant_check(record, snapshot, observed, **({"replay_catalog": archive} if archive else {}))
        evidence["input_qualification"] = qualification
        if checked.get("feature_timing") != qualification.get("feature_timing"):
            failures.append("当时采用期次、收件时间或陈旧期与冻结依据不符")
        if (qualification.get("status") != "passed" or checked["status"] != "passed"
                or any(qualification.get(k) != checked[k] for k in
                       ("version", "catalog_version", "target", "model_version", "snapshot_sha256", "fields"))):
            failures.append("新原分缺少匹配当时实际输入的用途资格证明")
    frozen = instant(snapshot.get("captured_at") or snapshot.get("collected_at") or stored["collected_at"])
    evidence["frozen_at"] = frozen.isoformat()
    if frozen > instant(row["observed_at"]):
        failures.append("量化输入冻结晚于原分")
    fields = quant_fields(record, snapshot)
    future = sorted({f["field"] for f in fields if
                     (f.get("observation_date") and f["observation_date"] > item["session"])
                     or (f.get("collected_at") and instant(f["collected_at"]) > frozen)})
    unknown_dates = sorted({f["field"] for f in fields if not f.get("observation_date")})
    if future:
        evidence["future_fields"] = future
        failures.append("量化冻结输入使用了当时不可见的数据：" + "、".join(future))
    if unknown_dates:
        evidence["undated_fields"] = unknown_dates
        gaps.append("量化输入缺少观察日：" + "、".join(unknown_dates))
    selection = _at_freeze(item, frozen)
    if archive:
        evidence["original_catalog"] = archive["id"]
        selection = dict(item, catalog_version=archive["id"],
                         qualifications=_qualifications(frozen, item["symbol"], QUANT, archive))
    _field_checks(selection, fields, evidence, failures, gaps)
    try:
        replay = recompute_quant(record, snapshot)
        evidence["recomputed"] = replay
        if not all(replay[k] for k in ("score_matches", "factors_match", "inputs_match")):
            failures.append("冻结输入复算原分或分项不同")
    except READ_ERRORS as exc:
        gaps.append("该模型冻结输入未完成复算：" + type(exc).__name__)
    if evidence["after_brief_time"] and not failures:
        proof = _wait_receipt(primary, item, evidence["observed_at"])
        if proof:
            evidence["wait_receipt"] = proof
        else:
            gaps.append("条件延时需由当日简报等待回执确认")
    if not failures and not gaps:
        from .feature_clock_review import review_periods

        evidence["period_review"] = review_periods(primary, item["session"], frozen, fields, snapshot)
    return _finish(item, evidence, failures, gaps)


def _extras(primary, manifest, end, results):
    """Look up actual originals independently, including the model displaced by a midweek cut."""
    start = instant(manifest["start"])
    markets = {a["symbol"]: a["market"] for a in ASSETS}
    lookup = {(r["consumer"], r["symbol"], r["session"]) for r in results}
    scored = {
        (r["evidence"]["record_id"], (i["route"] or {}).get("path"))
        for r, i in zip(results, manifest["expected"], strict=True)
        if r["consumer"] == QUANT and r["evidence"].get("record_id")
    }
    planned = {i["id"]: i for i in manifest["expected"]}
    failures = []

    first = (start.astimezone(LOCAL).date() - timedelta(days=1)).isoformat()
    last = end.astimezone(LOCAL).date().isoformat()
    extras = []

    def inspect(consumer, symbol, day, version, rid, stamp, route):
        if (consumer == AI and (consumer, symbol, day) in lookup) or (rid, route) in scored:
            return
        market = markets.get(symbol)
        due = score_deadline(market, day) if market else None
        observed = instant(stamp)
        if due and due > end and market and day in sessions(day, day, market) and observed >= instant(_close(day, market)):
            return
        if not ((due and start < due <= end) or start < observed <= end):
            return
        key = f"L3|actual|{consumer}|{symbol}|{day}|{digest([route, rid])}"
        item = dict(id=key, symbol=symbol, session=day, consumer=consumer, model_version=version)
        e = dict(outcome="unexpected", attempted=True, record_id=rid, observed_at=stamp, route=route, fields_seen=[])
        if due and due <= start:
            e["outcome"] = "late_catchup"
        frozen_at = None
        if consumer == AI:
            with ai_observation_store._db(primary) as conn:
                row = conn.execute(
                    "SELECT snapshot,result,metadata,enqueued_at FROM judgments WHERE symbol=? AND session=?",
                    (symbol, day),
                ).fetchone()
                snapshot, reply, metadata = (json.loads(row[k]) for k in ("snapshot", "result", "metadata"))
                frozen_at = instant(snapshot["as_of"])
                e.update(
                    snapshot_sha256=digest(snapshot),
                    score=reply.get("score"),
                    reply=reply,
                    skill_version=metadata.get("skill_version"),
                    fields_seen=ai_fields(snapshot),
                    evidence_ids=reply.get("evidence_ids"),
                )
        else:
            with connection(Path(route), readonly=True) as conn:
                rec = conn.execute("SELECT payload,snapshot_id FROM score_records WHERE id=?", (rid,)).fetchone()
                record = json.loads(rec["payload"])
                e.update(score=record.get("score"), snapshot_id=rec["snapshot_id"])
                snap = (
                    conn.execute("SELECT payload,collected_at FROM score_snapshots WHERE id=?", (rec["snapshot_id"],)).fetchone()
                    if _has(conn, "score_snapshots")
                    else None
                )
                if snap:
                    snapshot = json.loads(snap["payload"])
                    e["snapshot_hash_matches"] = digest(snapshot) == rec["snapshot_id"]
                    e["fields_seen"] = quant_fields(record, snapshot)
                    if e["snapshot_hash_matches"]:
                        frozen_at = instant(snapshot.get("captured_at") or snapshot.get("collected_at") or snap["collected_at"])
        e["catalog_version"] = load_catalog(frozen_at)["version"] if frozen_at else None
        rules = eligible_fields(frozen_at, symbol, consumer) if frozen_at else []
        pair = _paired_witnesses(primary, symbol, day, frozen_at, rules, e["fields_seen"]) if consumer == AI else {}
        input_check = None
        if consumer == AI:
            input_check = _inspect_ai_input(primary, symbol, day, snapshot, metadata, row["enqueued_at"])
            if input_check:
                e["production_input_check"] = input_check
        if pair:
            e["paired_receipts"] = pair
        e["unqualified"], e["qualification_unknown"] = assess_fields(
            e["fields_seen"], rules, bool(e["catalog_version"]), pair, input_check
        )
        extras.append(
            {**_result(item, "failed", "发现未与当周生效登记匹配的实际原分或跨周补分", e), "unexpected": True}
        )

    for path in manifest["routes"]:
        try:
            with connection(Path(path), readonly=True) as conn:
                if not _has(conn, "score_records"):
                    continue
                actual = conn.execute(
                    """SELECT id,symbol,date,model_version,observed_at FROM score_records WHERE
                        record_kind='original' AND julianday(observed_at)<=julianday(?) AND
                        (date BETWEEN ? AND ? OR julianday(observed_at)>julianday(?))""",
                    (end.isoformat(), first, last, start.isoformat()),
                ).fetchall()
            for row in actual:
                inspect(QUANT, row["symbol"], row["date"], row["model_version"], row["id"], row["observed_at"], path)
        except READ_ERRORS as exc:
            failures.append((QUANT, path, type(exc).__name__))
    try:
        with ai_observation_store._db(primary) as conn:
            actual = (
                conn.execute(
                    """SELECT symbol,session,generated_at,metadata FROM judgments WHERE state='saved'
                        AND julianday(generated_at)<=julianday(?) AND (session BETWEEN ? AND ? OR julianday(generated_at)>julianday(?))""",
                    (end.isoformat(), first, last, start.isoformat()),
                ).fetchall()
                if conn
                else []
            )
        for row in actual:
            inspect(
                AI,
                row["symbol"],
                row["session"],
                json.loads(row["metadata"]).get("model"),
                f"{row['symbol']}:{row['session']}",
                row["generated_at"],
                "AI",
            )
    except READ_ERRORS as exc:
        failures.append((AI, "AI", type(exc).__name__))
    for consumer, path, error in failures:
        # Preserve the rest of the audit when a companion or AI store is unreadable.
        affected = [
            r
            for r in results
            if r["consumer"] == consumer and (consumer == AI or (planned[r["id"]]["route"] or {}).get("path") == path)
        ]
        if not affected:
            affected = [r for r in results if r["consumer"] == consumer]
        if not affected:
            raise ValueError("无法完成额外原分反查：" + error)
        for result in affected:
            result.update(status="unchecked", reason="实际原分反查未完成：" + error)
            result["evidence"].setdefault("reverse_failures", []).append({"path": path, "error": error})
    return extras


def audit_production(db, manifest, asof, catalog):
    db, end = Path(db), _at(asof)
    if end != instant(manifest["asof"]) or catalog.get("version") != manifest["catalog_version"]:
        raise ValueError("L3 audit cutoff or catalog changed after manifest freeze")
    results = []
    for item in manifest["expected"]:
        try:
            result = _audit_ai(db, item, end) if item["consumer"] == AI else _audit_quant(item, end, db)
        except READ_ERRORS as exc:
            result = _result(
                item,
                "unchecked",
                "冻结记录读取或校验未完成：" + type(exc).__name__,
                {"outcome": "unknown", "fields_seen": []},
            )
        results.append(result)
    return results + _extras(db, manifest, end, results)

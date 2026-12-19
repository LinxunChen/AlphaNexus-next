"""Project the latest closed session in each market into the read-only factor catalogue."""

from copy import copy
from pathlib import Path

from .asset_catalog import ASSETS
from .factor_catalog import eligible_fields, fingerprint, load_catalog
from .factor_daily_inputs import ai_input, quant_inputs
from .factor_production import AI, QUANT, READ_ERRORS, _paired_witnesses, registered_paths
from .factor_production_inputs import assess_fields, instant
from .market_clock import timing
from .market_notifications import score_deadline


def _add_item(items, template, key, level, variant, source, use):
    if key not in items:
        items[key] = dict(template, id=key, tier=level, variants=[], fields=[], uses=[], sources=[])
    item = items[key]
    for name, value in (("fields", variant["field"]), ("uses", use), ("sources", source)):
        if value not in item[name]:
            item[name].append(value)
    if variant not in item["variants"]:
        item["variants"].append(variant)
    return item


def _use_check(field, day, when, version, origin, witness):
    try:
        future = (field.get("observation_date") or "") > day or any(
            field.get(k) and instant(field[k]) > when for k in ("collected_at", "published_at", "available_at")
        )
    except (ValueError, TypeError):
        return "资格证据不足", "原始记录中的观察或收件时间无法核对"
    if future:
        return "资格外实用", "观察日超过评分日，或数据在冻结后才可见"
    if field.get("qualified") is False and version and field.get("source") and field.get("source_version"):
        return "资格外实用", (
            "读数的主体、窗口、状态或配对条件未通过" if origin else "该标的、评分用途和来源版本在冻结时没有有效资格"
        )
    if field.get("qualified") is True and origin and witness:
        return "已达 L2", "实际输入与当时用途资格及冻结回执相符"
    return "资格证据不足", "缺少能绑定当时资格、字段和冻结输入的证据"


def _decision(db, project, local, symbol, day, use, run, cutoff):
    when = run.get("frozen", cutoff)
    catalog = load_catalog(when)
    version = catalog.get("version")
    rules = eligible_fields(when, symbol, use)
    if use == QUANT:
        rules.extend(eligible_fields(when, symbol, "备用"))
    selected = {r["key"]: r for r in rules}
    origins = {}
    assignments, links = project["taxonomy"]["assignments"], project["links"]
    for item in catalog["levels"]["L2"]:
        for variant in item["variants"]:
            rule = selected.get(variant.get("qualification_id"))
            if rule is None:
                continue
            key = item["id"]
            _add_item(local["L2"], item, key, "L2", variant, variant["source"], rule["use"])
            assignments[key] = catalog["taxonomy"]["assignments"].get(
                key, assignments.get(key, ["unresolved", "unknown"])
            )
            links[key] = catalog["links"].get(key, [])
            if rule["use"] == use:
                origins[rule["field"], rule["source"], rule["source_version"]] = (key, item, variant)
    versions = project["production"]["versions"]
    if version and version not in versions:
        versions.append(version)
    project["production"]["runs"].append(
        dict(
            asset=symbol,
            session=day,
            use=use,
            status=run["status"],
            reason=run.get("reason", ""),
            model=run.get("model"),
            record=run.get("record_id"),
        )
    )
    if not run["fields"]:
        return
    fields = run["fields"]
    scope_rules = [r for r in rules if r["use"] == use]
    try:
        witnesses = _paired_witnesses(db, symbol, day, when, scope_rules, fields) if use == AI else {}
    except READ_ERRORS:
        witnesses = {}
    assess_fields(fields, scope_rules, bool(version), witnesses)
    for f in fields:
        identity = (f["field"], f["source"], f["source_version"])
        origin = origins.get(identity)
        if origin:
            parent, template, declared = origin
            key = "L3-" + parent.removeprefix("L2-")
            assignments[key], links[key] = assignments[parent], links[parent]
        else:
            key = (
                "L3-actual-"
                + fingerprint([symbol, use, *identity, f.get("subject"), f.get("window", {}).get("method")])[:20]
            )
            template = dict(
                name=f["field"], assets=[symbol], category="待核", kind=f["kind"], summary="该笔评分实取的字段。"
            )
            declared = {}
            assignments[key] = ["unresolved", "unknown"]
        witness = f["witnessed"] and run.get("proof_version") == version
        state, reason = _use_check(f, day, when, version, origin, witness)
        by_use = project["qualification_states"].setdefault(key, {})
        priority = ("已达 L2", "资格证据不足", "资格外实用")
        by_use[use] = max(state, by_use.get(use, state), key=priority.index)
        source = declared.get("source") or f["source"] or "来源待核"
        variant = dict(
            field=f["field"],
            subject=f.get("subject") or symbol,
            source=source,
            source_id=f["source"],
            version=f["source_version"],
            uses=use,
            asof=day,
            observed=f.get("observation_date"),
            received=f.get("collected_at"),
            revision=f.get("revision"),
            availability_policy=declared.get("availability_policy"),
            unit=f.get("unit") or declared.get("unit"),
            definition=declared.get("definition"),
            window=f.get("window"),
            clock=when.isoformat(),
            clock_rule=declared.get("clock"),
            l2_id=origin[0] if origin else None,
            qualification_id=declared.get("qualification_id"),
            catalog_version=version,
            check=state,
            ref=reason,
            model=run["model"],
            record_id=run["record_id"],
            snapshot_id=run["snapshot_id"],
        )
        _add_item(local["L3"], template, key, "L3", variant, source, use)["dataDate"] = day


def daily_catalog(db, now, current):
    db = Path(db)
    markets = {market: timing(now, market) for market in sorted({a["market"] for a in ASSETS})}
    days = {market: clock["closed_session"] for market, clock in markets.items()}
    first_close = min(clock["actual_close"] for clock in markets.values())
    paths = registered_paths(db, instant(first_close), now) if db.is_file() else {}
    period = (
        "交易日 " + next(iter(days.values()))
        if len(set(days.values())) == 1
        else " · ".join(f"{market} {day}" for market, day in days.items())
    )
    production: dict = dict(days=days, period=period, runs=[], versions=[])
    local: dict[str, dict] = {"L2": {}, "L3": {}}
    taxonomy = dict(current["taxonomy"], assignments=copy(current["taxonomy"]["assignments"]))
    project = dict(
        current,
        levels=dict(current["levels"]),
        taxonomy=taxonomy,
        links=copy(current["links"]),
        production=production,
        qualification_states={},
    )
    for asset in ASSETS:
        symbol, market = asset["symbol"], asset["market"]
        day = days[market]
        due = score_deadline(market, day)
        cutoff = min(now, due)
        for use in (QUANT, AI):
            try:
                if use == AI:
                    runs = [ai_input(db, symbol, day, now)]
                else:
                    runs = quant_inputs(db, symbol, day, now, cutoff, paths.get(symbol, ()))
            except READ_ERRORS as exc:
                runs = [dict(status="证据不足", reason="运行记录无法核对（" + type(exc).__name__ + "）", fields=[])]
            for run in runs:
                if now < due and run["status"] in ("未见原分", "未见原始回复"):
                    run["status"] = "待出"
                _decision(db, project, local, symbol, day, use, run, cutoff)
    for level, items in local.items():
        project["levels"][level] = list(items.values())
    project["counts"] = {level: len(items) for level, items in project["levels"].items()}
    project["qualified_uses"] = {
        k: {u: state == "已达 L2" for u, state in v.items()} for k, v in project["qualification_states"].items()
    }
    production["outside"] = sum("资格外实用" in states.values() for states in project["qualification_states"].values())
    production["unverified"] = sum(
        "资格证据不足" in states.values() for states in project["qualification_states"].values()
    )
    project["basis"] = period + "，按原分和 AI 回复核对冻结输入，资格按对应决策时点计算。"
    project["projection_id"] = fingerprint(
        [current["version"], production, project["levels"]["L2"], project["levels"]["L3"]]
    )
    return project

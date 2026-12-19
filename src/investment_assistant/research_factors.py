"""Translate the full L1 review to an incremental queue. Never infer L2 from screening."""

from collections import Counter
from datetime import timedelta

from . import factor_catalog as cat
from .factor_catalog_review import promotion_receipt, review_candidates
from .research_ledger import LOCAL, event, items, latest, week

READY = "三维合格，待发布资格版本"
BUDGET = {"factor": 5, "explore": 3, "alternative": 2}


def match(identity, grant):
    required = ("asset", "field", "use", "definition", "source", "source_version", "window")
    return (
        all(identity.get(k) is not None and identity[k] == grant.get(k) for k in required)
        and identity.get("cutoff") == grant.get("cutoff", grant.get("clock"))
        and (grant.get("source") != "模型计算" or grant.get("definition_id") == identity.get("model_definition_id"))
    )


def need(c, identity, missing, reason, now):
    for k in ("asset", "field", "definition", "source", "source_version", "use", "window", "cutoff"):
        if not identity.get(k):
            raise ValueError("缺少补证身份 " + k)
    if identity["use"] != "量化评分" or not missing or not reason:
        raise ValueError("仅承接明确的量化研究补证需求")
    key = "need-" + cat.fingerprint(identity)
    if not latest(c, "task", key):
        event(
            c,
            "task",
            key,
            dict(
                asset=identity["asset"],
                identity=identity,
                kind="factor",
                missing=missing,
                restart=reason,
                state="waiting_data",
            ),
            now,
        )
    return key


def advance(c, now, grants):
    tasks = items(c, "task")
    for key, t in tasks.items():
        if t["kind"] == "factor":
            hits = [q for q in grants if match(t["identity"], q)]
            t.update(
                state="qualified" if len(hits) == 1 else "waiting_data",
                grant=cat.fingerprint(hits[0]) if len(hits) == 1 else None,
            )
        elif (
            t["kind"] == "coverage"
            and t["state"] == "waiting_sample"
            and now.astimezone(LOCAL).date().isoformat() >= t["after"]
        ):
            t["state"] = "recheck"
        event(c, "task", key, t, now)
    for key, t in tasks.items():
        if t["kind"] == "experiment" and t["dependencies"] and t["state"] in ("waiting_data", "recheck"):
            t["state"] = (
                "recheck"
                if all(tasks.get(k, {}).get("state") == "qualified" for k in t["dependencies"])
                else "waiting_data"
            )
            event(c, "task", key, t, now)


def discovery(c, rows, now, assets):
    groups = {kind: [] for kind in BUDGET}
    for key, t in items(c, "task").items():
        if t["kind"] == "factor" and t["state"] == "waiting_data":
            groups["factor"].append(key)
    seen = set()
    for rid, x in sorted(rows.items()):
        kind = {"可继续筛选": "explore", "同标的字段已有用途，先查重": "alternative"}.get(x["screening"])
        if not kind:
            continue
        for asset in sorted(set(x["asset"]) & set(assets)):
            identity = {
                k: x.get(k) for k in ("field", "subject", "source", "source_version", "scope", "boundary", "catalog_id")
            }
            family = asset, identity["field"].split("::")[0], identity["subject"]
            if family in seen:
                continue
            seen.add(family)
            key = "l1-" + cat.fingerprint([asset, identity])
            old = latest(c, "task", key)
            if not old or old.get("missing") != x["missing_dimensions"]:
                old = None
                event(
                    c,
                    "task",
                    key,
                    dict(
                        asset=asset,
                        identity=identity,
                        registration=rid,
                        kind=kind,
                        state="screen",
                        missing=x["missing_dimensions"],
                        found=week(now),
                    ),
                    now,
                )
            if not old or old["state"] == "screen":
                groups[kind].append(key)
    touched = items(c, "screen")
    for key, record in touched.items():
        if record["week"] == week(now):
            kind = latest(c, "task", key)["kind"]
            if key not in groups[kind]:
                groups[kind].append(key)
    return {
        k: sorted(
            keys,
            key=lambda key: (touched.get(key, {}).get("week") != week(now), touched.get(key, {}).get("week", ""), key),
        )[: BUDGET[k]]
        for k, keys in groups.items()
    }


def revalidate_implementation(rid, prior, plan, version):
    """A new verifier requires a fresh review, never a change to registered terms."""
    from .source_admission import implementation_hash

    for previous in reversed(cat.releases()):
        if cat._timestamp(previous["effective_from"]) >= cat._timestamp(version["effective_from"]):
            continue
        original = cat._part(previous, "candidates").get(rid)
        if not original or cat.fingerprint(original) != prior:
            continue
        updated = plan.get("implementations", {})
        if (
            not updated
            or not original.get("implementations")
            or original["implementations"].keys() - updated.keys()
            or dict(original, implementations=updated) != plan
        ):
            break
        for ref, sha in updated.items():
            if original["implementations"].get(ref) != sha and implementation_hash(ref) != sha:
                raise ValueError("变更的候选核验程序与本次目录不符")
        return previous["id"]
    raise ValueError("预登记内容变化，需新编号")


def survey(c, db, home, now, assets):
    v = cat._release(now)
    ledger = home / "promotion.sqlite"
    # Keep natural Tuesday and any intervening receipts separate from this research pass.
    prior, link = promotion_receipt(db, v["id"], now)
    review_candidates(db, ledger, now)
    rows, receipt = promotion_receipt(db, v["id"], now, ledger=ledger)
    plans = cat._part(v, "candidates")
    if set(rows) != set(cat._part(v, "origins")["registrations"]):
        raise ValueError("逐项审查不完整")
    from .personal_services import installed
    personal = {}
    if installed(db):
        from .personal_standby import pool
        personal = pool(home, db, now, v)
    current = link and now - cat._timestamp(link["asof"]) < timedelta(days=2)
    for rid, plan in plans.items():
        x = rows[rid]
        old = latest(c, "task", rid)
        if old and old["registration"] != cat.fingerprint(plan):
            earlier = revalidate_implementation(rid, old["registration"], plan, v)
            event(
                c,
                "implementation_review",
                rid,
                dict(
                    previous=earlier,
                    version=v["id"],
                    original=old["registration"],
                    registration=cat.fingerprint(plan),
                    review=receipt,
                ),
                now,
            )
        state = "published" if x.get("qualifications") else "publishable" if x["state"] == READY else "waiting_data"
        if rid in personal:
            state = "published" if x["state"] == READY else "conflict"
        if current and (prior.get(rid, {}).get("progress") or {}).get("failed") and state == "publishable":
            state = "conflict"
        event(
            c,
            "task",
            rid,
            dict(
                asset=plan["rule"]["asset"],
                identity=plan["rule"],
                kind="preregistered",
                registration=cat.fingerprint(plan),
                expires=plan["expires_at"],
                state=state,
                reason=x["state"],
                **({"standby_version": personal[rid]} if rid in personal else {}),
                progress=x.get("progress"),
                next_check=x.get("next_review_at"),
            ),
            now,
        )
    advance(c, now, [q for a in assets for q in cat.eligible_fields(now, a, "量化评分")])
    return dict(
        version=v["id"],
        release_hash=cat.fingerprint(v),
        review=receipt,
        tuesday=link if current else None,
        counts=Counter(x["screening"] for x in rows.values()),
        focus=discovery(c, rows, now, assets),
    )

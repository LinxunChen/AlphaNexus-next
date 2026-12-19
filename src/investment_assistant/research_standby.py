"""Build an append-only standby release from registered validators, never from a caller's verdict."""

import gzip
import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import factor_catalog as cat
from .factor_candidate_evidence import PASS, EvidenceBatch, require
from .research_factors import READY

VALIDATORS = {"local_ecdf_v1": 20, "sec_parent_equity_v1": 1}


def validate(plan, review, at):
    r = plan["rule"]
    p = review["progress"]
    rows = review["evidence"]
    n = VALIDATORS[plan["validator"]]
    require(
        r["role"] == "备用"
        and review["state"] == READY
        and not review["missing_dimensions"]
        and plan["minimum_sessions"] == n
        and p == dict(expected=n, passed=n, failed=[], pending=[])
        and len(rows) == n == len({x["date"] for x in rows}),
        "补证未完整通过",
    )
    require(
        cat._timestamp(plan["expires_at"]) > at
        and all(
            plan["validation_start"] <= e["date"] <= plan["validation_end"]
            and e["dimensions"] == PASS
            and cat._timestamp(plan["registered_at"])
            < cat._timestamp(e["received"])
            <= cat._timestamp(e["cutoff"])
            <= at
            and (
                e["receipt_hash"]
                and e["publication_id"]
                and cat._timestamp(e["published"]) <= cat._timestamp(e["cutoff"])
                if n > 1
                else e["raw_sha256"] and e["snapshot_id"] and e["admission_id"]
            )
            for e in rows
        ),
        "原件、时间或三维证据无效",
    )


def append(catalog, rules, plan, rid, item, variant, ref, start):
    r = plan["rule"]
    require(
        not any(
            q["asset"] == r["asset"] and (q["field"] == r["field"] or rid in q.get("registrations", [])) for q in rules
        ),
        "与已有用途、同义备用或依赖重合",
    )
    key = "standby-" + rid
    record = "L2-" + cat.fingerprint([key, r])[:14]
    require(record not in catalog["taxonomy"]["assignments"] and not any(q["key"] == key for q in rules), "重复资格")
    require(
        all(r["field"] not in x["fields"] for x in catalog["levels"]["L3"] if r["asset"] in x["assets"]),
        "与在用评分依赖重合",
    )
    rule = {
        k: r[k]
        for k in ("asset", "subject", "field", "source", "source_version", "definition", "unit", "boundary", "clock")
    }
    rule.update(
        use="备用",
        qualified_use=r["use"],
        role="备用",
        key=key,
        record_id=record,
        registrations=[rid],
        dependency_type="standby",
        receipt_validator=plan["validator"],
        valid_from=start,
        evidence_expires_at=plan["expires_at"],
        window=r.get("years", r.get("period")),
        baseline_dimensions=[r["definition"], r["clock"], ref["sha256"]],
        evidence="config/factor-library/" + ref["path"],
        evidence_sha256=ref["sha256"],
    )
    rules.append(rule)
    display = {**variant, "qualification_id": key, "uses": "备用", "scope": r["use"] + "备用，未启用"}
    display.pop("registration_id", None)
    levels = catalog["levels"]["L2"]
    levels.append(
        dict(
            id=record,
            tier="L2",
            assets=[r["asset"]],
            fields=[r["field"]],
            sources=[variant["source"]],
            name=item["name"],
            category=item["category"],
            kind=item["kind"],
            summary=r["definition"],
            uses=["备用"],
            variants=[display],
        )
    )
    catalog["counts"]["L2"] = len(levels)
    catalog["taxonomy"]["assignments"][record] = catalog["taxonomy"]["assignments"][item["id"]]
    catalog["links"][record] = [item["id"]]


def build(db, destination, ids, review_rows):
    """Only data files can leave this builder. Install before the future activation time or abort."""
    now = datetime.now(UTC)
    v = cat.releases()[-1]
    require(v == cat._release(now) and ids and len(ids) == len(set(ids)), "基线未启用或候选为空、重复")
    start = (now + timedelta(minutes=30)).isoformat()
    name = "standby-" + cat.fingerprint([v["id"], start, sorted(ids)])[:16]
    dest = Path(destination)
    dest.mkdir(parents=True, exist_ok=False)
    files = deepcopy(v["files"])

    def put(kind, data, compressed=False):
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        path = dest / (name + "-" + kind + ".json" + (".gz" if compressed else ""))
        if compressed:
            raw = gzip.compress(raw, mtime=0)
        path.write_bytes(raw)
        files[kind] = dict(path=path.name, sha256=hashlib.sha256(raw).hexdigest())
        return files[kind]

    catalog = deepcopy(cat._part(v, "catalog"))
    rules = list(cat._part(v, "qualifications"))
    batch = EvidenceBatch(db, v, now, full=True)
    for rid in sorted(ids):
        plan = cat._part(v, "candidates")[rid]
        [(item, variant)] = [
            (i, x) for i in catalog["levels"]["L1"] for x in i["variants"] if x.get("registration_id") == rid
        ]
        prior = review_rows[rid]
        require(prior["state"] == READY and prior["database"] == str(Path(db).resolve()), "独立全量审查不符")
        check = batch.review(plan, item, variant, prior["evidence"])
        validate(plan, check, now)
        require(check["evidence"] == prior["evidence"], "两次独立复核原件不一致")
        r = plan["rule"]
        proof = dict(
            r,
            use="备用",
            qualified_use=r["use"],
            registration=rid,
            plan=cat.fingerprint(plan),
            evidence=check["evidence"],
            checked_at=now.isoformat(),
        )
        append(catalog, rules, plan, rid, item, variant, put("witness-" + rid, proof), start)
    put("catalog", catalog, True)
    put("qualifications", rules)
    new = dict(id=name, effective_from=start, files=files)
    (dest / "versions.json").write_text(
        json.dumps(dict(schema=1, versions=[*cat.releases(), new]), ensure_ascii=False, indent=2) + "\n"
    )
    return new


def weekly(db, version, rule, schedules, asof, original):
    """Re-open the registered source, without inventing a use of the standby field in live scores."""
    if rule.get("dependency_type") != "standby" or rule["use"] != "备用":
        return original
    import sqlite3

    try:
        [rid] = rule["registrations"]
        plan = cat._part(version, "candidates")[rid]
        proof = cat._part(version, "witness-" + rid)
        require(
            not cat.qualification_evidence_issue(version, rule)
            and proof["plan"] == cat.fingerprint(plan)
            and proof["qualified_use"] == rule["qualified_use"]
            and cat.active_qualification(rule, asof),
            "备用资格原件失效",
        )
        batch = EvidenceBatch(db, version, asof, full=True)
        [(item, variant)] = [
            (i, x)
            for i in cat._part(version, "catalog")["levels"]["L1"]
            for x in i["variants"]
            if x.get("registration_id") == rid
        ]
        current = batch.review(plan, item, variant, proof["evidence"])
        validate(plan, current, cat._timestamp(asof))
        require(current["evidence"] == proof["evidence"], "备用原件发生修订")
        days = []
        for s in schedules:
            at = s["deadlines"].get("备用")
            if not at or not cat.active_qualification(rule, at):
                continue
            data = (
                batch.daily(plan["rule"], s["session"], None) if plan["cadence"] == "session" else proof["evidence"][0]
            )
            require(
                data["dimensions"] == PASS and cat._timestamp(data["cutoff"]) <= cat._timestamp(at),
                "当日备用原件不可核对",
            )
            days.append(
                dict(
                    session=s["session"],
                    cutoff=at,
                    dimensions=PASS,
                    status="passed",
                    calculation_sha256=cat.fingerprint(plan["implementations"]),
                    evidence=data,
                    reason="备用独立复算通过",
                )
            )
        status = "passed" if days else "not_applicable"
        return {
            **original,
            "status": status,
            "dimensions": dict.fromkeys(cat.DIMENSIONS, status),
            "reason": "备用原件重验通过" if days else "本周无到期备用班次",
            "evidence": dict(baseline=rule["evidence"], sessions=days, release=version["id"]),
        }
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, ArithmeticError):
        return {
            **original,
            "status": "failed",
            "reason": "备用资格复核未通过",
            "dimensions": dict.fromkeys(cat.DIMENSIONS, "failed"),
        }

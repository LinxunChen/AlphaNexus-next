"""Personal standby pool. Never replace the immutable scoring catalog or grant live use."""

import gzip
import hashlib
import json
from datetime import UTC, datetime

from . import factor_catalog as cat
from . import personal_services as services
from . import research_ledger as ledger
from . import research_standby as standby
from .factor_candidate_evidence import EvidenceBatch, require
from .personal_install import write_new


def part(folder, ref):
    path = folder / ref["path"]
    require(path.parent == folder and path.resolve() == path, "备用证据路径不符")
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == ref["sha256"], "备用证据指纹不符")
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def check_package(folder, version, ids, current):
    base = current["files"]
    files = version["files"]
    changed = {k for k in set(base) | set(files) if base.get(k) != files.get(k)}
    require(changed == {"catalog", "qualifications", *("witness-" + k for k in ids)}, "备用发布范围不符")
    catalog = part(folder, files["catalog"])
    original = cat._part(current, "catalog")
    require(catalog["levels"]["L3"] == original["levels"]["L3"], "不得更改正式依赖")
    before = cat._part(current, "qualifications")
    after = part(folder, files["qualifications"])
    require(after[: len(before)] == before and len(after) == len(before) + len(ids), "不得改写现有资格")
    proofs = {}
    for rid, rule in zip(ids, after[len(before) :], strict=True):
        ref = files["witness-" + rid]
        proof = part(folder, ref)
        require(
            rule["registrations"] == [rid]
            and rule["use"] == rule["role"] == "备用"
            and rule["dependency_type"] == "standby"
            and rule["evidence_sha256"] == ref["sha256"]
            and rule["valid_from"] == version["effective_from"]
            and proof["registration"] == rid
            and proof["use"] == "备用",
            "备用身份不符",
        )
        proofs[rid] = proof
    return proofs


def pool(home, db, at, current):
    """Re-open each original against today's validator. Never trust an old 'published' label."""
    path = home / "standby"
    if not path.exists():
        return {}
    require(path.resolve() == path, "备用目录不能是链接")
    active = {}
    for receipt in sorted(path.glob("*/accepted.json")):
        require(receipt.resolve() == receipt, "备用登记不能是链接")
        row = json.loads(receipt.read_bytes())
        version = row["version"]
        if cat._timestamp(version["effective_from"]) > at or row["base"] != cat.fingerprint(current):
            continue
        require(row["primary"] == str(db), "备用登记不属于本机")
        proofs = check_package(receipt.parent / "overlay/config/factor-library", version, row["ids"], current)
        batch = EvidenceBatch(db, current, at, full=True)
        for rid, proof in proofs.items():
            plan = cat._part(current, "candidates")[rid]
            if cat._timestamp(plan["expires_at"]) <= at:
                continue
            require(rid not in active and proof["plan"] == cat.fingerprint(plan), "备用资格重叠或已变更")
            [(item, variant)] = [
                (item, x)
                for item in cat._part(current, "catalog")["levels"]["L1"]
                for x in item["variants"]
                if x.get("registration_id") == rid
            ]
            result = batch.review(plan, item, variant, proof["evidence"])
            standby.validate(plan, result, at)
            require(result["evidence"] == proof["evidence"], "备用原件已修订")
            active[rid] = version["id"]
    return active


def publish(home, now):
    from . import research_cycle as cycle
    from .factor_catalog_review import promotion_receipt, review_candidates

    db = cycle.DB
    binding = cycle.active(home, now)
    with ledger.ledger(home) as c:
        quality = cycle.quality(db, now)
        plan = cycle.reviewed_plan(c, home, now, quality)
        ids = sorted(
            k
            for k, task in ledger.items(c, "task").items()
            if k in plan["due"]
            and task["state"] == "publishable"
            and task["asset"] in plan["available"]
            and task["asset"] not in quality["blocked"]
        )
    if not ids:
        return dict(published=[], scope="standby_only")
    current = cat.releases()[-1]
    folder = home / "standby" / now.strftime("%Y%m%dT%H%M%S%f")
    require(folder.resolve() == folder, "备用目录不能是链接")
    for path in folder.parent.glob("*/accepted.json"):
        require(path.resolve() == path, "备用登记不能是链接")
        previous = json.loads(path.read_bytes())
        require(not set(ids).intersection(previous["ids"]), "已有备用登记，禁止重复发布")
    folder.mkdir(parents=True)
    independent = folder / "independent.sqlite"
    review_candidates(db, independent, now, full=True)
    rows, _ = promotion_receipt(db, current["id"], now, ledger=independent)
    dest = folder / "overlay/config/factor-library"
    version = standby.build(db, dest, ids, rows)
    check_package(dest, version, ids, current)
    require(
        services.binding(db) == binding
        and current == cat.releases()[-1]
        and datetime.now(UTC) < cat._timestamp(version["effective_from"]),
        "研究版本变化或已超过时限",
    )
    write_new(folder / "accepted.json", dict(primary=str(db), version=version, ids=ids, base=cat.fingerprint(current)))
    return dict(published=ids, scope="standby_only", effective_from=version["effective_from"])

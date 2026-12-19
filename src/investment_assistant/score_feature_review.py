"""Read use-specific grants; isolate draft evidence from the published catalog."""

import json
from pathlib import Path

from .factor_candidate import check_fields
from .factor_catalog import eligible_fields, fingerprint, load_catalog
from .score_promotion_research import checked


def declaration(grant):
    return dict(
        qualification_id=grant["key"],
        field=grant["field"],
        source=grant["source"],
        source_version=grant["source_version"],
        role="optional" if grant.get("requires_qualification") else "required",
    )


def inventory(asset, at, identity, fields):
    catalog = load_catalog(at)
    approved = eligible_fields(at, asset, "量化评分")
    current = check_fields(asset, "量化评分", [declaration(g) for g in fields], at, identity)
    ai = eligible_fields(at, asset, "AI评分")
    l1 = [
        dict(id=r["id"], name=r["name"], fields=r["fields"], sources=r["sources"])
        for r in catalog["levels"]["L1"]
        if asset in r["assets"]
    ]
    return dict(at=at, catalog=catalog["version"], production=current, quant=approved, ai=ai, research=l1)


def draft(review, root):
    """Validate evidence packages for local review. Never issue a grant."""
    keys = ("asset", "field", "use", "source", "source_version", "window", "cutoff", "definition")
    if any(not review.get(k) for k in keys) or review["use"] != "量化评分":
        raise ValueError("缺少本标的量化评分用途、来源或时间定义")
    if review["source"] == "模型计算":
        keys += ("model_version", "model_definition_id")
        if not all(review.get(k) for k in keys):
            raise ValueError("计算字段缺少版本或定义")
    identity = {k: review[k] for k in keys}
    problems = []
    for axis in ("accuracy", "timeliness", "reproducibility"):
        ref = review["proofs"].get(axis)
        if not ref:
            problems.append(axis)
            continue
        proof = json.loads(checked(Path(root), ref).read_text())
        if proof.get("identity") != identity or proof.get("axis") != axis or not proof.get("observations"):
            raise ValueError("不匹配的本地补证 " + axis)
        for raw in proof.get("sources", []):
            checked(Path(root), raw)
        if proof.get("verified") is not True or not proof.get("sources"):
            problems.append(axis)
    return dict(
        identity=identity,
        digest=fingerprint(review),
        missing=problems,
        local_status="blocked" if problems else "ready_for_review",
        active=False,
        request=review,
    )

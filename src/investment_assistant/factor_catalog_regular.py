"""Frozen reader for the December 11 regular-session Treasury qualification."""
from . import factor_catalog as catalog
from .factor_catalog_values import WitnessError, _read_ai_rules


def read_ai_fields(db, asset, session, cutoff, fields, *, qualification_asof=None):
    instant = catalog._timestamp(cutoff)
    qualified_at = catalog._timestamp(qualification_asof) if qualification_asof is not None else instant
    if qualified_at < instant:
        raise ValueError("准入核验早于输入冻结")
    approved = {r["key"]: r for r in catalog.eligible_fields(qualified_at, asset, "AI评分")}
    fields = list(fields)
    result = _read_ai_rules(db, asset, session, instant, fields, approved, qualified_at)
    selected = {r["key"]: r["field"] for r in fields if r.get("key") in approved}
    for key, name in selected.items():
        if approved[key].get("calculation_family") == "gold_ai_treasury_regular_v1" and result[name]["status"] == "passed":
            from .gold_ai_treasury import verify_regular_receipt

            try:
                scope = catalog._part(catalog._release(qualified_at), "gold_ai_treasury_regular")["calendar"]
                verify_regular_receipt(result[name], session, instant, scope)
            except WitnessError as exc:
                current = result[name]
                current.update(status=exc.status, reason=str(exc))
                current["dimensions"][exc.dimension] = exc.status
                current.pop("value", None)
                current.pop("value_sha256", None)
        partner_key = approved[key].get("paired_qualification")
        if not partner_key:
            continue
        current = result[name]
        other = result.get(selected.get(partner_key))
        if current["status"] == "passed" and (not other or other["status"] != "passed"):
            reason = "该用途须同时取得合格的配对字段"
            if other:
                reason += "：" + other["reason"]
            current.update(
                status=other["status"] if other else "failed",
                reason=reason,
                dimensions=dict(other["dimensions"]) if other else dict.fromkeys(catalog.DIMENSIONS, "failed"),
            )
            if other and other.get("awaiting_observation"):
                current["awaiting_observation"] = True
            for field in ("value", "value_sha256"):
                current.pop(field, None)
    return result

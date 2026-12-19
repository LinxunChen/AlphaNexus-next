"""Minimum evidence for a daily AI judgment, independent of the quantitative model."""

from datetime import timedelta

from .pipeline import digest

VERSION = "factor-ai-inputs-v7-evidence"


def preparation_time(market, session):
    from .market_notifications import session_brief_time

    return session_brief_time(market, session) - timedelta(minutes={"US": 10, "CN": 15}[market])


def judgment_version(metadata, currency, index):
    identity = ["dashboard-ai-observation", metadata["model"], metadata["effort"], metadata["skill_version"],
                currency, index]
    proof = metadata.get("input_qualification") or {}
    if proof.get("input_contract") == VERSION:
        identity.extend([VERSION, proof["rules_sha256"]])
    return digest(identity)


def validate(policy):
    assets = policy["assets"]
    requirements = policy["minimum_evidence"]
    if set(assets) != set(requirements):
        raise ValueError("最低证据与标的清单不符")
    for symbol, rules in assets.items():
        spec = requirements[symbol]
        first = set(spec["primary"])
        second = set(spec.get("fallback", first))
        fields = {r["field"] for r in rules}
        required = {r["field"] for r in rules if r["role"] == "required"}
        if (not (first | second) <= fields or first & second != required or "quote.close" not in required
                or any(card + ".value" not in fields or not any(n.startswith(card + ".display_p") for n in fields)
                       for card in spec["paired_cards"])
                or len(fields) != len(rules) or not all(r.get("qualification_id") for r in rules)
                or ("fallback" in spec and (not spec.get("context") or second == first))):
            raise ValueError("最低证据与必需字段不符")


def select(spec, fields, evidence, omitted):
    """Prune unmatched readings before choosing a complete route. Repeat after dashboard verification."""
    def drop(name, reason):
        fields.pop(name)
        omitted[name] = reason

    for name in list(fields):
        card, _, attr = name.rpartition(".")
        if not attr.startswith(("display_p", "change")):
            continue
        base = card + ".value"
        entry = fields[name]
        source = fields.get(base)
        publication = (evidence.get(name) or {}).get("publication_id")
        if (not source or not entry.get("revision") or publication is None
                or publication != (evidence.get(base) or {}).get("publication_id")
                or any(entry.get(k) != source.get(k) for k in ("revision", "observation_date", "source", "source_version"))):
            drop(name, "与原值缺少同日同来源的发布回执")
    for name in list(fields):
        card, _, attr = name.rpartition(".")
        if (attr == "value" and card in spec["paired_cards"]
                and not any(k.startswith(card + ".display_p") for k in fields)):
            drop(name, "原值缺少同日同修订的历史分位")
    for route in ("primary", "fallback"):
        if route in spec and set(spec[route]) <= fields.keys():
            return route, []
    return "insufficient", sorted(set(spec["primary"]) - fields.keys())


def wait_for_primary(proof, market, session, now):
    return proof.get("selection") == "fallback" and now < preparation_time(market, session)

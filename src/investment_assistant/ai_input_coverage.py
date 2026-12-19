"""Check planned AI inputs even when no usable value was ever sent."""
from .factor_ai_shadow import _policy_at
from .factor_catalog import eligible_fields


def pending_qualifications(at):
    policy = _policy_at(at)
    if not policy:
        return []
    pending = []
    for symbol, rules in policy["assets"].items():
        granted = eligible_fields(at, symbol, "AI评分")
        for rule in rules:
            identity = {k: rule[k] for k in ("field", "source", "source_version")}
            matches = [q for q in granted if all(q[k] == v for k, v in identity.items())
                       and rule.get("qualification_id", q["key"]) == q["key"]]
            if len(matches) != 1:
                pending.append(dict(asset=symbol, use="AI评分", **identity, policy=policy["version"],
                                    reason="缺少对应资格" if not matches else "资格不唯一"))
    return pending

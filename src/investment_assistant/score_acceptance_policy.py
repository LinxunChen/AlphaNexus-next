"""One authority for primary/auxiliary meaning and support requirements."""

import json
from pathlib import Path


def rules(version="v4"):
    if version not in {"v4", "v5", "v6", "v7"}:
        raise ValueError("unknown score meaning policy version")
    return json.loads((Path(__file__).resolve().parents[2] / f"research/contracts/score-meaning-{version}.json").read_text())


def for_role(role, *, version="v4"):
    if role not in {"primary", "auxiliary"}:
        raise ValueError("explicit primary or auxiliary sampling role required")
    policy = rules(version)
    support, semantic = dict(policy["support"]), dict(policy["semantic_rules"])
    if role == "auxiliary":
        support["minimum_remaining_n"] = policy["auxiliary_minimum_remaining_n"]
        semantic["neutral_tolerance"] = policy["auxiliary_neutral_tolerance"]
    return support, semantic

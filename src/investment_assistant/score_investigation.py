"""Bind each explanation to the specific path reviewed. Never clear by enumeration."""

import json
from datetime import date

from .score_promotion_research import checked


class BoundReview(dict):
    """Only locally checked observations, or the frozen pre-upgrade recovery path."""


def verified_review(review, definition, daily_sha256, cutoff, base):
    """Use the intersection of signed-off items and independently bound observations.

    The evidence file is immutable. A missing observation stays pending and a
    negative finding remains a failure even if another trigger is unresolved.
    """
    if review.get("status") == "failed":
        return review
    binding = dict(
        model_definition_id=definition, daily_sha256=daily_sha256, as_of=cutoff, evidence_id=review.get("evidence_id")
    )
    valid = []
    evidence = json.loads(checked(base, review["source"]).read_text())
    if isinstance(evidence, dict) and all(evidence.get(k) == v for k, v in binding.items()):
        observations = evidence.get("observations", {})
        decisions = review.get("decisions", {})
        if isinstance(observations, dict) and isinstance(decisions, dict):
            for key, finding in decisions.items():
                fact = observations.get(key)
                if not isinstance(fact, dict) or not isinstance(finding, dict):
                    continue
                if not all(
                    isinstance(finding.get(k), str) and finding[k].strip()
                    for k in ("cause", "counterexample", "reviewer")
                ):
                    continue
                if not fact.get("measurement") or not fact.get("formula") or not fact.get("input"):
                    continue
                if finding.get("status") == "failed":
                    return dict(review, status="failed", conclusion=finding["cause"])
                if finding.get("status") == "passed" and finding.get("evidence_id") == binding["evidence_id"]:
                    valid.append(key)
    if review.get("expires_on") and date.fromisoformat(review["expires_on"]) < date.fromisoformat(cutoff):
        valid = []
    return BoundReview(review, resolved_triggers=sorted(valid))

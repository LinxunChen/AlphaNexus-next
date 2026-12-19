"""Current reading of frozen quality evidence; numerical research gates stay versioned."""

import json
from functools import lru_cache
from pathlib import Path

CONTRACTS = Path(__file__).resolve().parents[2] / "research/contracts"


@lru_cache(maxsize=1)
def standard():
    return json.loads((CONTRACTS / "score-history-quality-v1.json").read_text())


def economic_ratings(checks):
    return {name: checks[name] for name in standard()["economic_ratings"]}


@lru_cache(maxsize=1)
def _concentration_limits():
    spec = standard()["concentration"]
    rules = json.loads((CONTRACTS / spec["policy"]).read_text())
    return rules[spec["width_field"]], rules[spec["review_threshold_field"]]


def concentration_review(mass):
    """Compare the unrounded daily share, independently of economic qualification."""
    width, threshold = _concentration_limits()
    return dict(width=width, share=mass, threshold=threshold, review_triggered=mass > threshold,
                economic_veto=standard()["concentration"]["economic_veto"])

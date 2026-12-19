"""A historic summary is replayed from the exact schema of its frozen manifest."""

from investment_assistant.factor_weekly import _headlines


def test_pending_qualifications_only_appear_when_frozen():
    manifest = {"production": {"expected": []}, "inspection_revision": 2}
    items = {"L1": [], "L2": [], "L3": []}
    legacy = _headlines(manifest, items)
    assert "pending_ai_qualifications" not in legacy
    for pending in ([], [{"asset": "QQQM", "field": "DFII10.value"}]):
        manifest["production"]["pending_ai_qualifications"] = pending
        assert _headlines(manifest, items) == dict(legacy, pending_ai_qualifications=pending)

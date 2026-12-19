from copy import deepcopy
from datetime import UTC, datetime

import pytest

from investment_assistant import (
    factor_catalog as cat,
)
from investment_assistant import (
    research_factors as f,
)
from investment_assistant import (
    research_ledger as l,
)
from investment_assistant import (
    research_standby as s,
)


def test_targeted_dependency_only(tmp_path):
    now = datetime.now(UTC)
    ident = dict(
        asset="x",
        use="量化评分",
        field="a",
        definition="a",
        source="vendor",
        source_version="v1",
        window=12,
        cutoff="close",
    )
    with l.ledger(tmp_path, write=True) as c:
        dep = f.need(c, ident, ["accuracy"], "missing", now)
        assert f.need(c, ident, ["accuracy"], "missing", now) == dep
        l.event(c, "task", "resume", dict(kind="experiment", dependencies=[dep], state="waiting_data"), now)
        for change in (
            dict(use="AI评分"),
            dict(asset="y"),
            dict(window=6),
            dict(source_version="v2"),
            dict(cutoff="later"),
        ):
            f.advance(c, now, [{**ident, **change}])
            assert l.latest(c, "task", "resume")["state"] == "waiting_data"
        f.advance(c, now, [ident])
        assert l.latest(c, "task", "resume")["state"] == "recheck"
        f.advance(c, now, [])
        assert l.latest(c, "task", "resume")["state"] == "waiting_data"


def test_only_standby_append():
    v = next(x for x in cat.releases() if x["id"] == "2026-12-13.l1-forward-review.v2")
    for rid, p in cat._part(v, "candidates").items():
        catalog = deepcopy(cat._part(v, "catalog"))
        rules = list(cat._part(v, "qualifications"))
        [(i, x)] = [(i, x) for i in catalog["levels"]["L1"] for x in i["variants"] if x.get("registration_id") == rid]
        args = (catalog, rules, p, rid, i, x, dict(path="e", sha256="a"), p["validation_end"])
        s.append(*args)
        assert rules[-1]["use"] == "备用" and not rules[-1].get("card")
        assert catalog["levels"]["L3"] == cat._part(v, "catalog")["levels"]["L3"]
        with pytest.raises(ValueError):
            s.append(*args)


def test_proof_requires_complete_session_evidence():
    v = next(x for x in cat.releases() if x["id"] == "2026-12-13.l1-forward-review.v2")
    p = next(p for p in cat._part(v, "candidates").values() if p["cadence"] == "session")
    rows = [
        dict(
            date=d,
            dimensions=s.PASS,
            received=d + "T08:00+00:00",
            published=d + "T08:05+00:00",
            cutoff=d + "T10:00+00:00",
            receipt_hash="real",
            publication_id=d,
        )
        for d in p["sessions"]
    ]
    review = dict(
        progress=dict(expected=20, passed=20, pending=[], failed=[]),
        missing_dimensions={},
        state=f.READY,
        evidence=rows,
    )
    now = cat._timestamp(rows[-1]["cutoff"])
    s.validate(p, review, now)
    for edit in [dict(received="2028-01-01"), dict(receipt_hash=None), dict(dimensions={})]:
        with pytest.raises(ValueError):
            s.validate(p, dict(review, evidence=[*rows[:-1], {**rows[-1], **edit}]), now)
    with pytest.raises(ValueError):
        s.validate(p, review, cat._timestamp(p["expires_at"]))

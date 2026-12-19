from investment_assistant import feature_clock_review as clock

DAY = "2026-12-14"
OLD = "2026-12-10"
FRI = "2026-12-11"
NOW = DAY + "T18:10:00+08:00"
LATE = DAY + "T18:11:00+08:00"


def raw(name, date=OLD, endpoint=DAY):
    return dict(field=name, kind="raw", observation_date=date, adopted_session=endpoint)


def rows(*items):
    return dict(collected_at=NOW, observations=[dict(date=OLD, value=2), *items])


def review(fields, **series):
    return clock.review_periods(None, DAY, NOW, fields, dict(series=series))


def test_weekly_review_uses_current_endpoints_only():
    fields = [raw("DGS2"), raw("DGS2", "2026-09-11", "2026-09-15")]
    checks = review(fields, DGS2=rows(dict(date=FRI, value=3)))
    assert checks == [dict(field="DGS2", adopted=OLD, latest=FRI, status="review")]
    assert clock.weekly_review([dict(evidence={})]) == {}
    row = dict(symbol="QQQM", session=DAY, model_version="old", evidence=dict(period_review=checks))
    assert clock.weekly_review([row])["period_review"]["review"][0]["latest"] == FRI
    assert review([raw("DGS2", FRI)], DGS2=rows(dict(date=FRI, value=3)))[0]["status"] == "matched"


def test_no_future_or_withdrawn_period_and_no_unpaired_rate():
    for bad in (
        dict(received_at=LATE),
        dict(source_available_at=LATE),
        dict(first_available_at=LATE),
        dict(visible_at=LATE),
        dict(withdrawn=True),
        dict(status="conflict"),
        dict(value=None),
        dict(value=float("nan")),
        dict(date="2026-12-15"),
    ):
        newer = dict(date=DAY, value=1) | bad
        checks = review([raw("cd1y"), raw("cn1y")], cd1y=rows(newer), cn1y=rows(dict(date=DAY, value=3)))
        assert {r["status"] for r in checks} == {"matched"}
    missing = review([raw("cn1y")], cn1y=rows())
    assert missing[0]["status"] == "unknown"


def test_same_session_and_publication_clocks():
    check = review([raw("market800_pb")], market800_pb=rows(dict(date=DAY, value=1)))[0]
    assert (check["status"], check["latest"]) == ("review", DAY)
    assert review([raw("dy")], dy=dict(rows(), collected_at=LATE))[0]["status"] == "unknown"
    dup = rows(dict(date=OLD, value=8))
    assert review([raw("dy")], dy=dup)[0]["status"] == "unknown"
    ppi = dict(
        collected_at=NOW,
        observations=[
            dict(date=OLD, reference_date="2026-11-30", value=2),
            dict(date="2027-01-10", reference_date="2026-12-31", value=1),
        ],
    )
    assert review([raw("ppi", "2026-11-30")], ppi=ppi)[0]["status"] == "matched"
    peak = raw("index_total", "2025-12-14")
    assert review([peak, raw("index_total", DAY)], index_total=rows(dict(date=DAY, value=4)))[0]["status"] == "matched"


def test_financials_require_both_documents_and_protect_revisions():
    row = {k: 1 for k in clock._FINANCIALS} | dict(
        report_date="2026-09-30", filed=DAY, release_date=OLD, raw_sha256="1" * 64, effective_date="2026-12-15"
    )

    def status(**changes):
        docs = dict(collected_at=NOW, verification=dict(status="passed"), reports=[row | changes])
        return review([raw("equivalent_b_shares", "2026-06-30")], financials=docs)[0]["status"]

    assert status() == "review"
    assert status(revision_effective_date="2026-12-15") == "unknown"
    assert status(release_date=None) == "unknown"
    assert status(received_at=LATE) == "unknown"
    assert status(equivalent_b_shares=None) == "unknown"


def test_gold_reads_at_freeze_and_cannot_infer_a_missing_receipt(monkeypatch):
    assert review([raw("DFII10")])[0]["status"] == "unknown"

    def later(primary, day, frozen):
        assert frozen == clock.instant(NOW)
        return FRI

    monkeypatch.setattr(clock, "_gold_period", later)
    checks = review([raw("DFII10"), raw("DFII10_chg60"), raw("ECB_FIXED6_CHANGE", FRI)])
    assert [r["status"] for r in checks] == ["review", "review", "matched"]
    assert review([raw("ECB_FIXED6_CHANGE")])[0]["status"] == "unknown"

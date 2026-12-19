from investment_assistant.factor_weekly import _headlines


def slot(consumer, *, record_id=None, field="quote.close", outcome="scored", version="v1", missing=()):
    return dict(id=consumer, symbol="BRK-B", consumer=consumer, session="2026-12-07",
                status="passed", reason="已核实", evidence=dict(
                    catalog_version=version, outcome=outcome, missing_required=list(missing),
                    fields_seen=[dict(record_id=record_id, qualified=True, field=field, source="tiingo",
                                      source_version="daily")] if record_id else []))


def failed_use():
    return dict(id="v1/q1", record_id="shared", asset="BRK-B", use="AI评分", field="quote.close",
                source="tiingo", source_version="daily", status="failed", reason="资格异常",
                evidence=dict(release="v1", sessions=[dict(session="2026-12-07", status="failed")]))


def summary(rows, qualification):
    return _headlines(dict(inspection_revision=2, production=dict(expected=rows)),
                      dict(L1=[], L2=[qualification], L3=rows))


def test_shared_catalog_record_does_not_transfer_impact_between_consumers_or_releases():
    actual = slot("量化评分", record_id="shared")
    separate = slot("AI评分", record_id="other")
    result = summary([actual, separate], failed_use())
    assert result["L2_production_impacts"] == []
    assert len(result["alerts"]["weak"]) == 1

    different_release = slot("AI评分", record_id="shared", version="v2")
    result = summary([actual, different_release], failed_use())
    assert not result["L2_production_impacts"]
    assert result["alerts"]["impact_unconfirmed"]

    sibling = slot("AI评分", record_id="shared", field="quote.history")
    assert not summary([sibling], failed_use())["L2_production_impacts"]
    different_input = dict(failed_use(), production_binding=None)
    assert summary([sibling], different_input)["alerts"]["impact_unconfirmed"]
    used = slot("AI评分", record_id="shared", outcome="insufficient_basis")
    assert summary([used], failed_use())["L2_production_impacts"][0]["production_checks"] == ["AI评分"]


def test_verified_pause_names_missing_field_without_counting_it_as_used():
    paused = slot("AI评分", outcome="blocked", missing=["quote.close"])
    paused.update(catalog_version="v1", qualifications=[
        dict(field="quote.close", source="tiingo", source_version="daily")])
    result = summary([paused], failed_use())
    assert not result["L2_production_impacts"]
    assert not result["alerts"]["weak"]
    assert {"生产已暂停出分", "必需输入阻断出分"} <= {r["issue"] for r in result["alerts"]["strong"]}
    paused["qualifications"].append(dict(field="quote.close", source="backup", source_version="alternative"))
    ambiguous = summary([paused], failed_use())
    assert all(a["issue"] != "必需输入阻断出分" for a in ambiguous["alerts"]["strong"])
    assert ambiguous["alerts"]["impact_unconfirmed"]


def test_qualification_failure_with_all_daily_witnesses_passed_still_surfaces():
    qualifier = failed_use()
    qualifier["evidence"]["sessions"][0]["status"] = "passed"
    result = summary([], qualifier)
    assert result["alerts"]["impact_unconfirmed"][0]["issue"] == "资格失效"

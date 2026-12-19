import json

from investment_assistant.research_navigation import brief


def test_root_overview_and_legacy_deployment_alias_do_not_inherit_research_choice(tmp_path):
    root=tmp_path/"A"
    root.mkdir()
    active=tmp_path/"old/A"
    active.mkdir(parents=True)
    (root/"OVERVIEW.md").write_text("current")
    for folder in (root,active):
        (folder/"profile.json").write_text(json.dumps(dict(asset="A",product_asset="ETF")))
    result=dict(asset="A",root_profile=str(root/"profile.json"),profile=str(active/"profile.json"),
        active_assets_root=str(active.parent),configuration_gaps=[],current=dict(long_horizon=dict(retained_research_candidate="RESEARCH",latest_report="new.md")),
        deployment_record=dict(asset="A",live_model="LIVE",status="live_research_observation",evidence="launch.json",future_pending=["maturity"]))
    before=json.dumps(result,sort_keys=True)
    got=brief(result)
    assert got["overview"]==str(root/"OVERVIEW.md")
    assert got["retained_algorithm"]=="RESEARCH" and got["deployment"]["model_version"]=="LIVE"
    assert got["deployment_routing_verified"] is False and json.dumps(result,sort_keys=True)==before


def test_no_deployment_record_does_not_promote_a_research_candidate(tmp_path):
    p=tmp_path/"profile.json"
    p.write_text(json.dumps(dict(asset="A")))
    result=dict(asset="A",root_profile=str(p),profile=str(p),active_assets_root=str(tmp_path),configuration_gaps=[],
        current=dict(preferred_research_candidate="CANDIDATE"))
    got=brief(result)
    assert got["retained_algorithm"]=="CANDIDATE" and got["deployment"]["model_version"] is None


def test_old_not_deployed_stage_cannot_override_current_deployment(tmp_path):
    p=tmp_path/'profile.json'
    p.write_text(json.dumps(dict(asset='A')))
    result=dict(asset='A',root_profile=str(p),profile=str(p),active_assets_root=str(tmp_path),configuration_gaps=[],
        current=dict(score_calibration=dict(status='score_prerequisite_passed_not_deployed'),
            historical_stage_records={'score_calibration':{'scope':'historical_stage_snapshot'}}),
        deployment_record=dict(status='released_observation',model_version='NEW'))
    got=brief(result)
    assert got['deployment']['model_version']=='NEW'
    assert got['historical_stage_records']['score_calibration']['scope']=='historical_stage_snapshot'
    assert got['deployment_routing_verified'] is False


def test_changed_current_invalidates_curated_pointer(tmp_path):
    from investment_assistant.research_navigation import set_navigation
    p=tmp_path/'profile.json'
    p.write_text(json.dumps(dict(asset='A')))
    current=dict(latest_report='old.md')
    set_navigation(current,asset='A',retained_algorithm='OLD',latest_research_report='curated.md',latest_activity='audit')
    result=dict(asset='A',root_profile=str(p),profile=str(p),active_assets_root=str(tmp_path),configuration_gaps=[],current=current)
    assert brief(result)['navigation_status']=='bound'
    current['latest_report']='new.md'
    got=brief(result)
    assert got['navigation_status']=='stale' and got['latest_research_report']=='new.md'


def test_brief_status_does_not_read_or_verify_all_historical_experiments(tmp_path,monkeypatch):
    from investment_assistant import score_research_workflow as w
    w.initialize('A',tmp_path)
    def forbidden(*args):raise AssertionError('brief must not scan historical experiments')
    monkeypatch.setattr(w,'events',forbidden)
    got=w.status('A',tmp_path,verify_history=False)
    assert got['historical_bindings_checked'] is False
    assert brief(got)['deployment_routing_verified'] is False

from types import SimpleNamespace

from investment_assistant.first_observed import observe_periods
from investment_assistant.observation_models import inputs_for


def test_quality_and_scoring_share_original_first_seen(tmp_path,monkeypatch):
    monkeypatch.setattr('investment_assistant.x0599_runtime.model_path',lambda *a:tmp_path/'model.sqlite')
    monkeypatch.setattr('investment_assistant.observation_models.model_for_path',lambda *a,**k:SimpleNamespace(VERSION='159209-PCDD-RESEARCH-OBS-v1'))
    a=inputs_for(tmp_path/'runtime.sqlite',symbol='159209')
    b=inputs_for(tmp_path/'runtime.sqlite',symbol='159209',cache=tmp_path/'quality')
    assert a.first_seen_path==b.first_seen_path
    assert observe_periods(a.first_seen_path,['2026-10'],'2026-11-11')['2026-10']=='2026-11-11'
    assert observe_periods(b.first_seen_path,['2026-10'],'2026-11-16')['2026-10']=='2026-11-11'
    assert observe_periods(b.first_seen_path,['2026-11'],'2026-12-10')=={'2026-10':'2026-11-11','2026-11':'2026-12-10'}

def test_corrupt_ledger_fails_closed(tmp_path):
    import pytest
    p=tmp_path/'seen.json'
    p.write_text('{"2026-10":"bad"}')
    with pytest.raises(ValueError):
        observe_periods(p,['2026-10'],'2026-11-17')
    assert p.read_text()=='{"2026-10":"bad"}'

from datetime import datetime, timedelta


from investment_assistant import quality
from investment_assistant.dashboard_schedule import refresh_due
from investment_assistant.source_revision_receipts import display_wait, expire_wait


def test_dollar_placeholder_is_not_a_withdrawn_close():
    day = "2026-12-14"
    old = dict(source="yahoo-chart", target=day, observations=[dict(date=day, value=None)])
    fresh = dict(source="yahoo-chart", observations=[])
    now = datetime.fromisoformat("2026-12-14T23:45:00-05:00")
    wait = display_wait("DX-Y.NYB", old, fresh, [], [day], now)
    assert wait and wait["until"] == "2026-12-15T00:15:00-05:00"
    for changes, missing in (([day], [day]), ([], [day, "2026-12-11"])):
        assert not display_wait("DX-Y.NYB", old, fresh, changes, missing, now)
    assert not display_wait("DX-Y.NYB", old, fresh, [], [day], now + timedelta(minutes=30))
    old["observations"][0]["value"] = 105.92
    assert not display_wait("DX-Y.NYB", old, fresh, [], [day], now)


def test_dollar_keeps_one_slot_for_its_own_publication_deadline():
    day = "2026-12-14"
    now = datetime.fromisoformat("2026-12-15T00:15:00-05:00")
    runs = [{"started_at": "2026-12-14T20:31:00-05:00"}] * 4
    assert not refresh_due("DX-Y.NYB", day, now - timedelta(seconds=1), runs, None)
    assert refresh_due("DX-Y.NYB", day, now, runs, None)
    assert not refresh_due("DX-Y.NYB", day, now, runs + [{"started_at": now.isoformat()}], None)


def test_revision_wait_cannot_renew_itself_or_hide_changed_baseline():
    now = datetime.fromisoformat("2026-12-15T16:30:00+08:00")
    old = {"observations": [{"date": "2026-12-14", "value": 2}]}
    check = dict(dataset="a500_pb", rule="source_reread", status="wait",
                 comparison_basis=quality.reread_basis(old),
                 evidence={"display_wait": {"until": now.isoformat()}})
    assert not quality.pending_rereads({"checks": [check]}, {"a500_pb": old}, None, set())
    assert quality.pending_rereads({"checks": [check]}, {"a500_pb": {"observations": []}}, None, set()) == {"a500_pb"}
    assert expire_wait(check, now - timedelta(seconds=1))["status"] == "wait"
    assert expire_wait(check, now)["status"] == "action"
    assert check["status"] == "wait"


def test_only_verified_zero_call_block_retires_both_names(monkeypatch):
    from investment_assistant import incident_history as history
    from investment_assistant.brk_pb_input_monitor import PB, review_past_blocks

    target, day = '2026-12-14', '2026-12-09'
    now = datetime.fromisoformat('2026-12-15T13:00:00+08:00')
    reason = '收盘价除以富途每股净资产与三位小数 PB 不符'
    fact = dict(session=day, field=PB, status='blocked', reason=reason, record_id=None)
    audit = quality.Audit(target)
    for field in (PB, PB + ':' + day):
        audit.add('BRK-B:ai', field, 'ai_factor_input', 'action', fact.copy(), period=day,
                  assets=['BRK-B'], source='BRK-B AI评分输入核验', impact='BRK-B AI评分')
    audit.checks[0]['evaluated_in_run'] = False
    states = {day: dict(status='blocked', expected_model_version='v', factor_input=dict(
        field=PB, reason=reason, status='blocked'))}
    later = dict(status='current', record_id='valid', factor_input=dict(status='used'), model_version='v', score=3)
    states[target] = {**later, 'status': 'unverified'}
    monkeypatch.setattr(history, 'ai_history_reader', lambda *args: lambda d: states.get(d, later))
    review_past_blocks(None, audit.checks, target, now)
    assert all(c['status'] == 'action' for c in audit.checks)
    states[target] = later
    for override in ({'record_id': 'issued'}, {'reason': 'changed'}, {'status': 'invalid'}):
        audit.checks[0]['actual'] = {**fact, **override}
        review_past_blocks(None, audit.checks, target, now)
        assert all(c['status'] == 'action' for c in audit.checks)
    audit.checks[0]['actual'] = fact
    review_past_blocks(None, audit.checks, target, now)
    assert all(c['status'] == 'limit' and c['actual'] == fact for c in audit.checks)
    assert not audit.checks[0]['evaluated_in_run']


def test_catalog_rollout_cannot_cover_an_earlier_frozen_input(tmp_path, monkeypatch):
    import importlib.util
    import json
    from pathlib import Path

    import pytest

    from investment_assistant import ai_observation_store, factor_catalog

    script = Path(factor_catalog.__file__).parents[2] / 'scripts/check_runtime_bindings.py'
    monkeypatch.syspath_prepend(str(script.parent))
    spec = importlib.util.spec_from_file_location('bindings', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = tmp_path / 'db'
    monkeypatch.setattr(factor_catalog, 'DIRECTORY', tmp_path)
    frozen = '2026-12-15T00:15:00+00:00'
    with ai_observation_store._db(db, write=True, create=True) as conn:
        conn.execute("""INSERT INTO judgments(symbol,session,snapshot,metadata,enqueued_at,state,attempts,ready_at)
            VALUES('BRK-B','2026-12-14',?,?,?,'saved',1,0)""",
            (json.dumps({'as_of': frozen}), json.dumps({'input_qualification': {'catalog_version': 'v1'}}), frozen))
    versions = tmp_path / 'versions.json'

    def change(when):
        versions.write_text(json.dumps(dict(schema=1, versions=[
            dict(id='v1', effective_from='2026-12-15T00:00:00+08:00'), dict(id='v2', effective_from=when)])))

    change('2026-12-15T05:00:00+08:00')
    with pytest.raises(ValueError, match='BRK-B 2026-12-14'):
        module.check_frozen_ai_catalogs(db)
    change('2026-12-15T15:00:00+08:00')
    module.check_frozen_ai_catalogs(db)


def test_verified_historical_block_is_not_carried_back_into_the_summary():
    from investment_assistant.daily_health import daily_events
    from investment_assistant.pipeline import digest
    from investment_assistant.quality_dimensions import accepted_check, inactive_check

    field, day = 'brkb_pb.value', '2026-12-09'
    reason = '收盘价除以富途每股净资产与三位小数 PB 不符'
    receipt = dict(day=day, restored='2026-12-10', target='2026-12-14', model_version='v',
                   record_id='verified', reason=reason, score=3)
    fact = dict(field=field, reason=reason, session=day, status='blocked', record_id=None)
    checks = [dict(dataset='BRK-B:ai', field=name, rule='ai_factor_input', target=day, status='limit',
                   impact='BRK-B AI评分', source='BRK-B AI评分输入核验', assets=['BRK-B'],
                   key=digest(['BRK-B:ai', name, 'ai_factor_input']), evaluated_in_run=False,
                   actual=fact, evidence={'original_status': 'action', 'ai_recovery': receipt})
              for name in (field, field + ':' + day)]
    previous = {'incidents': [dict(id='prior', category='history', scope='history', assets=['BRK-B'],
                                   checks=checks, severity='error', extent=2)]}
    current = {'incidents': [], 'inactive_keys': [c['key'] for c in checks if inactive_check(c)]}
    assert len(current['inactive_keys']) == 2
    assert daily_events(previous, current) == [] and current['incidents'] == []
    for bad in ({'new_evidence': True}, {'current_impact': True}, {'actual': {**fact, 'record_id': 'emitted'}},
                {'target': '2026-12-10'}, {'status': 'action'}, {'evidence': {}}, {'field': 'different'}):
        assert not inactive_check({**checks[0], **bad})
    assert not accepted_check(dict(rule='source_reread', status='wait', evidence={'display_wait': {'until': day}}))

"""Regression cases for real audit lifecycle failures; controlled inputs only."""
from datetime import datetime

from investment_assistant.daily_health import build_daily_health, daily_events, market_note
from investment_assistant.market_clock import timing
from investment_assistant.quality import Audit, pending_rereads, reread_basis
from investment_assistant.source_release import release_deadline

NOW = datetime.fromisoformat('2026-10-20T15:48:00+00:00')


def summary(audit):
    return build_daily_health(True, {
        'run_id': 'controlled', 'snapshot_sha256': 'controlled',
        'finished_at': NOW.isoformat(), 'checks': audit.checks,
        'targets': {m: timing(NOW, m) for m in ('CN', 'US')},
    })


def test_release_day_receipt_does_not_expire_at_midnight_in_overview():
    receipt = {'status': 'verified', 'checked_at': '2026-10-20T11:15:00+00:00',
               'next_release_date': '2026-10-20'}
    audit = Audit('2026-10-19')
    audit.add('VXNCLS', 'observation_date', 'raw_catchup', 'wait',
              '2026-10-16', '2026-10-19', assets=['QQQM'], evidence=receipt)
    result = summary(audit)
    assert datetime.fromisoformat(result['valid_until']) == release_deadline(receipt)
    assert datetime.fromisoformat(result['valid_until']) > NOW
    assert result['waiting'][0]['date'] == '2026-10-16'


def test_compatibility_failure_cannot_offer_data_repair_or_claim_recovery():
    audit = Audit('2026-10-20')
    audit.add('518850:model', 'score', 'current_score', 'action',
              {'reason': '研究观察模型计算实现变化，须重新核验：score_history.py'},
              assets=['518850'])
    result = summary(audit)
    issue = result['incidents'][0]
    assert issue['category'] == 'compatibility'
    assert not issue['repair_keys']
    import copy
    old = copy.deepcopy(result)
    old['incidents'][0].update(id='old-generic-data', category='data', repair_keys=['model:518850'])
    events = daily_events(old, result)
    assert len(result['incidents']) == 1
    assert not any(e['transition'] == 'recovered' for e in events)


def test_retired_input_is_preserved_without_current_alarm_or_false_recovery():
    audit = Audit('2026-10-19')
    audit.add('model', 'pe_ratio', 'source_reread', 'unknown', assets=['QQQM'])
    previous = summary(audit)
    audit.checks[0].update(applicability='retired_model', evaluated_in_run=False)
    current = summary(audit)
    assert not current['incidents']
    assert daily_events(previous, current) == []
    assert audit.checks[0]['status'] == 'unknown'


def test_open_exchange_is_not_labelled_holiday():
    assert market_note(NOW, 'US') == '交易中'
    assert market_note(datetime.fromisoformat('2026-10-18T15:48:00+00:00'), 'US') == '休市'
    assert market_note(datetime.fromisoformat('2026-10-20T11:00:00+00:00'), 'US') == '等待开盘'


def test_changed_baseline_gets_one_bounded_reread_not_every_receipt():
    item = {'source': 'lixinger', 'observations': [{'date': '2026-10-16', 'value': 28.38}]}
    check = {'dataset': 'ndx_pe', 'field': 'history', 'rule': 'source_reread', 'status': 'action'}
    prior = {'checks': [check]}
    assert pending_rereads(prior, {'ndx_pe': item}, {}, set()) == {'ndx_pe'}
    check['comparison_basis'] = reread_basis(item)
    assert not pending_rereads(prior, {'ndx_pe': {**item, 'collected_at': NOW.isoformat()}}, {}, set())
    item['observations'][0]['value'] = 28.39
    assert pending_rereads(prior, {'ndx_pe': item}, {}, set()) == {'ndx_pe'}


def test_model_recheck_waits_for_baseline_and_filters_retired_dependencies():
    checks = [{'dataset': 'model', 'field': field, 'rule': 'source_reread', 'status': 'unknown'}
              for field in ['DGS2', 'pe_ratio']]
    assert not pending_rereads({'checks': checks}, {}, {}, {'DGS2'})
    assert pending_rereads({'checks': checks}, {}, {'model_version': 'current'}, {'DGS2'}) == {'model:QQQM'}
    assert not pending_rereads({'checks': checks[1:]}, {}, {'model_version': 'current'}, {'DGS2'})


def test_partial_deep_needs_same_model_target_and_actual_followup(tmp_path):
    import json
    import sqlite3

    from investment_assistant.quality_store import SCHEMA, deep_followup
    conn = sqlite3.connect(tmp_path / 'controlled.sqlite')
    from investment_assistant.diagnostic_store import install
    reader = install(conn)
    conn.executescript(SCHEMA)
    check = {'key': 'macro', 'rule': 'source_reread', 'status': 'unknown',
             'target': '2026-10-19', 'evaluated_in_run': True}
    payload = {'model_definition_id': 'fixed', 'coverage': {'external_checked': 1, 'external_planned': 1},
               'checks': [check]}
    conn.execute('INSERT INTO quality_reports VALUES (?,?,?,?,?,?)',
                 ('deep', 'deep', '2026-10-19', '2026-10-20T10:00:00+00:00', 'frozen', json.dumps(payload)))
    deep = {'execution_status': 'partial', 'finished_at': '2026-10-20T10:00:00+00:00'}
    assert deep_followup(conn, deep) is None
    for index, (definition, target, evaluated, expected) in enumerate([
        ('other', '2026-10-19', True, False),
        ('fixed', '2026-10-20', True, False),
        ('fixed', '2026-10-19', False, False),
        ('fixed', '2026-10-19', True, True),
    ]):
        follow = {'model_definition_id': definition, 'checks': [
            {**check, 'target': target, 'status': 'pass', 'evaluated_in_run': evaluated}]}
        conn.execute('INSERT INTO quality_reports VALUES (?,?,?,?,?,?)',
                     (f'follow-{index}', 'light', target, f'2026-10-20T11:0{index}:00+00:00', 'new', json.dumps(follow)))
        assert bool(deep_followup(conn, deep)) is expected
    receipt = deep_followup(conn, deep)
    assert receipt['resolved_checks'][0]['run_id'] == 'follow-3'
    assert json.loads(conn.execute("SELECT payload FROM quality_reports WHERE run_id='deep'").fetchone()[0]) == payload
    reader.close()
    conn.close()


def test_documented_fred_window_never_excuses_internal_or_other_series_gaps():
    from investment_assistant.quality import fred_rolled_prefix
    old = dict.fromkeys(['2023-10-20', '2023-10-23', '2024-04-01', '2026-10-16'])
    new = dict.fromkeys(['2023-10-23', '2026-10-16', '2026-10-19'])
    source = {'source': 'fred', 'collected_at': '2026-10-20T17:10:06+00:00',
              'source_window': {'kind': 'rolling', 'years': 3, 'as_of': '2026-10-20',
                                'lower_bound_exclusive': '2023-10-20',
                                'policy_url': 'https://fred.stlouisfed.org/series/BAMLH0A0HYM2'}}
    rolled = fred_rolled_prefix('BAMLH0A0HYM2', source, source, old, new)
    assert rolled == {'2023-10-20'}
    assert old.keys() - new.keys() - rolled == {'2024-04-01'}
    assert not fred_rolled_prefix('VXNCLS', source, source, old, new)
    assert not fred_rolled_prefix('BAMLH0A0HYM2', source, {**source, 'source_window': {}}, old, new)

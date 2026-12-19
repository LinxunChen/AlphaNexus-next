"""Shared problem projection must explain consequences without inventing causes."""

from datetime import UTC, datetime

from investment_assistant.issue_explanations import build_groups, threshold_for
from investment_assistant.issue_group_presentation import push_groups, render_groups

NOW = datetime(2026, 10, 21, 0, tzinfo=UTC)


def check(key, dataset, field='observation_date', rule='raw_catchup', **extra):
    return {'key': key, 'dataset': dataset, 'field': field, 'rule': rule, 'status': 'action',
            'actual': '2026-10-19', 'expected': '2026-10-20', 'target': '2026-10-20', **extra}


def issue(identity, source, datasets, checks, assets=('QQQM',), category='data'):
    return {'id': identity, 'source': source, 'category': category, 'assets': list(assets),
            'datasets': datasets, 'checks': checks, 'repair_keys': [k for k in datasets if not k.startswith('technical:')],
            'summary': '未更新'}


def models():
    return {'QQQM': {'version': 'active', 'dependencies': {
        'price:QQQM': {'features': ['一年动量', '200日均线趋势', '指数记忆风险'], 'dimension': '价格信号',
                       'lag': 0, 'carry_limit': 0},
        'T10YIE': {'features': ['平滑宏观信号'], 'dimension': '宏观信号', 'lag': 1, 'carry_limit': 5}},
        'admission': {'target': '2026-10-20', 'status': 'blocked',
                      'reasons': [{'dataset': 'price:QQQM'}]}}}


def test_physical_failure_merges_technical_and_publication_consequences_before_display():
    rows = [check('p', 'price:QQQM'), check('t', 'technical:QQQM', 'ma60', 'technical_window'),
            check('s', 'model', 'publication', 'publication_admission'), check('v', 'ndx_pe')]
    incidents = [issue('y', 'yfinance', ['price:QQQM'], rows[:1]),
                 issue('t', 'technical:QQQM', ['technical:QQQM'], rows[1:2]),
                 issue('s', 'QQQM计算', ['model'], rows[2:3]),
                 issue('l', 'lixinger', ['ndx_pe'], rows[3:])]
    attempts = [{'dataset': 'price:QQQM', 'status': 'failed', 'attempts': 1, 'reason': 'HTTP 429 限流'}]
    groups = build_groups(incidents, checks=rows, models=models(), attempts=attempts)
    assert len(groups) == 2
    assert groups[0]['label'] == '量化评分受阻'
    assert len(groups[0]['members']) == 3
    assert '200日均线趋势' in groups[0]['impact']
    assert '429' in groups[0]['cause']
    assert not groups[1]['dependencies'] and '展示' in groups[1]['label']
    web, push = render_groups(groups, report_id='report'), push_groups(groups)
    assert '一年动量' in groups[0]['impact'] and 'HTTP 429' in groups[0]['cause']
    assert '影响量化评分' in web and '影响量化评分' in push
    assert '原因待确认' not in groups[0]['incident']['title']
    assert web.count('data-issue-group=') == 2


def test_same_provider_different_causes_remain_separate_and_qualification_has_no_repair():
    incidents = [issue('fresh', 'fred', ['T10YIE'], [check('f', 'T10YIE')]),
                 issue('qual', 'fred', ['T10YIE'], [check('q', 'T10YIE')], category='compatibility')]
    groups = build_groups(incidents, models=models())
    assert len(groups) == 2
    protected = render_groups([g for g in groups if g['kind'] == 'compatibility'], report_id='r')
    assert 'data-quality-action="repair"' not in protected


def test_same_provider_does_not_spread_one_assets_rate_limit_to_another_old_response():
    rows = [check('q', 'price:QQQM'), check('b', 'price:BRK-B')]
    incidents = [issue('shared', 'yfinance', ['price:QQQM', 'price:BRK-B'], rows, assets=('QQQM', 'BRK-B'))]
    attempts = [{'dataset': 'price:QQQM', 'status': 'failed', 'attempts': 1, 'reason': 'HTTP 429'},
                {'dataset': 'price:BRK-B', 'status': 'complete', 'attempts': 1}]
    groups = build_groups(incidents, models=models(), attempts=attempts)
    assert len(groups) == 2
    by_key = {g['datasets'][0]: g for g in groups}
    assert by_key['price:QQQM']['assets'] == ['QQQM']
    assert by_key['price:BRK-B']['assets'] == ['BRK-B']
    assert '429' not in by_key['price:BRK-B']['cause']
    assert not by_key['price:BRK-B']['blocking']


def test_confirmed_shared_rate_limit_can_merge_quotes_but_retains_all_members():
    rows = [check('q', 'price:QQQM'), check('b', 'price:BRK-B')]
    incidents = [issue('q', 'yfinance', ['price:QQQM'], rows[:1]),
                 issue('b', 'yfinance', ['price:BRK-B'], rows[1:], assets=('BRK-B',))]
    attempts = [{'dataset': key, 'status': 'failed', 'id':'shared-fetch', 'attempts': 1, 'reason': 'HTTP 429'}
                for key in ['price:QQQM', 'price:BRK-B']]
    groups = build_groups(incidents, models=models(), attempts=attempts)
    assert len(groups) == 1
    assert set(groups[0]['assets']) == {'QQQM', 'BRK-B'}
    assert {m['incident_id'] for m in groups[0]['members']} == {'q', 'b'}
    assert groups[0]['id'] == build_groups(list(reversed(incidents)), models=models(), attempts=attempts)[0]['id']


def test_missing_current_score_quality_coverage_follows_bound_price_but_real_quality_failure_stays():
    actual = {'quality': {'status': 'passed'}, 'version_binding': True,
              'current_coverage': False, 'history_status': 'available'}
    rows = [check('p', 'price:QQQM'), check('q', 'QQQM', 'score_history', 'score_quality_v2', actual=actual)]
    incidents = [issue('p', 'yfinance', ['price:QQQM'], rows[:1]),
                 issue('q', 'QQQM分数质量', ['QQQM'], rows[1:], category='inspection')]
    groups = build_groups(incidents, models=models())
    assert len(groups) == 1 and len(groups[0]['members']) == 2
    actual['quality']['status'] = 'failed'
    assert len(build_groups(incidents, models=models())) == 2


def test_missing_field_checks_do_not_silently_drop_other_datasets_or_claim_numeric_failure():
    groups = build_groups([issue('shared', 'yfinance', ['price:QQQM', 'price:BRK-B'], [], assets=('QQQM', 'BRK-B'))])
    assert {key for g in groups for key in g['datasets']} == {'price:QQQM', 'price:BRK-B'}
    assert all(g['title'] == '数据问题需要复核' for g in groups)


def test_valid_publisher_wait_and_retired_model_are_not_active_faults():
    rows = [check('wait', 'T10YIE', status='wait'), check('retired', 'ndx_pe', applicability='retired_model')]
    assert build_groups([issue('fred', 'fred', ['T10YIE', 'ndx_pe'], rows)], checks=rows) == []


def test_history_revision_explanation_is_not_replaced_by_capture_catchup_text():
    row = check('pb-revision', 'ndx_pb', 'history', 'source_reread',
                actual={'changed_dates': ['2026-10-22', '2026-10-23'], 'missing_dates': []})
    group = build_groups([issue('revision', 'lixinger', ['ndx_pb'], [row])], checks=[row],
                         attempts=[{'dataset': 'ndx_pb', 'status': 'complete', 'attempts': 1}])[0]
    assert '历史数值' in group['cause'] and '2' in group['cause']
    assert '未追上' not in push_groups([group])
    assert '历史数值' in push_groups([group])


def test_inspection_failure_preserves_specific_cause_and_monitoring_impact():
    row = check('inspection:US', '', 'inspection', 'inspection_status',
                actual={'status': 'failed', 'summary': '美股数据检查失败，上次成功检查为10:33。'})
    group = build_groups([issue('inspection:US', '程序检查', [''], [row], category='inspection')])[0]
    assert push_groups([group]) == ''
    html = render_groups([group])
    assert group['checks'][0]['actual']['summary'].endswith('10:33。')
    assert '检查失败' not in html and not group['incident']['visible']
    assert '仅影响展示' not in html


def test_agent_interruption_stays_in_handling_and_web_details_not_push_headline():
    group = build_groups([issue('revision', 'lixinger', ['ndx_pb'], [check('pb', 'ndx_pb')])])[0]
    group['agent_notes'] = [{'id': 'stopped', 'summary': '自动排查未完成：上次调查中断', 'details': []}]
    group['handling_gap'] = '自动排查未完成。'
    assert '上次调查中断' not in push_groups([group])
    assert '自动排查未完成。' not in push_groups([group])
    assert '上次调查中断' in render_groups([group])


def test_each_feature_keeps_source_calendar_and_distinct_model_limits():
    configured = models()
    configured['OTHER'] = {'version': 'v2', 'dependencies': {
        'T10YIE': {'features': ['其他特征'], 'dimension': '宏观', 'lag': 2, 'carry_limit': 3}}}
    rule = threshold_for('T10YIE', models=configured)
    assert len(rule['model_rules']) == 2
    assert '最多5个交易日' in rule['model_rules'][0]
    assert '最多3个交易日' in rule['model_rules'][1]
    fx = threshold_for('DEXCHUS', models=configured)
    assert fx['allowance'] == 5 and fx['calendar'] == '美国来源工作日'
    assert '最多5个美国来源工作日' in fx['source_rule']
    assert '发布时间承诺' in fx['basis']


def test_cooldown_expiry_is_not_recovery_and_no_network_attempt_is_reported():
    groups = build_groups([issue('y', 'yfinance', ['price:QQQM'], [check('p', 'price:QQQM')])],
                          models=models(), cooldown={'status': 'ready_to_retry'},
                          attempts=[{'dataset': 'price:QQQM', 'status': 'deferred', 'attempts': 0}])
    assert '尚未确认恢复' in groups[0]['next_step']
    assert '未实际请求' in push_groups(groups)


def test_shared_source_keeps_another_asset_unresolved_after_partial_recovery():
    recent = [{'id': 'shared', 'source': 'yfinance', 'title': '来源读取', 'datasets': ['price:QQQM', 'price:BRK-B'],
               'assets': ['QQQM', 'BRK-B'], 'status': 'active', 'last_seen': NOW.isoformat(),
               'events': [{'at': NOW.isoformat(), 'message': 'QQQM仍失败', 'dataset': 'price:QQQM'},
                          {'at': NOW.isoformat(), 'message': 'BRK-B读取完成', 'dataset': 'price:BRK-B'}]}]
    groups = build_groups([], recent=recent, models=models(), now=NOW)
    assert groups[0]['status'] == 'active'
    assert groups[0]['label'] != '采集已恢复'
    assert 'QQQM仍失败' in render_groups(groups)


def test_html_escapes_evidence_and_sensitive_reason_is_redacted():
    groups = build_groups([issue('bad', '<script>', ['ndx_pe'], [check('x', 'ndx_pe')])],
                          attempts=[{'dataset': 'ndx_pe', 'status': 'failed',
                                     'reason': 'token=secret-value https://example.com/private'}])
    html = render_groups(groups)
    assert '<script>' not in html
    assert 'secret-value' not in html


def test_runtime_errors_are_recorded_without_persisting_sensitive_bodies():
    import threading
    from unittest.mock import patch

    from investment_assistant.notification_diagnosis import CodexDiagnosis
    runner = CodexDiagnosis()
    with patch.object(runner, 'command', side_effect=FileNotFoundError('token=secret-value')):
        result = runner({'scores': [], 'incidents': []}, threading.Event())
    assert result['category'] == 'unknown'
    assert runner.last_status['error_type'] == 'FileNotFoundError'
    assert runner.last_status['process_started'] is False
    assert 'secret-value' not in str(runner.last_status)


def test_release_expiry_is_recheck_not_confirmed_lateness():
    release = {'status': 'verified', 'series_id': 'T10YIE', 'checked_at': '2026-10-20T14:00:00+00:00',
               'next_release_date': '2026-10-20'}
    rule = threshold_for('T10YIE', models=models(), checks=[
        check('due', 'T10YIE', status='unknown', evidence={'evidence': release})])
    assert '发布依据待复核' in rule['source_rule']
    assert '正常发布等待' not in rule['source_rule']
    assert '不能直接确认迟到' in rule['source_rule']


def test_group_evidence_references_are_bound_but_invented_ids_still_rejected():
    import pytest

    from investment_assistant.notification_diagnosis import unavailable, validate_result

    evidence = {'scores': [], 'incidents': [], 'report_id': 'r', 'repairable': [], 'issue_groups': [{'id': 'bound'}]}
    result = {**unavailable(), 'category': 'collection', 'evidence_ids': ['bound']}
    assert validate_result(result, evidence) == result
    with pytest.raises(ValueError, match='unbound'):
        validate_result({**result, 'evidence_ids': ['fake']}, evidence)


def test_new_source_gate_rejection_is_not_an_ordinary_retryable_data_failure():
    group = build_groups([issue('gate', 'yfinance', ['price:QQQM'], [check('p', 'price:QQQM')])],
                         models=models(), attempts=[{'dataset': 'price:QQQM', 'status': 'failed',
                                                     'reason': 'price/QQQM: 来源计算实现变化，需重新核验'}])[0]
    assert group['kind'] == 'compatibility'
    assert 'data-quality-action="repair"' not in render_groups([group], report_id='r')
    assert '重复补取不能解除' in group['next_step']


def test_historical_explanation_cannot_use_future_admission_recovery(tmp_path):
    import json

    from investment_assistant.issue_explanations import read_models
    from investment_assistant.score_admission import SCHEMA
    from investment_assistant.storage import connection, initialize

    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    with connection(db) as conn:
        conn.executescript(SCHEMA)
        conn.execute('CREATE TABLE qqqm_model_activation(id TEXT PRIMARY KEY,activated_at TEXT,payload TEXT)')
        conn.execute('INSERT INTO qqqm_model_activation VALUES (?,?,?)',
                     ('model', '2026-10-20T00:00:00+00:00', json.dumps({'model_version': 'QQQM-EWPRICE-MACRO4-v1'})))
        for identity, stamp, status in [('blocked', '2026-10-20T23:00:00+00:00', 'blocked'),
                                        ('future', '2026-10-21T04:00:00+00:00', 'passed')]:
            value = {'status': status, 'target': '2026-10-20', 'reasons': [{'dataset': 'price:QQQM'}] if status == 'blocked' else []}
            conn.execute('INSERT INTO score_admissions VALUES (?,?,?,?,?,?,?)',
                         (identity, '2026-10-20', 'QQQM-EWPRICE-MACRO4-v1', stamp, None, None, json.dumps(value)))
    assert read_models(db, NOW)['QQQM']['admission']['status'] == 'blocked'


def test_read_models_uses_pb_source_clock_before_and_after_its_first_original(tmp_path):
    import json

    from investment_assistant import a500_pb_cycle_model, x0599_model
    from investment_assistant.issue_explanations import read_models
    from investment_assistant.scoring import SCORE_SCHEMA
    from investment_assistant.storage import connection, initialize

    primary = tmp_path / 'primary.sqlite'
    initialize(primary)
    for model in (a500_pb_cycle_model, x0599_model):
        path = tmp_path / (model.SYMBOL + '.sqlite')
        initialize(path, symbol=model.SYMBOL)
        with connection(primary) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS observation_models(symbol TEXT PRIMARY KEY,path TEXT)')
            conn.execute('INSERT INTO observation_models VALUES (?,?)', (model.SYMBOL, str(path)))
        with connection(path) as conn:
            conn.execute('CREATE TABLE model_activation(activated_at TEXT,payload TEXT)')
            conn.execute('INSERT INTO model_activation VALUES (?,?)', (NOW.isoformat(), json.dumps({'model_version':model.VERSION})))
            conn.executescript(SCORE_SCHEMA)

    first = read_models(primary, NOW)
    use = first['159361']['dependencies']['market800_pb']
    assert (use['lag'], use['carry_limit'], use['source']) == (2, 0, 'lixinger')
    old = first[x0599_model.SYMBOL]['dependencies']['dy']
    assert (old['lag'], old['carry_limit']) == (2, 5)
    record = {'record_id':'original', 'factors':[{'id':'pb_cycle','label':'市净率周期','inputs':[
        {'series_id':'market800_pb','lag_sessions':2,'carry_sessions':0}]}]}
    with connection(tmp_path/'159361.sqlite') as conn:
        conn.execute('INSERT INTO score_records(id,symbol,date,model_version,record_kind,observed_at,snapshot_id,payload) '
                     'VALUES (?,?,?,?,?,?,?,?)', ('original','159361','2026-10-20',a500_pb_cycle_model.VERSION,
                                                  'original',NOW.isoformat(),'snapshot',json.dumps(record)))
    current = read_models(primary, NOW)['159361']['dependencies']['market800_pb']
    assert (current['lag'], current['carry_limit'], current['source']) == (2, 0, 'lixinger')
    assert current['feature_ids']==['pb_cycle']


def test_model_macro_check_uses_physical_series_and_current_feature_dependency():
    configured = models()
    configured['QQQM']['dependencies']['T10YIE']['source'] = 'fred'
    rows = [check('macro', 'model', field='T10YIE')]
    group = build_groups([issue('macro', 'QQQM计算与账户', ['model'], rows)], checks=rows, models=configured)[0]
    assert group['source'] == 'fred' and group['datasets'] == ['T10YIE']
    assert group['label'] == '量化评分依赖需关注'
    assert '平滑宏观信号' in group['impact']
    assert group['thresholds'][0]['actual'] == '2026-10-19'

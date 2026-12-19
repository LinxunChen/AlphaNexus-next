import hashlib
import json

from investment_assistant.score_check_display import NAMES, project, render


def asset():
    return dict(symbol='TEST', tracking=dict(model_version='m', model_definition_id='d'),
                score_history={'diagnostics': {}}, score_effects={'historical': {}})


def test_no_report_and_rank_dependency_do_not_inherit_green_checks(tmp_path):
    a=asset()
    a['score_effects']['historical']={'status':'passed','robustness_status':'dependent'}
    p=project(a,root=tmp_path)
    assert p['checks']['序准']['status']=='不通过'
    assert p['checks']['值准']['status']=='待检查'
    html=render(p)
    assert all(name in html for name in NAMES)
    assert 'history-checks' in html


def test_source_report_is_model_bound_and_tamper_fails_closed(tmp_path):
    a=asset()
    p=tmp_path/'research/assets/TEST'
    p.mkdir(parents=True)
    saved=dict(asset='TEST',model_definition_id='d',four_checks={k:dict(status='通过',reason='controlled evidence') for k in NAMES})
    report=tmp_path/'report.json'
    report.write_text(json.dumps(saved))
    (p/'score-check-display.json').write_text(json.dumps(dict(asset='TEST',model_version='m',model_definition_id='d',report=dict(path='report.json',sha256=hashlib.sha256(report.read_bytes()).hexdigest()))))
    assert project(a,root=tmp_path)['checks']['序准']['status']=='通过'
    a['tracking']['model_definition_id']='different'
    assert all(v['status']=='待检查' for v in project(a,root=tmp_path)['checks'].values())
    a['tracking']['model_definition_id']='d'
    report.write_text(json.dumps(saved)+' ')
    assert project(a,root=tmp_path)['error']


def test_labels_and_evidence_are_escaped():
    p=dict(checks={k:dict(status='待检查',reason='<script>alert(1)</script>') for k in NAMES})
    assert '<script>' not in render(p)


def test_reference_review_binds_displayed_score_without_a_tracking_account(tmp_path):
    a = asset()
    a['tracking'] = {'status': 'not_started'}
    a['score'] = dict(qualification='research_reference', model_version='reference-v1',
                      explanation=dict(symbol='TEST', model_version='reference-v1', model_definition_id='reference-id'))
    folder = tmp_path / 'research/assets/TEST'
    folder.mkdir(parents=True)
    report = tmp_path / 'review.json'
    saved = dict(asset='TEST', model_definition_id='reference-id',
                 four_checks={k: dict(status='不通过', reason='frozen reference counterexample') for k in NAMES})
    report.write_text(json.dumps(saved))
    (folder / 'score-check-display.json').write_text(json.dumps(dict(
        asset='TEST', model_version='reference-v1', model_definition_id='reference-id',
        report=dict(path='review.json', sha256=hashlib.sha256(report.read_bytes()).hexdigest()))))
    assert all(v['status'] == '不通过' for v in project(a, root=tmp_path)['checks'].values())
    a['score']['explanation']['model_definition_id'] = 'other-reference'
    assert project(a, root=tmp_path)['error']
    a['score']['explanation']['model_definition_id'] = 'reference-id'
    a['score']['explanation']['model_version'] = 'other-version'
    assert project(a, root=tmp_path)['error']


def test_qqqm_four_checks_use_canonical_qqq_archive(tmp_path):
    a=asset()
    a['symbol']='QQQM'
    folder=tmp_path/'research/assets/QQQ'
    folder.mkdir(parents=True)
    saved=dict(asset='QQQM',model_definition_id='d',four_checks={
        k:dict(status='样本不足',reason='completed native support check') for k in NAMES})
    report=tmp_path/'report.json'
    report.write_text(json.dumps(saved))
    (folder/'score-check-display.json').write_text(json.dumps(dict(
        asset='QQQM',model_version='m',model_definition_id='d',
        report=dict(path=report.name,sha256=hashlib.sha256(report.read_bytes()).hexdigest()))))
    p=project(a,root=tmp_path)
    assert p['source']=='report'
    assert all(v['status']=='样本不足' for v in p['checks'].values())


def test_current_summary_cannot_hide_changed_case_inputs(tmp_path):
    def ref(path):
        return dict(path=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    a = asset()
    folder = tmp_path / 'research/assets/TEST'
    folder.mkdir(parents=True)
    source = tmp_path / 'outcomes.csv'
    source.write_text('date,value\n2020-01-01,0.1\n')
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps(dict(inputs={'outcomes': ref(source)})))
    case = tmp_path / 'case.json'
    case.write_text('{}')
    previous = tmp_path / 'previous.json'
    previous.write_text('{}')
    report = tmp_path / 'report.json'
    report.write_text(json.dumps(dict(asset='TEST', model_definition_id='d', standard_id='asset-score-quality-v8',
        check_completion='complete', previous_report=ref(previous), current_distribution=ref(case),
        cases=[dict(report=ref(case), source=dict(source=ref(plan)))],
        quality_checks={k: dict(status='通过', reason='checked evidence') for k in NAMES})))
    (folder / 'score-check-display.json').write_text(json.dumps(dict(asset='TEST', model_version='m',
        model_definition_id='d', report=ref(report))))
    assert not project(a, root=tmp_path)['error']
    source.write_text('date,value\n2020-01-01,-0.1\n')
    assert project(a, root=tmp_path)['error']


def test_tiingo_report_requires_the_active_price_and_nonprice_inputs(tmp_path):
    a = asset()
    a['tracking']['history_source'] = 'tiingo'
    provenance = dict(price_source='tiingo', prices_sha256='prices', market_input_id='market', nonprice_input_id='rates')
    a['score_effects']['source'] = provenance
    folder = tmp_path / 'research/assets/TEST'
    folder.mkdir(parents=True)
    evidence = tmp_path / 'evidence.json'
    evidence.write_text('{}')
    ref = dict(path=evidence.name, sha256=hashlib.sha256(evidence.read_bytes()).hexdigest())
    design = tmp_path / 'design.json'
    design.write_text(json.dumps(dict(asset='TEST', primary_clock='native',
                                     cases=[dict(definition=dict(clock='native', sampling_phase='day5'))])))
    cohort = dict(path=design.name, sha256=hashlib.sha256(design.read_bytes()).hexdigest())
    saved = dict(asset='TEST', model_definition_id='d', standard_id='asset-score-quality-v8',
                 check_completion='complete', price_provenance=provenance.copy(), cohort_contract=cohort,
                 primary_clock='native', current_daily=ref, current_distribution=ref, current_distribution_drivers=ref,
                 cases=[dict(report=ref, source={}, clock='native', phase='day5')],
                 quality_checks={k: dict(status='通过', reason='verified case') for k in NAMES})
    report = tmp_path / 'report.json'
    report.write_text(json.dumps(saved))
    binding = dict(asset='TEST', model_version='m', model_definition_id='d',
                   report=dict(path=report.name, sha256=hashlib.sha256(report.read_bytes()).hexdigest()))
    (folder / 'score-check-display.json').write_text(json.dumps(binding))
    assert all(v['status'] == '待检查' for v in project(a, root=tmp_path)['checks'].values())
    (folder / 'score-check-display-tiingo.json').write_text(json.dumps(binding))
    assert project(a, root=tmp_path)['source'] == 'report'
    for field in provenance:
        a['score_effects']['source'] = {**provenance, field: 'different'}
        result = project(a, root=tmp_path)
        assert result['error'] and all(v['status'] == '待检查' for v in result['checks'].values())
    a['score_effects']['source'] = provenance
    saved['cases'][0]['phase'] = 'day10'
    report.write_text(json.dumps(saved))
    binding['report']['sha256'] = hashlib.sha256(report.read_bytes()).hexdigest()
    (folder / 'score-check-display-tiingo.json').write_text(json.dumps(binding))
    assert project(a, root=tmp_path)['error']

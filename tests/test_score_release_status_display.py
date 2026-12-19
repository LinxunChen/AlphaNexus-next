"""A new review contract cannot erase a deployed model's original acceptance."""

import hashlib
import json

import pytest
from bs4 import BeautifulSoup

from investment_assistant.score_check_display import project
from investment_assistant.score_history import diagnostics
from investment_assistant.score_history_presentation import render_history

GATES = ('reproduction', 'current_admission', 'isolated_continuation', 'live_scoring',
         'automatic_monitor', 'simulation', 'presentation', 'preservation_rollback')


@pytest.fixture
def released(tmp_path):
    points = [dict(date='2026-10-26', score=5.0, raw_score=5.0, record_kind='historical_rebuild'),
              dict(date='2026-10-27', score=5.1, raw_score=5.1, record_kind='original')]
    history = dict(status='available', model_version='m', points=points, original_observations=1,
                   display_review_id='verified-review', diagnostics=diagnostics(points, 'US', True))
    history['diagnostics']['quality_v5'] = dict(
        status='passed', standard_id='asset-score-quality-v5',
        checks=dict(frozen_unified_acceptance=True),
        current_distribution=dict(full_period=dict(median=5.0, uniform_cdf_distance=.1)),
        meaning=dict(definition={}))
    a = dict(symbol='TEST', score=dict(model_version='m', qualification='research_observation'),
             tracking=dict(model_version='m', model_definition_id='d', tracking_id='t'), score_history=history)
    folder = tmp_path / 'research/assets/TEST'
    folder.mkdir(parents=True)
    proof = tmp_path / 'proof.json'
    proof.write_text('{}')
    reference = dict(path='proof.json', sha256=hashlib.sha256(proof.read_bytes()).hexdigest())
    manifest = dict(asset='TEST', model_version='m', model_definition_id='d', tracking_id='t',
                    schema_version='score-observation-release-v4', quality_standard='asset-score-quality-v5',
                    gates={k:dict(status='passed', evidence=[reference]) for k in GATES})
    path = tmp_path / 'release.json'
    path.write_text(json.dumps(manifest))
    deployment = dict(asset='TEST', model_version='m', model_definition_id='d', tracking_id='t',
                      release_evidence=str(path))
    (folder / 'deployment.json').write_text(json.dumps(deployment))
    return a, tmp_path, path


def rendered(a, root):
    h = a['score_history']
    h['four_check_display'] = project(a, root=root)
    return BeautifulSoup(render_history(h), 'html.parser')


def bind_completed(a, root):
    report = dict(asset=a['symbol'], model_definition_id='d', four_checks={
        k:dict(status='不通过' if k=='序准' else '样本不足' if k=='值准' else '通过', reason='controlled completed check')
        for k in ('序准', '值准', '分布', '策略')})
    path = root / 'completed.json'
    path.write_text(json.dumps(report))
    (root / 'research/assets/TEST/score-check-display.json').write_text(json.dumps(dict(
        asset=a['symbol'], model_version='m', model_definition_id='d',
        report=dict(path=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))))


@pytest.mark.parametrize('version,standard', [('v4','asset-score-quality-v5'), ('v7','asset-score-quality-v8')])
def test_released_acceptance_survives_current_quality_display(released, version, standard):
    a, root, path = released
    manifest = json.loads(path.read_text())
    manifest.update(schema_version='score-observation-release-'+version, quality_standard=standard)
    path.write_text(json.dumps(manifest))
    value = project(a, root=root)
    assert value['release_acceptance']['status'] == 'passed'
    assert all(v['status'] == '待检查' for v in value['checks'].values())
    bind_completed(a, root)
    page = rendered(a, root)
    summary = page.select_one('.score-history > summary')
    assert '上线验收通过' in summary.get_text()
    assert '待检查' not in summary.get_text()
    assert len(summary.select('.history-check')) == 2
    assert summary.select_one('.history-distribution-summary')
    assert not summary.select('.history-state')
    assert not page.select_one('.score-history').has_attr('open')


@pytest.mark.parametrize('defect', ['model', 'tracking', 'manifest', 'missing', 'tamper', 'incomplete', 'escape'])
def test_release_badge_requires_same_version_complete_intact_evidence(released, defect):
    a, root, path = released
    if defect == 'model':
        a['tracking']['model_definition_id'] = 'different'
    elif defect == 'tracking':
        a['tracking']['tracking_id'] = 'different'
    elif defect == 'manifest':
        value = json.loads(path.read_text())
        value['model_version'] = 'old'
        path.write_text(json.dumps(value))
    elif defect == 'missing':
        (root / 'proof.json').unlink()
    elif defect == 'tamper':
        (root / 'proof.json').write_text('changed')
    elif defect == 'incomplete':
        value = json.loads(path.read_text())
        value['gates']['presentation']['status'] = 'pending'
        path.write_text(json.dumps(value))
    else:
        value = json.loads(path.read_text())
        value['gates']['presentation']['evidence'][0]['path'] = '../outside.json'
        path.write_text(json.dumps(value))
    value = project(a, root=root)
    assert value['release_acceptance']['status'] == 'unverified'
    assert '上线验收通过' not in rendered(a, root).get_text()


def test_current_quality_failure_remains_visible_after_original_release(released):
    a, root, _ = released
    a['score_history']['diagnostics']['quality_v5']['status'] = 'failed'
    value = project(a, root=root)
    assert value['release_acceptance']['status'] == 'passed'
    page = rendered(a, root)
    assert '当前质量异常' in page.get_text()
    assert len(page.select('summary .history-check')) == 2
    assert page.select_one('summary .history-distribution-summary')
    assert '上线验收通过' in page.get_text()


def test_missing_display_evidence_does_not_erase_release_or_claim_current_quality(released):
    a, root, _ = released
    a['score_history']['display_review_error'] = '缺少历史审核文件'
    page = rendered(a, root)
    assert '质量资料待核验' in page.get_text()
    assert len(page.select('summary .history-check')) == 2
    assert page.select_one('summary .history-distribution-summary')
    assert '上线验收通过' in page.get_text()


def test_research_observation_release_does_not_grant_financial_checks(released):
    a, root, path = released
    manifest = json.loads(path.read_text())
    manifest.update(schema_version='research-observation-release-v1',
                    stage='research_observation_unqualified', quality_standard='research-observation-integrity-v1')
    path.write_text(json.dumps(manifest))
    a['score']['qualification'] = 'research_observation_unqualified'
    a['tracking']['stage'] = 'research_observation_unqualified'
    a['score_history']['diagnostics'].pop('quality_v5')
    page = rendered(a, root)
    assert '观察上线验收通过' in page.select_one('.score-history > summary').get_text()
    assert '未通过正式准入' in page.get_text()
    assert all(x['status']=='待检查' for x in a['score_history']['four_check_display']['checks'].values())


def test_new_research_failure_is_visible_without_rewriting_original_acceptance(released):
    a, root, _ = released
    a['score_history']['diagnostics']['quality_v7'] = dict(a['score_history']['diagnostics']['quality_v5'], status='failed', four_checks={
        k:dict(status='不通过' if k=='序准' else '通过', reason='current research evidence')
        for k in ('序准', '值准', '分布', '策略')})
    page = rendered(a, root)
    assert '序准不通过' in page.select_one('.score-history > summary').get_text()
    assert '上线验收通过' in page.select_one('.score-history > summary').get_text()


@pytest.mark.parametrize('research_status', ['不通过', '样本不足'])
def test_saved_release_remains_visible_beside_later_research_report(released, research_status):
    a, root, _ = released
    report = dict(asset='TEST', model_definition_id='d', four_checks={
        k:dict(status=research_status if k in ('序准', '值准') else '通过', reason='saved research result')
        for k in ('序准', '值准', '分布', '策略')})
    path = root / 'four-checks.json'
    path.write_text(json.dumps(report))
    (root / 'research/assets/TEST/score-check-display.json').write_text(json.dumps(dict(
        asset='TEST', model_version='m', model_definition_id='d',
        report=dict(path=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))))
    page = rendered(a, root)
    summary = page.select_one('.score-history > summary')
    assert '上线验收通过' in summary.get_text()
    assert len(summary.select('.history-check')) == 2
    assert summary.select_one('.history-distribution-summary')
    assert summary.select_one('[aria-label="序准：' + research_status + '"]')
    assert not page.select_one('.score-history').has_attr('open')


def test_observation_release_survives_insufficient_historical_effects(released):
    a, root, path = released
    manifest = json.loads(path.read_text())
    manifest.update(schema_version='research-observation-release-v1',
                    stage='research_observation_unqualified', quality_standard='research-observation-integrity-v1')
    path.write_text(json.dumps(manifest))
    a['score']['qualification'] = 'research_observation_unqualified'
    a['tracking']['stage'] = 'research_observation_unqualified'
    a['score_history']['diagnostics'].pop('quality_v5')
    a['score_effects'] = dict(historical=dict(status='insufficient'))
    page = rendered(a, root)
    summary = page.select_one('.score-history > summary')
    assert '观察上线验收通过' in summary.get_text()
    assert summary.select_one('[aria-label="序准：样本不足"]')
    assert summary.select_one('[aria-label="值准：待检查"]')
    assert '未通过正式准入' in page.get_text()


def test_verified_old_review_without_full_release_manifest_is_visible(released):
    a, root, _ = released
    (root / 'research/assets/TEST/deployment.json').write_text(json.dumps(dict(asset='TEST', live_model='m')))
    a['score_effects'] = dict(historical=dict(status='not_passed'))
    page = rendered(a, root)
    summary = page.select_one('.score-history > summary')
    assert '原版审核通过' in summary.get_text()
    assert '上线验收通过' not in page.get_text()
    assert summary.select_one('[aria-label="序准：不通过"]')
    assert '原版审核通过' in page.select_one('.history-method').get_text()


def test_research_reference_does_not_inherit_deployment_acceptance(released):
    a, root, _ = released
    a['score']['qualification'] = 'research_reference'
    a['score_history'].pop('display_review_id')
    a['score_effects'] = dict(historical=dict(status='not_passed'))
    page = rendered(a, root)
    assert '上线验收通过' not in page.get_text()
    assert '原版审核通过' not in page.select_one('summary').get_text()
    assert page.select_one('summary [aria-label="序准：不通过"]')


def test_publication_rejects_acceptance_hidden_only_in_expanded_explanation(released):
    from investment_assistant.score_check_display import validate_acceptance_visibility

    a, root, _ = released
    history = a['score_history']
    history['four_check_display'] = project(a, root=root)
    hidden = '<details><summary>评分历史与质量</summary><p>上线验收通过</p></details>'
    with pytest.raises(ValueError, match='hidden in the collapsed'):
        validate_acceptance_visibility(history, hidden)
    validate_acceptance_visibility(history, render_history(history))


def test_publication_render_gate_rejects_lost_acceptance_projection(released, monkeypatch):
    from investment_assistant import presentation
    from investment_assistant import score_release_workflow as workflow

    a, root, _ = released
    bind_completed(a, root)
    history = a['score_history']
    history['four_check_display'] = project(a, root=root)
    identity = dict(asset='TEST', stage='qualified-score')
    # Account identity/advancement is independently covered by product_identity;
    # retain the actual history projection, publication gate and history renderer.
    monkeypatch.setattr(workflow, 'product_identity', lambda product, identity: a)
    monkeypatch.setattr(presentation, 'render_product', lambda *args, **kwargs: render_history(history))
    assert '上线验收通过' in workflow.render_check({'assets':[a]}, identity)
    history['four_check_display'].pop('original_review')
    with pytest.raises(ValueError, match='original acceptance missing'):
        workflow.render_check({'assets':[a]}, identity)
    history.pop('four_check_display')
    with pytest.raises(ValueError, match='display missing'):
        workflow.render_check({'assets':[a]}, identity)


def test_modern_publication_rejects_four_checks_lost_by_projection(released, monkeypatch):
    from investment_assistant import presentation
    from investment_assistant import score_release_workflow as workflow

    a, root, _ = released
    history = a['score_history']
    history['diagnostics']['quality_v7'] = dict(history['diagnostics']['quality_v5'], four_checks={
        k:dict(status='通过', reason='saved current evidence', code='passed', name=k)
        for k in ('序准', '值准', '分布', '策略')})
    history['four_check_display'] = project(a, root=root)
    identity = dict(asset='TEST', stage='qualified-score')
    monkeypatch.setattr(workflow, 'product_identity', lambda product, identity: a)
    monkeypatch.setattr(presentation, 'render_product', lambda *args, **kwargs: render_history(history))
    assert '当前规范评分质量' in workflow.render_check({'assets':[a]}, identity)
    history['four_check_display']['checks']['序准'] = dict(status='待检查', reason='lost binding')
    with pytest.raises(ValueError, match='pending checks are not allowed'):
        workflow.render_check({'assets':[a]}, identity)


@pytest.mark.parametrize('stage', ['qualified-score', 'research-observation'])
def test_every_release_stage_rejects_unchecked_items(released, monkeypatch, stage):
    from investment_assistant import score_release_workflow as workflow

    a, root, _ = released
    h=a['score_history']
    h['four_check_display']=project(a,root=root)
    monkeypatch.setattr(workflow,'product_identity',lambda *args:a)
    with pytest.raises(ValueError,match='pending checks are not allowed'):
        workflow.render_check({'assets':[a]},dict(asset='TEST',stage=stage))


def test_completed_failure_and_insufficient_results_are_checked():
    from investment_assistant.score_check_display import require_completed_checks

    checks={k:dict(status='样本不足' if k=='序准' else '不通过' if k=='值准' else '通过',reason='actual completed check')
            for k in ('序准','值准','分布')}
    require_completed_checks(checks)
    checks['分布']['status']='待检查'
    with pytest.raises(ValueError,match='completed before release'):
        require_completed_checks(checks)


def test_daily_release_check_preserves_missing_days_and_rejects_duplicate_dates(released):
    from investment_assistant.score_check_display import validate_saved_review_display

    asset, root, _ = released
    bind_completed(asset, root)
    history = asset['score_history']
    history['points'].append(dict(date='2026-10-28', score=None, record_kind='missing'))
    history['four_check_display'] = project(asset, root=root)
    validate_saved_review_display(history)
    history['points'].append(history['points'][0].copy())
    history['four_check_display'] = project(asset, root=root)
    assert history['four_check_display']['daily_distribution']['n'] == 2
    with pytest.raises(ValueError, match='duplicate daily'):
        validate_saved_review_display(history)


@pytest.mark.parametrize('selector', ['.history-distribution-summary b', '.history-bands b',
    '.history-distribution > p', '.score-history-data', '[data-score-history-point]',
    '.history-bands rect', '.history-bands svg'])
def test_release_checks_the_rendered_daily_values(released, monkeypatch, selector):
    from investment_assistant import presentation
    from investment_assistant import score_release_workflow as workflow

    asset, root, _ = released
    bind_completed(asset, root)
    page = rendered(asset, root)
    identity = dict(asset='TEST', stage='qualified-score')
    monkeypatch.setattr(workflow, 'product_identity', lambda *_: asset)
    monkeypatch.setattr(presentation, 'render_product', lambda *args, **kwargs: str(page))
    workflow.render_check({}, identity)
    tag = page.select_one(selector)
    if selector == '[data-score-history-point]':
        tag['max'] = '10'
    elif selector == '.history-bands rect':
        tag['width'] = '50%'
    elif selector == '.history-bands svg':
        tag['style'] = 'width: 50%'
    else:
        tag.string = '[]' if selector == '.score-history-data' else '50%'
    with pytest.raises(ValueError, match='differs|differ'):
        workflow.render_check({}, identity)


def test_daily_facts_stay_separate_from_scoped_ratings_and_monthly_samples(released):
    a, root, _ = released
    history = a['score_history']
    value = project(a, root=root)
    history['four_check_display'] = value
    value.update(
        quality_subject_label='测试指数',
        ratings={'序准': dict(status='通过', reason='排名证据'), '值准': dict(status='不通过', reason='中档反例')},
        summary_notes={'序准': '排名依据 <测试>', '值准': '中档偏差 4 个百分点。', '研究说明': '指数样本。'},
        daily_distribution=dict(n=2, low=0, mid=2, high=0, peak=dict(lo=5, hi=7, n=2), subject_label='ETF 自身'),
        evidence_period_end='2026-10-27',
    )
    view = BeautifulSoup(render_history(history), 'html.parser')
    summary = view.select_one('.score-history > summary')
    assert [el['aria-label'] for el in summary.select('.history-check')] == ['序准：通过', '值准：不通过']
    assert summary.select_one('.history-rating-source').get_text().count('测试指数') == 1
    assert summary.select_one('.history-distribution-summary').get_text() == '分布100% 在4–6分'
    assert '收益样本截至 2026-10-27' in view.select_one('.history-quality-heading').get_text()
    assert '排名依据 <测试>' in view.select_one('.history-quality-reasons').get_text()
    assert view.select_one('.history-body > .history-visuals .history-chart svg')
    assert view.select_one('.history-daily [data-score-history-point]')['max'] == '1'
    assert 'ETF 自身 · 2 个有效评分日' in view.select_one('.history-distribution').get_text()
    assert [el.get_text() for el in view.select('.history-bands b')] == ['0.0%', '100.0%', '0.0%']
    assert [rect['width'] for rect in view.select('.history-bar rect')] == ['0.0000%', '100.0000%', '0.0000%']
    assert not view.select('.history-bands [style]')
    assert '5.00–7.00 分，占 100.0%' in view.select_one('.history-distribution').get_text()
    assert '相邻月份的持有期可以重叠' in view.select_one('.history-method').get_text()
    assert not view.select('.score-history[open],.history-method[open]')


def test_first_scored_day_still_has_quality_panel_and_curve(released):
    a, root, _ = released
    h = a['score_history']
    h['points'] = h['points'][:1]
    h['diagnostics'] = diagnostics(h['points'], 'US', True)
    page = rendered(a, root)
    assert page.select_one('.history-quality .history-chart svg .history-single-point')
    assert page.select_one('[data-score-history-point]')['max'] == '0'

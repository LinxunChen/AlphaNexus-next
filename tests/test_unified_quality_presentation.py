"""The actual page must display current acceptance, not fall back to smoothness."""
from investment_assistant.score_history_presentation import render_history


def history():
    return dict(status='available',original_observations=1,points=[dict(date='2026-10-23',score=5,record_kind='historical_rebuild'),dict(date='2026-10-26',score=4,record_kind='original')],diagnostics=dict(full=dict(expected=1,fraction_lower_bound=1),annual={},status='passed',continuous_mapping=True,average_move=1,largest_move=1,over1=0,over2=0,zero_fraction=0,ten_fraction=0,longest_zero_run=0,missing_days=0,days=2,quality_v5=dict(status='passed',current_distribution=dict(full_period=dict(median=5.1,uniform_cdf_distance=.11)),meaning=dict(definition=dict(display_interpretation=dict(midpoint='普通相对机会档'))))))


def test_actual_page_selects_quality_v5_and_preserves_closed_layout():
    html=render_history(history())
    assert '共同分数质量v5' in html and '质量通过' in html and '普通相对机会档' in html
    assert '删年敏感性' in html and '独立前瞻仍待验证' in html
    assert '共同平稳度' not in html and '旧版审核' not in html
    assert html.count('<details')==2 and '<details open' not in html


def test_failed_evidence_keeps_original_curve_and_displays_unverified():
    value=history()
    value['display_review_error']='证据指纹变化'
    html=render_history(value)
    assert '证据指纹变化' in html and '必要审核未验证' in html
    assert '2.7262' not in html and 'score-history-data' in html


def test_current_acceptance_takes_precedence_over_retained_old_diagnostics():
    value=history()
    # A real upgraded archive retains v2/v3 diagnostics; its active contract is v5.
    value['diagnostics'].update(quality_v2={'status':'failed'},quality_v3={'status':'passed'},
                                quality_contract={'standard_id':'asset-score-quality-v5'})
    html=render_history(value)
    assert '共同分数质量v5' in html and '质量通过' in html
    assert '旧版审核' not in html and '目标尚未验收' not in html
    assert '<details open' not in html


def test_economic_policy_v6_takes_precedence_and_keeps_shape_diagnostic():
    value = history()
    value['diagnostics']['quality_v6'] = value['diagnostics']['quality_v5']
    value['diagnostics']['quality_v5'] = dict(status='failed')
    html = render_history(value)
    assert '共同分数质量v6' in html and '质量通过' in html
    assert '分布形状仅作诊断' in html and '用途受实际证据支持限制' in html
    assert html.count('<details') == 2 and '<details open' not in html

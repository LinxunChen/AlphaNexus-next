"""Reviewed model meanings must survive shared presentation without becoming return claims."""
from investment_assistant.score_presentation import axis, render_score


def test_default_axis_retains_qqqm_layout_and_labels():
    html = axis(4.5)
    assert '吸引力较低' in html and '吸引力较高' in html
    assert 'data-position="45.0"' in html
    assert html.count('<p') == 1


def test_reviewed_axis_uses_own_meaning_without_adding_rows():
    interpretation = dict(lower_label='下行风险较高', upper_label='下行风险较低')
    html = axis(2.6, interpretation)
    assert '下行风险较高' in html and '下行风险较低' in html
    assert '吸引力较高' not in html
    assert html.count('<p') == axis(2.6).count('<p')
    assert 'data-position="26.0"' in html


def test_missing_score_does_not_lose_reviewed_direction_or_invent_value():
    asset = dict(score=dict(value=None, qualification='research_ready'), score_history=dict(diagnostics=dict(
        quality_v3=dict(meaning=dict(definition=dict(display_interpretation=dict(
            lower_label='下行风险较高', upper_label='下行风险较低')))))))
    html = render_score(asset)
    assert '下行风险较高' in html and '下行风险较低' in html
    assert 'score-marker' not in html
    assert '— <small>/ 10' in html


def test_interpretation_is_escaped():
    html = axis(3, dict(lower_label='<script>alert(1)</script>'))
    assert '<script>' not in html and '&lt;script&gt;' in html


def test_reference_meaning_does_not_require_borrowing_another_subjects_quality():
    asset = dict(score=dict(value=None, qualification='research_ready', display_interpretation=dict(
        lower_label='研究机会较低', upper_label='研究机会较高')))
    html = render_score(asset)
    assert '研究机会较低' in html and '研究机会较高' in html
    assert '必要审核通过' not in html and 'score-marker' not in html

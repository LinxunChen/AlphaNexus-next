import pytest
from bs4 import BeautifulSoup

from investment_assistant.gold_model import VERSION as GOLD_RISK_VERSION
from investment_assistant.presentation import render_asset_navigation

CURRENT = '2026-11-20'


def card(research, ai, symbol='159209'):
    row = {'name': '红利质量ETF', 'symbol': symbol, 'score': research, 'ai_observation': ai}
    return BeautifulSoup(render_asset_navigation([row], symbol), 'html.parser').select_one('a')


def observation(score=7, **metadata):
    return {'status': 'saved', 'target': CURRENT,
            'record': {'session': CURRENT, 'score': score, 'reason': '股息率与估值。', **metadata}}


def test_independent_numbers_have_separate_grades_and_one_shared_session():
    link = card({'value': 3.8168, 'date': CURRENT, 'change': {'status': 'available', 'score': 0.1, 'sessions': 1}},
                observation(reason='<script>unsafe</script>'))
    research, ai = link.select('.asset-tab-measure')
    assert [m.select_one('.asset-tab-label').text for m in (research, ai)] == ['量化评分', 'AI评分']
    assert [(m.strong.text, m.select_one('.asset-tab-band').text) for m in (research, ai)] == [('3.8', '偏低'), ('7', '偏高')]
    assert '量化评分较前日 +0.1' in link.select_one('.asset-tab-meta').text
    assert [day['datetime'] for day in link.select('time')] == [CURRENT]
    assert '股息率' not in link.text and link.select_one('script') is None
    assert link['href'] == '/?asset=159209' and link['aria-current'] == 'true'


@pytest.mark.parametrize(('view','expected'), [
    ({'status': 'missing', 'target': CURRENT}, '尚无评分'),
    ({'status': 'running', 'target': CURRENT, 'record': {'score': 7, 'session': '2026-11-19'}}, '正在生成'),
    ({'status': 'retry', 'target': CURRENT}, '等待重试'),
    ({'status': 'unavailable', 'target': CURRENT}, '归档暂不可读'),
    ({'status': 'failed', 'target': CURRENT}, '本次生成失败'),
    (observation(None), '数据不足'),
])
def test_unrated_or_missing_observations_do_not_supply_a_number(view, expected):
    link = card({'value': 8.4, 'date': CURRENT}, view)
    ai = link.select_one('[data-kind=ai]')
    assert ai.strong is None and ai.select_one('.asset-tab-band').text == expected
    assert link.select_one('[data-kind=research] strong').text == '8.4'


def test_research_and_ai_keep_their_dates_when_the_research_score_is_delayed():
    link = card({'value': 3.8, 'date': '2025-12-31', 'status': 'stale'}, observation())
    research, ai = link.select('.asset-tab-measure')
    assert research.time['datetime'] == '2025-12-31' and research.time.text == '2025-12-31'
    assert '上次评分' in research.text
    assert ai.time['datetime'] == CURRENT and ai.time.text == '11-20'
    assert link.select_one('.asset-tab-meta time') is None


def test_valid_ai_remains_when_research_missing_and_gold_uses_standard_labels():
    link = card({'status': 'unavailable', 'model_version': GOLD_RISK_VERSION}, observation(5), '518850')
    assert link.select_one('[data-kind=research] strong') is None
    assert link.select_one('[data-kind=ai] strong').text == '5'
    assert link.select_one('[data-kind=ai] .asset-tab-band').text == '普通'
    assert link.select_one('[data-kind=ai] time')['datetime'] == CURRENT
    assert '近期下行风险' not in link['title'] and 'aria-description' not in link.attrs

from datetime import UTC, datetime

import pytest
from bs4 import BeautifulSoup

from investment_assistant.gold_model import VERSION as GOLD_RISK_VERSION
from investment_assistant.market_notification_presentation import market_notification_content
from investment_assistant.score_brief import score_change

NOW = datetime(2026, 11, 21, 1, tzinfo=UTC)


def score(symbol, value, previous=None, *, ai=False, **fields):
    record = {'date': '2026-11-20', 'score': value}
    earlier = [] if previous is None else [{'date': '2026-11-19', 'score': previous}]
    return dict(symbol=symbol, score_kind='ai' if ai else 'research', status='current', **record,
                **score_change(record, earlier, 'US', lambda _: True), **fields)


def batch(research=(), ai=(), *, market='US', **extra):
    return dict(market=market, session='2026-11-20', evidence={'scores': research, 'ai_scores': ai}, **extra)


def render(*batches):
    title, html = market_notification_content(batches, NOW)
    return title, BeautifulSoup(html, 'html.parser')


@pytest.mark.parametrize('previous,value,headline,highlighted', [
    (None, 7, '美股评分', ['7 分']), (7, 7, '美股评分', ['7 分']),
    (5, 7, '美股评分｜QQQM AI评分上升', ['7 分', '+2']),
    (7, 5, '美股评分｜QQQM AI评分下降', ['-2']),
    (3, 5, '美股评分｜QQQM AI评分上升', ['+2']),
    (5, 3, '美股评分｜QQQM AI评分下降', ['-2']),
])
def test_ai_uses_the_research_highlight_and_headline_thresholds(previous, value, headline, highlighted):
    title, page = render(batch([score('QQQM', 5.8)], [score('QQQM', value, previous, ai=True)]))
    assert title == headline
    row = next(p for p in page.select('.score-asset') if 'QQQM' in p.h3.text)
    assert row.text.index('量化评分 5.80 分') < row.text.index('AI评分')
    assert [v.text for v in row.select('strong')] == highlighted


def test_research_headline_wins_but_ai_move_stays_at_the_top_even_across_markets():
    us = batch([score('QQQM', 5.8, 5.8), score('BRK-B', 4.8)],
               [score('QQQM', 5, ai=True), score('BRK-B', 7, 3, ai=True, brief_reason='估值回落')])
    cn = batch([score('563020', 6.1, 5.4)], [], market='CN')
    title, page = render(cn, us)
    assert title == 'A 股、美股评分｜红利低波 量化评分达到 6 分'
    rows = page.select('.score-asset')
    assert 'BRK-B' in rows[0].text
    assert 'AI评分' in rows[0].text and '+4' in rows[0].text
    assert 'AI评分理由 · 估值回落' in rows[0].text
    assert len(rows) == 3


def test_ai_supplement_uses_its_original_date_and_does_not_compete_for_title():
    late = score('QQQM', 7, 3, ai=True, session='2026-11-20', market='US', original_message_id='first')
    title, page = render(batch([score('BRK-B', 4.2)], [], late_scores=[late]))
    assert title == '美股评分'
    assert [h.text for h in page.select('.score-section h2')] == ['美股评分 2026-11-20', '美股补分 2026-11-20']
    supplement = page.select('.score-section')[1]
    assert '量化评分' not in supplement.text and 'AI评分' in supplement.text
    assert [s.text for s in supplement.select('strong')] == ['7 分', '+4']


def test_two_late_sources_for_one_symbol_share_one_supplement_row():
    identity = dict(session='2026-11-20', market='US', original_message_id='earlier')
    ai = score('QQQM', 7, 5, ai=True, **identity)
    research = score('QQQM', 6.85, 5.7, **identity)
    _, page = render(batch([score('159209', 3.82)], [], market='CN', late_scores=[ai, research]))
    headings = [h for h in page.select('h2') if h.text == '美股补分 2026-11-20']
    assert len(headings) == 1
    rows = [p for p in headings[0].parent.select('.score-asset') if 'QQQM' in p.h3.text]
    assert len(rows) == 1 and '量化评分 ' in rows[0].text and 'AI评分 ' in rows[0].text


@pytest.mark.parametrize('status,text', [
    ('missing', '尚未出分'), ('insufficient', '依据不足'), ('unverified', '待核验'),
    ('failed', '本期评估未完成'), ('not_captured', '当日未留下仪表盘快照'),
])
def test_absent_ai_does_not_create_a_research_alarm(status, text):
    ai = {'symbol': 'QQQM', 'status': status, 'score_kind': 'ai', 'brief_reason': '<script>alert(1)</script>'}
    title, page = render(batch([score('QQQM', 5.8)], [ai]))
    assert title == '美股评分'
    assert 'AI评分 ' + text in page.text and '量化评分 5.80 分' in page.text
    assert '影响量化评分' not in page.text and not page.select('script')
    if status == 'insufficient':
        assert '<script>alert(1)</script>' in page.text


def test_ai_only_asset_and_standard_gold_score_labels():
    title, page = render(batch([], [score('BRK-B', 7, 5, ai=True)]))
    assert 'AI评分' in title and 'AI评分' in page.text
    assert '量化评分' not in page.text and '影响量化评分' not in page.text
    _, page = render(batch([score('518850', 2.05, model_version=GOLD_RISK_VERSION)],
                           [score('518850', 7, ai=True)], market='CN'))
    row = next(p for p in page.select('.score-asset') if '518850' in p.h3.text)
    assert [value.text for value in row.select('.score-value')] == ['量化评分 2.05 分', 'AI评分 7 分']
    assert '同档' not in page.text and '分歧' not in page.text


def test_mobile_brief_keeps_each_reason_and_quote_with_its_own_asset():
    quant_gap = dict(symbol='159361', status='missing', brief_reason='中证800市净率的历史数据未通过核对。')
    ai_gap = dict(symbol='518850', status='missing', input_limitation='美国10年期实际利率待核验。')
    rows = batch([quant_gap, score('518850', 0.000529166, 0.000607757)],
                 [score('159361', 5, 5, ai=True, brief_reason='市盈率接近中位。'), ai_gap],
                 market='CN', gold_fx_quote={'date': '2026-11-20', 'value': 6.674})
    _, page = render(rows)
    blocks = page.select('.score-asset')
    assert [b.h3.text for b in blocks] == ['易方达中证A500ETF（159361）', '华夏黄金ETF（518850）']
    assert len(page.select('hr')) == 1
    for block in blocks:
        assert [p.text.split()[0] for p in block.select('.score-value')] == ['量化评分', 'AI评分']
    a500, gold = [b.text for b in blocks]
    assert '市盈率接近中位。' in a500 and '中证800市净率' in a500
    assert '不足 0.01 分' in gold and '微降' in gold and '0.00' not in gold
    assert ai_gap['input_limitation'] in gold and 'USD/CNY 6.674' in gold
    assert '量化评分尚未生成' not in page.text and 'AI评分理由' not in gold


@pytest.mark.parametrize('value,previous,amount,delta', [
    (0., 0., '0.00 分', '持平'),
    (0.0006, 0.0005, '不足 0.01 分', '微升'),
    (0.0005, 0.0006, '不足 0.01 分', '微降'),
    (0.005, 0., '0.01 分', '+0.01'),
])
def test_quant_score_rounding_at_zero(value, previous, amount, delta):
    _, page = render(batch([score('518850', value, previous)], [], market='CN'))
    assert amount in page.text and delta in page.text and '+0.00' not in page.text


def test_specific_gap_reason_replaces_only_the_generic_context_in_delivery_receipt():
    from investment_assistant.data_reminder_content import brief_context, rendered_notices

    gap = dict(symbol='159361', target='2026-11-20', status='missing', brief_reason='历史市净率核对未通过。')
    incident = dict(score_assets=['159361'], assets=['159361'], scopes=['score'], visible=True,
                    summary='易方达中证A500ETF的本期量化评分暂不可用。')
    group = dict(id='gap', alert={'delivery': 'digest'}, incident=incident)
    rows = batch([gap], [], market='CN')
    rows['evidence']['issue_groups'] = [group]
    for detail in ('', '当日行情也需复核。'):
        incident['summary'] += detail
        rows['data_context'] = brief_context(rows, [])
        _, html = market_notification_content([rows], NOW)
        assert html.count(gap['brief_reason']) == 1
        assert (incident['summary'] in html) == bool(detail)
        [receipt] = rendered_notices(rows['data_context'], html)
        assert receipt['body_excerpt'] == (incident['summary'] if detail else gap['brief_reason'])

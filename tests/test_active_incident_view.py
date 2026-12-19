"""The default Web row and the notification link share the same incident identity."""
from datetime import datetime

from bs4 import BeautifulSoup

from investment_assistant.alert_policy import incident_anchor
from investment_assistant.issue_explanations import build_groups
from investment_assistant.issue_group_presentation import _first_seen, render_groups


def test_first_seen_uses_beijing_calendar_and_preserves_evidence_timestamp():
    view_time = datetime.fromisoformat('2027-01-02T00:15:00+08:00')
    examples = {
        '2027-01-01T16:02:35+00:00': '今天 00:02',
        '2027-01-01T15:21:00+00:00': '昨天 23:21',
        '2026-12-21T00:03:00+00:00': '2026 年 12 月 21 日 08:03',
    }
    for stamp, label in examples.items():
        el = BeautifulSoup(_first_seen(stamp, view_time), 'html.parser').time
        assert el['datetime'] == stamp and el.get_text() == label + ' 首次发现'
    assert _first_seen(None, view_time) == _first_seen('2027-01-02', view_time) == ''


def test_web_lists_only_open_business_impacts_and_uses_closed_detail():
    stamp = '2026-11-21T23:21:25+00:00'
    issue = dict(id='history', source='futu', type='source_read', title='旧文案',
                 assets=['BRK-B'], datasets=['brkb_pb'], status='active', first_seen=stamp, last_seen=stamp,
                 events=[dict(at=stamp, dataset='brkb_pb', field='collection', state='active',
                              target='2026-11-20', message='原始记录',run_id='run')])
    group = build_groups([], recent=[issue])[0]
    group.update(open_dashboard_fields=['brkb_pb:value','brkb_pb:percentile_10y'],
                 user_action_id='futu_authorize', observed_since=stamp)
    recovered = {**group, 'status':'recovered', 'id':'finished'}
    page = BeautifulSoup(render_groups([group, recovered], now=datetime.fromisoformat('2026-11-22T08:00+08:00')), 'html.parser')
    assert len(page.select('article')) == 1 and page.article['id'] == incident_anchor(group)
    row = page.select_one('article > details')
    assert not row.has_attr('open')
    assert [label.text for label in row.summary.select('.incident-label')] == ['影响仪表盘']
    assert row.summary.strong.get_text() == '伯克希尔 · 富途行情需重新授权'
    assert row.summary.time.get_text() == '今天 07:21 首次发现'
    assert not page.select('.background-incidents, .recovered-problems')
    assert not BeautifulSoup(render_groups([recovered]),'html.parser').article

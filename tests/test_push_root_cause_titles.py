"""Score titles remain about the market and score when monitoring evidence is present."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest

from investment_assistant.daily_health import build_daily_health
from investment_assistant.issue_explanations import build_groups
from investment_assistant.market_clock import timing
from investment_assistant.market_notification_presentation import (
    exception_notification_content,
    market_notification_content,
)
from investment_assistant.quality import Audit

NOW = datetime(2026, 10, 28, 0, 15, tzinfo=UTC)


def group(identity='disk', **changes):
    return dict(dict(id=identity, status='active', source='程序检查', kind='inspection',
                     checks=[{'field': 'inspection', 'actual': {'classification': 'disk_space', 'run_id': 'run'}}],
                     assets=['QQQM'], datasets=['product'], blocking=[], dependencies=[], priority=1,
                     grouping={'basis': 'same_inspection'}), **changes)


def test_actual_daily_and_exception_outer_titles_both_name_disk_root():
    audit = Audit('2026-10-27')
    audit.add('product', 'inspection', 'evaluation', 'unknown',
              {'classification': 'disk_space', 'stage': 'snapshot_copy', 'run_id': 'run',
               'free_bytes': 10**8, 'required_bytes': 2 * 10**9}, assets=['QQQM'], source='程序检查')
    report = {'run_id': 'run', 'finished_at': NOW.isoformat(), 'snapshot_sha256': 'bound',
              'checks': audit.checks, 'execution_status': 'failed',
              'targets': {market: timing(NOW, market) for market in ('CN', 'US')}}
    health = build_daily_health(None, report)
    packet = {'market': 'US', 'session': '2026-10-27', 'scores': [], 'incidents': health['incidents'],
              'issue_groups': build_groups(health['incidents'], checks=audit.checks)}
    before = deepcopy(packet)
    title, html = exception_notification_content([packet], NOW)
    assert title is None and html == ''  # An isolated monitor failure is background work.
    daily_title, _ = market_notification_content([{'market': 'US', 'session': '2026-10-27', 'evidence': packet}], NOW)
    assert daily_title == '美股评分'
    assert packet == before


@pytest.mark.parametrize('fault', [
    group(blocking=['QQQM']),
    group('fred', source='fred', kind='freshness', datasets=['DFII10'],
          checks=[], dependencies=[{'symbol': 'QQQM'}], blocking=['QQQM'],
          grouping={'basis': 'confirmed_failure', 'signature': ['http', 429, 'fetch']}),
    group('display', source='lixinger', kind='freshness', checks=[], datasets=['ndx_pb']),
    group('context', kind='calculation', role='score_context', score_symbol='QQQM'),
    group('review', source='BRK-B分数质量', checks=[{'actual': {'display_review_failure':
          {'classification': 'review_evidence_missing', 'file': 'runtime.json'}}}]),
    group('storage', checks=[{'field': 'inspection', 'actual': {'classification': 'storage_io'}}]),
    group('unknown', source='fred', kind='collection', checks=[], datasets=['DFII10'], grouping={}),
])
def test_monitoring_facts_never_replace_a_score_title_or_inject_diagnosis(fault):
    packet = {'issue_groups': [fault], 'scores': [dict(symbol='QQQM', status='current', score=7.66,
              sessions=1, change=1.35)], 'agent_state': {'summary': 'FRED服务器宕机 token=private'}}
    copy = deepcopy(packet)
    title, html = market_notification_content([{'market': 'US', 'session': '2026-10-27', 'evidence': packet}], NOW)
    assert title == '美股评分｜QQQM 量化评分上升'
    assert '宕机' not in html and 'private' not in html and '原因待确认' not in html
    assert copy == packet


def test_healthy_daily_title_stays_daily_without_inventing_a_fault():
    packet = {'scores': [], 'incidents': [], 'issue_groups': []}
    title, _ = market_notification_content([{'market': 'CN', 'session': '2026-10-27', 'evidence': packet}], NOW)
    assert title == 'A 股评分'

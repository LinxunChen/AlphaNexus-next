"""A light check must not revive a historical discrepancy already incorporated."""
import json
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.alert_policy import visible_groups
from investment_assistant.issue_explanations import build_groups
from investment_assistant.read_index import install, rewrite
from investment_assistant.source_issues import read_source_issues
from investment_assistant.storage import connection, initialize


@pytest.mark.parametrize('indexed', [False, True])
def test_revision_receipts_control_current_alerts(tmp_path, indexed):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    start = datetime(2026, 11, 24, 20, tzinfo=UTC)
    target = '2026-11-24'
    source = 'lixinger'
    proof = dict(current_publication_id='later-publication', current_calculation_affected=False,
                 revision_already_in_current_publication=True)
    with connection(db) as conn:
        conn.executescript('CREATE TABLE quality_reports(run_id,finished_at,payload);'
                           'CREATE TABLE dashboard_publications(id,key,payload,run_id,published_at);')
        conn.execute('INSERT INTO dashboard_publications(id,key,payload) VALUES(1,?,?)', ('ndx_pe', json.dumps({'source': source})))
        def save(i, changed, missing, evidence, *, report_target=target):
            check = dict(key='ndx_pe:history:source_reread', rule='source_reread', dataset='ndx_pe',
                         field='history', status='action', assets=['QQQM'], source=source, target=report_target,
                         actual=dict(changed_dates=changed, missing_dates=missing), evidence=evidence)
            conn.execute('INSERT INTO quality_reports VALUES(?,?,?)',
                         (str(i), (start + timedelta(minutes=i)).isoformat(), json.dumps({'checks': [check]})))
        save(0, [target], [], {})
        save(1, [target], [], proof)
        save(2, [target], [], proof)
        save(3, [target], [], {**proof, 'current_calculation_affected': True})
        save(4, [target], [], proof, report_target='2026-11-25')
        save(5, [target], ['2026-11-23'], proof)
        save(6, [target], [], proof)
        if indexed:
            install(conn)

    with connection(db, readonly=True) as conn:
        class Reader:
            def execute(self, sql, args=()):
                return conn.execute(rewrite(conn, sql) if indexed else sql, args)
        for i, active in enumerate((True, False, False, True, True, True, True)):
            now = start + timedelta(minutes=i)
            for full in (False, True):
                recent = read_source_issues(Reader(), now, include_events=full)
                groups = visible_groups(build_groups([], recent=recent, now=now, include_timeline=full))
                assert bool(groups) == active, (i, full)
                if i == 3:
                    message = groups[0]['incident']['summary']
                    assert target in message and '数据商修订' in message
                    assert groups[0]['incident']['scopes'] == ['dashboard']
        checks = [json.loads(r[0])['checks'][0] for r in conn.execute('SELECT payload FROM quality_reports')]
        assert all(c['status'] == 'action' for c in checks)


def test_treasury_conflict_names_the_values_and_keeps_known_score_scope():
    from investment_assistant.incident_facts import incident_facts
    day = '2026-12-09'
    group = dict(kind='collection', status='active', assets=['QQQM'], datasets=['DFII10'],
                 open_dashboard_fields=['DFII10'], verified_scores={'QQQM':dict(date=day, score=6.66)},
                 attempts=[dict(dataset='DFII10', status='failed', finished_at='2026-12-10', target=day,
                                source_failure=dict(source='us-treasury', classification='same_date_mismatch', target=day,
                                                    last_mismatch=dict(date=day, treasury=2.81, fred=2.80)))])
    result = incident_facts(group)
    assert '财政部给出 2.81%，FRED 给出 2.8%' in result['summary']
    assert '6.66 分仍有效' in result['summary'] and result['scopes'] == ['dashboard']
    group['attempts'].append(dict(dataset='DFII10',status='complete',finished_at='2026-12-11',target=day))
    assert '财政部给出' not in incident_facts(group)['summary']

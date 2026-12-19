import gzip
import hashlib
import json
import sqlite3
from copy import deepcopy

import pytest

from investment_assistant.incident_facts import incident_facts
from investment_assistant.incident_history import merge_brk_input_issue


@pytest.mark.parametrize('change', ['', 'date', 'receipt', 'reason', 'extra_field', 'other_ai_failure', 'wrong_run', 'corrupt'])
def test_shared_pb_requires_the_same_verified_snapshot_and_all_failed_fields(tmp_path, change):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript('CREATE TABLE quality_reports(run_id,snapshot_sha256,payload);'
                     'CREATE TABLE dashboard_publications(id,key,run_id,revision);')
    day, reason = '2026-12-09', '同一收盘核验失败'
    fingerprint = 'a' * 64
    check = dict(key='value', rule='numeric_verification', field='value', dataset='brkb_pb',
                 source='futu', status='action', target=day, actual={'reason':reason})
    other = dict(check, key='rank', field='provider_percentile:10')
    pb = dict(key='brkb_pb', source='futu', target=day, run_id='source-run', revision='v1',
              source_admission=dict(binding='dashboard/brkb_pb', payload_sha256=fingerprint))
    cap = {'datasets': {'brkb_pb': pb}, 'checks': [check,other], 'scores':{'snapshots':[]}}
    path = tmp_path / 'quality-run.json.gz'
    path.write_bytes(gzip.compress(json.dumps(cap).encode()))
    db.execute('INSERT INTO quality_reports VALUES(?,?,?)',
               ('quality-run',hashlib.sha256(path.read_bytes()).hexdigest(), json.dumps({'snapshot_path':str(path)})))
    db.execute('INSERT INTO dashboard_publications VALUES(?,?,?,?)', (1,'brkb_pb','other' if change=='wrong_run' else 'source-run','v1'))
    if change == 'corrupt':
        path.write_bytes(gzip.compress(b'{}'))
    witness = dict(publication_id=1, payload_sha256='b'*64 if change=='receipt' else fingerprint, reason=reason)
    refusal = dict(key='ai', rule='ai_input_qualification', dataset='BRK-B:ai', status='action',
                   target='2026-12-08' if change=='date' else day, checked_at='2026-12-10T01:00:00+00:00',
                   actual={'detail':'市净率原值未通过本期核验。', 'receipt':'frozen', 'pb_failure':witness})
    base = dict(assets=['BRK-B'], source='futu', kind='quality', status='active', checks=[deepcopy(check),deepcopy(other)],
                datasets=['brkb_pb'], members=[{'check_key':'value'},{'check_key':'rank'}], thresholds=[],
                grouping={'basis':'individual_evidence'})
    ai = dict(base,source='BRK-B AI评分输入核验',checks=[refusal],datasets=['BRK-B:ai'],members=[{'check_key':'ai'}])
    if change == 'reason':
        base['checks'][0]['actual']['reason'] = '独立错误'
    if change == 'extra_field':
        base['checks'].append(dict(check,key='independent',field='other'))
    if change == 'other_ai_failure':
        ai['checks'].append(dict(check, key='frozen-card', rule='ai_factor_input', field='brkb_pb.value',
                                 actual={'status':'invalid', 'reason':'模型输入与冻结原件不符'}))
    groups=[base,ai]
    merge_brk_input_issue(db, 'quality-run', groups)
    assert len(groups) == (2 if change else 1)
    if not change:
        facts = incident_facts(groups[0])
        assert set(facts['scopes']) == {'ai_score','dashboard'}
        assert '十年' in facts['title'] and 'AI评分暂停' in facts['summary']
        assert {c['key'] for c in groups[0]['checks']} == {'value','rank','ai'}

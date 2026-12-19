import json
import sqlite3
from datetime import datetime, timedelta

from investment_assistant.notification_presentation import visible_text
from investment_assistant.weekly_notification_audit import _body_verified, _frozen_obligations
from investment_assistant.weekly_window_audit import _reviewed_by, compare, obligations

NOW = datetime.fromisoformat('2026-12-02T19:00:00+08:00')
GAP = '2026-11-26'
TEXT = '华夏黄金ETF的ICE美元指数缺少 2026-11-26 的观察值，5、20 期变化暂不可用。'


def check(period, dates):
    return {'key': str(period), 'source': 'yahoo-chart', 'dataset': 'DX-Y.NYB', 'field': f'change:{period}',
            'assets': ['518850'], 'rule': 'observation_window', 'status': 'limit', 'evaluated_in_run': True,
            'actual': {'value': None, 'status': 'incomplete_history', 'missing_dates': dates}}


def report_db():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.create_function('diagnostic_checks', 1, lambda payload: json.dumps(json.loads(payload)['checks']))
    db.execute('CREATE TABLE quality_reports(run_id PRIMARY KEY,mode,finished_at,snapshot_sha256,payload)')
    db.execute('CREATE TABLE runs(id PRIMARY KEY,mode,finished_at,revision,status)')
    checks = [check(5, [GAP]), check(20, [GAP]), {**check(1, []), 'status': 'pass'},
              {**check(60, [GAP]), 'evaluated_in_run': False}]
    ended = NOW - timedelta(minutes=30)
    report = {'run_id': 'original', 'mode': 'light', 'finished_at': ended.isoformat(),
              'model_definition_id': 'model', 'snapshot_sha256': 'sha', 'checks': checks}
    db.execute('INSERT INTO quality_reports VALUES(?,?,?,?,?)',
               ('original', 'light', ended.isoformat(), 'sha', json.dumps(report)))
    db.execute('INSERT INTO runs VALUES(?,?,?,?,?)', ('original', 'quality_light', ended.isoformat(), 'sha', 'complete'))
    return db, ended.isoformat()


def msg(key, now, stamp, text='', *, market='CN', marks=(), status='accepted'):
    body = '<p>' + text + '</p>'
    return {'id': key, 'at': now, 'status': status, 'text': visible_text(body),
            'payload': {'kind': 'daily', 'score_brief_as_of': now.isoformat(), 'rendered_notices': list(marks),
                        'rendered_notice_ids': [n['id'] for n in marks], 'content': body,
                        'batches': [{'session': now.date().isoformat(), 'market': market,
                                     'evidence': {'report_id': 'original', 'checked_at': stamp, 'issue_groups': []}}]}}


def marks(rows, wording):
    return [{'kind': 'context', 'market': 'CN', 'id': r['notice_id'], 'body_excerpt': wording,
             'assets': ['518850'], 'datasets': ['DX-Y.NYB']} for r in rows]


def analyze(rows, msgs):
    return compare(rows, msgs, _body_verified, lambda m: m['status'] == 'accepted')


def test_original_inspection_missing_from_brief_and_rolling_dedup():
    db, ended = report_db()
    first = msg('first', NOW, ended)
    second = msg('next', NOW + timedelta(days=1), ended)
    rows = obligations(db, [first, second, msg('us', NOW, ended, market='US')])
    assert [(x['message_id'], x['field']) for x in rows] == [
        ('first','change:5'), ('first','change:20'), ('next','change:5'), ('next','change:20')]
    assert {r['state'] for r in analyze(rows, [first, second])} == {'no_bound_body'}
    bound = msg('first', NOW, ended, TEXT, marks=marks(rows[:2], TEXT))
    second['payload']['batches'][0]['evidence']['issue_groups'] = [{
        'id': 'g', 'checks': [check(5, [GAP]), check(20, [GAP])], 'datasets':['DX-Y.NYB'],
        'incident': {'visible':True, 'summary':TEXT}, 'alert':{'delivery':'digest'}}]
    result = analyze(rows, [bound, second])
    assert [r['state'] for r in result] == ['rendered','rendered','previously_disclosed','previously_disclosed']
    assert _frozen_obligations([second], result) == []
    assert [r['state'] for r in analyze(rows[2:], [bound, second])] == ['previously_disclosed'] * 2
    assert [r['state'] for r in analyze(rows, [{**bound, 'status':'failed'}, second])][-2:] == ['no_bound_body']*2
    assert [r['state'] for r in analyze(rows, [msg('first', NOW, ended, TEXT), second])][-2:] == ['previously_disclosed']*2


def test_no_borrowing_dates_periods_or_hidden_text_and_allow_authenticated_extra_dates():
    db, ended = report_db()
    rows = obligations(db, [msg('first', NOW, ended)])
    for body in (TEXT.replace(GAP, '2026-11-25') + '另一项信用利差在 2026-11-26 缺值。',
                 '<span hidden>' + TEXT + '</span>', TEXT.replace('黄金ETF', '别的资产')):
        m = msg('first', NOW, ended, body, marks=marks(rows, body))
        assert [r['state'] for r in analyze(rows,[m])] == ['no_bound_body']*2
    only_five = TEXT.replace('5、20 期', '5 期')
    assert [r['state'] for r in analyze(rows,[msg('first', NOW, ended, only_five)])] == ['rendered','no_bound_body']
    extra = TEXT.replace(GAP, '2026-11-25 等日期') + '另有缺值日期 2026-11-26。'
    assert [r['state'] for r in analyze(rows,[msg('first', NOW, ended, extra)])] == ['no_bound_body']*2
    assert [r['state'] for r in analyze(rows,[msg('first', NOW, ended, extra, marks=marks(rows, extra))])] == ['rendered']*2


def test_unbound_future_report_and_disposition_date_are_not_backdated():
    db, ended = report_db()
    assert obligations(db,[msg('future', NOW-timedelta(hours=1), ended)])[0]['state'] == 'evidence_gap'
    db.execute("UPDATE runs SET revision='other'")
    assert obligations(db,[msg('wrong', NOW, ended)])[0]['state'] == 'evidence_gap'
    assert not _reviewed_by('2026-12-02', NOW)
    assert _reviewed_by('2026-12-01', NOW)
    assert not _reviewed_by('2026-12-02T11:01:00+00:00', NOW)
    assert _reviewed_by('2026-12-02T10:59:00+00:00', NOW)


def test_weekly_review_can_read_an_indexed_disclosure_before_the_week():
    from investment_assistant.weekly_notification_audit import _read_messages
    old = NOW - timedelta(days=8)
    db, ended = report_db()
    current = msg('current', NOW, ended)
    rows = obligations(db, [current])
    prior = msg('prior', old, ended, TEXT, marks=marks(rows, TEXT))
    ledger = sqlite3.connect(':memory:')
    ledger.row_factory = sqlite3.Row
    ledger.execute('CREATE TABLE message_notices(notice_id TEXT,message_id TEXT)')
    ledger.execute('CREATE TABLE messages(id TEXT, day TEXT,status TEXT,attempts INTEGER,next_at TEXT,payload TEXT,receipt TEXT)')
    for m in (prior, current):
        ledger.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', (m['id'],m['at'].date().isoformat(),
            'accepted',1,m['at'].isoformat(),json.dumps(m['payload']),json.dumps({'acceptance':'accepted'})))
    ledger.executemany('INSERT INTO message_notices VALUES(?,?)', [(r['notice_id'],'prior') for r in rows])
    indexed = _read_messages(ledger,NOW-timedelta(days=7),NOW,[],[],prior_notice_ids=[r['notice_id'] for r in rows])
    assert [m['id'] for m in indexed] == ['prior']
    assert [r['state'] for r in analyze(rows,[*indexed,current])] == ['previously_disclosed']*2

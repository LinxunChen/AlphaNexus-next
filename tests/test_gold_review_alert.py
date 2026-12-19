"""A missed Treasury receipt remains actionable, including after a cross-market holiday."""
from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from investment_assistant import ai_observation_store as store
from investment_assistant import factor_catalog
from investment_assistant import incident_history as history
from investment_assistant.alert_policy import incident_anchor, visible_groups
from investment_assistant.factor_ai_shadow import _policy_at
from investment_assistant.issue_explanations import build_groups
from investment_assistant.market_notifications import score_deadline, session_brief_time
from investment_assistant.pipeline import digest
from investment_assistant.scoring_input_guard import VERSION
from investment_assistant.treasury_real_yield import real_yield_target

FIELD = 'DFII10.value'
DAY = '2026-12-09'


def source_at(stamp):
    date = real_yield_target(stamp)
    return dict(date=date, revision='revision-' + date, official=date + 'T20:00:00+00:00',
                received=date + 'T21:00:00+00:00')


def freeze(primary, day, error=None):
    at = score_deadline('CN', day)
    raw = source_at(at)
    policy = _policy_at(at)
    required = {r['field'] for r in policy['assets']['518850'] if r['role'] == 'required'}
    card = dict(key='DFII10',subject='DFII10',source='us-treasury',source_version='daily-par-real-yield-10y-v1',
                status='missing',value=None,unit='%',date=raw['date'],expected_quote_date=raw['date'],
                freshness=dict(lag=0,publication_state='current'),revision=raw['revision'],
                source_available_at=raw['official'],collected_at=raw['received'])
    if error == 'wrong_frozen_revision':
        card['revision'] = 'other'
    snapshot = dict(symbol='518850',session=day,as_of=at.isoformat(),metrics=[card])
    proof = dict(version=VERSION,consumer='AI评分',status='blocked',input_contract=policy['version'],
                 rules_sha256=factor_catalog.fingerprint(policy),checked_at=at.isoformat(), used=sorted(required-{FIELD}),
                 omitted={FIELD:'该用途与来源版本尚无 L2 资格'},missing_required=[FIELD],snapshot_sha256=digest(snapshot))
    if error == 'new_required':
        proof['missing_required'].append('quote.close')
        proof['omitted']['quote.close'] = '当期收盘价缺失'
        proof['used'].remove('quote.close')
    if error == 'new_source_error':
        proof['omitted'][FIELD] = '原值与来源回执不一致'
    if error == 'corrupt_contract':
        proof['rules_sha256'] = 'unbound'
    written = at + timedelta(microseconds=100)
    store.record_input_qualification(primary,'518850',day,proof,written)
    store.enqueue(primary,'518850',day,snapshot,dict(input_qualification=proof),written,
                  blocked_reason='评分输入用途资格未通过：' + '、'.join(proof['missing_required']))


def project(primary, at, days, *, incidents=None):
    from investment_assistant.market_clock import timing
    incidents = list(incidents or ())
    target = timing(at,'CN')['expected_session']
    history.project_ai_input_issues(primary,'CN',target,at,incidents,calendar_rows=days)
    return visible_groups(build_groups(incidents,now=at))


def precheck(primary, day, *, reason='该用途与来源版本尚无 L2 资格'):
    cutoff = session_brief_time('CN', day)
    at = cutoff - timedelta(seconds=23)
    policy = _policy_at(cutoff)
    required = {r['field'] for r in policy['assets']['518850'] if r['role'] == 'required'}
    proof = dict(version=VERSION,consumer='AI评分',status='waiting',input_contract=policy['version'],
                 rules_sha256=factor_catalog.fingerprint(policy),checked_at=at.isoformat(), used=sorted(required-{FIELD}),
                 omitted={FIELD:reason},missing_required=[FIELD],snapshot_sha256='s'*64,packet_sha256='p'*64)
    store.record_input_qualification(primary,'518850',day,proof,at)


def test_short_closeout_requires_same_day_receipt_and_ready_original_then_times_out(tmp_path, monkeypatch):
    from investment_assistant.notification_evidence import ATTEMPT_GRACE
    primary = tmp_path/'primary.sqlite'
    day = '2026-12-10'
    due = session_brief_time('CN',day)
    freeze(primary,DAY)
    precheck(primary,day)
    short = due+timedelta(seconds=27)
    monkeypatch.setattr(history,'_visible_treasury_rate',lambda _,t:source_at(t))
    assert project(primary,short,[]) == []
    late, = project(primary,due+ATTEMPT_GRACE,[])
    assert late['incident']['title'] == '黄金AI评分的截止核验未完成'
    assert late['checks'][0]['actual']['current_gap']['review_problem']['pending_receipt']
    monkeypatch.setattr(history,'_visible_treasury_rate',lambda _,t:None if t == due else source_at(t))
    bad, = project(primary,short,[])
    assert bad['checks'][0]['actual']['current_gap']['review_problem']['reason'] == 'source'
    monkeypatch.setattr(history,'_visible_treasury_rate',lambda _,t:source_at(t))
    precheck(primary,day,reason='另一项来源校验失败')
    bad, = project(primary,short,[])
    assert bad['checks'][0]['actual']['current_gap']['review_problem']['reason'] == 'freeze'
    freeze(primary,day)
    dates = [dict(date=day)]
    assert project(primary,short,dates) == []
    assert dates[0]['ai_input_blocks'][0]['detail'] == '美国10年期实际利率已收到，当时尚未获准用于AI评分。'


@pytest.mark.parametrize('now_qualified',[False,True])
def test_gold_timer_wakes_without_a_refresh_and_never_queues_inference(tmp_path, monkeypatch, now_qualified):
    import threading
    from time import monotonic

    from investment_assistant import ai_observation as ai
    from investment_assistant import scoring_input_guard as guard
    day = '2026-12-10'
    due = session_brief_time('CN',day)
    primary = tmp_path/'primary.sqlite'
    precheck(primary,day)
    completed = threading.Event()
    original = ai.capture_sessions
    def capture(db, at, *, only_symbol, close_gold_wait):
        assert only_symbol == '518850' and close_gold_wait and at >= due
        original(db, at, only_symbol=only_symbol, close_gold_wait=close_gold_wait, reader=lambda *_:{
            'quote':{'date':day}, 'data_status':'current'})
        completed.set()
    monkeypatch.setattr(ai,'capture_sessions',capture)
    monkeypatch.setattr(ai.gold_ai_dollar,'active',lambda *_:False)
    monkeypatch.setattr(ai,'build_snapshot',lambda *args,**kw:{'symbol':'518850','session':day,'as_of':due.isoformat()})
    monkeypatch.setattr(guard,'qualify_ai',lambda db,s: (s,{'status':'passed' if now_qualified else 'blocked',
        'missing_required':[] if now_qualified else [FIELD],'omitted':{FIELD:'该用途与来源版本尚无 L2 资格'}}))
    monkeypatch.setattr(ai,'reconcile',lambda *_:None)
    monkeypatch.setattr(ai,'run_next',lambda *_:False)
    start = monotonic()
    service = ai.AIObservationService(primary,clock=lambda:due+timedelta(seconds=monotonic()-start-.15))
    try:
        assert completed.wait(3)
    finally:
        service.close()
    with store._db(primary) as conn:
        records = [tuple(r) for r in conn.execute('SELECT symbol,session,state,attempts FROM judgments')]
        assert records == ([] if now_qualified else [('518850',day,'failed',0)])
    assert store.claim_next(primary,due+timedelta(minutes=1)) is None


def test_delivered_brief_gap_bound_to_exact_market_asset_session_and_delivery(tmp_path):
    import json
    import sqlite3

    from investment_assistant import notification_store
    from investment_assistant.daily_presentation import render_daily
    day = '2026-12-10'
    due = session_brief_time('CN',day)
    at = due + timedelta(seconds=6)
    primary = tmp_path/'primary.sqlite'
    with sqlite3.connect(notification_store.state_path(primary)) as conn:
        conn.executescript(notification_store.SCHEMA)
        conn.execute(f'PRAGMA application_id={notification_store.APP_ID}')
        conn.execute('INSERT INTO batches VALUES (?,?,?,?,?,?)',('batch','CN',day,day,'sent','{}'))
        batch = dict(id='batch',market='CN',session=day,evidence={'ai_scores':[dict(symbol='518850',status='missing')]})
        def message(key, status, **changes):
            payload = json.dumps({'batches':[{**batch,**changes}]})
            receipt = json.dumps({'checked_at':store._stamp(at)})
            conn.execute('INSERT INTO messages VALUES(?,?,?,1,?,?,?)',(key,day,status,store._stamp(at),payload,receipt))
        message('ambiguous','ambiguous')
        message('wrong-day','accepted',session=DAY)
        message('wrong-symbol','accepted',evidence={'ai_scores':[dict(symbol='159361',status='missing')]})
        conn.commit()
        assert history._gold_brief_gaps(primary,[day],at) == {}
        message('sent','accepted')
    assert history._gold_brief_gaps(primary,[day],due) == {}
    receipt = history._gold_brief_gaps(primary,[DAY,day],at)
    assert receipt == {day:{'message_id':'sent','accepted_at':store._stamp(at)}}
    row = dict(date=day,gold_brief_gap=receipt[day],cells={k:dict(label='正常',state='normal',components=[])
               for k in ('cn_price','cn_indicators','us_price','us_indicators','score')})
    daily = {'calendar':[row]}
    html = render_daily(daily)
    assert html.count('发出的简报中缺少黄金AI评分') == 1 and '模型调用 0 次' not in html
    row['ai_input_blocks'] = [dict(symbol='518850',receipt='proof',cutoff=due.isoformat(),detail='利率已收到。')]
    html = render_daily(daily)
    assert html.count('发出的简报中缺少黄金AI评分') == 1 and '模型调用 0 次' in html


def test_noon_and_0834_before_new_receipt_preserve_original_and_independent_incident(tmp_path,monkeypatch):
    primary = tmp_path/'primary.sqlite'
    freeze(primary,DAY)
    called = []
    def received(primary, at):
        called.append(at)
        assert at == session_brief_time('CN',DAY)
        return source_at(at)
    monkeypatch.setattr(history,'_visible_treasury_rate',received)
    days = [dict(date=DAY)]
    for time in ('08:34','12:37','17:59'):
        at = datetime.fromisoformat('2026-12-10T' + time + ':00+08:00')
        assert project(primary,at,days) == []
    assert called and len(days[0]['ai_input_blocks']) == 1
    assert '尚未获准' in days[0]['ai_input_blocks'][0]['detail']
    independent = dict(id='source-fault',category='data',source='us-treasury',assets=['518850'],datasets=['DFII10'],
                       checks=[dict(key='changed',dataset='DFII10',field='value',rule='numeric_verification',
                                    status='action',target=DAY,actual={'changed':True})])
    alerts = project(primary,at,days,incidents=[independent])
    assert any(c['key']=='changed' for g in alerts for c in g['checks'])


@pytest.mark.parametrize('error,reason', [('missing_source','source'),('wrong_day','source'),('late','source'),
    ('no_freeze','freeze'),('wrong_frozen_revision','freeze'),('corrupt_contract','freeze'),
    ('new_required','required_inputs'),('new_source_error','required_inputs')])
def test_due_data_and_new_frozen_failures_still_alert(tmp_path, monkeypatch, error, reason):
    primary = tmp_path/'primary.sqlite'
    freeze(primary,DAY)
    day = '2026-12-10'
    if error != 'no_freeze':
        freeze(primary,day,error)
    due = session_brief_time('CN',day)
    def found(primary, at):
        if at == due and error in ('missing_source','late'):
            return None
        if at == due and error == 'wrong_day':
            return source_at(at-timedelta(days=1))
        return source_at(at)
    monkeypatch.setattr(history,'_visible_treasury_rate',found)
    alerts = project(primary,due+timedelta(minutes=1),[dict(date=day)])
    assert len(alerts) == 1
    gap = alerts[0]['checks'][0]['actual']['current_gap']
    assert gap['review_problem']['reason'] == reason and gap['review_problem']['day'] == day
    if error == 'late':
        assert project(primary,due+timedelta(hours=5),[dict(date=day)])


def test_missed_holiday_and_first_following_session_checked_beyond_the_recent_table(tmp_path,monkeypatch):
    # This exercises the original all-days grant still awaiting holiday evidence.
    # Replay the actual December 10 contract even after a narrower grant ships.
    import json

    from investment_assistant import factor_ai_shadow
    version_at = datetime.fromisoformat('2026-12-10T21:00:00+08:00')
    old_refs = [r for r in factor_catalog.releases()
                if datetime.fromisoformat(r['effective_from']) <= version_at]
    monkeypatch.setattr(factor_catalog, 'releases', lambda: old_refs)
    policies = [r for r in json.loads(factor_ai_shadow.POLICIES.read_bytes())
                if datetime.fromisoformat(r['effective_from']) <= version_at]
    history_file = tmp_path / 'ai-policies.json'
    history_file.write_text(json.dumps(policies))
    monkeypatch.setattr(factor_ai_shadow, 'POLICIES', history_file)
    primary = tmp_path/'primary.sqlite'
    monkeypatch.setattr(history,'_visible_treasury_rate',lambda db,at:source_at(at))
    friday, monday, ordinary = '2026-12-25', '2026-12-28', '2027-01-08'
    freeze(primary,'2026-12-24')
    freeze(primary,ordinary)
    before = score_deadline('CN',friday)-timedelta(seconds=1)
    assert project(primary,before,[]) == []
    after = score_deadline('CN',ordinary)+timedelta(minutes=1)
    alerts = project(primary,after,[dict(date=ordinary)])
    def receipt(groups):
        return groups[0]['checks'][0]['actual']['current_gap']['review_problem']
    assert receipt(alerts)['day'] == friday and receipt(alerts)['reason'] == 'freeze'
    freeze(primary,friday)
    followup = project(primary,after,[dict(date=ordinary)])
    assert receipt(followup)['day'] == monday and incident_anchor(alerts[0]) == incident_anchor(followup[0])
    from investment_assistant.data_reminder_content import brief_context
    def briefing(groups, day, sent=()):
        return brief_context(dict(session=day,market='CN',evidence={'market':'CN','issue_groups':groups}),[],
                             unreported=lambda ids:[key for key in ids if key not in sent])
    sent = [item['id'] for item in briefing(alerts,friday)]
    assert sent and not briefing(followup,monday,sent)
    freeze(primary,monday)
    assert project(primary,after,[dict(date=ordinary)]) == []


def test_loss_of_grant_or_change_of_required_inputs_is_never_just_a_wait(tmp_path,monkeypatch):
    from investment_assistant import factor_ai_shadow
    primary = tmp_path/'primary.sqlite'
    freeze(primary,DAY)
    stamp = datetime.fromisoformat('2026-12-10T12:37:00+08:00')
    monkeypatch.setattr(history,'_visible_treasury_rate',lambda db,t:source_at(t))
    monkeypatch.setattr(history,'_last_ai_grant_end',lambda *args:'2026-12-08T01:00:00+00:00')
    assert project(primary,stamp,[])[0]['checks'][0]['actual']['current_gap']['last_grant_end']
    monkeypatch.setattr(history,'_last_ai_grant_end',lambda *args:None)
    def revised(at):
        policy = deepcopy(_policy_at(at))
        if at == stamp:
            row = deepcopy(policy['assets']['518850'][0])
            row.update(field='a_new_required_field',role='required')
            policy['assets']['518850'].append(row)
        return policy
    monkeypatch.setattr(factor_ai_shadow,'_policy_at',revised)
    alert, = project(primary,stamp,[])
    assert alert['checks'][0]['actual']['current_gap']['review_problem']['reason'] == 'contract'

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from investment_assistant.weekly_notification_audit import _body_verified, _due, _plain, _source_outcomes

BJ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 28, 8, tzinfo=BJ)
ITEM = {
    "kind": "source",
    "source": "lixinger",
    "scope": "index",
    "generation": "fault-1",
    "stage": "action",
    "id": "notice-1",
    "action": "请续期",
    "body_excerpt": "估值停更",
    "body_fragments": ["估值停更", "请续期"],
}
FACT = {
    **ITEM,
    "datasets": ["ndx_pe"],
    "market": "US",
    "transitions": [{"stage": "action", "at": (NOW - timedelta(hours=3)).isoformat()}],
}


def message(html, status="accepted"):
    return {
        "id": "message-1",
        "at": NOW,
        "payload": {"rendered_notices": [ITEM], "rendered_notice_ids": [ITEM["id"]]},
        "text": _plain(html),
        "status": status,
        "receipt": {"acceptance": "unknown", "human_receipt": "unverified"},
    }


def run(messages):
    return _source_outcomes([FACT], messages, NOW - timedelta(days=1), NOW + timedelta(days=1))[0]


def test_body_includes_visible_impact_and_action_and_preserves_unknown_receipt():
    missing = message('<p title="估值停更">请续期</p><script>估值停更</script>')
    assert not _body_verified(ITEM, missing)
    assert run([missing])["state"] == "body_missing"
    legacy = message("今日评分均已产生")
    legacy["payload"] = {"episode_ids": ["notice-1"]}
    assert run([legacy])["state"] == "no_bound_body"
    hit = run([message("<p>估值停更</p><p>请续期</p>", "ambiguous")])
    assert hit["state"] == "rendered"
    assert hit["matches"][0]["acceptance"] == "unknown"
    assert hit["matches"][0]["human_receipt"] == "unverified"


def test_exhausted_regular_slot_carries_to_next_brief_or_next_morning():
    used = message("其他提醒", "ambiguous")
    used["payload"] = {"kind": "exception"}
    at = NOW + timedelta(hours=1)
    assert _due("action", at, "US", [used]) == NOW + timedelta(days=1)
    later = {**used, "at": NOW + timedelta(hours=2), "payload": {"batches": [{"market": "CN"}]}}
    assert _due("action", at, "US", [used, later]) == later["at"]


@pytest.mark.parametrize('attrs', ['hidden', 'aria-hidden="true"', 'style="color:red; DISPLAY: none !important;"',
                                   'style="visibility: hidden"', 'style="mso-hide:all"'])
def test_hidden_fragments_cannot_certify_a_delivered_notice(attrs):
    hidden = message(f'<div {attrs}><br><span>估值停更</span> 请续期</div><p>今日评分已更新</p>')
    assert hidden['text'] == '今日评分已更新'
    assert run([hidden])['state'] == 'body_missing'


def test_first_omitted_brief_remains_visible_after_a_later_delivery():
    missed = {**message('只有评分'), 'id':'omitted', 'payload':{'batches':[{'market':'US'}]}}
    later = {**message('估值停更 请续期'), 'id':'later', 'at': NOW + timedelta(days=2)}
    row = _source_outcomes([FACT], [missed, later], NOW - timedelta(days=1), later['at'])[0]
    assert row['state'] == 'disclosed_after_missed_window'
    assert row['missed_message_ids'] == ['omitted'] and row['matches'][0]['message_id'] == 'later'


def test_a_delayed_or_restarted_brief_uses_the_actual_content_cut():
    at = datetime(2026,12,2,8,45,tzinfo=BJ)
    stage = {**ITEM, 'stage':'brief'}
    fact = {**FACT, 'transitions':[{'stage':'brief','at':at.isoformat()}]}
    earlier = {**message('旧分'), 'id':'old', 'at':at + timedelta(minutes=20),
               'payload':{'batches':[{'market':'US'}], 'score_brief_as_of':(at-timedelta(minutes=1)).isoformat()}}
    later = {**message('估值停更 请续期'), 'id':'actual', 'at':at + timedelta(minutes=44),
             'payload':{'batches':[{'market':'US'}], 'rendered_notices':[stage], 'rendered_notice_ids':[stage['id']]}}
    row = _source_outcomes([fact], [earlier, later], at, later['at'])[0]
    assert row['state'] == 'rendered' and not row['missed_message_ids']

    deadline = datetime(2026,12,2,9,30,tzinfo=BJ)
    waits = [('US',deadline-timedelta(minutes=30),deadline)]
    row = _source_outcomes([fact], [], at, deadline-timedelta(seconds=1), waits)[0]
    assert row['state'] == 'not_due' and row['due_at'] == deadline.isoformat()
    row = _source_outcomes([fact], [], at, deadline, waits)[0]
    assert row['state'] == 'no_bound_body'


def test_sender_only_reserves_notices_with_visible_title_impact_and_action():
    import sqlite3

    from investment_assistant.data_reminder_content import rendered_notices
    from investment_assistant.notification_corrections import ensure, reserve

    source = {**ITEM, 'title':'纳指估值'}
    visible = '<p>纳指估值</p><p>估值停更</p><p>请续期</p>'
    with sqlite3.connect(':memory:') as conn:
        ensure(conn)
        for hidden in [f'<span hidden>{visible}</span>', '<p>纳指估值</p><p>估值停更</p><p aria-hidden="true">请续期</p>']:
            reserve(conn, 'test', rendered_notices([source], hidden))
            assert not conn.execute('SELECT 1 FROM message_notices').fetchall()
        reserve(conn,'test',rendered_notices([source],visible))
        assert conn.execute('SELECT notice_id,message_id FROM message_notices').fetchall() == [(source['id'],'test')]


def test_equal_score_corrections_are_bound_to_their_own_visible_card():
    from investment_assistant.data_reminder_content import correction_cards, correction_heading, rendered_notices
    first = {'id':'first','kind':'correction','symbol':'QQQM','target':'2026-11-25','score':6.0}
    second = {**first,'id':'second','symbol':'BRK-B'}
    body = ''.join(correction_cards([first])) + '<p>' + correction_heading(second) + '</p>'
    assert [n['id'] for n in rendered_notices([first,second],body)] == ['first']
    # An older sender's excerpt-only mark cannot satisfy the independent review.
    stale_mark = {**second, 'body_excerpt':'6.00 分 已失效'}
    assert not _body_verified(stale_mark,{'payload':{'rendered_notice_ids':['second']},'text':_plain(body)})


@pytest.mark.parametrize(('status','acceptance','row_state','review_state'), [
    ('failed','rejected','rendered_without_channel_acceptance','review_required'),
    ('accepted','accepted','rendered','checked'), ('ambiguous','unknown','rendered','review_required')])
def test_weekly_correction_separates_rejection_from_body_and_human_receipt(
        tmp_path, monkeypatch, status, acceptance, row_state, review_state):
    import json
    import sqlite3

    from investment_assistant import dashboard_store, notification_store, source_notices, weekly_notification_audit
    from investment_assistant.data_reminder_content import correction_cards, correction_text
    from investment_assistant.notification_corrections import ensure
    from investment_assistant.storage import initialize

    db = tmp_path/'business.sqlite'
    initialize(db)
    with sqlite3.connect(db) as conn:
        for statement in dashboard_store.SCHEMA:
            conn.execute(statement)
    notice = {'id':'correction-1','kind':'correction','symbol':'QQQM','target':'2026-11-25','score':6,
              'first_seen':NOW.isoformat(),'body_excerpt':'此前 6 分已失效'}
    notice['body_excerpt'] = correction_text(notice)
    frozen = {'rendered_notices':[notice],'rendered_notice_ids':[notice['id']],'content':''.join(correction_cards([notice]))}
    with sqlite3.connect(notification_store.state_path(db)) as conn:
        conn.execute(f'PRAGMA application_id={notification_store.APP_ID}')
        conn.executescript(notification_store.SCHEMA)
        ensure(conn)
        conn.execute('INSERT INTO score_corrections VALUES (?,?)',(notice['id'], json.dumps(notice)))
        conn.execute('INSERT INTO messages VALUES (?,?,?,?,?,?,?)',('m',NOW.date().isoformat(),status,1,NOW.isoformat(),
                     json.dumps(frozen),json.dumps({'checked_at':NOW.isoformat(),'acceptance':acceptance})))
    monkeypatch.setattr(source_notices,'read_source_notices',lambda *a,**kw:[])
    monkeypatch.setattr(weekly_notification_audit,'_score_alerts',lambda *a:[])
    result=weekly_notification_audit.audit_week(db,NOW+timedelta(minutes=5))
    correction,=result['corrections']
    assert result['state']==review_state and correction['state']==row_state
    assert correction['matches'][0]['human_receipt']=='unverified'
    assert bool(result['delivery_review']['acceptance_unknown']) == (status == 'ambiguous')


@pytest.mark.parametrize(("case", "verdict"), [
    ("original", "rendered"), ("wrong date", "body_missing"), ("other asset", "body_missing"),
    ("hidden withdrawal", "body_missing"), ("different score", "body_missing"),
    ("missing ledger link", "unbound"), ("different record", "unbound"),
    ("different snapshot", "unbound"), ("empty modern marks", "unbound"),
    ("rejected", "rendered_without_channel_acceptance"), ("no acceptance receipt", "rendered_without_channel_acceptance"),
])
def test_legacy_correction_checks_original_score_snapshot_visible_card_and_receipt(case, verdict):
    import json
    import sqlite3

    from investment_assistant import notification_corrections as ledger
    from investment_assistant import notification_store
    from investment_assistant.data_reminder_content import correction_cards
    from investment_assistant.weekly_notification_audit import _matches, _read_messages, _rendered_state

    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(notification_store.SCHEMA)
        ledger.ensure(conn)
        old = dict(message_id="original-message", symbol="QQQM", target="2026-11-24", version="v1",
                   record_id="original-score", snapshot_id="original-snapshot", score=7.279327585543006)
        key = ledger._correction_id(old)
        raw = dict(id=key, kind="correction", symbol=old["symbol"], target=old["target"], score=old["score"],
                   record_id=old["record_id"], original_message_id=old["message_id"], original_delivery="accepted")
        conn.execute("INSERT INTO score_corrections VALUES (?,?)", (key, json.dumps(raw)))
        if case == "different snapshot":
            old["snapshot_id"] = "different-snapshot"
        conn.execute("INSERT INTO communicated_scores VALUES (?,?,?,?,?,?,?)", tuple(old.values()))
        if case != "missing ledger link":
            conn.execute("INSERT INTO message_notices VALUES (?,?)", (key, "correction-message"))
        card = dict(raw)
        if case == "different record":
            raw["record_id"] = "other-score"
        if case == "wrong date":
            card["target"] = "2026-11-25"
        if case == "other asset":
            card["symbol"] = "BRK-B"
        if case == "different score":
            card["score"] = 7.30
        # Historical correction cards used the original impact label.
        body = "".join(correction_cards([card])).replace("影响量化评分", "影响评分")
        if case == "hidden withdrawal":
            body = body.replace("已失效", "<span hidden>已失效</span>")
        payload = {"kind": "exception", "notices": [raw], "content": body}
        if case == "empty modern marks":
            payload["rendered_notice_ids"] = []
        status = "failed" if case == "rejected" else "accepted"
        acceptance = {"rejected": "rejected", "no acceptance receipt": "unknown"}.get(case, "accepted")
        conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?)", ("correction-message", NOW.date().isoformat(),
                     status, 1, NOW.isoformat(), json.dumps(payload), json.dumps({"acceptance": acceptance,
                     "checked_at": NOW.isoformat()})))
        messages = _read_messages(conn, NOW, NOW, [], [raw])
        matches, errors = _matches(messages, NOW, lambda n: n["id"] == key)
    actual = _rendered_state(matches) if matches else "body_missing" if errors else "unbound"
    assert actual == verdict
    if matches:
        assert matches[0]["binding"] == "legacy_ledger_and_body"
        assert matches[0]["human_receipt"] == "unverified"


@pytest.mark.parametrize(("case", "verdict"), [
    ("original", "rendered"), ("missing link", "verify_wording"), ("other generation", "verify_wording"),
    ("impact missing", "verify_wording"), ("action hidden", "verify_wording"),
    ("rejected", "rendered_without_channel_acceptance"),
])
def test_legacy_action_requires_frozen_incident_identity_and_whole_visible_card(case, verdict):
    import json
    import sqlite3

    from investment_assistant import notification_store
    from investment_assistant.data_reminder_content import notice_cards
    from investment_assistant.notification_corrections import ensure
    from investment_assistant.pipeline import digest
    from investment_assistant.weekly_notification_audit import _frozen_obligations, _read_messages

    gen = NOW.isoformat()
    raw = dict(id=digest(["user-action", "permission", gen]), action_id="permission",
               action_generation=gen, kind="action", visible=True, title="纳指估值",
               summary="估值停更", action="请核对权限")
    incident = {**raw, "action_generation": "later" if case == "other generation" else gen}
    group = {"id": "issue", "alert": {"delivery": "digest"}, "incident": incident}
    html = "".join(notice_cards([raw]))
    if case == "impact missing":
        html = html.replace("估值停更", "评分已就绪")
    if case == "action hidden":
        html = html.replace("请核对权限", "<span hidden>请核对权限</span>")
    payload = {"batches": [{"evidence": {"issue_groups": [group]}, "data_notices": [raw]}], "content": html}
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(notification_store.SCHEMA)
        ensure(conn)
        if case != "missing link":
            conn.execute("INSERT INTO message_notices VALUES (?,?)", (raw["id"], "daily"))
        failed = case == "rejected"
        conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?)", ("daily", NOW.date().isoformat(),
                     "failed" if failed else "accepted", 1, NOW.isoformat(), json.dumps(payload),
                     json.dumps({"acceptance": "rejected" if failed else "accepted", "checked_at": NOW.isoformat()})))
        messages = _read_messages(conn, NOW, NOW, [], [])
        row = next(r for r in _frozen_obligations(messages) if r["incident_id"] == "issue")
        assert row["state"] == verdict
        if case in {"original", "rejected", "action hidden"}:
            messages[0]["payload"].pop("batches")
            standalone, = _frozen_obligations(messages)
            assert standalone["state"] == verdict

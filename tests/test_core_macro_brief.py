from datetime import UTC, datetime, timedelta

from bs4 import BeautifulSoup

from investment_assistant.ai_observation import _macro_ready
from investment_assistant.ai_observation_model import build_snapshot
from investment_assistant.ai_observation_store import claim_next, enqueue, finish
from investment_assistant.ai_score_brief import read_ai_scores
from investment_assistant.core_macro_observation import limitation_text
from investment_assistant.score_brief import score_line


def test_early_us_brief_waits_for_attempt_and_names_old_day_in_delivered_text(tmp_path):
    now = datetime(2026, 12, 5, 0, 16, tzinfo=UTC)
    day = '2026-12-04'
    old = {'key': 'DFII10', 'subject_id': 'DFII10', 'date': '2026-12-03', 'value': 2.95, 'status': 'current'}
    panel = {'symbol':'QQQM', 'quote':{'date':day, 'close':269.52}, 'dashboard':[old]}
    snapshot = build_snapshot(panel, day, now)
    macro = next(m for m in snapshot['metrics'] if m['key']=='DFII10')
    assert (macro['date'],macro['value'],macro['expected_quote_date'],macro['status']) == ('2026-12-03',2.95,day,'stale')
    assert not _macro_ready(snapshot,panel,now)
    old['collection_status'] = dict(key='DFII10', target=day, status='complete', finished_at=now.isoformat())
    assert _macro_ready(snapshot,panel,now)
    db=tmp_path/'runtime.sqlite'
    enqueue(db,'QQQM',day,snapshot,dict(model='frozen',effort='test',skill_version='v1'),now)
    job=claim_next(db,now)
    finish(db,job,dict(score=5,reason='其他依据足够。',watch='留意利率变化。',evidence_ids=['ma60']),now)
    frozen=read_ai_scores(db,'US',day,['QQQM'],now+timedelta(minutes=1))['QQQM']
    html = BeautifulSoup(score_line(None, ai_score=frozen), 'html.parser')
    assert '生成AI评分时，10年期实际利率应到 2026-12-04，可见值截至 2026-12-03' in html.get_text()
    old.update(date=day,value=2.90)
    fresh=build_snapshot(panel,day,now)
    assert _macro_ready(fresh,panel,now)
    assert next(m for m in fresh['metrics'] if m['key']=='DFII10')['status']=='current'


def test_brief_explains_an_empty_ai_input_without_claiming_the_provider_is_late():
    metric = dict(label='10年期实际利率', expected_quote_date='2026-12-10', date='2026-12-10')
    assert limitation_text([{**metric, 'value': None}]) == '本次AI评分未使用 2026-12-10 的10年期实际利率。'
    assert limitation_text([{**metric, 'value': 0.0}]) == ''

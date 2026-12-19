import json
from datetime import UTC, datetime

from bs4 import BeautifulSoup

from investment_assistant.daily_health import read_daily_health
from investment_assistant.daily_presentation import render_daily
from investment_assistant.market_clock import timing
from investment_assistant.quality_store import SCHEMA
from investment_assistant.storage import connection, initialize

NOW=datetime(2026,11,7,10,tzinfo=UTC)

def example(tmp_path, fingerprint="new"):

    db=tmp_path/'runtime.sqlite'
    initialize(db)
    checks=[]
    for n in (5,20):
        checks.append({'key':f'window-{n}','dataset':'BAMLH0A0HYM2','field':f'change:{n}', 'rule':'observation_window','status':'limit','actual':{'value':None,'periods':n,'missing_dates':['2026-10-31'],'reason':'来源日期网格缺少整行观察','status':'incomplete_history'}})
    clocks={m:timing(NOW,m) for m in ('CN','US')}
    health={'status':'issues','checked_at':NOW.isoformat(),'run_id':'report','targets':{m:c['expected_session'] for m,c in clocks.items()},'incidents':[{'id':'fred','source':'fred','scope':'today','category':'data','summary':'窗口不可算','handling':'保留原值','human_action':'等待来源','assets':['QQQM'],'checks':[{k:c[k] for k in ('key','dataset','field','rule','status')} for c in checks]}], 'cells':{'us_indicators':{'date':'2026-11-06','state':'abnormal','checks':['window-5','window-20']}}}
    report={'run_id':'report','mode':'deep','target':'2026-11-06','finished_at':NOW.isoformat(),'snapshot_sha256':'snapshot','input_fingerprint':'old','daily_health':health,'checks':checks,'execution_status':'partial'}
    with connection(db) as c:
        for sql in SCHEMA.split(";"):
            if sql.strip():
                c.execute(sql)
        c.execute('insert into quality_reports values(?,?,?,?,?,?)',('report','deep','2026-11-06',NOW.isoformat(),'snapshot',json.dumps(report)))
        summary={k:v for k,v in report.items() if k!='checks'}
        daily=read_daily_health(c,NOW,clocks,fingerprint,{'latest':summary,'deep_status':'partial'},{})
    return daily


def test_summary_read_shows_exact_window_problem_without_changing_labels(tmp_path):
    daily=example(tmp_path)
    before=[(r['date'],{k:(v['label'],v['state']) for k,v in r['cells'].items()}) for r in daily['calendar']]
    page=BeautifulSoup(render_daily(daily),'html.parser')
    detail=page.select_one('#update-evidence-2026-11-06')
    problem=detail.select_one('.daily-detail-problem')
    assert problem is not None
    assert '高收益债信用利差' in problem.get_text()
    assert '10/31' in problem.get_text() and '5 期、20 期变化无法计算' in problem.get_text()
    assert '待复核' in problem.get_text()
    assert before==[(r['date'],{k:(v['label'],v['state']) for k,v in r['cells'].items()}) for r in daily['calendar']]
    assert not page.select_one('.update-evidence').has_attr('open')


def test_failed_acquisition_is_not_rendered_as_obtained():
    cells={k:{'label':'正常','state':'normal','components':[]} for k in ('cn_price','cn_indicators','us_price','us_indicators','score')}
    cells['us_indicators']={'label':'异常','state':'abnormal','components':[
        {'key':'brkb_pb','state':'failed','completed_at':NOW.isoformat(),'actual_date':None,'reason':'富途授权不可读取','target':'2026-11-05','run_id':'private-run','mode':'scheduled','planned_at':NOW.isoformat(),'timeliness':'unknown','raw_current':False},
        {'key':'ndx_pb','state':'updated','completed_at':NOW.isoformat(),'actual_date':'2026-11-05','target':'2026-11-05','run_id':'normal-run','mode':'scheduled','planned_at':NOW.isoformat(),'timeliness':'later','raw_current':True}]}
    d={'status':'normal','calendar':[{'date':'2026-11-05','cells':cells}], 'markets':[]}
    page=BeautifulSoup(render_daily(d),'html.parser')
    detail=page.select_one('#update-evidence-2026-11-05')
    problem=detail.select_one('.daily-detail-problem')
    assert problem is not None and 'BRK-B PB' in problem.get_text() and '富途授权不可读取' in problem.get_text()
    assert '自动取得' not in problem.get_text() and 'None' not in detail.get_text()
    rest=detail.select_one('.daily-detail-others')
    assert rest is not None and not rest.has_attr('open') and '纳斯达克 PB' in rest.get_text()
    assert 'private-run' not in detail.get_text()


def test_unrelated_deep_failure_does_not_stale_a_verified_field(tmp_path):
    daily=example(tmp_path, fingerprint="old")
    assert daily['inspection']['deep']=='partial'
    assert '全面巡检' not in daily.get('reason', '')
    page=BeautifulSoup(render_daily(daily),'html.parser')
    problem=page.select_one('#update-evidence-2026-11-06 .daily-detail-problem')
    assert '变化无法计算' in problem.get_text()
    assert '待复核' not in problem.get_text()


def test_summary_reread_explains_cooldown_in_plain_language(tmp_path):
    from investment_assistant.daily_details import attach_details, render_details
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    check={'key':'reread','dataset':'price:QQQM','field':'history','rule':'source_reread',
           'status':'unknown','source':'yfinance','evaluated_in_run':True,
           'actual':'外部重新读取失败或未配置；未核验，不自动恢复',
           'evidence':{'failure':{'classification':'source_cooldown','error_type':'YahooDeferred'}}}
    member={k:v for k,v in check.items() if k not in {'actual','evidence','source'}}
    cell={'state':'normal','label':'正常','components':[{'key':'price:QQQM','state':'updated','actual_date':'2026-11-06','raw_current':True}]}
    daily={'incidents':[{'scope':'today','checks':[member]}],
           'cells':{'us_price':{'date':'2026-11-06','state':'unchecked','checks':['reread']}},
           'calendar':[{'date':'2026-11-06','cells':{'us_price':cell}}]}
    report={'run_id':'reread-report','finished_at':NOW.isoformat(),'checks':[check]}
    with connection(db) as c:
        for sql in SCHEMA.split(';'):
            if sql.strip():
                c.execute(sql)
        c.execute('insert into quality_reports values(?,?,?,?,?,?)',
                  ('reread-report','deep','2026-11-06',NOW.isoformat(),'snapshot',json.dumps(report)))
        attach_details(c,daily,{k:v for k,v in report.items() if k!='checks'})
    page=BeautifulSoup(render_details(cell),'html.parser')
    yellow=page.select_one('.daily-detail-pending')
    assert yellow is not None
    assert 'Yahoo 访问受限，本轮暂停重试，历史数据还没核对' in yellow.get_text()
    assert '原值已取得至 11/06' in yellow.get_text()
    assert '当前数据可用' in yellow.get_text() and '历史数据与来源一致' in yellow.get_text()
    assert '来源复核尚未完成' not in yellow.get_text()
    assert cell['state']=='normal' and cell['label']=='正常'


def test_score_gap_explains_current_usability_and_exact_impact():
    from investment_assistant.daily_details import render_details
    check={'rule':'score_quality_v5','status':'unknown','actual':{
        'current_score_status':'current','missing_dates':['2026-11-02'],
        'reason':'缺少 2026-11-02 的原始评分，无法检查包含这些日期的完整评分分布。'}}
    html=render_details({'components':[{'key':'score:QQQM','state':'updated','actual_date':'2026-11-06'}], 'detail_issues':[{'dataset':'QQQM','checks':[check]}]})
    assert '当前量化评分可用' in html and '2026-11-02' in html and '无法检查' in html
    assert '版本或完整性' not in html
    assert '评分已更新至 11/06' in html and '其他 1 项' not in html

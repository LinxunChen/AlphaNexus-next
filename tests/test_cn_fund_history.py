import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError

import pytest

from investment_assistant import cn_fund_history as history
from investment_assistant.market_clock import sessions
from investment_assistant.source_errors import SourceReadError
from investment_assistant.static_data_sources import ResearchSources, SourceRejected

ASSET = {'symbol': '159361', 'source': 'tushare_cn_fund_market', 'market': 'CN'}
START = '2026-11-02'
END = '2026-11-25'
STAMP = datetime(2026, 11, 25, 10, tzinfo=UTC)


class Feed(ResearchSources):
    def __init__(self, stamp=STAMP):
        self.now, self.calls, self.receipts = stamp, [], []
        self.missing = None
        self.change = None
        self.rebase = False

    def _tushare(self, api, params, fields):
        self.calls.append((api, params['start_date'], params['end_date']))
        cols = fields.split(',')
        rows = []
        for d in sessions(params['start_date'], params['end_date'], 'CN'):
            if self.missing == (api, d):
                continue
            f = (2 if d >= '2026-11-26' else 1) * (3 if self.rebase else 1)
            row = dict(ts_code=params['ts_code'], trade_date=d.replace('-', ''), open=4., high=6., low=3.,
                       close=5., vol=1., adj_factor=f)
            if self.change == (api, d):
                row['close' if api == 'fund_daily' else 'adj_factor'] *= 2
            rows.append({k: row[k] for k in cols})
        body = json.dumps({'code': 0, 'data': {'fields': cols, 'items': [list(r.values()) for r in rows]}})
        self.receipts.append({'api': api, 'params': params, 'body': body,
                              'sha256': hashlib.sha256(body.encode()).hexdigest(), 'fetched_at': self.now.isoformat()})
        return rows


def fetch(feed, path, target=END):
    return history.prices(feed, ASSET, START, target, path, clock=lambda: feed.now)


def rows(result):
    return [{k:v for k,v in r.items() if k != 'source_timestamp'} for r in result['rows']]


def test_same_target_and_concurrent_restart_reuse_original_raw_data(tmp_path):
    feeds = [Feed(), Feed()]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda f: fetch(f, tmp_path), feeds))
    assert sorted(len(f.calls) for f in feeds) == [0, 2]
    assert sorted(r['price_capture']['mode'] for r in results) == ['full', 'retained_target']
    assert results[0]['raw']['responses'] == results[1]['raw']['responses']
    assert rows(results[0]) == rows(results[1])


def test_cross_day_refetches_overlapping_tail_and_rebases_old_units(tmp_path):
    fetch(Feed(), tmp_path)
    feed = Feed(STAMP + timedelta(days=1))
    got = fetch(feed, tmp_path, '2026-11-26')
    cold = Feed(feed.now).prices(ASSET, START, '2026-11-26')
    assert rows(got) == rows(cold)
    assert got['rows'][0]['adj_close'] == 2.5
    assert [(a,b) for a,b,_ in feed.calls] == [('fund_daily','20261118'),('fund_adj','20261118')]
    assert got['price_capture']['latest_response_at'] == feed.now.isoformat()
    assert got['raw']['responses'][0]['fetched_at'] == STAMP.isoformat()


@pytest.mark.parametrize('api', ['fund_daily','fund_adj'])
def test_revised_overlap_or_incomplete_provider_data_cannot_replace_good_cache(tmp_path, api):
    fetch(Feed(), tmp_path)
    before = (tmp_path/'159361.json').read_bytes()
    f = Feed(STAMP+timedelta(days=1))
    f.missing = (api, END)
    with pytest.raises(ValueError, match='differs|calendar'):
        fetch(f, tmp_path, '2026-11-26')
    f.missing, f.change = None, (api, END)
    with pytest.raises(ValueError, match='修订'):
        fetch(f, tmp_path, '2026-11-26')
    with pytest.raises(ValueError, match='修订'):
        fetch(f, tmp_path, '2026-11-26')
    assert f.calls[-1][1] == START.replace('-','')
    assert (tmp_path/'159361.json').read_bytes() == before


def test_full_recheck_can_accept_proportional_factor_scale_and_detect_distant_revision(tmp_path):
    fetch(Feed(), tmp_path)
    f = Feed(STAMP+timedelta(days=1))
    f.rebase = True
    with pytest.raises(ValueError, match='全量'):
        fetch(f, tmp_path, '2026-11-26')
    result = fetch(f, tmp_path, '2026-11-26')
    assert result['price_capture']['mode'] == 'full'
    assert rows(result) == rows(f.prices(ASSET, START, '2026-11-26'))
    f.now += timedelta(days=7)
    f.change = ('fund_daily', START)
    with pytest.raises(ValueError, match='修订'):
        fetch(f, tmp_path, '2026-11-27')


def test_corrupt_cache_cold_recovers_and_historical_query_does_not_replace_new_state(tmp_path):
    fetch(Feed(), tmp_path)
    state = tmp_path/'159361.json'
    state.write_text('{}')
    fresh = Feed()
    assert fetch(fresh,tmp_path)['price_capture']['mode'] == 'full'
    before = state.read_bytes()
    assert fetch(Feed(),tmp_path,'2026-11-24')['rows'][-1]['trade_date'] == '2026-11-24'
    assert before == state.read_bytes()


def test_429_charges_one_request_then_all_models_respect_common_cooldown(tmp_path, monkeypatch):
    calls = []
    class Limited:
        def _tushare_once(self, *args):
            calls.append(args[0])
            try:
                raise HTTPError('https://invalid',429,'limited',{},None)
            except HTTPError as e:
                raise SourceRejected('Tushare request failed') from e
    monkeypatch.setattr(history.time,'sleep',lambda _: None)
    with pytest.raises(SourceReadError) as sent:
        history.fund_request(Limited(),tmp_path,'fund_daily',{'ts_code':'563020.SH'},'close')
    with pytest.raises(SourceReadError) as waiting:
        history.fund_request(Limited(),tmp_path,'fund_adj',{'ts_code':'159361.SZ'},'adj_factor')
    assert sent.value.evidence['network_attempted']
    assert not waiting.value.evidence['network_attempted']
    assert len(calls) == 1


@pytest.mark.parametrize('msg,classification', [('每分钟访问最多5次','rate_limit'),('当前账号无接口权限','permission')])
def test_http_200_business_rejection_reaches_real_adapter_and_respects_scope(tmp_path, monkeypatch, msg, classification):
    from investment_assistant import static_data_sources
    from investment_assistant.x0599_sources import _TushareCN
    monkeypatch.setattr(static_data_sources, 'TUSHARE_ENDPOINT', 'https://minitick.top/')
    sent = []
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def geturl(self): return 'https://minitick.top/'
        def read(self,*args):
            return json.dumps({'code':2002,'msg':msg+' dummy00'}).encode()
    class Opener:
        def open(self,*args,**kwargs):
            sent.append(1)
            return Response()
    monkeypatch.setattr(static_data_sources,'build_opener',lambda *_: Opener())
    monkeypatch.setattr(history.time,'sleep',lambda _: None)
    live=_TushareCN({'tushare_api_token':'dummy00'})
    with pytest.raises(SourceReadError) as exc:
        history.fund_request(live,tmp_path,'fund_daily',{'ts_code':'563020.SH'},'close')
    assert exc.value.evidence['classification']==classification
    assert exc.value.evidence['provider_code']==2002 and exc.value.evidence['http_status']==200
    assert 'dummy00' not in str(exc.value.evidence)
    assert sent==[1]
    assert (tmp_path/'tushare-fund-cooldown.json').exists() == (classification=='rate_limit')


def test_explicit_refresh_and_quality_routes_are_fresh_and_brkb_is_independent(tmp_path):
    from investment_assistant.observation_models import inputs_for
    db=tmp_path/'runtime.sqlite'
    for symbolic in ('563020','159361','159209','518850'):
        normal=inputs_for(db,symbol=symbolic)
        forced=inputs_for(db,symbol=symbolic,fresh=True)
        checked=inputs_for(db,symbol=symbolic,cache=tmp_path/'audit')
        assert normal.price_cache is not None and forced.price_cache is checked.price_cache is None
        assert normal.price_request_state==forced.price_request_state==checked.price_request_state
        if symbolic=='159361':
            assert normal.observation_path == forced.observation_path and not checked.observation_path
            assert forced.force_fresh and not normal.force_fresh
    assert not hasattr(inputs_for(db,symbol='BRK-B'),'price_cache')


def test_model_partial_success_survives_later_rejection_without_repulling_long_chunks(tmp_path, monkeypatch):
    from investment_assistant.x0599_sources import _TushareCN
    live=_TushareCN({})
    live.price_request_state=tmp_path
    model_clock=datetime.now(UTC)
    tape=Feed(model_clock)
    calls=[]
    def once(api,params,fields):
        calls.append(api)
        if len(calls)==5:
            raise SourceRejected('source rejected request code=429')
        result=tape._tushare(api,params,fields)
        live.receipts.append(tape.receipts[-1])
        return result
    monkeypatch.setattr(live,'_tushare_once',once)
    monkeypatch.setattr(history.time,'sleep',lambda _:None)
    asset={**ASSET,'symbol':'518850'}
    with pytest.raises(SourceReadError):
        history.prices(live,asset,'2020-06-05','2026-11-27',tmp_path)
    assert len(calls)==5
    (tmp_path/'tushare-fund-cooldown.json').write_text(json.dumps({'retry_at':STAMP.isoformat()}))
    live.receipts.clear()
    result=history.prices(live,asset,'2020-06-05','2026-11-27',tmp_path)
    assert len(calls)==7 and result['rows'][-1]['trade_date']=='2026-11-27'
    assert len(live.receipts)==6 and not (tmp_path/'518850.pending.json').exists()


def test_cn_wait_without_network_preserves_regular_and_shared_model_budget(tmp_path,monkeypatch):
    import sqlite3

    from investment_assistant import notification_repair, notification_store
    from investment_assistant.x0599_runtime import _regular_attempts
    model_db=tmp_path/'model.sqlite'
    from investment_assistant.storage import APPLICATION_ID
    c=sqlite3.connect(model_db)
    c.execute(f'PRAGMA application_id={APPLICATION_ID}')
    c.executescript("""CREATE TABLE score_attempts(id INTEGER PRIMARY KEY,target,attempted_at,payload);
                       CREATE TABLE runs(id INTEGER PRIMARY KEY,target,mode,status,attempts);""")
    for i,(classification,network) in enumerate([('rate_limit',True),('source_cooldown',False)]):
        payload={'source_failure':{'classification':classification,'network_attempted':network}}
        c.execute('INSERT INTO score_attempts VALUES (NULL,?,?,?)',(END,STAMP.isoformat(),json.dumps(payload)))
        c.execute('INSERT INTO runs VALUES (NULL,?,?,?,?)',(END,'cn-test-scheduled','failed' if i==0 else 'deferred',1 if not i else 0))
    c.commit()
    assert _regular_attempts(c,END,'159361')[0]==1
    monkeypatch.setattr(notification_store,'model_routes',lambda _: {'159361':model_db})
    assert notification_repair._scheduled_count(tmp_path/'runtime.sqlite','model:159361',END)==1

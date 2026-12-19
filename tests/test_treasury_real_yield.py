import copy
import hashlib
import json
from datetime import datetime, timedelta

import pytest

from investment_assistant import treasury_real_yield as t
from investment_assistant.asset_catalog import DATASETS
from investment_assistant.dashboard_metrics import project_metric
from investment_assistant.dashboard_schedule import refresh_due
from investment_assistant.quality import Audit, _dataset
from investment_assistant.source_errors import SourceReadError

NOW = datetime.fromisoformat('2026-12-04T23:20:00+00:00')
TARGET = '2026-12-04'


def files(effective=TARGET, latest_value=2.90):
    stamp = effective + 'T20:46:57Z'
    art = {'complete':True, 'render_mode':'rate_type', 'slug':'par-real-yield-curve', 'legacy_type':t.TYPE,
           'rate_type':'par_real_yield_curve', 'published_at':stamp,'effective_date':effective,
           'current':{'Date':datetime.fromisoformat(effective).strftime('%m/%d/%Y'),'10 YR':str(latest_value)}}
    paths = {t.CURRENT:json.dumps(art).encode()}
    for y in t._years(TARGET)[1]:
        data = f'Date,10 YR\n12/01/{y},-0.20\n'
        if y == 2026:
            data += '12/03/2026,2.95\n'
            if effective==TARGET:
                data += f'12/04/2026,{latest_value}\n'
        paths[t.ANNUAL.format(y)] = data.encode()
    manifest = {'complete':True, 'pipeline':'dfu-rates-publisher','published_at':stamp,'effective_date':effective,
                'artifacts':[{'path':k,'bytes':len(v),'sha256':hashlib.sha256(v).hexdigest()} for k,v in paths.items()]}
    paths[t.MANIFEST] = json.dumps(manifest).encode()
    return {t.HOST+k:v for k,v in paths.items()}


def fed(day='2026-12-03', value=2.95):
    return {'source':'fred','subject':'DFII10','calendar':'US_FED','unit':'percent','raw_sha256':'a'*64,
            'collected_at':NOW.isoformat(), 'observations':[{'date':day,'value':value}],
            'source_receipt':{'series_id':'DFII10','receipt_sha256':'b'*64,
                              'raw_sha256':'a'*64,'fetched_at':NOW.isoformat()}}


def fetch(data, reference=None, when=NOW, cache=None):
    return t.collect(data.__getitem__, lambda *_: reference or fed(), TARGET, cache, lambda:when)


def test_same_series_history_current_publication_and_asof_boundary(tmp_path):
    data=files()
    primary=fetch(data, cache=tmp_path)
    assert t.verify(primary) == hashlib.sha256(data[t.HOST+t.CURRENT]).hexdigest()
    assert primary['observations'][-1] == {'date':TARGET,'value':2.90}
    assert primary['treasury_crosscheck']['through']=='2026-12-03' and primary['source_available_at']=='2026-12-04T20:46:57Z'
    annual=t.HOST+t.ANNUAL.format(2021)
    del data[annual]
    assert fetch(data, cache=tmp_path)['observations']==primary['observations']
    for field in ('source_available_at','observations','treasury_crosscheck'):
        broken=copy.deepcopy(primary)
        if field=='observations':
            broken[field][-1]['value']=2.95
        elif field=='source_available_at':
            broken[field]=None
        else:
            broken[field]['matched_sha256']='incorrect'
        with pytest.raises(ValueError):
            t.verify(broken)
    with pytest.raises(ValueError,match='时刻'):
        fetch(files(),when=datetime.fromisoformat('2026-12-04T20:43:00Z'))
    primary['target']=TARGET
    prior = project_metric('DFII10',DATASETS['DFII10'],primary,None,{'expected_session':TARGET,'read_at':(NOW-timedelta(minutes=1)).isoformat()})
    assert prior['value'] is None
    audit=Audit(TARGET)
    _dataset(audit,'DFII10',DATASETS['DFII10'],primary,NOW,mode='light')
    assert [c['status'] for c in audit.checks if c['rule'] in ('treasury_delivery','same_series_crosscheck','raw_catchup')]==['pass']*3


def test_nonmatching_data_not_replaced_and_only_same_date_fred_fallback():
    with pytest.raises(SourceReadError,match='不一致'):
        fetch(files(),fed(value=2.77))
    broken=files()
    broken[t.HOST+t.CURRENT] += b' '
    with pytest.raises(ValueError,match='原件'):
        fetch(broken, fed(TARGET,2.90))
    def offline(*args): raise TimeoutError()
    with pytest.raises(SourceReadError,match='FRED还未给出'):
        t.collect(offline, lambda *_:fed(), TARGET, clock=lambda:NOW)
    fallback=t.collect(offline, lambda *_:fed(TARGET,2.90), TARGET, clock=lambda:NOW)
    assert fallback['source']=='fred' and fallback['treasury_fallback']['target']==TARGET
    fallback=fetch(files('2026-12-03',2.95),{**fed(TARGET,2.90),'observations':[{'date':'2026-12-03','value':2.95},{'date':TARGET,'value':2.90}]})
    assert fallback['treasury_fallback']['primary_error']=='not_published'
    unchecked=t.collect(files().__getitem__, offline, TARGET, clock=lambda:NOW)
    assert unchecked['source']=='us-treasury' and unchecked['treasury_crosscheck']['status']=='unavailable' and t.verify(unchecked)


def test_new_york_target_bounded_wait_and_weekend():
    assert t.real_yield_target(datetime.fromisoformat('2026-12-04T20:59:00Z'))=='2026-12-03'
    assert t.real_yield_target(datetime.fromisoformat('2026-12-04T21:00:00Z'))==TARGET
    assert t.real_yield_target(datetime.fromisoformat('2026-12-06T11:30:00Z'))==TARGET
    target_evening=datetime.fromisoformat('2026-12-04T21:15:00Z')
    prev=fetch(files('2026-12-03',2.95), {**fed(),'collected_at':target_evening.isoformat(),
        'source_receipt':{**fed()['source_receipt'],'fetched_at':target_evening.isoformat()}},when=target_evening)
    prev['target']=TARGET
    def metric(at):
        return project_metric('DFII10',DATASETS['DFII10'],prev,None,{'read_at':at.isoformat(),'expected_session':TARGET})
    assert metric(target_evening)['freshness']['publication_state']=='scheduled_wait'
    assert metric(NOW)['freshness']['publication_state']=='late' and metric(NOW)['date']=='2026-12-03'
    run=[{'started_at':target_evening.isoformat()}]
    assert not refresh_due('DFII10',TARGET,target_evening+timedelta(minutes=5),run,prev)
    assert refresh_due('DFII10',TARGET,target_evening+timedelta(hours=1),run,prev)
    assert not refresh_due('DFII10',TARGET,NOW,run*5,prev)


def test_official_files_preserve_special_sessions_and_do_not_fill_other_missing_weekdays():
    rows=[{'date':'2018-12-04','value':0.8},{'date':'2018-12-07','value':0.7}]
    assert t.quote_grid('2018-12-04','2018-12-07',rows)==['2018-12-04','2018-12-06','2018-12-07']
    assert t.quote_grid('2026-04-03','2026-04-03',[{'date':'2026-04-03','value':1.99}])==['2026-04-03']
    assert t.real_yield_target(datetime.fromisoformat('2026-04-04T03:00:00Z'))=='2026-04-03'


def test_network_failure_may_use_same_period_fred_but_certificate_failure_never_does():
    import ssl
    from urllib.error import URLError
    def fail(*args):
        raise URLError(ssl.SSLCertVerificationError('certificate'))
    with pytest.raises(URLError):
        t.collect(fail, lambda *_:fed(TARGET,2.90), TARGET, clock=lambda:NOW)


def test_fred_unavailable_does_not_block_the_official_treasury_file():
    from investment_assistant.source_inputs import FredCaptureFailure
    def fail(*args):
        raise FredCaptureFailure({'series_id':'DFII10','code':'network_failure'})
    primary=t.collect(files().__getitem__, fail, TARGET, clock=lambda:NOW)
    assert primary['treasury_crosscheck']['status']=='unavailable' and t.verify(primary)


def test_direct_retry_does_not_reuse_the_failed_proxy_tunnel(monkeypatch):
    import io
    from urllib.error import URLError
    spy = {}
    class Refusal:
        def open(self, request, timeout):
            request.set_proxy('127.0.0.1:3128', 'https')
            spy['attempt'] = request
            raise URLError(ConnectionRefusedError())
    class Reply(io.BytesIO):
        headers={}
        def geturl(self):
            return t.HOST+t.CURRENT
    def direct(request, timeout):
        assert request is not spy['attempt'] and request.host == 'home.treasury.gov'
        return Reply(b'{}')
    monkeypatch.setattr(t,'build_opener',lambda *_:Refusal())
    monkeypatch.setattr(t,'backup_transport',lambda _: (direct, {'kind':'direct_https'}))
    assert t.read_official(t.HOST+t.CURRENT)==b'{}'


def test_partial_chunk_never_leaves_an_unhandled_worker_error(monkeypatch):
    import io
    from http.client import IncompleteRead
    class Broken(io.BytesIO):
        def read(self, *args):
            raise IncompleteRead(b'partial')
        def geturl(self):
            return t.HOST+t.MANIFEST
    class Server:
        def open(self,*args,**kwargs):
            return Broken()
    monkeypatch.setattr(t,'build_opener',lambda *args:Server())
    with pytest.raises(ConnectionError,match='中断'):
        t.read_official(t.HOST+t.MANIFEST)
    fallback=t.collect(t.read_official,lambda *_:fed(TARGET,2.9),TARGET,clock=lambda:NOW)
    assert fallback['source']=='fred' and fallback['treasury_fallback']['primary_error']=='ConnectionError'


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_catalogue_sized_response_is_only_allowed_for_the_global_manifest(monkeypatch, encoding):
    import gzip
    import io
    from unittest.mock import Mock

    data = b" " * (20_114_749 - 2) + b"{}"
    wire = gzip.compress(data, compresslevel=1) if encoding == "gzip" else data

    def reply(request, timeout):
        response = io.BytesIO(wire)
        response.headers = {"Content-Encoding": encoding}
        response.geturl = lambda: request.full_url
        return response

    monkeypatch.setattr(t, "build_opener", lambda *_: Mock(open=reply))
    assert t.read_official(t.HOST + t.MANIFEST) == data
    with pytest.raises(SourceReadError) as failure:
        t.read_official(t.HOST + t.CURRENT)
    assert failure.value.evidence["classification"] == "response_size_limit"
    assert failure.value.evidence["document"] == "curve"
    assert failure.value.evidence["limit_bytes"] == 8 * 1024**2


def test_global_catalogue_capacity_only_uses_verified_same_day_backup():
    def beyond_budget(_):
        raise SourceReadError({"classification": "response_size_limit", "document": "manifest",
                               "limit_bytes": 64 * 1024**2}, message="财政部发布清单超过读取上限")

    fallback = t.collect(beyond_budget, lambda *_: fed(TARGET, 2.90), TARGET, clock=lambda: NOW)
    assert fallback["source"] == "fred"
    assert fallback["treasury_fallback"]["primary_error"] == "manifest_size_limit"
    with pytest.raises(SourceReadError) as failure:
        t.collect(beyond_budget, lambda *_: fed(), TARGET, clock=lambda: NOW)
    assert failure.value.evidence["classification"] == "response_size_limit"
    assert failure.value.evidence["fallback_reference_date"] == "2026-12-03"


@pytest.mark.parametrize("error", ["response_size_limit", "unsupported_content_encoding"])
def test_deterministic_treasury_transport_failure_stops_the_batch(tmp_path, monkeypatch, error):
    import io
    import sqlite3
    from unittest.mock import Mock

    from investment_assistant.dashboard_sources import DashboardSources
    from investment_assistant.dashboard_store import update_dashboard
    from investment_assistant.storage import initialize

    def reply(request, timeout):
        response = io.BytesIO(b"{}")
        response.headers = {"Content-Encoding": "br" if error == "unsupported_content_encoding" else "identity"}
        if error == "response_size_limit":
            response.read = lambda limit: b" " * limit
        response.geturl = lambda: request.full_url
        return response

    opener = Mock(open=Mock(side_effect=reply))
    monkeypatch.setattr(t, "build_opener", lambda *_: opener)
    src = DashboardSources(tmp_path / "cache")
    monkeypatch.setattr(src, "_fred", lambda *_: fed())
    db = tmp_path / "isolated.sqlite"
    initialize(db)
    result = update_dashboard(db, src, NOW, scheduled=False, keys=["DFII10"], pause=lambda _: None)
    assert result["results"]["DFII10"]["status"] == "failed"
    assert opener.open.call_count == 1
    with sqlite3.connect(db) as conn:
        log = json.loads(conn.execute("select attempt_log from dashboard_runs").fetchone()[0])
    assert len(log) == 1 and log[0]["source_failure"]["classification"] == error

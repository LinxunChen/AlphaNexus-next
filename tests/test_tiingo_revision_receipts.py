"""Bind a rejected EOD response to its source, without publishing it as a valid day's price."""
import gzip
import hashlib
import json
import sqlite3

import pytest

from investment_assistant import tiingo_prices as tp


def response(cache, url, body, at):
    raw = json.dumps(body).encode()
    sha = hashlib.sha256(raw).hexdigest()
    folder = cache / 'objects'
    folder.mkdir(exist_ok=True)
    (folder / (sha + '.gz')).write_bytes(gzip.compress(raw))
    return body, dict(url=url, http=200, raw_sha256=sha, started_at=at, received_at=at)


def test_missing_target_keeps_dated_originals_and_does_not_publish(tmp_path, monkeypatch):
    day='2020-10-14'
    previous='2020-10-13'
    bars=[dict(date=previous+'T00:00:00Z')]
    asset=dict(ticker='QQQM',exchangeCode='NASDAQ',startDate=previous)
    at=iter(['2020-10-14T22:00:00+00:00','2020-10-14T22:01:00+00:00','2020-10-14T22:01:00+00:00'])
    def read(cache,url):
        if url==tp.BASE+'QQQM':
            return response(cache,url,asset,'2020-10-14T21:59:59+00:00')
        return response(cache,url,bars,next(at))
    monkeypatch.setattr(tp,'request',read)
    source=tp.TiingoPrices(symbol='QQQM',evidence_dir=tmp_path)
    for _ in range(3):
        with pytest.raises(tp.SourceReadError) as error:
            source.fetch(previous,day)
        evidence=error.value.evidence
        assert evidence['classification']=='target_not_published'
        assert tp.raw_response(tmp_path,{'raw_sha256':evidence['response_sha256']})==bars
    with sqlite3.connect(tmp_path/'rejected-eod.sqlite3') as conn:
        actual=conn.execute('SELECT id,symbol,target,received_at FROM events ORDER BY received_at').fetchall()
    assert len(actual)==2 and all(e[:3]==(evidence['rejected_receipt'],'QQQM',day) for e in actual)
    assert not (tmp_path/'sessions'/'QQQM'/(day+'.json')).exists()
    assert not (tmp_path/'QQQM-history.json').exists()


def test_qqqm_revision_review_replays_both_originals_for_web_and_notification(tmp_path, monkeypatch):
    from copy import deepcopy
    from datetime import datetime

    from investment_assistant import price_revisions as changes
    from investment_assistant import quality
    from investment_assistant.alert_policy import visible_groups
    from investment_assistant.asset_catalog import ASSETS
    from investment_assistant.daily_health import build_daily_health
    from investment_assistant.data_reminder_content import brief_context
    from investment_assistant.issue_explanations import build_groups
    from investment_assistant.market_clock import timing
    from investment_assistant.pipeline import digest

    symbol='QQQM'
    days=['2020-10-13','2020-10-14','2020-10-15']
    target=days[-1]
    at=datetime.fromisoformat('2020-10-15T23:00:00+00:00')
    monkeypatch.setattr(tp,'CACHE',tmp_path)
    _,identity=response(tmp_path,tp.BASE+symbol,dict(ticker=symbol,exchangeCode='NASDAQ',startDate=days[0]),at.isoformat())
    def publication(run,bars):
        source=tp.TiingoPrices(symbol=symbol,evidence_dir=tmp_path)
        _,receipt=response(tmp_path,tp.history_url(symbol,target),bars,at.isoformat())
        rows=source._slice(identity,receipt,tp.normalize(symbol,target,bars),days[0],target,target)
        revision=digest(dict(rows=rows,source='tiingo',version=tp.VERSION))
        return dict(symbol=symbol,source='tiingo',market='US',currency='USD',unit='USD/share',source_version=tp.VERSION,
                    history_start=days[0],run_id=run,collected_at=at.isoformat(),revision=revision,source_receipt=source.source_receipt,
                    rows=rows,coverage={'complete':True,'missing_sessions':[]})
    bars=[dict(date=d+'T00:00:00Z',open=100.,high=101.,low=99.,close=100.,adjOpen=100.,adjHigh=101.,
               adjLow=99.,adjClose=100.,splitFactor=1.,divCash=0.,volume=300,adjVolume=300) for d in days]
    old=publication('first',bars)
    altered=deepcopy(bars)
    altered[0]['close']+=.01
    current=publication('second',altered)
    current['revision_assessment']=changes.assess_prices(old,current)
    assert not current['revision_assessment']['blocked']
    different_open=deepcopy(altered)
    different_open[0]['adjOpen']+=.01
    assert changes.assess_prices(old,publication('third',different_open))['blocked']
    assert changes.assess_prices(old,{**current,'source_receipt':{}})['blocked']
    def public_status(verified):
        audit=quality.Audit(target)
        contract={**ASSETS[0],'kind':'price','assets':[symbol],'subject':symbol,'unit':'USD/share'}
        quality._dataset(audit,'price:QQQM',contract,current,at,mode='light',qqqm_revision=verified)
        item,=[c for c in audit.checks if c['rule']=='source_revision']
        reports={'run_id':'test','snapshot_sha256':digest(current),'mode':'light','finished_at':at.isoformat(),
                 'targets':{m:timing(at,m) for m in ('CN','US')},'checks':[item]}
        health=build_daily_health(True,reports)
        groups=visible_groups(build_groups(health['incidents'],now=at))
        packet=dict(market='US',session=target,evidence={'market':'US','issue_groups':groups})
        return item['status'],health['status'],len(groups),len(brief_context(packet,[],unreported=lambda ids:ids))
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('CREATE TABLE publications(id INTEGER PRIMARY KEY,run_id,revision,payload)')
        for pub in (old,current):
            conn.execute('INSERT INTO publications(run_id,revision,payload) VALUES(?,?,?)',(pub['run_id'],pub['revision'],json.dumps(pub)))
        assert public_status(changes.checked_qqqm_revision(conn,current))==('pass','normal',0,0)
        raw=tmp_path/'objects'/(current['source_receipt']['prices']['raw_sha256']+'.gz')
        raw.unlink()
        assert public_status(changes.checked_qqqm_revision(conn,current))==('action','issues',1,1)

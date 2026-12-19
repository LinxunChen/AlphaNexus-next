import gzip
import hashlib
import json

import pytest

from investment_assistant import tiingo_prices as tp
from investment_assistant.static_data_contract import CONFIG, contract
from investment_assistant.static_data_sources import ResearchSources, SourceRejected


def _bar(day, price, split=1., dividend=0.):
    return dict(date=day+"T00:00:00Z", open=price, high=price+1, low=price-1, close=price,
                adjOpen=10., adjHigh=11., adjLow=9., adjClose=10., volume=100, adjVolume=100,
                splitFactor=split, divCash=dividend)


def _retained(cache, symbol, exchange, bars, *, first=None):
    start=first or bars[0]["date"][:10]
    end=bars[-1]["date"][:10]
    def store(name, payload, url):
        raw=json.dumps(payload).encode()
        h=hashlib.sha256(raw).hexdigest()
        tp.persist(cache/"objects"/(h+".gz"), gzip.compress(raw))
        ev=dict(http=200, url=url, raw_sha256=h, received_at=end+"T23:00:00+00:00")
        tp.persist(cache/(symbol+"-"+name+".json"), json.dumps(ev).encode())
    store("identity", dict(ticker=symbol,exchangeCode=exchange,startDate=start), tp.BASE+symbol)
    store("history", bars, tp.history_url(symbol, end))


def test_us_source_contract_covers_all_configured_symbols():
    import json
    def listed(value):
        if isinstance(value, dict):
            if value.get("market") == "US" and "symbol" in value:
                yield value["symbol"]
            for sub in value.values():
                yield from listed(sub)
        elif isinstance(value, list):
            for sub in value:
                yield from listed(sub)
    assert set(tp.LISTINGS) == {"QQQM", *listed(json.loads(CONFIG.read_text()))}
    assert all(a["source"]=="tiingo" for a in contract()["assets"] if a["market"]=="US")


def test_static_and_research_use_covering_local_history_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(tp,"CACHE",tmp_path)
    monkeypatch.setitem(tp.LISTINGS,"VOO",("NYSE","2026-11-02"))
    monkeypatch.setattr(tp,"request",lambda *a:pytest.fail("unexpected upstream fetch"))
    bars=[_bar("2026-11-02",20.,dividend=.50),_bar("2026-11-03",10.,split=2.),_bar("2026-11-04",10.)]
    _retained(tmp_path,"VOO","NYSE",bars)
    adapter=tp.TiingoPrices(symbol="VOO",include_open=True)
    data=adapter.read_history("2026-11-02","2026-11-03")
    assert adapter.source_receipt["target"]=="2026-11-03" and adapter.source_receipt["history_through"]=="2026-11-04"
    assert tp.verify(dict(symbol="VOO",rows=data,source_receipt=adapter.source_receipt))==adapter.source_receipt["prices"]["raw_sha256"]
    capture=ResearchSources(tmp_path,{}).prices({"symbol":"VOO","market":"US","source":"tiingo"},"2026-11-02","2026-11-03")
    first=capture["rows"][0]
    assert capture["source"]==first["source_name"]=="tiingo" and first["volume"]==200
    assert (first["open"],first["high"],first["low"],first["close"],first["adj_close"],first["dividend"])==(10.,10.5,9.5,10.,10.,.25)
    with pytest.raises(tp.HistoryUnavailable):
        adapter.read_history("2026-11-02","2026-11-05")
    # Corruption is never interpreted as an absent cache eligible for network fallback.
    path=tmp_path/"objects"/(adapter.source_receipt["prices"]["raw_sha256"]+".gz")
    path.write_bytes(gzip.compress(b"[]"))
    with pytest.raises(ValueError,match="raw evidence"):
        ResearchSources(tmp_path,{}).prices({"symbol":"VOO","market":"US"},"2026-11-02","2026-11-03")


def test_known_aapl_gap_is_reported_and_new_real_bar_is_accepted(tmp_path,monkeypatch):
    monkeypatch.setattr(tp,"CACHE",tmp_path)
    monkeypatch.setitem(tp.LISTINGS,"AAPL",("NASDAQ","1981-08-07"))
    bars=[_bar("1981-08-07",10.),_bar("1981-08-11",10.)]
    _retained(tmp_path,"AAPL","NASDAQ",bars)
    source=tp.TiingoPrices(symbol="AAPL",include_open=True)
    data=source.read_history("1981-08-07","1981-08-11")
    assert [v["date"] for v in data]==["1981-08-07","1981-08-11"]
    assert source.source_receipt["missing_sessions"]==["1981-08-10"]
    assert tp.verify(dict(symbol="AAPL",rows=data,source_receipt=source.source_receipt))
    with pytest.raises(SourceRejected,match="1981-08-10"):
        ResearchSources(tmp_path,{}).prices({"symbol":"AAPL","market":"US"},"1981-08-07","1981-08-11")
    bars.insert(1,_bar("1981-08-10",10.))
    _retained(tmp_path,"AAPL","NASDAQ",bars)
    assert len(source.read_history("1981-08-07","1981-08-11"))==3
    assert source.source_receipt["missing_sessions"]==[]
    with pytest.raises(tp.SourceReadError,match="incomplete_calendar"):
        tp.normalize("AAPL","1981-08-11",bars[1:])


def test_revision_review_recovers_original_tiingo_evidence(tmp_path, monkeypatch):
    from datetime import datetime

    from investment_assistant.revision_review import _capture_proof, _files_intact

    monkeypatch.setattr(tp, "CACHE", tmp_path)
    start, end = "2026-11-02", "2026-11-03"
    monkeypatch.setitem(tp.LISTINGS, "BRK-B", ("NYSE", start))
    _retained(tmp_path, "BRK-B", "NYSE", [_bar(start, 10.), _bar(end, 10.)])
    provider = tp.TiingoPrices(symbol="BRK-B", include_open=True)
    snapshot = dict(symbol="BRK-B", source="tiingo", requested_target=end,
                    collected_at=end+"T23:00:00+00:00", prices=provider.read_history(start, end),
                    price_receipt=provider.source_receipt)

    def capture():
        raw = json.dumps({"snapshot": snapshot}).encode()
        path = tmp_path / (hashlib.sha256(raw).hexdigest() + ".json")
        path.write_bytes(raw)
        return dict(snapshot, capture_path=str(path))

    now = datetime.fromisoformat(snapshot["collected_at"])
    proof = _capture_proof(capture(), [{"date": start}], now)
    evidence = {"evidence_files": {str(k): v for k, v in proof.items()}}
    assert len(proof) == 3 and _files_intact(evidence)
    with pytest.raises(ValueError, match="修订日"):
        _capture_proof(capture(), [{"date": "2026-10-30"}], now)
    snapshot["prices"][0]["open"] = 999
    with pytest.raises(ValueError, match="raw price mismatch"):
        _capture_proof(capture(), [{"date": start}], now)
    path = tmp_path / "objects" / (snapshot["price_receipt"]["prices"]["raw_sha256"] + ".gz")
    path.write_bytes(gzip.compress(b"[]"))
    assert not _files_intact(evidence)


import pytest

from investment_assistant import tiingo_prices as tp
from investment_assistant.price_revisions import assess_prices


def row(day, price, factor=1):
    return dict(date=day+"T00:00:00Z",open=price,high=price,low=price,close=price,
                adjOpen=2.,adjClose=2.,adjLow=2.,adjHigh=2.,volume=5,adjVolume=5,splitFactor=factor,divCash=0.)


def test_split_and_regular_session_identity(monkeypatch):
    dates=["2010-01-20","2010-01-21"]
    monkeypatch.setattr(tp,"sessions",lambda *_:dates)
    source=[row(dates[0],100),row(dates[1],2,50)]
    assert [x["close"] for x in tp.normalize("BRK-B",dates[1],source)] == [2.,2.]
    with pytest.raises(tp.SourceReadError):
        tp.normalize("BRK-B",dates[1],source[:-1])
    with pytest.raises(tp.SourceReadError):
        tp.normalize("BRK-B",dates[1],source+[source[-1]])
    with pytest.raises(tp.SourceReadError):
        tp.identity("BRK-B",{"ticker":"BRK-A","exchangeCode":"NYSE","startDate":"1996-05-09"})


def test_new_source_does_not_waive_an_unreviewed_revision():
    old=dict(symbol="QQQM",source="yfinance",revision="unknown",rows=[dict(date="2026-11-24",close=10,adj_close=10)])
    new=dict(old,source="tiingo",rows=[dict(date="2026-11-24",close=12,adj_close=12)])
    assert assess_prices(old,new)["blocked"]
    assert assess_prices(dict(old,source="tiingo"),new)["blocked"]


def test_gates_resolve_real_tiingo_and_reject_wrong_listing():
    from investment_assistant.source_admission import implementation_hash, load_contract
    conf,_=load_contract()
    for name,spec in conf["bindings"].items():
        if name.endswith("/tiingo"):
            assert spec["expected"]["source"] == "tiingo"
            assert all(implementation_hash(k)==v for k,v in spec["implementation"].items())

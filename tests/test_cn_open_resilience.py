import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from investment_assistant import cn_open_quote, x0599_sources
from investment_assistant.x0599_sources import X0599Inputs, admitted_open

SYMBOLS = ("563020", "159361", "159209")
NOW = datetime(2026, 11, 2, 9, 30, 20, tzinfo=ZoneInfo("Asia/Shanghai"))


def raw_quote(symbol, stamp="20261102093010", volume="100"):
    f = [""] * 36
    f[0] = "1" if symbol.startswith("5") else "51"
    f[1], f[2], f[4], f[5], f[6], f[30] = "测试ETF", symbol, "1.2", "1.21", volume, stamp
    code = ("sh" if symbol.startswith("5") else "sz") + symbol
    return ("v_" + code + '="' + "~".join(f) + '";').encode("gbk")


def snapshot():
    return {"prices": [{"date": "2026-10-30", "close": 1.2, "adj_close": 1.1}]}


def dividends(symbol, day="2026-10-01"):
    return [{"ts_code": symbol + (".SH" if symbol.startswith("5") else ".SZ"), "ex_date": day}]


@pytest.mark.parametrize("symbol", SYMBOLS)
@pytest.mark.parametrize("delay", [0, 30])
def test_futu_failure_uses_independent_open_source(tmp_path, monkeypatch, symbol, delay):
    ticks = iter([0, delay])
    monkeypatch.setattr(x0599_sources, "monotonic", lambda: next(ticks), raising=False)
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    source = X0599Inputs(tmp_path / "captures", symbol=symbol, settings_file=settings)

    def failed(*args):
        raise RuntimeError("invalid_grant")

    source.futu.fund_snapshot = failed
    calls = []

    def fallback(code):
        calls.append(code)
        return {
            "ret_code": 0,
            "source": "https://qt.gtimg.cn/q=" + ("sh" if code.startswith("5") else "sz") + code,
            "data": {
                "snapshot_list": [
                    {
                        "code": ("SH." if code.startswith("5") else "SZ.") + code,
                        "data_date": "2026-11-02",
                        "update_time": int((NOW + timedelta(seconds=delay)).timestamp() * 1000),
                        "trust_valid": True,
                        "suspension": False,
                        "open_price": 1.21,
                        "prev_close_price": 1.2,
                    }
                ]
            },
        }

    monkeypatch.setattr(cn_open_quote, "etf_open_quote", fallback, raising=False)
    monkeypatch.setattr(x0599_sources._TushareCN, "_tushare", lambda *a: dividends(symbol))
    bar, receipt = source.opening("2026-11-02", snapshot(), NOW)
    assert calls == [symbol]
    assert bar["adj_open"] == pytest.approx(1.21 * 1.1 / 1.2)
    from investment_assistant.source_admission import admit

    assert admit(f"opening/{symbol}/tencent", receipt)["binding"].endswith("/tencent")
    assert json.loads(Path(receipt["path"]).read_text())["primary_failure"]


@pytest.mark.parametrize("symbol", SYMBOLS)
def test_backup_identity_freshness_and_dividends(symbol):
    q = cn_open_quote.parse_etf_quote(raw_quote(symbol), symbol)
    assert admitted_open(q, dividends(symbol), snapshot(), "2026-11-02", NOW, symbol=symbol)["open"] == 1.21
    for stamp in ("20261030150000", "20261102092500", "20261102093100"):
        with pytest.raises(ValueError):
            admitted_open(
                cn_open_quote.parse_etf_quote(raw_quote(symbol, stamp), symbol),
                dividends(symbol),
                snapshot(),
                "2026-11-02",
                NOW,
                symbol=symbol,
            )
    for d in ([], dividends(symbol, "2026-11-02"), dividends("000000")):
        with pytest.raises(ValueError):
            admitted_open(q, d, snapshot(), "2026-11-02", NOW, symbol=symbol)
    with pytest.raises(ValueError):
        cn_open_quote.parse_etf_quote(raw_quote("518850"), symbol)
    with pytest.raises(ValueError):
        admitted_open(
            cn_open_quote.parse_etf_quote(raw_quote(symbol, volume="0"), symbol),
            dividends(symbol),
            snapshot(),
            "2026-11-02",
            NOW,
            symbol=symbol,
        )
    q["data"]["snapshot_list"][0]["prev_close_price"] = 1.201
    with pytest.raises(ValueError):
        admitted_open(q, dividends(symbol), snapshot(), "2026-11-02", NOW, symbol=symbol)


@pytest.mark.parametrize("primary_valid,backup_valid", [(True, False), (False, True), (False, False)])
def test_validation_failure_falls_back_but_never_bypasses_gate(tmp_path, monkeypatch, primary_valid, backup_valid):
    symbol = "159361"
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    source = X0599Inputs(tmp_path / "captures", symbol=symbol, settings_file=settings)

    def quote(valid):
        return cn_open_quote.parse_etf_quote(
            raw_quote(symbol, stamp="20261102093010" if valid else "20261030150000"), symbol
        )

    source.futu.fund_snapshot = lambda code: quote(primary_valid)
    calls = []

    def fallback(code):
        calls.append(code)
        return quote(backup_valid)

    monkeypatch.setattr(cn_open_quote, "etf_open_quote", fallback)
    monkeypatch.setattr(x0599_sources._TushareCN, "_tushare", lambda *a: dividends(symbol))
    if primary_valid or backup_valid:
        bar, _ = source.opening("2026-11-02", snapshot(), NOW)
        assert bar["open"] == 1.21
    else:
        with pytest.raises(ValueError):
            source.opening("2026-11-02", snapshot(), NOW)
    assert calls == ([] if primary_valid else [symbol])


def test_backup_source_identity_cannot_cross_assets():
    from investment_assistant.source_admission import SourceAdmissionError, admit

    payload = {
        "symbol": "159361",
        "market": "CN",
        "unit": "CNY/share",
        "source": "https://qt.gtimg.cn/q=sh563020+Tushare fund_div",
        "source_version": "raw-open;prior-adjustment-anchor;fund-div-check;v1",
    }
    with pytest.raises(SourceAdmissionError):
        admit("opening/159361/tencent", payload)
    with pytest.raises(ValueError):
        cn_open_quote.parse_etf_quote(raw_quote("000001"), "000001")

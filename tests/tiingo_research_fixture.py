"""Controlled EOD transport and research inputs; never exported to production."""

import gzip
import hashlib
import json
import zipfile
from urllib.parse import parse_qs, urlsplit

from investment_assistant import tiingo_prices as tp
from investment_assistant.research_captures import RESEARCH_START, price_capture


def wire_row(day, opening, close, adj_open, adj_close, dividend=0., split=1.):
    return {"date": day + "T00:00:00Z", "open": opening, "close": close,
            "high": max(opening, close), "low": min(opening, close),
            "adjOpen": adj_open, "adjClose": adj_close, "adjHigh": max(adj_open, adj_close),
            "adjLow": min(adj_open, adj_close), "volume": 100., "adjVolume": 100.,
            "divCash": dividend, "splitFactor": split or 1.}


def install_transport(monkeypatch, cache, get_bars):
    def response(directory, url):
        parsed = urlsplit(url)
        segments = parsed.path.split("/")
        if segments[-1] == "prices":
            symbol = segments[-2]
            target = parse_qs(parsed.query)["endDate"][0]
            data = get_bars(symbol, target)
        else:
            symbol = segments[-1]
            exchange, first = tp.LISTINGS[symbol]
            data = dict(ticker=symbol, exchangeCode=exchange, startDate=first)
        raw = json.dumps(data, allow_nan=False).encode()
        digest = hashlib.sha256(raw).hexdigest()
        tp.persist(directory / "objects" / (digest + ".gz"), gzip.compress(raw, compresslevel=1))
        return data, dict(url=url, raw_sha256=digest, http=200,
                          started_at="2026-10-13T02:00:00+00:00", received_at="2026-10-13T02:00:01+00:00")

    monkeypatch.setattr(tp, "CACHE", cache)
    monkeypatch.setattr(tp, "request", response)


def research_inputs(tmp_path, monkeypatch):
    """Preserve archived numerical model test vectors inside a simulated EOD response."""
    with zipfile.ZipFile("research/qqqm-r006-adaptation-v1/captures.zip") as archive:
        archive.extractall(tmp_path)
    per_symbol = {}
    for symbol, _start in RESEARCH_START.items():
        rows = json.loads((tmp_path / (symbol + ".json")).read_bytes())["rows"]
        values = [wire_row(d, 100., 100., 100., 100.) for d in tp.trading_dates(tp.LISTINGS[symbol][1], rows[0]["date"])[:-1]]
        values.extend(wire_row(r["date"], r["open"], r["close"], r["adj_open"], r["adj_close"], r["dividend"], r["split"]) for r in rows)
        per_symbol[symbol] = values
    install_transport(monkeypatch, tmp_path / "raw", lambda symbol, end: [r for r in per_symbol[symbol] if r["date"][:10] <= end])

    def write_through(end, *, offline=True):
        for symbol, start in RESEARCH_START.items():
            capture = price_capture(symbol, start, end, offline=offline)
            (tmp_path / (symbol + ".json")).write_text(json.dumps(capture))

    write_through(per_symbol["QQQM"][-1]["date"][:10], offline=False)
    return write_through

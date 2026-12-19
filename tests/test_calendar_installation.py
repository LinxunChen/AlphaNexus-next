"""Synthetic announcements exercise rollover. No dates in these fixtures are live calendars."""

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest

from investment_assistant import calendar_notices as notices
from investment_assistant import gold_treasury as rates
from investment_assistant import market_clock as clock
from investment_assistant import market_publications as updates
from investment_assistant import personal_gold as gold
from investment_assistant import source_calendars as sources
from investment_assistant import weekly_notification_audit as audit
from investment_assistant.brkb_x_sources import BRKBInputs
from investment_assistant.dividend_macro_delivery import MacroDelivery
from investment_assistant.dividend_quality_sources import ppi_by_receipt
from investment_assistant.first_observed import observe_periods
from investment_assistant.static_data_sources import ResearchSources
from investment_assistant.x0599_sources import X0599Inputs, _TushareCN

NOW = datetime.fromisoformat("2027-12-30T18:20:00+08:00")


def chinese(year, *, change=False):
    # 2027 matches the shipped provisional grid, 2028 deliberately uses synthetic test closures.
    spans = {
        2027: [(101, 103), (205, 212), (403, 405), (501, 505), (609, 609), (915, 915), (1001, 1007)],
        2028: [(101, 103), (201, 207), (404, 405), (501, 503), (605, 606), (911, 912), (1001, 1006)],
    }[year]
    if change:
        spans[1] = (201, 208)

    def render(day):
        return f"{day.month}月{day.day}日（星期{'一二三四五六日'[day.weekday()]}）"

    rows = [f"{year}年休市安排"]
    for label, (a, b) in zip("元旦 春节 清明节 劳动节 端午节 中秋节 国庆节".split(), spans, strict=True):
        start, end = [date(year, d // 100, d % 100) for d in (a, b)]
        resume = end + timedelta(days=1)
        while resume.weekday() >= 5:
            resume += timedelta(days=1)
        rows.append(f"{label}：{render(start)}至{render(end)}休市，{render(resume)}起照常开市。")
    return "".join(rows).encode()


def english(day):
    return f"{notices.WEEK[day.weekday()]}, {notices.MONTHS[day.month - 1]} {day.day}, {day.year}"


def bonds():
    full = (117, 221, 414, 529, 619, 704, 904, 1009, 1123, 1225)
    early = (413, 526, 703, 1124)
    dates = ["U.S. Holiday Recommendations"]
    for d in full + early:
        label = english(date(2028, d // 100, d % 100))
        dates.append(("Early Close (2:00 p.m. Eastern Time): " if d in early else "") + label)
    row = ["$", "div", None, {"id": "us", "children": dates}]
    chunk = json.dumps([1, "30:" + json.dumps(row) + "\n"])
    return f"<script>self.__next_f.push({chunk})</script>".encode()


def ppi():
    days = "".join(f"9/{'一二三四五六日'[date(2028, m, 9).weekday()]}" for m in range(1, 13))
    return ("2028年国家统计局主要统计信息发布日程表 工业生产者价格指数月度报告" + days + "9:30" * 12).encode()


def feeds():
    notice = "/disclosure/announcement/general/c/c_20261228_123456.shtml"
    return {
        updates.SOURCES["CN"]: chinese(2028),
        updates.SH_LIST: f'<a href="{notice}">关于上海证券交易所2027年部分节假日休市安排的通知</a>'.encode(),
        updates.SSE + notice: chinese(2027),
        updates.SZ_LIST + "index.html": "".join(
            f"var curHref = './t{y - 1}1226_1234.html'; var curTitle ='关于{y}年部分节假日休市安排的通知';"
            for y in [2028, 2027]
        ).encode(),
        updates.SZ_LIST + "t20261226_1234.html": chinese(2027),
        updates.SZ_LIST + "t20271226_1234.html": chinese(2028),
        updates.SOURCES["bonds"]: bonds(),
        updates.SOURCES["ppi"]: ppi(),
    }


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "STORE", tmp_path / "calendars")
    for fn in (rates.rate_day, rates.quote_days):
        fn.cache_clear()
    yield
    for fn in (rates.rate_day, rates.quote_days):
        fn.cache_clear()


def refresh(data):
    return updates.refresh(force=True, fetch=data.__getitem__, clock=lambda: NOW)


def test_rollover_and_isolation(local):
    assert clock.calendar("CN").last_session.year == 2027
    assert audit._next_brief(datetime.fromisoformat("2027-12-02T19:00:00+08:00"), "CN").day == 3
    assert audit._next_brief(datetime.fromisoformat("2027-12-31T19:00:00+08:00"), "CN") is None
    with pytest.raises(ValueError, match="日历"):
        gold.first_session("2027-12-31T15:00:00+08:00")
    before = clock.sessions("2026-12-01", "2027-12-31", "CN")
    data = feeds()
    state = refresh(data)
    assert set(state["errors"]) == {"US", "options"}
    assert before == clock.sessions("2026-12-01", "2027-12-31", "CN")
    assert gold.first_session("2027-12-31T15:00:00+08:00") == "2028-01-04"
    assert clock.calendar("CN").next_session("2027-12-31").date().isoformat() == "2028-01-04"
    assert rates.rate_day("2028-01-18") == "2028-01-14"
    assert rates.rate_day("2028-04-17") == "2028-04-13"
    assert "2028-01-17" not in rates.quote_days("2028-01-14", "2028-01-19")
    assert clock.timing(datetime.fromisoformat("2028-01-04T18:00:00+08:00"), "CN")["expected_session"] == "2028-01-04"
    assert (
        MacroDelivery.expected_ppi(updates.ppi_schedule(), "2028-02-10", datetime(2028, 2, 10, tzinfo=UTC)) == "2028-01"
    )
    assert clock.calendar("US").session_close("2028-11-24").hour == 18
    assert updates.refresh(fetch=lambda _: pytest.fail("unexpected retry"), clock=lambda: NOW) == state
    previous = updates.status()["editions"]
    data[updates.SOURCES["CN"]] = chinese(2028, change=True)
    assert "CN" in refresh(data)["errors"]
    assert updates.status()["editions"] == previous
    data[updates.SZ_LIST + "t20271226_1234.html"] = chinese(2028, change=True)
    assert "CN" in refresh(data)["errors"]
    assert updates.status()["editions"] == previous


def test_last_weekend_is_not_a_new_account_session(local, tmp_path):
    from test_tracking_product import seed_at

    from investment_assistant import gold_dollar_market, tracking
    from investment_assistant.storage import initialize

    refresh(feeds())
    db = tmp_path / "gold.sqlite"
    initialize(db, symbol="518850")
    now = datetime.fromisoformat("2028-12-31T12:00:00+08:00")
    seed = dict(seed_at("2028-12-29"), market="CN", symbol="518850")
    assert tracking.initialize_tracking(db, seed, now)["status"] == "initialized"
    assert tracking.advance_tracking(db, None, now, symbol="518850")["status"] == "already_recorded"
    with patch.object(gold_dollar_market, "read_ecb", return_value={}) as reader:
        gold_dollar_market.dashboard_ecb(db, now)
        assert reader.call_args.args[1] == "2028-12-29"
    later = now + timedelta(days=1)
    assert tracking.advance_tracking(db, None, later, symbol="518850")["status"] == "pending_settlement"
    assert gold_dollar_market.dashboard_ecb(db, later)["date"] is None


def test_missing_and_corrupt_data(local):
    data = feeds()
    data[updates.SOURCES["CN"]] = chinese(2028).split("国庆节".encode())[0]
    assert "CN" in refresh(data)["errors"]
    assert clock.calendar("CN").last_session.year == 2027
    assert "CN" not in refresh(feeds())["errors"]
    row = updates.entries("CN")["2028"]
    file = updates.STORE / "objects" / row["sources"][0]["sha256"]
    file.write_bytes(b"corrupt")
    updates._load.cache_clear()
    with pytest.raises(ValueError, match="指纹"):
        updates.entries("CN")


def test_no_invented_closures(local):
    with pytest.raises(ValueError):
        notices.mainland(chinese(2028).replace("星期六".encode(), "星期日".encode(), 1), 2028)
    with pytest.raises(ValueError):
        notices.nbs(ppi().replace(b"9:30", b"11:00"))
    assert sources._holiday_nulls("VXNCLS", {"2028-01-17"}, "2028-01-01", "2028-02-01") == set()
    assert refresh({})["errors"].keys() == {"US", "CN", "options", "ppi", "bonds"}


def test_full_regional_tables_and_partial_updates(local):
    dates = (117, 221, 414, 529, 619, 704, 904, 1123, 1225)
    labels = [f"{notices.MONTHS[d // 100 - 1]} {d % 100}" for d in dates]
    rows = "".join(f"<tr><td>Holiday</td><td>{d}</td><td>None</td><td></td></tr>" for d in labels)
    data = feeds()
    data[updates.SOURCES["options"]] = (
        "<h2>2028 Options Holiday Schedule</h2><table><tr><th>Regular Trading Hours</th></tr>"
        + rows
        + "<tr><td>Early Close</td><td>November 24</td><td>09:30-13:00</td><td></td></tr></table>"
    ).encode()
    assert set(refresh(data)["errors"]) == {"US"}
    assert sources._holiday_nulls("VXNCLS", {"2028-01-17", "2028-11-24"}, "2028-01-01", "2028-12-01") == {
        "2028-01-17"
    }
    before = updates.status()["editions"]
    data[updates.SOURCES["options"]] = data[updates.SOURCES["options"]].replace(b"January 17", b"January 18")
    data[updates.SOURCES["bonds"]] = bonds().replace(b"Monday, January 17", b"Tuesday, January 18")
    assert set(refresh(data)["errors"]) == {"US", "options", "bonds"}
    assert updates.status()["editions"] == before
    with pytest.raises(ValueError, match="共同假日"):
        updates._check("bonds", "2028", notices.sifma(data[updates.SOURCES["bonds"]])["2028"])


def test_search_pages_follow_archive_metadata(local):
    data = feeds()
    first = updates.SZ_LIST + "index.html"
    data[updates.SZ_LIST + "index_1.html"] = data[first]
    data[first] = b"pageCount:2, var curHref = './t20280102_1.html'; var curTitle ='Other';"
    data[updates.SH_LIST + "s_list_2.shtml"] = data[updates.SH_LIST]
    data[updates.SH_LIST] = b"<script>createPageHTML('paging',2,1,'s_list','shtml',28);</script>"
    assert "CN" not in refresh(data)["errors"]
    assert updates.status()["through"]["CN"] == 2028


def test_one_personal_credential_and_explicit_override(tmp_path):
    secret = tmp_path / "secrets.json"
    secret.write_text(json.dumps(dict(api_keys=dict(tushare_api_token="fixture", unrelated="ignore"))))
    settings = tmp_path / "static-research.json"
    source = X0599Inputs(tmp_path, secrets_file=secret, settings_file=settings)
    assert source.provider_settings() == {"tushare_api_token": "fixture"}
    assert not settings.exists()
    settings.write_text(json.dumps(dict(tushare_api_token="override")))
    assert source.provider_settings() == {"tushare_api_token": "override"}


def test_long_shibor_and_broken_page():
    def page(self, api, params, fields):
        first, last = (date.fromisoformat(params[k]) for k in ("start_date", "end_date"))
        return [
            {"date": (first + timedelta(days=i)).strftime("%Y%m%d"), "3m": 1.0}
            for i in range((last - first).days, -1, -1)
        ]

    params = dict(start_date="20200101", end_date="20320101")
    ts = _TushareCN({})
    with patch.object(ResearchSources, "_tushare", page):
        rows = ts._tushare("shibor", params, "date,3m")
        assert len(rows) == (date(2032, 1, 1) - date(2020, 1, 1)).days + 1
        assert [r["date"] for r in rows] == sorted({r["date"] for r in rows})
    with patch.object(ResearchSources, "_tushare", return_value=[{"date": "20200101"}] * 2):
        with pytest.raises(ValueError, match="重复"):
            ts._tushare("shibor", params, "date,3m")


def test_ppi_receipt_is_not_a_historical_publication(tmp_path):
    path = tmp_path / "first.json"
    seen = observe_periods(path, ["2026-10", "2026-11"], "2026-12-18")
    assert len(seen) == 2
    assert observe_periods(path, ["2026-10"], "2026-12-23") == seen
    rows = [dict(date=d, reference_date=m + "-28", value=i) for i, (m, d) in enumerate(seen.items())]
    assert ppi_by_receipt(list(reversed(rows))) == [rows[1]]
    assert ppi_by_receipt(rows + [dict(rows[0], date="2026-12-21")]) == [rows[1]]
    with pytest.raises(ValueError, match="晚于"):
        ppi_by_receipt([dict(rows[1], date="2026-11-01")])


def test_sec_history_traversal_and_conflicts(tmp_path):
    client = BRKBInputs(tmp_path)

    def table(n):
        return dict(
            form=["10-Q"],
            filingDate=[f"202{n}-05-11"],
            reportDate=[f"202{n}-03-31"],
            accessionNumber=[f"0001067983-2{n}-000001"],
            primaryDocument=["quarter.htm"],
        )

    file = dict(name="CIK0001067983-submissions-001.json", filingFrom="2027-01-01", filingTo="2027-12-31")
    data = dict(recent=table(8), files=[file])
    with patch("investment_assistant.brkb_x_sources._http_json", return_value=table(7)) as get:
        merged, evidence = client._submission_history(data, "2026-10-01", "2028-05-12")
        assert len(merged["form"]) == 2 and len(evidence) == 1 and get.call_count == 1
        assert (tmp_path / (evidence[0]["sha256"] + ".json")).is_file()
        client._submission_history(data, "2027-12-31", "2028-05-12")
        assert get.call_count == 1
        with pytest.raises(ValueError, match="冲突"):
            client._submission_history(
                dict(data, recent=dict(table(7), primaryDocument=["other.htm"])), "2026-10-01", "2028-05-12"
            )
        with pytest.raises(ValueError, match="身份"):
            client._submission_history(dict(data, files=[dict(file, name="../wrong.json")]), "2026-10-01", "2028-05-12")

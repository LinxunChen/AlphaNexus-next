"""Continuous accounts observed at the agreed public product seam."""

from datetime import UTC, datetime

import pytest
from source_fixtures import source_fields

from investment_assistant.product import read_product, read_records
from investment_assistant.storage import initialize


def test_seed_handoff_inherits_each_cost_and_strategy_without_another_purchase(tmp_path):
    from investment_assistant.tracking import initialize_tracking

    db = tmp_path / "test.sqlite"
    initialize(db)
    seed = {
        "symbol": "QQQM",
        "model_version": "QQQM-R006-v1",
        "model_definition_id": "definition",
        "boundary": "2026-01-30",
        "start": "2026-01-29",
        "initial_capital": 100.0,
        "input_identity": "controlled",
        "record_kind": "controlled_history",
        "reference_errors": {},
        "scenarios": [
            {
                "friction": cost,
                "strategy": strategy,
                "points": [
                    {
                        "date": "2026-01-30",
                        "shares": shares,
                        "cash": 20.0,
                        "nav": shares * 100 + 20.0,
                        "peak": 150.0,
                        "decision_nav": shares * 100 + 20.0,
                        "cost_paid": cost,
                        "trades": [],
                    }
                ],
            }
            for cost in (0.0, 0.0005, 0.001)
            for strategy, shares in [("model", 0.8), ("fixed75", 0.75), ("hold100", 1.0)]
        ],
    }
    now = datetime(2026, 1, 31, 12, tzinfo=UTC)
    result = initialize_tracking(db, seed, now)
    product = read_product(db, now)["assets"][0]["tracking"]
    assert product["status"] == "active"
    assert len(product["scenarios"]) == 9
    assert product["first_real_month_end"] == "unverified"
    states = {r["strategy"]: r["points"][-1] for r in product["scenarios"] if r["friction"] == 0}
    assert [states[s]["nav"] for s in ["model", "fixed75", "hold100"]] == [100.0, 95.0, 120.0]
    assert all(v["peak"] == 150 and v["phase"] == "historical" for v in states.values())
    assert initialize_tracking(db, seed, now)["tracking_id"] == result["tracking_id"]
    records = read_records(db)["tracking"]
    assert len(records["accounts"]) == 9
    assert records["executions"] == []


def seed_at(boundary="2026-01-30"):
    return {
        "symbol": "QQQM",
        "model_version": "QQQM-R006-v1",
        "model_definition_id": "definition",
        "boundary": boundary,
        "start": boundary,
        "initial_capital": 100.0,
        "input_identity": "controlled",
        "record_kind": "controlled_history",
        "reference_errors": {},
        "scenarios": [
            {
                "friction": cost,
                "strategy": strategy,
                "points": [
                    {
                        "date": boundary,
                        "shares": shares,
                        "cash": 20.0,
                        "nav": shares * 100 + 20,
                        "peak": 150.0,
                        "decision_nav": shares * 100 + 20,
                        "cost_paid": 0.0,
                        "trades": [],
                    }
                ],
            }
            for cost in (0.0, 0.0005, 0.001)
            for strategy, shares in [("model", 0.8), ("fixed75", 0.75), ("hold100", 1.0)]
        ],
    }


def save_signal(db, observed, score=10.0, kind="controlled"):
    from investment_assistant.scoring import save_score

    return save_score(
        db,
        {
            "symbol": "QQQM",
            "date": "2026-01-30",
            "model_version": "QQQM-R006-v1",
            "model_definition_id": "definition",
            "record_kind": kind,
            "reference_contract": "controlled",
        },
        [{"id": "example", "subscore": score, "coefficient": 1.0, "label": "example"}],
        {"kind": "controlled"},
        observed,
    )


class TrackingSource:
    def __init__(self, now, missing=None):
        self.now = now
        self.missing = missing

    def fetch(self, start, end):
        return {
            "symbol": "QQQM",
            **source_fields("tracking/QQQM"),
            "collected_at": self.now.isoformat(),
            "rows": [
                {
                    "date": d,
                    "adj_open": None if self.missing == "open" else 100.0,
                    "adj_close": None if self.missing == d else 110.0,
                }
                for d in ["2026-01-30", "2026-02-02", "2026-02-03", "2026-02-04"]
                if start <= d <= end
            ],
            "dff": {
                "object": "DFF",
                "unit": "percent",
                **source_fields("cash/DFF"),
                "collected_at": self.now.isoformat(),
                "observations": [
                    {"date": d, "value": 3.65}
                    for d in ["2026-01-26", "2026-01-27", "2026-01-28", "2026-01-29", "2026-01-30", "2026-02-02"]
                ],
            },
        }


def test_timely_month_end_next_open_costs_and_weekend_cash_are_saved_once(tmp_path):
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "account.sqlite"
    initialize(db)
    initialization = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), initialization)
    save_signal(db, initialization)
    opening = datetime(2026, 2, 2, 14, 31, tzinfo=UTC)
    assert advance_tracking(db, TrackingSource(opening), opening, clock=lambda: opening)["status"] == "complete"
    record = read_records(db)["tracking"]
    fills = [r for r in record["executions"] if r["strategy"] == "model"]
    assert len(fills) == 3 and all(r["payload"]["status"] == "executed" for r in fills)
    zero = next(r["payload"] for r in fills if r["friction"] == 0)
    assert abs(zero["cash"] - 0.006) < 1e-10
    assert zero["shares"] == 1.0
    assert next(r["payload"]["cost"] for r in fills if r["friction"] == 0.001) == pytest.approx(0.019986013986013986)
    assert not any(r["strategy"] == "hold100" for r in record["executions"])
    count = len(record["executions"])
    assert advance_tracking(db, TrackingSource(opening), opening, clock=lambda: opening)["status"] == "already_recorded"
    assert len(read_records(db)["tracking"]["executions"]) == count
    close = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    advance_tracking(db, TrackingSource(close), close, clock=lambda: close)
    point = read_product(db, close)["assets"][0]["tracking"]["scenarios"][0]["points"][-1]
    assert point["nav"] == 110.006
    assert point["peak"] == 150.0
    assert point["record_kind"] == "controlled_observation"
    assert point["cash_factor"] == 1.0
    assert point["trades"][0]["status"] == "executed"


@pytest.mark.parametrize("fault", ["late", "open", "missed"])
def test_late_signal_or_missing_open_never_backfills_and_benchmark_is_independent(tmp_path, fault):
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "account.sqlite"
    initialize(db)
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    opening = datetime(2026, 2, 2, 14, 31, tzinfo=UTC)
    save_signal(db, opening if fault == "late" else init)
    when = datetime(2026, 2, 3, 0, 30, tzinfo=UTC) if fault == "missed" else opening
    advance_tracking(db, TrackingSource(when, "open" if fault == "open" else None), when, clock=lambda: when)
    records = read_records(db)["tracking"]
    assert all(r["payload"]["status"] == "skipped" for r in records["executions"] if r["strategy"] == "model")
    if fault == "late":
        assert all(r["payload"]["status"] == "executed" for r in records["executions"] if r["strategy"] == "fixed75")
    later = datetime(2026, 2, 4, 0, 30, tzinfo=UTC)
    advance_tracking(db, TrackingSource(later), later, clock=lambda: later)
    assert [r["payload"] for r in read_records(db)["tracking"]["executions"]] == [
        r["payload"] for r in records["executions"]
    ]
    states = read_product(db, later)["assets"][0]["tracking"]["scenarios"][0]["points"]
    assert states[-1]["shares"] == 0.8


def test_closing_gap_recovery_keeps_null_and_frozen_peak_version_and_old_records(tmp_path):
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "account.sqlite"
    initialize(db)
    init = datetime(2026, 2, 1, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    now = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    advance_tracking(db, TrackingSource(now, "2026-02-02"), now, clock=lambda: now)
    before = read_records(db)["tracking"]["accounts"]
    point = read_product(db, now)["assets"][0]["tracking"]["scenarios"][0]["points"][-1]
    assert point["nav"] is None and point["peak"] == 150.0
    later = datetime(2026, 2, 4, 0, 30, tzinfo=UTC)
    advance_tracking(db, TrackingSource(later), later, clock=lambda: later)
    points = read_product(db, later)["assets"][0]["tracking"]["scenarios"][0]["points"]
    assert points[-2]["nav"] is None and points[-1]["nav"] > 100
    assert read_records(db)["tracking"]["accounts"][: len(before)] == before
    assert read_product(db, later)["assets"][0]["tracking"]["events"][-1]["kind"] == "data_revision"
    assert (
        advance_tracking(db, TrackingSource(later), later, model_version="next-model")["status"] == "version_mismatch"
    )
    revised = seed_at()
    revised["model_version"] = "next-model"
    initialize_tracking(db, revised, later, tracking_version="v2")
    assert read_product(db, later)["assets"][0]["tracking"]["version_count"] == 2
    assert read_records(db)["tracking"]["accounts"][: len(before)] == before


def test_http_window_fee_research_views_and_records_are_consistent_and_readonly(tmp_path):
    import json
    from threading import Thread
    from urllib.request import urlopen

    from investment_assistant.tracking import initialize_tracking
    from investment_assistant.web import create_server

    db = tmp_path / "read.sqlite"
    initialize(db)
    now = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), now)
    before = read_records(db)
    server = create_server(db, port=0, as_of=now)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/?friction=0.001&range=all") as response:
            html = response.read().decode()
        assert "100%持有" in html and "单边0.1%" in html and "展开数值表" in html
        assert "首次真实月末待验证" in html
        with urlopen(base + "/api/product") as response:
            product = json.load(response)
        with urlopen(base + "/api/records") as response:
            records = json.load(response)
        public = product["assets"][0]["tracking"]["scenarios"][0]["points"][0]
        assert public == records["tracking"]["accounts"][0]["payload"]
        with urlopen(base + "/?friction=0.2") as response:
            assert "该费用方案未计算" in response.read().decode()
        assert read_records(db) == before
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_tracking_respects_existing_writer_and_preserves_failed_cash_and_price_time_inputs(tmp_path):
    from investment_assistant.pipeline import collect
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "writer.sqlite"
    initialize(db)
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    now = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    attempts = []

    class PriceWriter:
        name = "controlled"
        version = "v1"

        def fetch(self, start, end):
            attempts.append(advance_tracking(db, TrackingSource(now), now, clock=lambda: now))
            raise RuntimeError("controlled failure")

    collect(db, PriceWriter(), now, history_start="2026-01-30", pause=lambda _: None)
    assert all(r["status"] == "busy" for r in attempts)
    records = read_records(db)["tracking"]["accounts"]

    class FutureCash(TrackingSource):
        def fetch(self, start, end):
            value = super().fetch(start, end)
            value["dff"]["collected_at"] = "2027-01-01T00:00:00+00:00"
            return value

    assert advance_tracking(db, FutureCash(now), now, clock=lambda: now, scheduled=True)["status"] == "failed"
    assert read_records(db)["tracking"]["accounts"] == records
    assert advance_tracking(db, TrackingSource(now), now, clock=lambda: now, scheduled=True)["status"] == "failed"
    assert advance_tracking(db, TrackingSource(now), now, clock=lambda: now)["status"] == "complete"


def test_new_adjustment_vintage_uses_frozen_share_units_without_rewriting_history(tmp_path):
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "units.sqlite"
    initialize(db)
    seed = seed_at()
    seed["price_anchor"] = {"date": "2026-01-30", "close": 100.0, "adj_close": 100.0}
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed, init)
    original = read_records(db)["tracking"]["accounts"]
    now = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)

    class Revised(TrackingSource):
        def fetch(self, start, end):
            value = super().fetch(start, end)
            for row in value["rows"]:
                row["adj_close"] = 80.0 if row["date"] == "2026-01-30" else 88.0
                row["adj_open"] = 80.0
            return value

    advance_tracking(db, Revised(now), now, clock=lambda: now)
    point = read_product(db, now)["assets"][0]["tracking"]["scenarios"][0]["points"][-1]
    assert point["price"] == 110.0
    assert point["nav"] == pytest.approx(108.006)
    assert read_records(db)["tracking"]["accounts"][: len(original)] == original


def test_controlled_tracking_with_actual_price_source_cannot_count_as_real_month_end(tmp_path):
    from investment_assistant.presentation import render_product
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "identity.sqlite"
    initialize(db)
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    save_signal(db, init)
    now = datetime(2026, 2, 2, 14, 31, tzinfo=UTC)

    class ActualNamedSource(TrackingSource):
        def fetch(self, start, end):
            value = super().fetch(start, end)
            value["source"] = "yfinance"
            return value

    advance_tracking(db, ActualNamedSource(now), now, clock=lambda: now)
    assert read_product(db, now)["assets"][0]["tracking"]["first_real_month_end"] == "unverified"
    assert all(r["payload"]["record_kind"] == "controlled" for r in read_records(db)["tracking"]["executions"])
    closing = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    advance_tracking(db, ActualNamedSource(closing), closing, clock=lambda: closing)
    html = render_product(read_product(db, closing))
    assert "受控观察" in html and "已记录真实月末执行" not in html


def test_execution_contract_upgrade_requires_new_tracking_version(tmp_path, monkeypatch):
    from investment_assistant.tracking import EXECUTION, advance_tracking, initialize_tracking

    db = tmp_path / "version.sqlite"
    initialize(db)
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    original = read_records(db)["tracking"]["accounts"]
    # Runtime configuration upgrade at the public lifecycle boundary.
    monkeypatch.setitem(EXECUTION, "version", "monthly-next-open-dff-v2")
    now = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    assert advance_tracking(db, TrackingSource(now), now, clock=lambda: now)["status"] == "version_mismatch"
    assert read_records(db)["tracking"]["accounts"] == original
    initialize_tracking(db, seed_at(), now, tracking_version="v2")
    assert advance_tracking(db, TrackingSource(now), now, clock=lambda: now)["status"] == "complete"
    assert read_product(db, now)["assets"][0]["tracking"]["version_count"] == 2


def test_missed_first_open_check_or_late_month_end_budget_never_backfills(tmp_path):
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "open.sqlite"
    initialize(db)
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    save_signal(db, init)
    noon = datetime(2026, 2, 2, 17, 0, tzinfo=UTC)
    advance_tracking(db, TrackingSource(noon), noon, clock=lambda: noon)
    assert all(r["payload"]["status"] == "skipped" for r in read_records(db)["tracking"]["executions"])
    late_db = tmp_path / "budget.sqlite"
    initialize(late_db)
    initialize_tracking(late_db, seed_at("2026-01-29"), init)
    save_signal(late_db, init)
    opening = datetime(2026, 2, 2, 14, 31, tzinfo=UTC)
    advance_tracking(late_db, TrackingSource(opening), opening, clock=lambda: opening)
    assert all(r["payload"]["status"] == "skipped" for r in read_records(late_db)["tracking"]["executions"])


def test_real_version_rejects_controlled_source_without_creating_observation(tmp_path):
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "real.sqlite"
    initialize(db)
    seed = seed_at()
    seed["record_kind"] = "historical_rebuild"
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed, init)
    original = read_records(db)["tracking"]["accounts"]
    now = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    class Unqualified(TrackingSource):
        def fetch(self, start, end):
            return {**super().fetch(start, end), "source": "controlled"}
    result = advance_tracking(db, Unqualified(now), now, clock=lambda: now)
    assert result["status"] == "failed"
    assert read_records(db)["tracking"]["accounts"] == original


def test_three_strategy_result_cards_share_fee_and_selected_window_metrics(tmp_path):
    import json
    from html.parser import HTMLParser
    from threading import Thread
    from urllib.request import urlopen

    from investment_assistant.tracking import initialize_tracking
    from investment_assistant.web import create_server

    db = tmp_path / "comparison.sqlite"
    initialize(db)
    seed = seed_at()
    seed["start"] = "2024-12-31"
    for scenario in seed["scenarios"]:
        old = dict(scenario["points"][0], date="2024-12-31", nav=130.0, peak=150.0, drawdown=-0.1333333333333333)
        latest = scenario["points"][0]
        latest["drawdown"] = latest["nav"] / 150.0 - 1
        if scenario["friction"] == 0.001:
            latest["nav"] -= 1
            latest["drawdown"] = latest["nav"] / 150.0 - 1
        scenario["points"].insert(0, old)
    now = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed, now)
    server = create_server(db, port=0, as_of=now)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class Cards(HTMLParser):
        def __init__(self):
            super().__init__()
            self.cards = {}

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if "data-result-strategy" in attributes:
                self.cards[attributes["data-result-strategy"]] = attributes

    try:
        base = f"http://127.0.0.1:{server.server_port}"
        before = read_records(db)
        for window in [None, "invalid", "year", "all"]:
            query = "friction=0.001" + ("&range=" + window if window is not None else "")
            with urlopen(base + "/?" + query) as response:
                html = response.read().decode()
            parsed = Cards()
            parsed.feed(html)
            assert set(parsed.cards) == {"model", "fixed75", "hold100"}
            assert [float(parsed.cards[s]["data-nav"]) for s in ["model", "fixed75", "hold100"]] == ([100.0] * 3 if window == "year" else [99.0, 94.0, 119.0])
            assert float(parsed.cards["model"]["data-return"]) == pytest.approx(0.0 if window == "year" else -0.01)
            assert float(parsed.cards["model"]["data-max-drawdown"]) == pytest.approx(0.0 if window == "year" else -0.23846153846)
            assert ('aria-current="true">近1年' if window == "year" else 'aria-current="true">全部') in html
            assert "等待首个模拟日记录" in html
            assert "模型定稿" not in html
            assert "区间收益" in html
        with urlopen(base + "/api/product") as response:
            product = json.load(response)
        assert product["assets"][0]["tracking"]["scenarios"][6]["points"][-1]["nav"] == 99.0
        assert read_records(db) == before
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_result_cards_mark_missing_valuation_and_unknown_drawdown_instead_of_zero(tmp_path):
    from investment_assistant.presentation import render_product
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "gaps.sqlite"
    initialize(db)
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    now = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    advance_tracking(db, TrackingSource(now, "2026-02-02"), now, clock=lambda: now)
    html = render_product(read_product(db, now))
    assert html.count('data-nav=""') == 3
    assert html.count('data-return=""') == 3
    assert html.count('data-max-drawdown=""') == 3
    assert html.count("<dt>区间最大回撤</dt><dd>待核验</dd>") == 3
    assert html.count('data-phase="simulated"') == 0


def test_simulated_observation_count_uses_whole_account_when_chart_window_changes(tmp_path, monkeypatch):
    # Exercise a full year under a single execution policy.
    from investment_assistant import offline_settlement
    monkeypatch.setattr(offline_settlement, "FIRST_SESSION", "2027-03-01")
    from investment_assistant.presentation import render_product
    from investment_assistant.tracking import advance_tracking, initialize_tracking

    db = tmp_path / "long-observation.sqlite"
    initialize(db)
    init = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), init)
    first = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    advance_tracking(db, TrackingSource(first), first, clock=lambda: first)
    later = datetime(2027, 2, 4, 0, 30, tzinfo=UTC)
    class YearSource(TrackingSource):
        def fetch(self, start, end):
            from investment_assistant.market_clock import calendar
            snapshot = super().fetch(start, end)
            snapshot["dff"]["observations"] = [
                {"date": day.date().isoformat(), "value": 3.65}
                for day in calendar("US").sessions_in_range("2026-01-26", end)
            ]
            return snapshot

    assert advance_tracking(db, YearSource(later), later, clock=lambda: later)["status"] == "complete"
    product = read_product(db, later)
    # Feb2 2026 through Feb3 2027 contains 253 NYSE sessions. A one-year
    # display excludes the first, but the account's accumulated count is253.
    assert "当前累计 253 个交易日" in render_product(product, window="year")
    assert "当前累计 253 个交易日" in render_product(product, window="all")


def test_short_history_preserves_dates_with_window_specific_values(tmp_path):
    from investment_assistant.presentation import render_product
    from investment_assistant.tracking import initialize_tracking

    db = tmp_path / "short-history.sqlite"
    initialize(db)
    now = datetime(2026, 1, 31, 12, tzinfo=UTC)
    initialize_tracking(db, seed_at(), now)
    product = read_product(db, now)
    summaries = []
    import re
    for window in ("year", "all"):
        html = render_product(product, window=window, friction="0.001")
        assert "历史不足一年，两个范围日期相同" in html
        assert "2026-01-30 — 2026-01-30 · 1 个交易日" in html
        summaries.append(re.findall(r'data-result-strategy="[^"]+" data-nav="[^"]*" data-return="[^"]*" data-max-drawdown="[^"]*"', html))
    assert summaries[0] and summaries[1]
    assert all('data-nav="100.0" data-return="0.0" data-max-drawdown="0.0"' in card for card in summaries[0])
    assert 'data-nav="95.0"' in summaries[1][1]
    unavailable = render_product(product, friction="0.2")
    assert "该费用方案未计算，暂不可用" in unavailable
    assert "未计算费用</option>" in unavailable
    assert 'data-nav="' not in unavailable


def test_pending_cash_retries_are_bounded_per_target_and_mode(tmp_path):
    from investment_assistant.tracking import CASH_RATE_WAIT, _tracking_wait

    db = tmp_path / "cash.sqlite"
    initialize(db, symbol="159361")
    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    from investment_assistant.storage import connection
    with connection(db) as conn:
        conn.execute("CREATE TABLE tracking_source_waits(run_id TEXT PRIMARY KEY, retry_at TEXT)")
        for n in range(3):
            conn.execute("""INSERT INTO runs(id,target,mode,started_at,status,reason)
                VALUES(?, '2026-12-11','tracking-close',?,'deferred',?)""", (str(n), now.isoformat(), CASH_RATE_WAIT))
            conn.execute("INSERT INTO tracking_source_waits VALUES(?,?)", (str(n), now.isoformat()))
        assert _tracking_wait(conn, "159361", "2026-12-11", "tracking-close", False, now)["attempts"] == 3
        assert _tracking_wait(conn, "159361", "2026-12-14", "tracking-close", False, now) is None

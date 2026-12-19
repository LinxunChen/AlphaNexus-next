"""Offline checks for the published single-user installation."""

import hashlib
import json
import runpy
from datetime import UTC, datetime

import pytest

from investment_assistant import personal_install as app
from investment_assistant import score_history, tracking
from investment_assistant.storage import connection, initialize

SETUP = runpy.run_path(str(app.ROOT / "scripts/setup_local.py"))


def test_fresh_ledger_requires_own_evidence(tmp_path, monkeypatch):
    if not (app.METHODS / "index.json").is_file():
        pytest.skip("仅在分发源码中有方法摘要")
    current = app.METHODS.parent / "factor-library/versions.json"
    if current.exists() and app.sha(current) != json.loads((app.METHODS / "index.json").read_bytes())["catalog"]:
        pytest.skip("本机保有独立的历史目录，新装用例在空白检出上运行")
    data = tmp_path / "data"
    for key, path in (
        ("DATA", data),
        ("PRIMARY", data / "runtime.sqlite"),
        ("LOCAL", data / "personal"),
        ("BUNDLE", data / "personal/qqqm"),
    ):
        monkeypatch.setattr(app, key, path)
    from investment_assistant import brkb_calibrated_model as brk

    monkeypatch.setattr(brk, "BUNDLE", data / "local-artifacts/parameters")
    monkeypatch.setattr(brk, "SOURCE_BUNDLE", data / "local-artifacts/filings")
    assets = tmp_path / "research/assets"
    assets.mkdir(parents=True)
    (assets / "index.json").write_bytes((app.ROOT / "research/assets/index.json").read_bytes())
    # Source files stay in the checkout. Redirect only the personal research directory.
    original = app.empty_research

    def create_research():
        with monkeypatch.context() as patch:
            patch.setattr(app, "ROOT", tmp_path)
            original()

    monkeypatch.setattr(app, "empty_research", create_research)
    app.create()
    from unittest.mock import patch

    from investment_assistant import gold_dollar_basket_ecb as fx
    from investment_assistant import gold_treasury_capture as treasury

    morning = datetime.fromisoformat("2027-04-12T08:30:00+08:00")
    with patch("subprocess.Popen") as start:
        assert fx.start_if_due(app.PRIMARY, morning) == "started"
        assert treasury.start_if_due(app.PRIMARY, morning) == "started"
        assert start.call_count == 2
    assert not list((fx.default_store(app.PRIMARY) / "receipts").iterdir())
    results = SETUP["verify_install"]()
    assert set(results) == app.SYMBOLS and all(v["scores"] == 0 for v in results.values())
    assert set(app.start_accounts(app.PRIMARY, datetime.now(UTC)).values()) == {"waiting_for_admitted_score"}
    before = app.sha(data / "runtime-settings.json")
    with pytest.raises(ValueError, match="拒绝覆盖"):
        app.create()
    assert app.sha(data / "runtime-settings.json") == before
    path = app.BUNDLE / "admission.json"
    path.write_text("{}")
    with pytest.raises(ValueError):
        app.admission(path)


@pytest.mark.parametrize("symbol", sorted(app.SYMBOLS))
def test_no_earlier_scores_or_trades(tmp_path, symbol):
    db = tmp_path / "test.sqlite"
    initialize(db, symbol=symbol)
    now = datetime(2026, 12, 19, tzinfo=UTC)
    method = dict(symbol=symbol, model_version="fixture", model_definition_id="controlled")
    seed = app.account_seed(method, "2026-12-17", 20, "example")
    assert app.initialize_accounts(db, seed, now)["status"] == "initialized"
    with connection(db, readonly=True) as conn:
        result = tracking.read_tracking(conn)
        assert len(result["accounts"]) == 9
        assert result["executions"] == result["decisions"] == []
        for row in result["accounts"]:
            point = row["payload"]
            assert point["cash"] + 20 * point["shares"] == 100 and point["trades"] == []
        meta = result["versions"][0]["payload"]
        archive = json.loads(conn.execute("SELECT payload FROM score_history_archives").fetchone()[0])
        assert archive["seed_identity"] == meta["seed_identity"] and archive["points"] == []
    assert score_history.initialize_history(db, now)["status"] in {"not_required", "already_initialized"}


def test_reconstructed_inputs_are_checked(monkeypatch):
    from investment_assistant import a500_pb_cycle_sources as pb
    from investment_assistant import dividend_quality_model as div
    from investment_assistant import market_clock

    monkeypatch.setattr(market_clock, "sessions", lambda *_: ["2026-10-21"])
    monkeypatch.setattr(pb, "SEED_HASH", hashlib.sha256(b"date,pb.mcw\n2026-10-21,1.5\n").hexdigest())
    assert SETUP["encode_pb"]({"2026-10-21": 1.5})
    with pytest.raises(ValueError):
        SETUP["encode_pb"]({"2026-10-21": 1.4})
    with pytest.raises(ValueError):
        SETUP["encode_pb"]({})
    calendar = dict(
        columns=["tradeDate", "close"],
        index_subject="example",
        index_start="2026-10-21",
        release_events=[],
        sources={},
        schema_version=1,
    )
    row = dict(tradeDate="20261021", close=5)
    expected = dict(
        schema_version=1,
        index_subject="example",
        index_start="2026-10-21",
        index_rows=[row],
        release_events=[],
        sources={},
    )
    compressed = (json.dumps(expected, separators=(",", ":")) + "\n").encode()
    monkeypatch.setattr(div, "PREFIX_SHA256", hashlib.sha256(compressed).hexdigest())
    assert SETUP["encode_index"](calendar, [row]) == compressed
    with pytest.raises(ValueError):
        SETUP["encode_index"](calendar, [dict(row, close=4)])


def test_existing_config_and_links_are_not_replaced(tmp_path):
    path = tmp_path / "existing"
    path.write_bytes(b"keep")
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(ValueError):
        app.write_new(link, {})
    with pytest.raises(FileExistsError):
        app.write_new(path, {})
    assert path.read_bytes() == b"keep"

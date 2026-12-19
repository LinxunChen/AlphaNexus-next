import hashlib
import json

import pytest

from investment_assistant.dividend_index import DividendIndex
from investment_assistant.pipeline import digest
from investment_assistant.source_errors import SourceReadError

DAYS = ["2026-11-25", "2026-11-26", "2026-11-27"]
TARGET = DAYS[-1]
PREFIX = {DAYS[0]: 61}


def packet(hour, value):
    stamp = f"{TARGET}T{hour}:00+08:00"
    official = dict(index_code=DividendIndex.code, target=TARGET, start=DAYS[-2], collected_at=stamp)
    if value is None:
        official["failure"] = dict(classification="transport")
    else:
        official["response"] = dict(
            code=200,
            success=True,
            data=[
                dict(indexCode=DividendIndex.code, tradeDate=day.replace("-", ""), close=close)
                for day, close in [(DAYS[-2], 62), (TARGET, value)]
            ],
        )
    return dict(
        target=TARGET,
        collected_at=stamp,
        official_index=official,
        index=[dict(stockCode="932315", date=d, r_cp=v) for d, v in zip(DAYS, [61, 62, None], strict=True)],
    )


def save(cache, macro):
    path = cache / ("macro-" + digest(macro) + ".json")
    path.write_text(json.dumps(macro))
    return dict(path=str(path), kind="dividend_macro_v1", sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def test_same_day_bound_to_prior_raw_and_reconciled(monkeypatch, tmp_path):
    monkeypatch.setattr(DividendIndex, "configured_caches", {tmp_path})
    ref = save(tmp_path, packet("18:00", 63))
    save(tmp_path, packet("22:00", 64))
    current = packet("20:00", None)
    current["earlier_official_receipts"] = DividendIndex.same_day_receipts(tmp_path, TARGET, current["collected_at"])
    assert current["earlier_official_receipts"] == [ref]
    values, proof = DividendIndex.resolve(current, DAYS, PREFIX, {})
    assert values[TARGET] == 63
    assert proof["status"] == "retained_official" and proof["csindex"] == "unavailable"
    assert proof["retained_official"]["unit"] == "points" and proof["retained_official"]["capture"] == ref
    assert TARGET in proof["lixinger_dates_pending"] and TARGET in proof["csindex_dates_pending"]
    latest = packet("21:00", 63)
    latest["index"][-1]["r_cp"] = 63
    latest["earlier_official_receipts"] = [ref]
    assert DividendIndex.resolve(latest, DAYS, PREFIX, values)[1]["status"] == "matched"
    latest["index"][-1]["r_cp"] = 64
    with pytest.raises(SourceReadError, match="不一致"):
        DividendIndex.resolve(latest, DAYS, PREFIX, values)


def test_no_future_no_unanchored_no_tampered_no_dispute(monkeypatch, tmp_path):
    monkeypatch.setattr(DividendIndex, "configured_caches", {tmp_path})
    prior = packet("18:00", 63)
    ref = save(tmp_path, prior)
    with pytest.raises(ValueError, match="时间"):
        DividendIndex.checked_point(ref, DAYS, PREFIX, packet("17:00", None)["collected_at"])
    prior["official_index"]["response"]["data"].pop(0)
    unanchored = save(tmp_path, prior)
    with pytest.raises(ValueError, match="历史重叠"):
        DividendIndex.checked_point(unanchored, DAYS, PREFIX, packet("20:00", None)["collected_at"])
    with pytest.raises(ValueError, match="丢失或变化"):
        DividendIndex.checked_point({**ref, "sha256": "0" * 64}, DAYS, PREFIX, packet("20:00", None)["collected_at"])
    now = packet("20:00", None)
    now["earlier_official_receipts"] = [ref]
    now["official_index"]["disputed_dates"] = [TARGET]
    with pytest.raises(SourceReadError, match="争议"):
        DividendIndex.resolve(now, DAYS, PREFIX, {})


def test_later_revision_of_prior_overlap_is_not_covered(tmp_path, monkeypatch):
    monkeypatch.setattr(DividendIndex, "configured_caches", {tmp_path})
    ref = save(tmp_path, packet("18:00", 63))
    now = packet("20:00", None)
    now["earlier_official_receipts"] = [ref]
    now["index"][1]["r_cp"] = 62.1
    with pytest.raises(SourceReadError) as conflict:
        DividendIndex.resolve(now, DAYS, PREFIX, {})
    assert conflict.value.evidence["conflicts"][DAYS[1]]["earlier_official"] == 62


def test_unanchored_prior_cannot_block_better_live_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(DividendIndex, "configured_caches", {tmp_path})
    earlier = packet("18:00", 900)
    earlier["official_index"]["response"]["data"].pop(0)
    ref = save(tmp_path, earlier)
    current = packet("20:00", 63)
    current["earlier_official_receipts"] = [ref]
    assert DividendIndex.resolve(current, DAYS, PREFIX, {})[0][TARGET] == 63
    missing = packet("21:00", None)
    missing["earlier_official_receipts"] = [ref]
    with pytest.raises(SourceReadError, match="必需数据缺失"):
        DividendIndex.resolve(missing, DAYS, PREFIX, {})


@pytest.mark.parametrize("case", ["confirmed", "missing", "disagree", "prior", "target", "tampered"])
def test_bad_range_requires_new_independent_confirmation(monkeypatch, tmp_path, case):
    monkeypatch.setattr(DividendIndex, "configured_caches", {tmp_path})
    old = packet("18:00", 63)
    old["official_index"]["response"]["data"][0]["close"] = 63
    current = packet("19:00", 63)
    ref = save(tmp_path, old)
    current["earlier_official_receipts"] = [ref]
    if case == "confirmed":
        current["index"][-1]["r_cp"] = 63
        values, proof = DividendIndex.resolve(current, DAYS, PREFIX, {DAYS[-2]: 62})
        assert values[TARGET] == 63 and proof["status"] == "matched"
        assert "retained_official" not in proof
        return
    if case == "tampered":
        ref["sha256"] = "0" * 64
        with pytest.raises(ValueError, match="丢失或变化"):
            DividendIndex.resolve(current, DAYS, PREFIX, {})
        return
    if case == "missing":
        current["official_index"]["response"]["data"].pop(0)
    if case == "disagree":
        current["official_index"]["response"]["data"][0]["close"] = 63
    if case == "target":
        old["index"][-1]["r_cp"] = 64
        current["earlier_official_receipts"] = [save(tmp_path, old)]
    with pytest.raises(SourceReadError, match="不一致"):
        DividendIndex.resolve(current, DAYS, PREFIX, {DAYS[-2]: 60} if case == "prior" else {})

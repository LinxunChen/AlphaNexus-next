from datetime import date

import pytest

from investment_assistant.gold_dollar_basket_ecb import previous_target
from investment_assistant.gold_pit_features import PublishedRates, feature_inputs, rate_rule, window_start

DAY = "2026-11-06"
AT = DAY + "T17:00:00+08:00"
EARLY = DAY + "T14:00:00+08:00"
LATE = DAY + "T17:05:00+08:00"
GRANT = dict(
    asset="518850",
    use="量化评分",
    field="DFII10",
    source="fred",
    unit="%",
    availability_policy=dict(lag_sessions=2, max_staleness=5, market="CN", age_unit="sessions"),
)


def receipt(obs, value, t, **kwargs):
    row = dict(
        observation_date=obs,
        value=value,
        first_available_at=t,
        availability_basis="packet",
        received_at=t,
        visible_at=t,
    )
    return dict(row, **kwargs)


def rates(*rows, frozen=None):
    return PublishedRates(rate_rule(GRANT), rows, frozen_at=frozen)


def test_late_arrival_and_real_time_research_use_one_clock():
    a = receipt("2026-11-03", 2.65, EARLY)
    b = receipt("2026-11-04", 2.64, DAY + "T16:15:45+08:00")
    c = receipt("2026-11-05", 2.58, LATE)
    for frozen in (None, "2026-12-15T15:00:00+08:00"):
        feed = rates(a, b, c, frozen=frozen)
        assert feed.select(DAY, AT)["value"] == 2.64
        assert feed.select(DAY, LATE)["value"] == 2.58
    with pytest.raises(ValueError):
        rates(a).select(DAY, DAY + "T19:31:00+08:00")
    assert GRANT["availability_policy"]["lag_sessions"] == 2


def test_research_can_revise_an_existing_period_but_cannot_invent_one():
    first = receipt("2026-11-04", 2.64, EARLY)
    revised = receipt("2026-11-04", 2.70, LATE, first_available_at=EARLY)
    future = receipt("2026-11-05", 2.80, LATE)
    assert rates(first, revised, future).select(DAY, AT)["value"] == 2.64
    assert rates(first, revised, future, frozen=LATE).select(DAY, AT)["value"] == 2.70
    with pytest.raises(ValueError):
        rates(first, dict(first, value=0.0)).select(DAY, AT)


@pytest.mark.parametrize(
    "invalid",
    [
        dict(value=None),
        dict(value=float("nan")),
        dict(withdrawn=True),
        dict(unit="bps"),
        dict(asset="QQQM"),
        dict(availability_basis=""),
        dict(observation_date=DAY),
    ],
)
def test_do_not_fall_back_after_bad_input(invalid):
    with pytest.raises(ValueError):
        rates(receipt("2026-11-03", 2.65, EARLY), dict(receipt("2026-11-04", 2.64, EARLY), **invalid)).select(DAY, AT)


def test_unsupported_or_stale():
    with pytest.raises(ValueError):
        rate_rule(dict(GRANT, use="AI评分"))
    with pytest.raises(ValueError):
        rates(receipt("2026-10-20", 2.65, EARLY)).select(DAY, AT)


def test_both_endpoints_and_separate_fx_cutoff():
    start = window_start(DAY)
    start_at = start + "T17:00:00+08:00"
    prior = previous_target(date.fromisoformat(start)).isoformat()
    before = previous_target(date.fromisoformat(prior)).isoformat()
    history = rates(receipt(before, 2.1, start_at), receipt(prior, 2.3, start + "T18:30:00+08:00"))
    now = rates(receipt("2026-11-04", 2.64, EARLY))
    fx = dict(
        target=DAY, reference_cn_session=start, latest="2026-11-05", lookback=prior, value=0.02, available_at=EARLY
    )
    args = (DAY, AT, now, start, start_at, history)
    edition = receipt(before, 2.2, EARLY)
    out = feature_inputs(*args, fx, prior_edition=edition)
    assert out["DFII10_chg60"]["previous_date"] == before
    assert out["DFII10_chg60"]["value"] == pytest.approx(0.44)
    for wrong in (dict(edition, observation_date=prior), dict(edition, visible_at=LATE), dict(edition, withdrawn=True)):
        with pytest.raises(ValueError):
            feature_inputs(*args, fx, prior_edition=wrong)
    with pytest.raises(ValueError):
        feature_inputs(*args, dict(fx, available_at=AT))
    with pytest.raises(ValueError):
        feature_inputs(DAY, AT, now, prior, start_at, history, fx)


def test_china_holiday_does_not_buy_an_extra_day_of_carry():
    # 7 domestic sessions between Oct 7 (holiday) and Oct 16 inclusive, 8 by Oct 19.
    feed = rates(receipt("2026-10-07", 2.4, "2026-10-09T07:00:00+08:00"))
    assert feed.select("2026-10-16", "2026-10-16T17:00:00+08:00")["value"] == 2.4
    with pytest.raises(ValueError):
        feed.select("2026-10-19", "2026-10-19T17:00:00+08:00")

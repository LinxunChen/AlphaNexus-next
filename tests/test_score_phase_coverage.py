from copy import deepcopy

import pytest

from investment_assistant.score_phase_coverage import cohort, validate


def test_short_native_month_has_explicit_absence_without_shift():
    result = cohort("CN", "2025-01-02", "2026-09-30", "day15")
    assert {"month": "2026-02", "reason": "signal_ordinal_absent"} in result["calendar_absences"]
    assert {"month": "2025-02", "reason": "exit_ordinal_absent", "exit_month": "2026-02"} in result["calendar_absences"]
    assert all(not x["signal_date"].startswith("2025-02") for x in result["rows"])


def test_dropped_or_shifted_mature_outcome_is_not_a_pass():
    result = cohort("US", "2015-01-02", "2022-12-30", "month_end")
    d = dict(
        market="US",
        daily_start="2015-01-02",
        daily_end="2022-12-30",
        evaluation_cutoff="2022-12-31",
        evaluation_signal_dates=[x["signal_date"] for x in result["rows"]],
    )
    assert validate(d, result["rows"], "month_end")["status"] == "passed"
    altered = deepcopy(result["rows"])
    altered[0]["entry_date"] = altered[0]["signal_date"]
    with pytest.raises(ValueError, match="no dropped or shifted"):
        validate(d, altered, "month_end")
    with pytest.raises(ValueError, match="no dropped or shifted"):
        validate(d, result["rows"][1:], "month_end")

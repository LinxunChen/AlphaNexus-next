# ruff: noqa: E402
# Standalone research entrypoints bootstrap the repository and common research modules.
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "research/score-framework/common"), str(Path(__file__).parent)]
from models import path, pool
from score_quality import audit

from investment_assistant.market_clock import sessions


def test_constant_five_cannot_fake_discrimination():
    d = sessions("2025-01-01", "2025-12-31", "CN")
    r = audit(pd.Series(5.0, index=d), "CN")
    assert r["full"]["fraction_le1_lower_bound"] == 1
    assert r["full"]["checks"]["central_range"] is False and r["status"] == "failed"


def test_missing_day_retained_in_denominator_and_no_cross_gap_move():
    d = sessions("2025-01-01", "2025-12-31", "CN")
    s = pd.Series(5 + 2.2 * np.sin(np.arange(len(d)) / 20), index=d)
    s.iloc[40] = np.nan
    r = audit(s, "CN")
    assert r["full"]["unknown_pairs"] == 2 and r["input_complete"] is False
    assert r["full"]["pairs"] == len(d) - 1 and r["status"] == "unverified"


def test_all_maps_causal_prefix_and_values_valid():
    d = pd.bdate_range("2023-01-01", periods=400)
    from investment_assistant.x0599_model import COEFFICIENTS

    frame = pd.DataFrame({k: 5 + 4 * np.sin(np.arange(400) / 17 + j) for j, k in enumerate(COEFFICIENTS)}, index=d)
    for m in pool():
        a = path(frame, m)
        b = path(frame.iloc[:333], m)
        np.testing.assert_allclose(a.iloc[:333], b, equal_nan=True, atol=1e-12)
        assert a.dropna().between(0, 10).all()
        if m["kind"] in ("slew", "tanh_slew"):
            assert a.diff().abs().max() <= m["step"] + 1e-12


def test_soft_map_does_not_merely_relabel_a_clipped_zero():
    from investment_assistant.x0599_model import COEFFICIENTS

    f = pd.DataFrame({k: [2.0, 3.0] for k in COEFFICIENTS}, index=pd.bdate_range("2025-01-01", periods=2))
    assert (path(f, {"kind": "identity"}) == 0).all()
    s = path(f, {"kind": "tanh", "scale": 10})
    assert 0 < s.iloc[0] < s.iloc[1] < 5


def test_short_complete_input_is_not_mislabeled_as_a_data_gap():
    d = sessions("2026-01-01", "2026-09-30", "CN")
    s = pd.Series(5 + 2.5 * np.sin(np.arange(len(d)) / 20), index=d)
    r = audit(s, "CN")
    assert r["input_complete"] is True and r["qualification_complete"] is False
    assert r["status"] == "unverified"

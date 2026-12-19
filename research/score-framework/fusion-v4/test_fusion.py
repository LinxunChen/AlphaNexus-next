# ruff: noqa: E402
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import models
import numpy as np
import pandas as pd
import run


def frame():
    return pd.DataFrame(
        {k: 5 + 4 * np.sin(np.arange(400) / 17 + j) for j, k in enumerate(models.COEFFICIENTS)},
        index=pd.bdate_range("2023-01-01", periods=400),
    )


def test_all_structures_causal_bounded_and_missing_not_silently_skipped():
    f = frame()
    for m in models.pool():
        a = models.path(f, m)
        b = models.path(f.iloc[:333], m)
        np.testing.assert_allclose(a.iloc[:333], b, atol=1e-12)
        assert a.between(0, 10).all()
        bad = f.copy()
        bad.loc[bad.index[200], next(iter(models.coefficients(m)))] = np.nan
        assert np.isnan(models.path(bad, m).iloc[200])


def test_fixed_total_maps_monotone_and_preserve_clipped_ties():
    f = frame()
    r = models.raw(f, models.COEFFICIENTS)
    for m in models.pool():
        if m["kind"] != "total_map":
            continue
        x = r.clip(0, 10) if m["source"] == "clipped" else r
        y = models.path(f, m)
        table = pd.DataFrame({"x": x, "y": y}).sort_values("x")
        assert (table.y.diff().dropna() >= -1e-12).all()
        assert table.groupby("x").y.nunique().max() == 1
        unique = table.drop_duplicates("x")
        assert (unique.y.diff().dropna() > 0).all()


def test_t0619_original_formula_exact():
    f = frame()
    m = {"kind": "t0619"}
    expected = (5 + sum(w * (f[k] - 5) for k, w in models.T.items())).clip(0, 10)
    np.testing.assert_array_equal(models.path(f, m), expected)
    assert len(models.coefficients(m)) == 4


def test_parent_A_B_deletions_joint_control():
    f = frame()
    for m in models.pool():
        if not m["id"].startswith("HY"):
            continue
        np.testing.assert_allclose(models.path(f, {**m, "disable_both": True}), models.old.path(f, models.v19.SQ))
        paths = models.ablation_paths(f, m)
        assert "remove_A" in paths and "remove_B" in paths and "remove_A_and_B" in paths
        assert "drop_technical_and_fast" in paths


def test_native_scoped_inputs_complete_and_current_parents_unchanged():
    _, data = run.read_frozen(run.SOURCE)
    for i, f in data.values():
        scoped = f.loc[str(i.decision_dates[0]) : str(i.dates[-1]), list(models.COEFFICIENTS)]
        assert scoped.notna().all().all()
        for name, m in [("SR008", models.A), ("SR024", models.B)]:
            np.testing.assert_allclose(
                models.path(f, {"id": name, **m}).loc[scoped.index], models.v19.path(f, m).loc[scoped.index], atol=1e-12
            )

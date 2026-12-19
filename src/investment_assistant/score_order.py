"""Exact whole-period order/tie and same-origin G preservation proofs."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from .forecast_research import groups
from .score_meaning_v2 import _frame, digest


def review(reference, daily, outcomes, *, numeric_policy=None):
    contract = Path(__file__).resolve().parents[2]/"research/contracts/score-meaning-v4.json"
    tolerance = json.loads(contract.read_text())["G_invariance_tolerance"]
    before = _frame(reference, ["value"], date="date")
    after = _frame(daily, ["score"], date="date")
    if before.date.tolist() != after.date.tolist():
        raise ValueError("strict order requires identical full native daily dates")
    source, target = before.value, after.score
    equal = bool(source.rank(method="average").equals(target.rank(method="average")))
    ordered = pd.DataFrame(dict(date=before.date, before=source, after=target)).sort_values(["before", "date"])
    same = ordered.before.diff().eq(0)
    bad_tie = same & ordered.after.diff().ne(0)
    bad_order = ~same & ordered.after.diff().le(0)
    numerical_ok = False
    merged_groups = []
    if numeric_policy is not None:
        max_ulps = numeric_policy["maximum_merge_ulps"]
        if type(max_ulps) is not int or not 0 <= max_ulps <= 4:
            raise ValueError("bounded machine precision policy required")
        # Check the entire target tie group, not adjacent pairs (which could chain).
        numerical_ok = not bool(bad_tie.any() or ordered.after.diff().lt(0).any())
        for value, part in ordered.groupby("after", sort=False):
            lo, hi = float(part.before.min()), float(part.before.max())
            if hi > lo:
                ulp = max(abs(float(np.spacing(lo))), abs(float(np.spacing(hi))))
                permitted = hi - lo <= max_ulps * ulp
                numerical_ok &= permitted
                merged_groups.append(dict(after=float(value), source_min=lo, source_max=hi,
                                          span_ulps=(hi-lo)/ulp, permitted=bool(permitted), n=len(part)))
    examples = ordered.loc[bad_tie | bad_order].head(5).to_dict("records")
    frame = _frame(outcomes, ["score", "simple_excess", "log_return", "drawdown"])
    aligned = before.set_index("date").value.reindex(frame.signal_date)
    if aligned.isna().any():
        raise ValueError("all registered outcome origins must exist in the reference")
    actual = after.set_index("date").score.reindex(frame.signal_date)
    if not np.array_equal(actual.to_numpy(), frame.score.to_numpy()):
        raise ValueError("outcome scores differ from the complete daily candidate")
    a, b = groups(aligned.reset_index(drop=True)), groups(frame.score.reset_index(drop=True))
    means = {}
    for name, grouping in [("before", a), ("after", b)]:
        high = frame.loc[np.asarray(grouping) == "high", "simple_excess"]
        means[name] = float(high.mean()-frame.simple_excess.mean()) if len(high) else None
    membership_equal = np.array_equal(a, b)
    deletions = []
    # Keep original v6 groups after deletion; additionally verify re-ranking
    # each subset so no machine tie can hide a boundary shift under reuse.
    masks = [("entry:"+year, frame.entry_date.str[:4].eq(year))
             for year in sorted(frame.entry_date.str[:4].unique())]
    masks += [("holding:"+str(year), (frame.entry_date <= f"{year}-12-31") & (frame.exit_date >= f"{year}-01-01"))
              for year in range(int(frame.entry_date.min()[:4]), int(frame.exit_date.max()[:4])+1)]
    for name, removed in masks:
        keep = ~removed.to_numpy()
        if not keep.any():
            deletions.append(dict(test=name, n=0, memberships_equal=True, G_difference=None))
            continue
        ga = groups(pd.Series(aligned.to_numpy()[keep]))
        gb = groups(pd.Series(frame.score.to_numpy()[keep]))
        exact = bool(np.array_equal(ga, gb))
        subset = frame.loc[keep, "simple_excess"].to_numpy()
        ha, hb = np.asarray(ga) == "high", np.asarray(gb) == "high"
        delta = float(subset[hb].mean()-subset[ha].mean()) if ha.any() and hb.any() else None
        deletions.append(dict(test=name, n=int(keep.sum()), memberships_equal=exact, G_difference=delta))
    deletion_equal = all(x["memberships_equal"] and (x["G_difference"] is None or abs(x["G_difference"]) <= tolerance)
                         for x in deletions)
    accepted = equal or (numerical_ok and deletion_equal)
    before_mean, after_mean = means["before"], means["after"]
    difference = None if before_mean is None or after_mean is None else after_mean-before_mean
    g_status = "insufficient" if difference is None else "passed" if membership_equal and abs(difference) <= tolerance else "not_passed"
    return dict(status="passed" if accepted and g_status == "passed" else "not_passed", daily_order_and_ties_equal=equal,
                numeric_order_accepted=bool(accepted), numeric_policy=numeric_policy,
                rounding_merge_groups=merged_groups, deletion_checks=deletions,
                daily_n=len(before), outcome_n=len(frame), unique_reference_values=int(source.nunique()),
                tie_split_adjacencies=int(bad_tie.sum()), reversed_or_merged_adjacencies=int(bad_order.sum()),
                counterexamples=examples, outcome_memberships_equal=bool(membership_equal), G=means, G_difference=difference,
                G_status=g_status, arithmetic_tolerance=tolerance,
                reference_sha256=digest(before.to_dict("records")), candidate_sha256=digest(after.to_dict("records")),
                same_group_risks_and_registered_deletions_preserved=bool(accepted and membership_equal and deletion_equal),
                reusable_scope="same dates, outcomes, groups and registered deletions only; no account or independence qualification")

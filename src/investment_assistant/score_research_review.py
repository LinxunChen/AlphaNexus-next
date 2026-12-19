"""Bounded shared review with exact cohort/rank/support evidence reuse."""

from copy import deepcopy

import pandas as pd

from . import forecast_opportunity as opportunity
from .score_meaning_v2 import digest, rank_reuse


class CohortReviewer:
    def __init__(self, support, standard, *, deletion_budget):
        self.support = deepcopy(support)
        self.standard = deepcopy(standard)
        self.deletion_budget = deletion_budget
        self.deletions = 0
        self.computations = 0
        self.reuses = 0
        self._cache = {}
        self._pairs = {}

    def _identity(self, frame):
        fields = ["signal_date", "entry_date", "exit_date", "simple_excess", "log_return", "log_excess", "drawdown", "horizon"]
        return digest(frame[fields].to_dict("records"))

    def _support(self, frame):
        return digest(dict(n=frame.training_n.tolist(), applicable=frame.training_applicable.tolist()))

    def _count(self, number):
        self.deletions += number
        if self.deletions > self.deletion_budget:
            raise ValueError("shared review deletion budget exceeded")

    def evaluate(self, frame, *, candidate, clock, scope):
        frame = opportunity.simple_outcomes(frame).sort_values("signal_date").reset_index(drop=True)
        horizon = int(frame.horizon.iloc[0])
        key = (clock, scope, self._identity(frame), self._support(frame), digest(frame.prediction.rank(method="average").tolist()))
        reuse = None
        if key in self._cache:
            previous, full, stress = self._cache[key]
            reuse = rank_reuse(previous, frame)
            if reuse["status"] != "passed":
                raise ValueError("rank evidence cannot be reused")
            grouped = frame.copy()
            grouped["group"] = previous.group.to_numpy()
            self.reuses += 1
        else:
            full, grouped = opportunity.screen(frame, self.support, self.standard, opportunity.ORDINAL_TARGET)
            stress = opportunity._stress(grouped, self.support, self.standard["opportunity_review"]) if horizon == 12 else None
            self._count(len(full["leave_entry_year"])+(len(stress["tests"]) if stress else 0))
            self._cache[key] = (grouped.copy(), full, stress)
            self.computations += 1
        return dict(candidate_id=candidate, clock=clock, scope=scope, summary=full, stress=stress,
                    status=full["status"], robustness_status=stress["robustness_status"] if stress else None,
                    rows=grouped.to_dict("records"), reuse=reuse)

    def compare(self, actual, reference, *, tolerance):
        if actual["clock"] != reference["clock"] or actual["scope"] != reference["scope"]:
            raise ValueError("paired review clock and scope must match")
        a, b = pd.DataFrame(actual["rows"]), pd.DataFrame(reference["rows"])
        if self._identity(a) != self._identity(b):
            raise ValueError("paired review requires identical outcomes and holding dates")
        key = (actual["clock"], actual["scope"], self._identity(a), self._support(a), self._support(b),
               digest(a.prediction.rank(method="average").tolist()), digest(b.prediction.rank(method="average").tolist()), tolerance)
        if key in self._pairs:
            prior_a, prior_b, result = self._pairs[key]
            proofs = [rank_reuse(prior_a, a), rank_reuse(prior_b, b)]
            if any(p["status"] != "passed" for p in proofs):
                raise ValueError("paired evidence cannot be reused")
            return dict(result, candidate_id=actual["candidate_id"], reference_id=reference["candidate_id"], reuse=proofs)
        result = opportunity.compare(actual, reference, self.support, dict(G_tolerance=tolerance), self.standard["opportunity_review"])
        self._count(len(result["tests"]))
        self._pairs[key] = (a.copy(), b.copy(), result)
        return result


def nondegrading(pair, tolerance):
    return bool(pair["full"]["coverage_equal"] and pair["full"]["G_gain"] is not None
                and pair["full"]["G_gain"] >= -tolerance and pair["risk_conclusion"] == "passed"
                and all(t["supported"] and t["G_gain"] is not None and t["G_gain"] >= -tolerance for t in pair["tests"]))

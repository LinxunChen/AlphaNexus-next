"""Noncausal fixed-band feasibility screening; never a scoring or release API.

The distribution envelope is necessary, not sufficient. Economic prefix sums
are an optimistic arithmetic filter; selected witnesses need shared scalar review.
"""

import json
from pathlib import Path

import numpy as np

from . import fixed_score_shape, score_distribution
from .score_acceptance_policy import for_role
from .score_meaning_v2 import _frame

ROOT = Path(__file__).resolve().parents[2]
FLAGS = ('support', 'neutrality', 'year_sensitivity', 'band_order', 'high_risk')


def _prefix(index, weights, size):
    return np.r_[0., np.cumsum(np.bincount(index, weights=weights, minlength=size))]


def _mean(total, count):
    return np.divide(total, count, out=np.full(np.shape(total), np.inf, dtype=float), where=np.asarray(count) > 0)


class CasePrefix:
    """Same immutable origins and year deletions as shared score-meaning review."""

    def __init__(self, rows, unique, role="primary"):
        self.frame = f = _frame(rows, ['raw_signal', 'simple_excess', 'log_return', 'drawdown'])
        if not f.drawdown.between(-1, 0).all() or not f.horizon.eq(12).all():
            raise ValueError('one-year ordinary outcomes and negative drawdowns required')
        if not ((f.signal_date < f.entry_date) & (f.entry_date < f.exit_date)).all():
            raise ValueError('invalid holding dates')
        index = np.searchsorted(unique, f.raw_signal.to_numpy())
        if (index >= len(unique)).any() or not np.array_equal(unique[index], f.raw_signal.to_numpy()):
            raise ValueError('outcome raw signals must exist in the daily universe')
        self.index, self.size = index, len(unique)
        self.n = _prefix(index, np.ones(len(f)), self.size)
        self.y = _prefix(index, f.simple_excess.to_numpy(), self.size)
        self.all_mean = float(f.simple_excess.mean())
        self.years = np.array([_prefix(index, f.entry_date.str[:4].eq(year).to_numpy(), self.size)
                               for year in sorted(f.entry_date.str[:4].unique())])
        self.deletions = []
        masks = [('entry:'+year, f.entry_date.str[:4].eq(year)) for year in sorted(f.entry_date.str[:4].unique())]
        masks += [('holding:'+str(year), (f.entry_date <= f'{year}-12-31') & (f.exit_date >= f'{year}-01-01'))
                  for year in range(int(f.entry_date.min()[:4]), int(f.exit_date.max()[:4])+1)]
        for name, removed in masks:
            keep = ~removed.to_numpy()
            self.deletions.append((name, _prefix(index, keep, self.size),
                _prefix(index, f.simple_excess.to_numpy()*keep, self.size), float(f.loc[keep].simple_excess.mean()) if keep.any() else 0.))
        gross = np.expm1(f.log_return.to_numpy())
        values = [gross < 0, np.maximum(-gross, 0), -f.drawdown.to_numpy()]
        self.risk = [_prefix(index, value, self.size) for value in values]
        self.risk_fields = ['principal_loss_frequency', 'mean_principal_shortfall', 'mean_holding_drawdown']
        risk = json.loads((ROOT/'research/contracts/score-review-standard-v6.json').read_text())['opportunity_review']
        self.support, self.rules = for_role(role)
        self.risk_rules = risk

    def evaluate(self, a, b):
        b = np.asarray(b, dtype=int)
        eps = score_distribution.policy()['numeric_tolerance']
        low_n, middle_n, high_n = self.n[a], self.n[b]-self.n[a], self.n[-1]-self.n[b]
        low = self.y[a]/low_n if low_n else np.inf
        middle = _mean(self.y[b]-self.y[a], middle_n)
        high = _mean(self.y[-1]-self.y[b], high_n)
        years = self.years
        s, r = self.support, self.rules
        support = (low_n >= s['minimum_n']) & (middle_n >= s['minimum_n']) & (high_n >= s['minimum_n'])
        support &= np.count_nonzero(years[:, a]) >= s['minimum_years']
        support &= np.count_nonzero(years[:, b]-years[:, a, None], axis=0) >= s['minimum_years']
        support &= np.count_nonzero(years[:, -1, None]-years[:, b], axis=0) >= s['minimum_years']
        worst, remaining = np.zeros(len(b)), np.full(len(b), np.inf)
        for _, n, y, average in self.deletions:
            count = n[b]-n[a]
            difference = _mean(y[b]-y[a], count)-average
            worst = np.maximum(worst, np.abs(difference))
            remaining = np.minimum(remaining, count)
        support &= remaining >= s['minimum_remaining_n']
        difference = middle-self.all_mean
        risk_ok = np.ones(len(b), dtype=bool)
        for field, values in zip(self.risk_fields, self.risk, strict=True):
            risk_ok &= _mean(values[-1]-values[b], high_n) <= values[-1]/self.n[-1]+self.risk_rules['risk_tolerances'][field]+self.risk_rules['numeric_tolerance']
        flags = dict(support=support, neutrality=np.abs(difference) <= r['neutral_tolerance']+eps,
            year_sensitivity=worst <= r['neutral_stress_tolerance']+eps,
            band_order=(middle-low > -eps) & (high-middle > -eps) & (high-low >= r['minimum_delta']-eps),
            high_risk=risk_ok)
        return dict(flags=flags, middle_difference=difference, worst_year_difference=worst, minimum_remaining_n=remaining)


class Problem:
    """Exhaust all contiguous tie-preserving bands inside a necessary envelope."""

    def __init__(self, cases):
        if not cases or len(cases) > 8 or len({c['id'] for c in cases}) != len(cases):
            raise ValueError('one to eight uniquely identified diagnostic cases required')
        self.days: dict
        self.cases, self.days = cases, {}
        for case in cases:
            days = _frame(case['daily'], ['raw_signal', 'score'], date='date')
            checked = score_distribution.review(days, market=case['market'], start=case['start'], end=case['end'])
            if checked['checks']['complete_year_support'] != 'passed':
                raise ValueError('complete native year support required for this feasibility diagnosis')
            if case['clock'] in self.days and not self.days[case['clock']].equals(days):
                raise ValueError('the same clock must retain the identical full daily path')
            self.days[case['clock']] = days
        self.unique = np.unique(np.concatenate([d.raw_signal.to_numpy() for d in self.days.values()]))
        self.day_counts = {clock: _prefix(np.searchsorted(self.unique, d.raw_signal), np.ones(len(d)), len(self.unique))
                           for clock, d in self.days.items()}
        self.prefixes = []
        for case in cases:
            rows = _frame(case['rows'], ['raw_signal', 'simple_excess', 'log_return', 'drawdown'])
            aligned = self.days[case['clock']].set_index('date').raw_signal.reindex(rows.signal_date)
            if not np.array_equal(aligned.to_numpy(), rows.raw_signal.to_numpy()):
                raise ValueError('daily and outcome raw signals differ')
            self.prefixes.append(CasePrefix(rows, self.unique, case.get("role", "primary")))
        self.rules = score_distribution.policy()
        self.neutral = np.asarray(json.loads((ROOT/'research/contracts/score-meaning-v4.json').read_text())['neutral_bounds'])/10

    def envelope(self, a, b):
        """Include both a gap at score6 and an exact, unsplit score6 tie group."""
        b = np.asarray(b, dtype=int)
        eps, distance = self.rules['numeric_tolerance'], self.rules['maximum_uniform_cdf_distance']
        lo, hi = self.rules['fixed_bin_mass_bounds']
        common = b > a
        gap, exact = common.copy(), common.copy()
        for counts in self.day_counts.values():
            n = counts[-1]
            left, right = counts[a]/n, counts[b]/n
            middle = right-left
            tie6 = (counts[b]-counts[np.maximum(b-1, 0)])/n
            common &= (left >= self.neutral[0]-distance-eps) & (left <= self.neutral[0]+distance+eps)
            common &= (right >= self.neutral[1]-distance-eps) & (right <= self.neutral[1]+distance+eps)
            common &= middle <= self.rules['maximum_sliding_interval_mass']+eps
            gap &= (middle >= lo-eps) & (middle <= hi+eps)
            exact &= (middle-tie6 >= lo-eps) & (middle-tie6 <= hi+eps) & (right-tie6 >= self.neutral[1]-distance-eps)
        return common & gap, common & exact

    def search(self, *, max_all_pairs=50_000_000, max_outer_pairs=5_000_000,
               max_semantic_units=40_000_000, max_deletion_calcs=1_500_000_000, progress=None):
        size = len(self.unique)
        total = size*(size+1)//2
        if total > max_all_pairs:
            raise ValueError('all-pair diagnostic budget exceeded; no exhaustive claim')
        fields = ['a', 'b', 'gap6', 'exact6', 'case_pass_bits', 'worst_mean_difference', 'worst_year_difference', *FLAGS]
        chunks: dict[str, list] = {key: [] for key in fields}
        seen, units, deleted = 0, 0, 0
        for a in range(size):
            # The lower CDF condition rejects entire rows independently of b.
            if any(not self.neutral[0]-self.rules['maximum_uniform_cdf_distance']-self.rules['numeric_tolerance'] <= c[a]/c[-1] <= self.neutral[0]+self.rules['maximum_uniform_cdf_distance']+self.rules['numeric_tolerance'] for c in self.day_counts.values()):
                continue
            b = np.arange(a+1, size+1)
            gap, exact = self.envelope(a, b)
            keep = gap | exact
            b, gap, exact = b[keep], gap[keep], exact[keep]
            if not len(b):
                continue
            seen += len(b)
            if seen > max_outer_pairs:
                raise ValueError('outer-pair diagnostic budget exceeded; no exhaustive claim')
            if seen*len(self.prefixes) > max_semantic_units or seen*sum(len(p.deletions) for p in self.prefixes) > max_deletion_calcs:
                raise ValueError('semantic/deletion diagnostic budget exceeded; no exhaustive claim')
            combined = {key: np.ones(len(b), dtype=bool) for key in FLAGS}
            case_bits = np.zeros(len(b), dtype=np.uint8)
            worst_mean, worst_year = np.zeros(len(b)), np.zeros(len(b))
            for index, prefix in enumerate(self.prefixes):
                value = prefix.evaluate(a, b)
                passed = np.ones(len(b), dtype=bool)
                for key in FLAGS:
                    combined[key] &= value['flags'][key]
                    passed &= value['flags'][key]
                case_bits |= passed.astype(np.uint8) << index
                worst_mean = np.maximum(worst_mean, np.abs(value['middle_difference']))
                worst_year = np.maximum(worst_year, value['worst_year_difference'])
                units += len(b)
                deleted += len(b)*len(prefix.deletions)
            values = dict(a=np.full(len(b), a, dtype=np.int32), b=b.astype(np.int32), gap6=gap, exact6=exact,
                case_pass_bits=case_bits, worst_mean_difference=worst_mean, worst_year_difference=worst_year, **combined)
            for key, value in values.items():
                chunks[key].append(value)
            if progress and len(chunks['a']) % 100 == 0:
                progress(dict(lower_rows=len(chunks['a']), outer_pairs=seen, semantic_units=units))
        arrays = {key: np.concatenate(value) if value else np.array([], dtype=np.int32 if key in ['a', 'b'] else bool) for key, value in chunks.items()}
        return arrays, dict(all_contiguous_partition_pairs=total, unique_raw_values=size, outer_pairs=seen,
            semantic_case_checks=units, year_deletion_numeric_checks=deleted, new_deployable_models=0,
            independent_investment_evidence=False, release_eligible=False,
            scope='optimistic necessary distribution envelope, not a sufficient shape test')


def joint_mask(arrays):
    return np.logical_and.reduce([arrays[key] for key in FLAGS])


def oracle_witness(problem, a, b, *, exact_six=False):
    """A full-history existence tool, explicitly forbidden as a fitted model."""
    u, r = problem.unique, problem.rules
    combined = np.sum(list(problem.day_counts.values()), axis=0)
    counts = np.diff(combined)
    q = (combined[:-1]+counts/2)/combined[-1]
    eps = r['numeric_tolerance']
    lo, hi = r['fixed_bin_mass_bounds']

    def gap(i):
        value = u[i-1]/2+u[i]/2
        if not u[i-1] < value < u[i]:
            raise ValueError('no representable raw midpoint for this constructive witness')
        return float(value)

    lower, upper = np.arange(1, a), np.arange(b, len(u))
    lower_ok, upper_ok = np.ones(len(lower), dtype=bool), np.ones(len(upper), dtype=bool)
    for prefix in problem.day_counts.values():
        c2, c8, left, right = prefix[lower]/prefix[-1], prefix[upper]/prefix[-1], prefix[a]/prefix[-1], prefix[b]/prefix[-1]
        tie6 = (prefix[b]-prefix[b-1])/prefix[-1] if exact_six else 0.
        lower_ok &= (c2 >= lo-eps) & (c2 <= hi+eps) & (left-c2 >= lo-eps) & (left-c2 <= hi+eps)
        lower_ok &= np.abs(c2-.2) <= r['maximum_uniform_cdf_distance']+eps
        upper_ok &= (1-c8 >= lo-eps) & (1-c8 <= hi+eps) & (c8-(right-tie6) >= lo-eps) & (c8-(right-tie6) <= hi+eps)
        upper_ok &= np.abs(c8-.8) <= r['maximum_uniform_cdf_distance']+eps
    lower, upper = lower[lower_ok], upper[upper_ok]
    if not len(lower) or not len(upper):
        raise ValueError('the fixed score2/8 construction has no common cut')
    cut2 = int(lower[np.argmin(np.abs(combined[lower]/combined[-1]-.2))])
    cut8 = int(upper[np.argmin(np.abs(combined[upper]/combined[-1]-.8))])
    raw_median = float(np.median(np.concatenate([d.raw_signal.to_numpy() for d in problem.days.values()])))
    raw_knots = [gap(cut2), gap(a), raw_median, float(u[b-1]) if exact_six else gap(b), gap(cut8)]
    if not np.all(np.diff(raw_knots) > 0):
        raise ValueError('median/outer knot order fails for this constructive witness family')
    q_knots = np.r_[0., np.interp(raw_knots, u, q), 1.]
    scores = np.array([r['near_endpoint_bounds'][0]+.0001, 2., 4., 5., 6., 8., r['near_endpoint_bounds'][1]-.0001])
    if not np.all(np.diff(q_knots) > 0):
        raise ValueError('strict probability knot order required')
    params = dict(knots=u.tolist(), probabilities=q.tolist(),
        left_tail_scale=float((u[1]-u[0])*q[0]/(q[1]-q[0])),
        right_tail_scale=float((u[-1]-u[-2])*(1-q[-1])/(q[-1]-q[-2])))
    paths = {clock: days[['date', 'raw_signal']].assign(score=np.interp(fixed_score_shape._probability(days.raw_signal.to_numpy(), params), q_knots, scores))
             for clock, days in problem.days.items()}
    return paths, dict(purpose='oracle_feasibility_only', future_information_required=True, release_eligible=False,
        deployable_model=False, raw_knots=raw_knots, probability_knots=q_knots.tolist(), score_knots=scores.tolist(),
        raw_probability_parameters=params, lower_index=int(a), upper_index=int(b), exact_score_six=exact_six,
        calibration='entire evaluation-period pooled empirical ranks; prohibited as an ordinary score calibration')

"""Isolated research evaluation. No qualification, report approval or live writes."""

import hashlib
from collections import Counter, OrderedDict

import numpy as np
import pandas as pd

from . import score_promotion_metrics as m
from .frozen_inputs import ResearchInputs
from .replay import replay_daily


def market_key(frame):
    h = hashlib.sha256(frame.index.asi8.tobytes())
    h.update(frame[["open", "close", "cash_factor"]].to_numpy(dtype="<f8").tobytes())
    h.update(frame.score.isna().to_numpy().tobytes())
    return h.hexdigest()


def compare(y, old, new, target="advantage"):
    """Inputs already calendar-checked. Require identical coverage even for diagnostics."""
    if not old.index.equals(new.index) or not old.isna().equals(new.isna()):
        raise ValueError("不可选择性删减买点")
    pairs = pd.DataFrame({"old": old, "new": new}).dropna()
    if not y.index.isin(pairs.index).all():
        raise ValueError("缺失成熟买点")
    mode = "mapping" if target == "middle_error" else "ranking"
    if target not in ("advantage", "spread", "middle_error"):
        raise ValueError("未登记的研究目标")
    return m._compare_pairs(y.assign(score=new), pairs, mode, target)


def account_inputs(f, market):
    z = f.loc[f.score.first_valid_index() :]
    month = z.index.to_period("M")
    ix = np.flatnonzero(month[:-1] != month[1:])
    if not len(ix) or z.score.iloc[ix].isna().any():
        raise ValueError("应调仓月末缺分或窗口不足")
    start = ix[0] + 1
    g = z.iloc[start:]
    exe = ix + 1 - start
    return ResearchInputs(
        g.index.strftime("%Y-%m-%d").to_numpy(),
        g.open.to_numpy(),
        g.close.to_numpy(),
        g.cash_factor.to_numpy(),
        z.index[ix].strftime("%Y-%m-%d").to_numpy(),
        exe,
        np.r_[exe[1:] - 1, len(g) - 1],
        np.empty(0),
        z.score.iloc[ix].to_numpy(),
        market,
    )


def account_stats(x, run):
    nav = np.r_[1.0, run.daily_nav]
    daily = nav[1:] / nav[:-1] - x.cash_daily_factor
    sd = daily.std(ddof=1)
    return dict(
        net_return=nav[-1] - 1,
        max_drawdown=(1 - nav / np.maximum.accumulate(nav)).max(),
        sharpe=daily.mean() / sd * np.sqrt(252) if sd > 0 else None,
        weight=run.daily_weight.mean(),
        turnover=run.turnover,
        fee=run.cost_paid,
    )


class ResearchCache:
    """Per-run bounded memoization, with no shared state across datasets or workers."""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.labels = OrderedDict()
        self.accounts = OrderedDict()
        self.counts = Counter()

    def get(self, table, key, build, name, limit):
        if self.enabled and key in table:
            self.counts[name + "_hits"] += 1
            table.move_to_end(key)
            return table[key]
        self.counts[name + "_misses"] += 1
        result = build()
        if self.enabled:
            table[key] = result
            if len(table) > limit:
                table.popitem(last=False)
        return result

    def outcomes(self, f):
        y = self.get(self.labels, market_key(f), lambda: m._outcomes(f), "labels", 16)
        return y.assign(score=f.score.reindex(y.index))

    def portfolios(self, f, old, market, fees=(0, 5, 10)):
        if not old.index.equals(f.index) or not old.isna().equals(f.score.isna()):
            raise ValueError("新旧覆盖不同")
        x = account_inputs(f, market)
        prior = old.loc[pd.to_datetime(x.decision_dates)].to_numpy()
        sig = x.current_scores
        prefix = (market, market_key(f))

        def sim(values, bp, hold=False):
            key = (*prefix, bp, hold, np.asarray(values, dtype="<f8").tobytes())
            return self.get(
                self.accounts,
                key,
                lambda: replay_daily(x, values, friction=bp / 10000, buy_and_hold=hold),
                "replay",
                256,
            )

        # Keep the same 5bp matched control across fee stress runs.
        actual = sim(sig, 5).daily_weight.mean()
        lo, hi = 0.0, 10.0
        for _ in range(18):
            mid = (lo + hi) / 2
            if sim(np.full(len(sig), mid), 5).daily_weight.mean() < actual:
                lo = mid
            else:
                hi = mid
        signals = dict(
            model=sig,
            old=prior,
            fixed75=np.full(len(sig), 5.0),
            buy_hold=np.full(len(sig), 10.0),
            matched=np.full(len(sig), mid),
        )
        results, paths = {}, pd.DataFrame(index=pd.to_datetime(x.dates))
        for bp in fees:
            results[str(bp)] = {}
            for name, values in signals.items():
                run = sim(values, bp, name == "buy_hold")
                results[str(bp)][name] = account_stats(x, run)
                paths[f"{bp}_{name}"] = run.daily_nav
        return results, paths


def phase_stats(f, y, s):
    """No relabelling on removal of a holding year."""
    months = f.index.to_period("M")
    pos = f.groupby(months).cumcount() + 1
    signals = {"end": f.groupby(months).tail(1).index}
    signals.update({str(k): pos.index[pos == k] for k in (5, 10, 15)})
    phases = {}
    for key, idx in signals.items():
        t = y.loc[y.index.intersection(idx)]
        phases[key] = dict(n=len(t), differences=m._deltas(m._means(t, m.groups(s.loc[t.index]))))
    enter = f.index[f.index.get_indexer(y.index) + 1]
    leave = f.index[f.index.searchsorted(enter + pd.DateOffset(years=1))]
    high = m.groups(s.loc[y.index]).eq("high")
    stress = {}
    for yr in sorted(set(enter.year) | set(leave.year)):
        kept = (enter.year > yr) | (leave.year < yr)
        stress[str(yr)] = dict(
            n=int(kept.sum()),
            high=int((kept & high).sum()),
            advantage=(y.excess[kept & high].mean() - y.excess[kept].mean()) if (kept & high).any() else None,
        )
    previous, n = None, 0
    for b, e in zip(enter, leave, strict=True):
        if previous is None or previous < b:
            previous, n = e, n + 1
    return dict(nonoverlap=n, excluded_year=stress, phase=phases)


def waiting(f):
    """Signal month-end, buy next open vs keep cash to next rebalance, before fees."""
    mo = f.index.to_period("M")
    end = np.flatnonzero(mo[1:] != mo[:-1])
    start, finish = end[:-1] + 1, end[1:] + 1
    op = f.open.to_numpy()
    c = f.cash_factor.cumprod().to_numpy()
    t = pd.DataFrame(
        dict(score=f.score.iloc[end[:-1]].to_numpy(), excess=op[finish] / op[start] - c[finish] / c[start]),
        index=f.index[end[:-1]],
    )
    valid = t.dropna()
    g = m.groups(valid.score)
    return dict(
        n=len(valid),
        missing=len(t) - len(valid),
        groups={k: valid.excess[g == k].mean() if (g == k).any() else None for k in m.GROUPS},
        difference=valid.excess[g == "high"].mean() - valid.excess.mean() if (g == "high").any() else None,
    )

"""Expanding-window experiments. Labels are visible only after the exit close."""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import score_promotion_metrics as m
from .score_validation import compare


def targets(f):
    """Anchor the training clock to the trade date, not the signal date."""
    dates = f.index
    if not dates.is_monotonic_increasing or dates.has_duplicates:
        raise ValueError("交易日顺序错误")
    t = m._outcomes(f)
    entry = dates[dates.get_indexer(t.index) + 1]
    c = f.cash_factor.cumprod().to_numpy()
    for h in (1, 3, 6, 12, 24, 36):
        end = dates.searchsorted(entry + pd.DateOffset(months=h))
        ok = end < len(dates)
        first = dates.get_indexer(entry[ok])
        last = end[ok]
        rebased = f.close.to_numpy()[last] / f.open.to_numpy()[first]
        cash = c[last] / c[first]
        t.loc[t.index[ok], f"exit{h}"] = dates[last]
        t.loc[t.index[ok], f"y{h}"] = rebased - cash if h <= 12 else rebased ** (12 / h) - cash ** (12 / h)
    np.testing.assert_allclose(t.y12, t.excess, atol=1e-12, rtol=0)
    return t


def blocks(t, minimum, lag=12):
    if minimum < 36 or lag not in (12, 24):
        raise ValueError("滚动初训不足36月或期限错误")
    # Every validation month needs some support. Start/end fragments stay diagnostic.
    months = t.index.to_period("M")
    first = months[0] + 1
    last = months[-1] - 1
    while first + 11 <= last:
        start = first.start_time
        if months[t[f"exit{lag}"] < start].nunique() >= minimum:
            stop = (first + 12).start_time
            yield start, stop
            first += 12
        else:
            first += 1


@dataclass(frozen=True)
class Recipe:
    horizon: int = 12
    sampling: str = "monthly_weight"
    window: int = 0
    loss: str = "square"
    risk: str = ""
    shape: str = "linear"
    auxiliary: int = 0


def train(t, x, cutoff, cols, recipe, minimum, lag):
    if lag < max(12, recipe.horizon, recipe.auxiliary) or minimum < 36:
        raise ValueError("标签尚未成熟或初训不足")
    rows = t[t[f"exit{lag}"] < cutoff]
    months = rows.index.to_period("M")
    if recipe.window:
        rows = rows[months >= months.max() - recipe.window + 1]
    if recipe.sampling == "month_end":
        # Never substitute the last available label for a calendar month end.
        ends = x.groupby(x.index.to_period("M")).tail(1).index
        rows = rows[rows.index.isin(ends)]
    months = rows.index.to_period("M")
    if months.nunique() < minimum:
        raise ValueError("没有足够成熟信号月")
    if not (rows[f"exit{recipe.horizon}"] < cutoff).all():
        raise ValueError("训练包含未来退出")
    X = x.loc[rows.index, cols].to_numpy(dtype=float)
    if not np.isfinite(X).all():
        raise ValueError("训练特征缺失")
    y = rows[f"y{recipe.horizon}"].to_numpy()
    from .research_sandbox import Method
    if isinstance(recipe, Method):
        return recipe.train(X, y, cols)
    w = np.ones(len(y))
    if recipe.sampling != "uniform":
        w /= rows.groupby(months).excess.transform("size").to_numpy()
    if recipe.sampling == "regime":
        # Equalize previously observed blocks of 36 signal months.
        era = (months.asi8 - months.asi8[0]) // 36
        w /= np.bincount(era, weights=w)[era]
    w /= w.sum()

    # Small matrices: avoid alignment-dependent BLAS reduction paths. A one-ulp
    # variation in scale can split equal predictions at a group boundary.
    def weighted(weights, a):
        return np.einsum("i,i...->...", weights, a, optimize=False)

    def project(a, coeff):
        return np.einsum("ij,j->i", a, coeff, optimize=False)

    mu = weighted(w, X)
    sd = np.sqrt(weighted(w, (X - mu) ** 2))
    sd[sd < 1e-10] = 1
    z = (X - mu) / sd

    def basis(a):
        if recipe.shape == "hinge":
            return np.column_stack((a, np.maximum(a, 0)))
        if recipe.shape == "monotone":
            return np.tanh(a)
        if recipe.shape == "stump":
            return (a > 0).astype(float)
        return a

    Z = basis(z)

    def solve(response):
        a = Z
        b = response
        weight = w
        if recipe.loss == "rank":
            b = pd.Series(b).rank(pct=True).to_numpy()
        if recipe.loss in ("pair", "direction"):
            # Month-separated pairs use actual session offsets, never shift missing dates.
            pos = x.index.get_indexer(rows.index)
            idx = rows.index.get_indexer(x.index[np.maximum(pos - 63, 0)])
            ok = (pos >= 63) & (idx >= 0)
            a = a[ok] - a[idx[ok]]
            b = b[ok] - b[idx[ok]]
            if recipe.loss == "direction":
                b = np.sign(b)
            weight = w[ok] / w[ok].sum()
        else:
            a = a - weighted(w, a)
            b = b - weighted(w, b)
        u = weight
        for _ in range(80):
            slope = np.linalg.solve(
                np.einsum("ij,ik,i->jk", a, a, u, optimize=False) + np.eye(a.shape[1]) * 0.25, weighted(u * b, a)
            )
            if recipe.loss != "huber":
                break
            nxt = weight * np.minimum(1.0, 0.10 / np.maximum(np.abs(b - project(a, slope)), 1e-12))
            if abs(nxt - u).max() < 1e-13:
                break
            u = nxt
        else:
            raise ArithmeticError("Huber未收敛")
        return slope

    beta = solve(y)
    if recipe.auxiliary:
        beta = 0.75 * beta + 0.25 * solve(rows[f"y{recipe.auxiliary}"].to_numpy())
    risk_beta = None
    if recipe.risk:
        risk_beta = solve(rows[recipe.risk].to_numpy())
        beta = beta - (0.1 if recipe.risk == "loss_frequency" else 1.0) * risk_beta
    center = weighted(w, Z)
    width = np.sqrt(weighted(w, project(Z - center, beta) ** 2))
    if width < 1e-10:
        raise ValueError("常数预测不作有效排序")

    def predict(frame):
        values = frame[cols].to_numpy(dtype=float)
        centered = basis((values - mu) / sd) - center
        return pd.Series(5 + 5 * np.tanh(0.5 * (project(centered, beta)) / width), index=frame.index)

    return predict, dict(
        first=str(rows.index.min().date()),
        last=str(rows.index.max().date()),
        n=len(rows),
        months=months.nunique(),
        latest_exit=str(rows[f"exit{lag}"].max().date()),
        cutoff=str(cutoff.date()),
        mu=mu.tolist(),
        sd=sd.tolist(),
        beta=beta.tolist(),
        basis_center=(center).tolist(),
        risk_beta=None if risk_beta is None else risk_beta.tolist(),
        width=width,
    )


def rolling(x, t, dates, predictors, minimum, lag):
    """One shared information set per fit. Include diagnostics for partial folds."""
    panels = []
    fits = []
    for start, end in dates:
        test = x.loc[(x.index >= start) & (x.index < end)]
        part = {}
        records = {}
        for name, (cols, recipe) in predictors.items():
            predict, records[name] = train(t, x, start, cols, recipe, minimum, lag)
            part[name] = predict(test).where(test.index.isin(t.index))
        panels.append(pd.DataFrame(part))
        fits.append(dict(start=str(start.date()), end_exclusive=str(end.date()), fits=records))
    if not panels:
        return pd.DataFrame(), []
    return pd.concat(panels), fits


def advantage(y, s):
    if y.empty:
        return None
    top = m.groups(s.loc[y.index]).eq("high")
    return float(y.excess[top].mean() - y.excess.mean()) if top.any() else None


def improvement(y, old, new, target):
    if target == "middle_error":

        def mid(s):
            a = y.excess[s.loc[y.index].between(4, 6)]
            return abs(a.mean() - y.excess.mean()) if len(a) else None

        a, b = mid(old), mid(new)
        return a - b if a is not None and b is not None else None
    a, b = advantage(y, old), advantage(y, new)
    return b - a if a is not None and b is not None else None


def diagnose(t, panel, periods, target="advantage"):
    """Only prospectively generated scores belong in panel."""
    cols = ["control", "trial"]
    if not panel.index.is_unique or not panel.index.is_monotonic_increasing:
        raise ValueError("验证日期重复或倒序")
    if not panel.control.isna().equals(panel.trial.isna()):
        raise ValueError("验证覆盖不一致")
    if not np.isfinite(panel[cols].dropna().to_numpy()).all():
        raise ValueError("预测非有限")
    folds = []
    keep = []
    for start, end in periods:
        y = t.loc[(t.index >= start) & (t.index < end)]
        if not y.index.isin(panel.dropna(subset=cols).index).all():
            raise ValueError("验证段缺预测")
        if keep and len(y) and y.index[0] <= keep[-1]:
            raise ValueError("验证段重叠")
        keep.extend(list(y.index))
        full = start + pd.DateOffset(months=12) == end and y.index.to_period("M").nunique() == 12
        delta = improvement(y, panel.control, panel.trial, target)
        folds.append(
            dict(
                start=str(start.date()),
                end_exclusive=str(end.date()),
                n=len(y),
                full=full,
                delta=delta,
                base=advantage(y, panel.control),
                candidate=advantage(y, panel.trial),
            )
        )
    if not keep:
        return dict(status="证据不足", folds=folds, reason="没有完整验证段")
    y = t.loc[keep]
    tested = panel.loc[keep]
    rank = m._quality(y.assign(score=tested.trial), "rank")
    value = m._quality(y.assign(score=tested.trial), "value")
    pair = compare(y, panel.control, panel.trial, target)
    full = [f for f in folds if f["full"]]
    wins = sum(d["delta"] is not None and d["delta"] > m.EPS for d in full)
    ok = rank["passed"] and pair["passed"] and (target != "middle_error" or value["passed"])
    gap = len(full) < 2 or any(d["delta"] is None for d in full)
    status = "证据不足" if gap else ("有效" if ok and wins * 2 > len(full) else "无效")
    return dict(
        status=status,
        folds=folds,
        wins=wins,
        complete=len(full),
        gain=improvement(y, panel.control, panel.trial, target),
        rank=rank,
        value=value,
        pair=pair,
        reason="验证段不足或缺少可比较分档"
        if gap
        else (
            "多数验证段未改善"
            if wins * 2 <= len(full)
            else "；".join(rank["reasons"] + pair["reasons"] + (value["reasons"] if target == "middle_error" else []))
        ),
    )


def forward_selection(singletons, assess):
    """Add one at a time; veto the latest addition if any deletion loses its benefit."""
    eligible = [k for k, v in singletons.items() if v["status"] == "有效" and v.get("eligible") is True]
    order = sorted(eligible, key=lambda k: (-singletons[k]["gain"], singletons[k]["complexity"], k))[:3]
    kept = ()
    log = []
    for key in order:
        trial = (*kept, key)
        checks = [("前版", assess(kept, trial))]
        if kept:
            checks.append(("原版", assess((), trial)))
            for excluded in kept:
                checks.append((excluded, assess(tuple(i for i in trial if i != excluded), trial)))
        accepted = all(ok for _, ok in checks)
        if accepted:
            kept = trial
        log.append(dict(add=key, checks=checks, accepted=accepted))
    return kept, log


def cross_horizons(t, predictions):
    """Report fixed-date Spearman correlations and high-group excess for each horizon."""
    result = {}
    for h in (1, 3, 6, 12, 24, 36):
        z = t.loc[t.index.intersection(predictions.index)].dropna(subset=[f"y{h}"])
        result[str(h)] = {}
        for key, s in predictions.items():
            score = s.loc[z.index]
            if score.isna().any():
                raise ValueError("同日比较缺少预测")
            v = z[f"y{h}"]
            g = m.groups(score)
            rho = score.rank().corr(v.rank()) if min(score.nunique(), v.nunique()) > 1 else None
            result[str(h)][key] = dict(
                n=len(v), rho=rho, high_advantage=v[g == "high"].mean() - v.mean() if (g == "high").any() else None
            )
    return result


def transfer(x, t, native, minimum, lag, predictors):
    """Pre-inception fit then refit annually. Auxiliary and tradable histories stay separate."""
    start = native.score.first_valid_index()
    parts = []
    log = []
    while start <= native.index[-1]:
        end = start + pd.DateOffset(months=12)
        segment = native.loc[(native.index >= start) & (native.index < end)]
        out = {}
        params = {}
        for key, (cols, recipe) in predictors.items():
            predict, params[key] = train(t, x, start, cols, recipe, minimum, lag)
            out[key] = predict(segment).where(segment.score.notna())
        log.append(dict(start=str(start.date()), fits=params))
        parts.append(pd.DataFrame(out))
        start = end
    panel = pd.concat(parts).reindex(native.index)
    if not all(s.isna().equals(native.score.isna()) for _, s in panel.items()):
        raise ValueError("原生信号不完整")
    return panel, log

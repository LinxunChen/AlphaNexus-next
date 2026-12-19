"""Same-window account attribution: four controls and all existing cost scenarios."""

from pathlib import Path

import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs, load_inputs
from .replay import replay_daily
from .score_iteration import sha

STANDARD = "score-strategy-four-controls-v1"


def review(inputs_path, new_path, old_path, *, model_definition_id):
    source = load_inputs(Path(inputs_path))
    new = pd.read_csv(new_path, float_precision="round_trip")
    old = pd.read_csv(old_path, float_precision="round_trip")
    keep = np.asarray([(str(x) >= new.date.min() and str(x) <= new.date.max()) for x in source.decision_dates])
    if not keep.any():
        raise ValueError("strategy has no common declared native decisions")
    last = np.flatnonzero(np.asarray([str(x) <= new.date.max() for x in source.dates]))[-1] + 1
    first = int(source.execution_indices[keep][0])
    valid = keep & (source.execution_indices < last)
    x = ResearchInputs(
        dates=source.dates[first:last],
        opens=source.opens[first:last],
        closes=source.closes[first:last],
        cash_daily_factor=source.cash_daily_factor[first:last],
        decision_dates=source.decision_dates[valid],
        execution_indices=source.execution_indices[valid] - first,
        month_end_indices=source.month_end_indices[valid] - first,
        factors=np.empty(0),
        current_scores=np.empty(0),
        market=source.market,
        stages=(),
    )
    scores = new.set_index("date").score.reindex(x.decision_dates).to_numpy()
    previous = old.set_index("date").score.reindex(x.decision_dates).to_numpy()
    if not np.isfinite(scores).all() or not np.isfinite(previous).all():
        raise ValueError("missing strategy scores cannot shrink decisions")
    rows = []
    for fee in [0.0, 0.0005, 0.001]:
        main = replay_daily(x, scores, friction=fee)
        target = float(np.mean(main.daily_weight))
        lo, hi = 0.0, 10.0
        for _ in range(40):
            mid = (lo + hi) / 2
            matched = replay_daily(x, np.full(len(scores), mid), friction=fee)
            error = float(np.mean(matched.daily_weight)) - target
            if abs(error) <= 1e-7:
                break
            if error < 0:
                lo = mid
            else:
                hi = mid
        if abs(error) > 1e-7:
            raise ValueError("matched actual mean weight did not converge")
        controls = {
            "candidate": main,
            "old": replay_daily(x, previous, friction=fee),
            "fixed75": replay_daily(x, np.full(len(scores), 5.0), friction=fee),
            "hold100": replay_daily(x, np.full(len(scores), 10.0), friction=fee, buy_and_hold=True),
            "matched_mean": matched,
        }
        for name, value in controls.items():
            rows.append(
                dict(
                    name=name,
                    fee=fee,
                    cagr=value.cagr,
                    max_drawdown=value.max_drawdown,
                    average_weight=float(np.mean(value.daily_weight)),
                    turnover=value.turnover,
                    trade_count=value.trade_count,
                    ex_post_only=name == "matched_mean",
                )
            )
    return dict(
        standard_id=STANDARD,
        status="completed_not_predictive_certification",
        model_definition_id=model_definition_id,
        start=str(x.dates[0]),
        end=str(x.dates[-1]),
        rows=rows,
        inputs_sha256=sha(inputs_path),
        candidate_sha256=sha(new_path),
        old_sha256=sha(old_path),
        execution="50%+5%S; month-end signal, next native open",
        future_returns="unverified",
    )

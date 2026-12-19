"""Research proxies from same-vintage, same-aggregation financial levels."""

import numpy as np
import pandas as pd


def earnings_support(levels, *, lag=2):
    """Compute paired ratios before native-session delay; never fill missing.

    Source identity/aggregation/publication vintages are caller-admitted.
    Q=expected yield times PE is not a realized cash-payout ratio. The retained
    fraction encoding is a hypothesis, not cash safety or a probability.
    """
    if type(lag) is not int or lag < 0:
        raise ValueError("nonnegative integer native lag required")
    if levels.index.has_duplicates or not levels.index.is_monotonic_increasing:
        raise ValueError("ordered unique native calendar required")
    names = ["pe_ttm.mcw", "pb.mcw", "dyr.mcw"]
    x = levels[names].astype(float)
    if np.isinf(x.to_numpy()).any() or ((x <= 0) & x.notna()).any().any():
        raise ValueError("positive observed ratios required; missing remains unknown")
    e = 1 / x["pe_ttm.mcw"]
    burden = x["dyr.mcw"] * x["pe_ttm.mcw"]
    book = x["pb.mcw"] / x["pe_ttm.mcw"]
    result = pd.DataFrame(
        dict(
            earnings_yield=e,
            expected_burden=burden,
            earnings_to_book=book,
            earnings=5 + 5 * np.tanh((e - 0.10) / 0.05),
            retention=10 * (1 - burden).clip(0, 1),
        ),
        index=levels.index,
    )
    return result.shift(lag)

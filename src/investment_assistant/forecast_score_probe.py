"""Experimental mean-consistent power score; never an alias for official J."""
import numpy as np


def power_score(actual, prediction, *, power=1.5):
    """Bregman score phi(y)-phi(p)-phi'(p)(y-p), phi(u)=|u|**power.

    Strictly targets the conditional mean for 1<power<=2. Slower growth in
    absolute outcomes does NOT give bounded influence or remove real crises.
    Its penalties depend on the return level, not only forecast residuals.
    """
    if not np.isfinite(power) or not 1 < power <= 2:
        raise ValueError('finite power in (1, 2] required')
    y, p = np.broadcast_arrays(np.asarray(actual, float), np.asarray(prediction, float))
    if not np.isfinite(y).all() or not np.isfinite(p).all():
        raise ValueError('finite actual and predicted returns required')
    score = np.abs(y)**power-np.abs(p)**power-power*np.sign(p)*np.abs(p)**(power-1)*(y-p)
    if np.any(score < -1e-12):
        raise ArithmeticError('negative Bregman score beyond rounding tolerance')
    return np.maximum(score, 0.)

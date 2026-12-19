"""Ordinary-return diagnostics must not silently correlate against log labels."""
import numpy as np
import pytest

from investment_assistant.forecast_visuals import diagnostics


def test_correlation_outcome_is_explicit_and_legacy_default_unchanged():
    returns = [.01, .1, 1., 10.]
    rows = [dict(entry_date=f'2020-0{i+1}-01', prediction=float(i), log_excess=float(np.log1p(y)),
                 simple_excess=y) for i, y in enumerate(returns)]
    ordinary = diagnostics(rows, outcome_field='simple_excess')['correlation']
    old = diagnostics(rows)['correlation']
    assert ordinary == pytest.approx(np.corrcoef(range(4), returns)[0, 1])
    assert old == pytest.approx(np.corrcoef(range(4), np.log1p(returns))[0, 1])
    assert abs(old-ordinary) > .05

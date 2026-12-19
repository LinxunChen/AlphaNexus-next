"""Portable frozen research input; never opens an operational database."""

from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(slots=True)
class ResearchInputs:
    dates: np.ndarray
    opens: np.ndarray
    closes: np.ndarray
    cash_daily_factor: np.ndarray
    decision_dates: np.ndarray
    execution_indices: np.ndarray
    month_end_indices: np.ndarray
    factors: np.ndarray
    current_scores: np.ndarray
    market: str = "US"
    stages: tuple[tuple[str, str], ...] = ()


def load_inputs(path: Path) -> ResearchInputs:
    with np.load(path, allow_pickle=False) as data:
        arrays = {key: data[key].copy() for key in data.files}
    for key in ("dates", "decision_dates"):
        arrays[key] = np.asarray([str(value) for value in arrays[key]], dtype=object)
    return ResearchInputs(**arrays)

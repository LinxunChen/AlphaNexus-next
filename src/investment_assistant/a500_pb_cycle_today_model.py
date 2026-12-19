"""159361 PB_CYCLE. Only the endpoint of the 1260-session window changes."""

from . import a500_pb_cycle_model as prior
from .pipeline import digest

SYMBOL, VERSION = prior.SYMBOL, "A500-PB-CYCLE-OBS-v2"
LAG, WINDOW, SCALE = 0, prior.WINDOW, prior.SCALE
MARKET, CURRENCY, STAGE = prior.MARKET, prior.CURRENCY, prior.STAGE
HISTORY_START, SCORE_HISTORY_START = prior.HISTORY_START, prior.SCORE_HISTORY_START
TRACKING_START, PB_START = prior.TRACKING_START, prior.PB_START
SEED_EXCLUDE_LATEST = prior.SEED_EXCLUDE_LATEST
RESEARCH_DEFINITION_ID = prior.RESEARCH_DEFINITION_ID
COEFFICIENTS, DEPENDENCIES = prior.COEFFICIENTS, prior.DEPENDENCIES
CODE_DEPENDENCIES = [*prior.CODE_DEPENDENCIES, "a500_pb_cycle_today_model.py"]
OBSERVATION_INTERPRETATION = prior.OBSERVATION_INTERPRETATION
raw_scores = prior.raw_scores


def definition():
    return {**prior.definition(), "version": VERSION, "lag_sessions": LAG}


def components(snapshot):
    return prior.components(snapshot, lag=LAG)


def frames(snapshot):
    return components(snapshot)[list(COEFFICIENTS)]


def raw_usage(item, target):
    return prior.raw_usage(item, target, lag=LAG)


def validate_snapshot(snapshot, target, now):
    prior.validate_snapshot(snapshot, target, now, lag=LAG)
    return digest(definition())


def calculate(snapshot, target):
    return prior.calculate(snapshot, target, lag=LAG)

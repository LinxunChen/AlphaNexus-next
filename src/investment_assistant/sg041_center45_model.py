"""Frozen SG041 followed by CENTER45; research observation, qualification ungranted."""

from copy import deepcopy

import numpy as np
import pandas as pd

from . import sg041_model as base
from .fixed_score_warp import ANCHOR_KIND, map_scores
from .pipeline import digest

SYMBOL, VERSION = base.SYMBOL, '563020-SG041-CENTER45-OBS-v1'
MARKET, CURRENCY = 'CN', 'CNY'
HISTORY_START, SCORE_HISTORY_START, TRACKING_START = '2023-12-14', '2024-12-25', '2025-01-02'
SEED_EXCLUDE_LATEST = True
SOURCE_CACHE_KEY = base.VERSION
STAGE = 'research_observation_unqualified'
RESEARCH_DEFINITION_ID = '28989880cbabd0cbf951b02ae0a4277191e6afbcf43b7bee273753403063b721'
COEFFICIENTS, DEPENDENCIES = base.COEFFICIENTS, base.DEPENDENCIES
FINAL_SCORE_MAPPING = dict(kind=ANCHOR_KIND, parameter_source='predeclared',
    source_anchors=[0., 3.5, 4.5, 5.5, 10.], target_anchors=[0., 4., 5., 6., 10.])
CODE_DEPENDENCIES = ['sg041_center45_model.py', 'fixed_score_warp.py', 'score_meaning_v2.py']
OBSERVATION_INTERPRETATION = dict(
    midpoint='5分对应原SG041的4.5分；指数值准通过，ETF原生仍样本不足。',
    description='自身MA250乖离反向与指数股息率沿用SG041，最终采用CENTER45固定保序映射。',
    lower_label='模型内吸引力较低', upper_label='模型内吸引力较高')
raw_usage, frames, calculate = base.raw_usage, base.frames, base.calculate


def definition():
    result = deepcopy(base.definition())
    result.update(version=VERSION, market=MARKET, currency=CURRENCY, stage=STAGE,
        base_model_definition_id=digest(base.definition()), research_definition_id=RESEARCH_DEFINITION_ID,
        research_reference='563020-score-quality-v15/CENTER45',
        score_quality='research-observation-integrity-v1', score_qualification='not_granted')
    result['mapping']['final_score_mapping'] = deepcopy(FINAL_SCORE_MAPPING)
    return result


def raw_scores(mapped):
    original = base.raw_scores(mapped).clip(0, 10)
    result = pd.Series(np.nan, index=original.index, dtype=float)
    finite = np.isfinite(original.to_numpy())
    result.loc[finite] = map_scores(original.loc[finite].to_numpy(), FINAL_SCORE_MAPPING)
    return result


def validate_snapshot(snapshot, target, now):
    base.validate_snapshot(snapshot, target, now)
    if not np.isfinite(raw_scores(frames(snapshot)).loc[pd.Timestamp(target)]):
        raise ValueError('SG041原生预热或CENTER45输入不完整')
    return digest(definition())

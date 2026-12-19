"""Frozen RD prediction with the approved strictly increasing terminal score warp."""
import hashlib
import json
from pathlib import Path

from . import qqqm_rd_model as base
from .fixed_score_warp import map_scores
from .pipeline import digest

VERSION = 'QQQM-RD-CAL-v2'
REQUIRED_SERIES = base.REQUIRED_SERIES
WARP = dict(kind='fixed_score_tail_warp_v1', lower_power=2.0, upper_anchor=6.1)
COEFFICIENTS = base.COEFFICIENTS


def algorithm_definition():
    value = base.algorithm_definition()
    value['mapping']['terminal_mapping'] = WARP.copy()
    value['mapping']['meaning'] = '5分表示普通相对机会；固定末端映射保持原模型排序，不代表胜率或精确预期收益。'
    value['mapping']['display']['formula'] = 'fixed_score_tail_warp_v1(5+5*tanh((prediction-normal_reference)/scale))'
    return value


MAPPING = algorithm_definition()['mapping']

def map_inputs(inputs, days):
    mapped = base.map_inputs(inputs, days)
    valid = mapped.score.notna()
    mapped.loc[valid, 'score'] = map_scores(mapped.loc[valid, 'score'].to_numpy(), WARP)
    return mapped


def explain_factors(inputs, days, mapped, target):
    # Base explanation already expresses the exact final score as three unchanged
    # linear terms plus one shared mapping adjustment. Only its label changes.
    factors = base.explain_factors(inputs, days, mapped, target)
    factors[-1].update(label='共同固定映射调整（非新增因子）',
                      mapping='固定S形及末端保序映射后的评分减去线性换算项合计')
    factors[-1]['reference']['terminal_mapping'] = WARP.copy()
    return factors


def score_metadata(mapped, target):
    value = base.score_metadata(mapped, target)
    value.update(score_meaning=algorithm_definition()['mapping']['meaning'],
                 explanation_note='两个原始因子与收益预测保持；共同映射调整包含固定S形及末端保序换算，不是新增因子。')
    return value


def load_admission(path):
    from .fixed_score_meaning import validate_review
    value = json.loads(path.read_text())
    if (value.get('model_version') != VERSION or value.get('symbol') != 'QQQM'
            or value.get('model_definition_id') != digest(algorithm_definition())):
        raise ValueError('calibrated QQQM identity mismatch')
    manifest = json.loads((path.parent / 'manifest.json').read_text())
    if value.get('input_manifest_digest') != digest(manifest):
        raise ValueError('calibrated QQQM manifest changed')
    root = Path(__file__).resolve().parents[2]
    from .bundle_implementation import verify
    verify(path.parent, manifest, value['model_definition_id'], root=root)
    for name, expected in manifest['files'].items():
        item = (path.parent / name).resolve()
        if not item.is_relative_to(path.parent.resolve()) or hashlib.sha256(item.read_bytes()).hexdigest() != expected:
            raise ValueError('calibrated QQQM evidence changed')
    for key in ('reproduction', 'adaptation', 'meaning'):
        ref = value[key]
        data = json.loads((path.parent / ref['path']).read_text())
        if digest(data) != ref['digest']:
            raise ValueError('calibrated QQQM review digest differs')
        if key == 'meaning':
            validate_review(data)
        elif data.get('status') != 'passed':
            raise ValueError('calibrated QQQM reproduction/adaptation incomplete')
    if not value.get('research_checks_passed'):
        raise ValueError('calibrated QQQM not admitted')
    return value

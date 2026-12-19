"""Version-bound presentation supplements; no fitting, scoring or account writes."""

import hashlib
import json
import math
from pathlib import Path

from .runtime_evidence import in_project

ROOT = Path(__file__).resolve().parents[2]


def evaluation_source(reference, tracking, archive_id, primary):
    if reference.get('schema') != 'score-effect-display-v1' or reference.get('archive_id') != archive_id:
        raise ValueError('effect display archive differs')
    file = (ROOT / reference['source']['path']).resolve(strict=True)
    if not in_project(file, ROOT) or file.stat().st_size > 1024 * 1024:
        raise ValueError('small project evaluation supplement required')
    raw = file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference['source']['sha256']:
        raise ValueError('effect display source changed')
    value = json.loads(raw)
    if (value.get('schema') != 'score-evaluation-view-v1'
            or value.get('archive_id') != archive_id
            or value.get('evaluation_standard') != 'score-review-standard-v6-20261025'
            or any(value.get(k) != tracking.get(k) for k in
                   ('symbol', 'model_version', 'model_definition_id', 'tracking_id'))):
        raise ValueError('evaluation supplement belongs to another model or standard')
    old = value['primary']
    if old['n'] != primary['n'] or not math.isclose(old['G'], primary['G'], abs_tol=1e-12, rel_tol=0):
        raise ValueError('supplement does not reproduce the installed one-year evaluation')
    aux = value['auxiliary']
    if (aux['ranking_horizon_months'] != 12 or aux['outcome_horizon_months'] != 36
            or aux['return_unit'] != 'annualized_simple_cash_excess_return'
            or aux['affects_selection'] is not False or aux['n'] < 1
            or not math.isfinite(aux['G']) or {g['group'] for g in aux['groups']} != {'high', 'middle', 'low', 'all'}):
        raise ValueError('same-score three-year auxiliary definition differs')
    groups = {g['group']: g for g in aux['groups']}
    if (sum(groups[k]['n'] for k in ('high', 'middle', 'low')) != aux['n']
            or groups['all']['n'] != aux['n']
            or not math.isclose(groups['high']['excess'] - groups['all']['excess'], aux['G'], abs_tol=1e-12, rel_tol=0)):
        raise ValueError('auxiliary groups or G differ')
    for group in aux['groups']:
        if (not math.isfinite(group['mean_return']) or not math.isfinite(group['excess'])
                or not 0 <= group['principal_loss_frequency'] <= 1
                or not 0 <= group['mean_holding_drawdown'] <= 1):
            raise ValueError('auxiliary return/risk values invalid')
    if aux.get('reference'):
        other = aux['reference']
        if other['n'] != aux['n'] or not math.isfinite(other['G']) or not isinstance(other['candidate_id'], str):
            raise ValueError('auxiliary reference cohort differs')
    return value


def reviewed_effects(effects, history, tracking):
    """Keep original v6 results; add only explicitly reviewed display evidence."""
    reference = (history or {}).get('effect_review')
    if not reference or effects.get('status') != 'available':
        return effects
    try:
        value = evaluation_source(reference, tracking, effects['archive_id'], effects['historical'])
        definition = history['diagnostics']['quality_v3']['meaning']['definition']
        context = dict(effects['context'], evidence_scope=value['evidence_scope'],
                       research_limitations=definition['limitations'])
        return dict(effects, context=context,
                    historical=dict(effects['historical'], auxiliary=value['auxiliary']),
                    display_review_id=history['display_review_id'])
    except (OSError, ValueError, KeyError, TypeError):
        return dict(effects, display_review_error='补充分值评价未通过版本或完整性核验，三年辅助资料暂停展示。')

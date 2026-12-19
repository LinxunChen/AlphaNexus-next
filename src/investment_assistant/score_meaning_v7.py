"""Three basic quality dimensions; strategy remains functional acceptance."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

from . import score_basic_quality as basic
from . import score_meaning_v2, score_meaning_v4, score_meaning_v6

ROOT = Path(__file__).resolve().parents[2]
STANDARD, QUALITY = 'score-meaning-v7', 'asset-score-quality-v8'
_status = basic.status


def policy():
    return {**score_meaning_v6.policy(), **json.loads((ROOT / 'research/contracts/score-meaning-v7.json').read_text())}


def implementation_bindings():
    names = ['src/investment_assistant/score_meaning_v7.py', 'src/investment_assistant/score_basic_quality.py',
             'research/contracts/score-meaning-v7.json', 'research/contracts/score-meaning-v7.md',
             'research/contracts/score-quality-v8.json']
    return {**score_meaning_v6.implementation_bindings(),
            **{n: hashlib.sha256((ROOT / n).read_bytes()).hexdigest() for n in names}}


def adopt(definition, *, reason='review_existing_mapping'):
    d = score_meaning_v6.adopt(definition, reason=reason)
    d['acceptance_revision'] = policy()['revision']
    return d


def rank_review(outcomes, reference, *, sampling_role='primary', max_stress_comparisons=None):
    from .score_rank_review import review as full_review
    return basic.rank_result(full_review(outcomes, reference, sampling_role=sampling_role,
                                        max_stress_comparisons=max_stress_comparisons))


def review(definition, calibration, rows, daily, rank_reference):
    if definition.get('acceptance_revision') != policy()['revision']:
        raise ValueError('explicit basic-quality revision required')
    legacy = deepcopy(definition)
    legacy['acceptance_revision'] = score_meaning_v6.policy()['revision']
    old = score_meaning_v6.review(legacy, calibration, rows, daily, rank_reference)
    return from_review(old, definition=definition)


def value_details(base, values):
    bands = base['bands']
    middle = bands['middle']
    counts = '/'.join(str(bands[k]['n']) for k in ('low', 'middle', 'high'))
    reason = f'固定低/中/高档{counts}例。'
    if not all(b['sufficient'] for b in bands.values()):
        reason += '部分分档未达到每档12例及3个买入年份，完整值准证据不足。'
    if middle['sufficient']:
        reason += f'中档相对全部案例均值偏差{middle["advantage"]*100:+.2f}pp。'
    if values['band_order'] == 'not_passed':
        reason += '有支持的分档顺序或高低差未满足要求。'
    if values['high_group_risk'] == 'not_passed':
        reason += '高档风险高于全部案例。'
    tests = base['neutral_year_tests']
    limit = policy()['semantic_rules']['neutral_stress_tolerance']
    failed = [t for t in tests if t['sufficient'] and t['difference'] is not None and abs(t['difference']) > limit]
    missing = [t for t in tests if not t['sufficient'] or t['difference'] is None]
    notes = []
    if failed:
        worst = max(failed, key=lambda t: abs(t['difference']))
        notes.append(dict(kind='neutral_year_sensitivity', qualification_gate=False,
            reason=f'删年中档偏差超4pp的场景{len(failed)}个；最大偏差{worst["difference"]*100:+.2f}pp，剩余中档{worst["n"]}例。'))
    if missing:
        notes.append(dict(kind='neutral_year_support', qualification_gate=False,
                          reason=f'{len(missing)}个删年场景中档支持不足；不认定稳定，也不否决完整样本。'))
    return reason, notes


def from_review(old, *, definition=None):
    """Versioned reclassification of complete saved arithmetic, without refitting."""
    rank = basic.rank_result(old['source_rank_review'])
    value = {k: old['checks'][k] for k in ('neutrality', 'band_support', 'band_order', 'high_group_risk')}
    value_state = _status([*value.values(), old['checks']['strict_order'], old['checks']['fixed_final_mapping']])
    year = old['diagnostics']['neutral_year_sensitivity']
    reason, warnings = value_details(old['semantic_review'], value)
    if any(old['checks'][k] != 'passed' for k in ('strict_order', 'fixed_final_mapping')):
        reason = '全期排序、原并列或固定映射未通过核验。'
    checks = {k: v for k, v in old['checks'].items() if k not in {'remaining_year_support', 'neutral_year_sensitivity'}}
    checks.update(value, source_rank=rank['status'])
    state = _status(checks.values())
    quality = basic.quality_checks(rank, value_state, checks['distribution_investigation'],
                                   value_warnings=warnings, value_reason=reason)
    d = definition or adopt(old['definition'])
    result = dict(old, standard_id=STANDARD, quality_standard=QUALITY, definition=d,
                  acceptance_revision=policy()['revision'], checks=checks, objective_status=state,
                  release_eligible=state == 'passed' and not old.get('research_only'),
                  implementation=implementation_bindings(), source_rank_review=rank, value_status=value_state,
                  quality_checks=quality, eligibility_scope='主评价基本质量；压力诊断及策略功能验收分别记录')
    result.pop('four_checks', None)
    result['diagnostics'] = dict(old['diagnostics'], neutral_year_sensitivity=dict(year, qualification_gate=False),
                                 original_standard=old['standard_id'], original_verdict=old['objective_status'])
    return result


def review_observations(definition, rows, daily, rank_reference):
    """Same shared economics for fixed scores; does not certify a new mapping."""
    import pandas as pd

    from . import score_distribution

    rows, days = pd.DataFrame(rows), pd.DataFrame(daily)
    distribution = score_distribution.review(days, market=definition['market'],
        start=definition['daily_start'], end=definition['daily_end'], rules=score_distribution.active_policy())
    investigation = score_meaning_v6.distribution_investigation(definition, distribution)
    rank = rank_review(rows, rank_reference, sampling_role=definition['sampling_role'])
    if rows.empty:
        base, value_state, warnings, reason = None, 'insufficient', [], '原生完整一年成熟案例为0，三档支持不足。'
    else:
        base = score_meaning_v2.evaluate_objective(definition, rows, days, integrity=distribution['status'])
        values = score_meaning_v6.value_checks(base)
        value_state = _status(values[k] for k in ('neutrality', 'band_support', 'band_order', 'high_group_risk'))
        reason, warnings = value_details(base, values)
    return dict(standard_id=STANDARD, quality_standard=QUALITY, definition=definition,
        source_rank_review=rank, semantic_review=base, distribution_review=distribution,
        quality_checks=basic.quality_checks(rank, value_state, _status([distribution['status'], investigation]),
                                           value_warnings=warnings, value_reason=reason),
        implementation=implementation_bindings(), release_eligible=False,
        eligibility_scope='既有固定评分研究重评；不授予新映射、来源、PIT或发布资格')


def audit_file(plan_path, directory):
    plan = json.loads(Path(plan_path).read_text())
    return score_meaning_v2.audit_file(plan_path, directory, reviewer=review,
                                      input_keys=score_meaning_v4._keys(plan['definition']))


def verify_artifact(report_path, asset, model_definition_id, *, root=None, require_passed=True):
    path = Path(report_path)
    saved = json.loads(path.read_text())
    raw = json.loads((path.parent / 'plan.json').read_text())
    if root is not None and any(not (path.parent / r['path']).resolve().is_relative_to(Path(root).resolve()) for r in raw['inputs'].values()):
        raise ValueError('release score inputs must remain within the project')
    plan, inputs = score_meaning_v2._inputs(path.parent / 'plan.json', score_meaning_v4._keys(raw['definition']))
    actual = review(plan['definition'], *(inputs[k] for k in score_meaning_v4._keys(plan['definition'])))
    if actual != saved or actual['asset'] != asset or actual['model_definition_id'] != model_definition_id:
        raise ValueError('basic-quality artifact differs from recomputation')
    if actual.get('research_only') or (require_passed and not actual['release_eligible']):
        raise ValueError('basic score prerequisite not passed')
    if any(actual['checks'].get(k) != 'passed' for k in ('integrity', 'strict_order', 'fixed_final_mapping', 'distribution_investigation')):
        raise ValueError('auxiliary integrity and investigation must be complete')
    return actual

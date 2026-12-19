"""序准、值准、分布、策略: restored support and deletion requirements."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

from . import score_meaning_v2, score_meaning_v4, score_meaning_v5, score_rank_review
from .score_check_labels import summary

ROOT = Path(__file__).resolve().parents[2]
STANDARD, QUALITY = 'score-meaning-v6', 'asset-score-quality-v7'


def policy():
    from .score_rank_support import rules
    base = json.loads((ROOT / 'research/contracts/score-meaning-v6.json').read_text())
    support = rules()
    base.update(revision=support['acceptance_revision'], rank_support_standard_id=support['standard_id'])
    return base


def implementation_bindings():
    names = ['src/investment_assistant/score_meaning_v6.py', 'src/investment_assistant/score_rank_review.py',
             'src/investment_assistant/score_check_labels.py', 'research/contracts/score-meaning-v6.json',
             'research/contracts/score-quality-v7.json', 'research/contracts/score-checks-active.json',
             'research/contracts/score-rank-support-v1.json', 'src/investment_assistant/score_rank_support.py',
             'research/contracts/limited-score-research-v1.json']
    return {**score_meaning_v5.implementation_bindings(),
            **{n: hashlib.sha256((ROOT / n).read_bytes()).hexdigest() for n in names}}


def adopt(definition, *, reason='review_existing_mapping'):
    d = score_meaning_v5.adopt(definition, reason=reason)
    d['acceptance_revision'] = policy()['revision']
    d['meaning_reference'] = 'unselected_same_cohort'
    d['rank_support_standard_id'] = policy()['rank_support_standard_id']
    return d


def _status(values):
    return ('not_passed' if 'not_passed' in values else 'insufficient' if 'insufficient' in values
            else 'pending' if 'pending' in values else 'passed')


def value_checks(base):
    """Fail supported counterexamples even if another deletion has insufficient support."""
    bands = base['bands']
    checks = {k: base['checks'][k] for k in ('neutrality', 'high_group_risk')}
    checks['band_support'] = 'passed' if all(b['sufficient'] for b in bands.values()) else 'insufficient'
    # Preserve every supported adjacent/high-low counterexample; unknown is not a pass.
    failures = any(bands[a]['sufficient'] and bands[b]['sufficient'] and
                   bands[b]['actual_mean'] <= bands[a]['actual_mean']
                   for a, b in [('low', 'middle'), ('middle', 'high')])
    if bands['low']['sufficient'] and bands['high']['sufficient']:
        failures |= bands['high']['actual_mean'] - bands['low']['actual_mean'] < policy()['semantic_rules']['minimum_delta']
    checks['band_order'] = 'not_passed' if failures else checks['band_support']
    tests = base['neutral_year_tests']
    limit = policy()['semantic_rules']['neutral_stress_tolerance']
    failed = [t for t in tests if t['sufficient'] and t['difference'] is not None and abs(t['difference']) > limit]
    missing = [t for t in tests if not t['sufficient'] or t['difference'] is None]
    checks['neutral_year_sensitivity'] = 'not_passed' if failed else 'insufficient' if missing or not tests else 'passed'
    return checks


def distribution_investigation(definition, distribution):
    """Document inspected shape, without reinstating universal numeric shape vetoes."""
    review = definition.get('distribution_investigation')
    if not review:
        return 'pending'
    expected = hashlib.sha256(json.dumps(distribution['full_period'], sort_keys=True, allow_nan=False).encode()).hexdigest()
    if review.get('full_period_sha256') != expected:
        raise ValueError('distribution investigation must bind the actual full-period diagnostics')
    needed = {'concentration', 'endpoints', 'jumps', 'drift'}
    if set(review.get('findings', {})) != needed:
        raise ValueError('all four distribution investigation topics required')
    for note in review['findings'].values():
        if note.get('status') not in {'explained', 'unresolved', 'error'} or not note.get('reason') or not note.get('evidence'):
            raise ValueError('distribution findings require status, reason and evidence')
    states = [x['status'] for x in review['findings'].values()]
    return 'not_passed' if 'error' in states else 'pending' if 'unresolved' in states else 'passed'


def review(definition, calibration, rows, daily, rank_reference):
    research = definition.get('research_policy')
    if research is not None and research != 'limited-score-research-v1':
        raise ValueError('unknown limited research policy')
    if (definition.get('acceptance_revision') != policy()['revision'] or definition.get('meaning_reference') != 'unselected_same_cohort'
            or definition.get('rank_support_standard_id') != policy()['rank_support_standard_id']):
        raise ValueError('explicit current four-check revision and meaning reference required')
    legacy = deepcopy(definition)
    legacy['acceptance_revision'] = score_meaning_v5.policy()['revision']
    old = score_meaning_v5.review(legacy, calibration, rows, daily, rank_reference)
    value = value_checks(old['semantic_review'])
    rank = score_rank_review.review(rows, rank_reference, sampling_role=definition['sampling_role'])
    checks = {**old['checks'], **value, 'source_rank': rank['status']}
    investigation = distribution_investigation(definition, old['distribution_review'])
    checks['distribution_investigation'] = investigation
    status = _status(checks.values())
    result = dict(old, standard_id=STANDARD, quality_standard=QUALITY, definition=definition,
                  acceptance_revision=policy()['revision'], checks=checks, objective_status=status,
                  release_eligible=status == 'passed' and research is None, implementation=implementation_bindings(),
                  source_rank_review=rank, value_status=_status(value.values()),
                  four_checks=summary(rank, _status(value.values()), investigation),
                  eligibility_scope='序准、值准与分布审核；策略和八项发布检查另验；不修改既有发布')
    result['diagnostics'] = dict(old['diagnostics'], neutral_year_sensitivity=dict(
        status=value['neutral_year_sensitivity'], qualification_gate=True, tests=old['semantic_review']['neutral_year_tests']))
    if research is not None:
        result.update(research_only=True, eligibility_scope='有限研究诊断；各项判定保留，不授予评分或发布资格')
    return result


def audit_file(plan_path, directory):
    plan = json.loads(Path(plan_path).read_text())
    return score_meaning_v2.audit_file(plan_path, directory, reviewer=review,
                                      input_keys=score_meaning_v4._keys(plan['definition']))


def verify_artifact(report_path, asset, model_definition_id, *, root=None):
    path = Path(report_path)
    saved = json.loads(path.read_text())
    raw = json.loads((path.parent / 'plan.json').read_text())
    if root is not None and any(not (path.parent / r['path']).resolve().is_relative_to(Path(root).resolve()) for r in raw['inputs'].values()):
        raise ValueError('release score inputs must remain within the project')
    plan, inputs = score_meaning_v2._inputs(path.parent / 'plan.json', score_meaning_v4._keys(raw['definition']))
    actual = review(plan['definition'], *(inputs[k] for k in score_meaning_v4._keys(plan['definition'])))
    if actual != saved or actual['asset'] != asset or actual['model_definition_id'] != model_definition_id:
        raise ValueError('four-check artifact differs from recomputation')
    if actual.get('research_only'):
        raise ValueError('limited research artifact cannot qualify a release')
    if not actual['release_eligible']:
        raise ValueError('four-check score prerequisite not passed: ' + str(actual['four_checks']))
    return actual

"""Algorithm-stage exit: full shared rank checks, frozen evidence, no mapping or DB."""

import re
from copy import deepcopy
from pathlib import Path

import numpy as np
import pandas as pd

from . import forecast_opportunity as economics
from . import score_iteration as iteration
from .artifact_jobs import budgeted_research
from .artifact_store import copy_file, copy_tree
from .score_effects import clean
from .score_meaning_v7 import rank_review
from .score_phase_coverage import validate as validate_cohort

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = 'score-algorithm-review-v1'
PHASES = ('month_end', 'day5', 'day10', 'day15')


def bindings():
    names = ['score_basic_quality', 'score_meaning_v7', 'score_algorithm_review', 'score_rank_review', 'score_rank_support', 'forecast_opportunity',
             'forecast_research', 'forecast_comparison', 'frozen_signal_review', 'score_phase_coverage', 'market_clock']
    paths = ['src/investment_assistant/'+name+'.py' for name in names]
    paths += ['src/investment_assistant/'+name+'.py' for name in ['artifact_store','artifact_jobs']]
    paths += ['research/contracts/'+name+'.json' for name in [
        'score-stages-v1', 'score-review-standard-v6', 'score-meaning-v6', 'score-meaning-v7', 'score-quality-v8', 'score-rank-support-v1', 'score-checks-active']]
    return {p: iteration.sha(ROOT/p) for p in paths}


def phase(case, definition):
    return 'month_end' if case['role']=='primary' else definition['sampling_phase']


def fingerprint(definition, frames):
    """Bind source/economics; changing a terminal mapping or its calibration is separate."""
    from .score_meaning_v2 import digest
    fields = ['asset', 'market', 'clock', 'sampling_role', 'daily_start', 'daily_end', 'evaluation_cutoff']
    daily, ref, rows = frames['daily'], frames['rank_reference'], frames['outcomes']
    outcome_fields = ['signal_date', 'entry_date', 'exit_date', 'simple_excess', 'log_return', 'drawdown']
    outcome_fields += [k for k in ['log_excess', 'horizon', 'included_in_evaluation'] if k in rows]
    return digest(dict(definition={k: definition[k] for k in fields},
        semantics={k: definition.get(k) for k in ['currency', 'cash', 'return_definition', 'horizon_months', 'acceptance_revision', 'rank_reference']},
        daily=daily[['date', 'raw_signal']].to_dict('records'), reference=ref[['date', 'value']].to_dict('records'),
        outcomes=rows[outcome_fields].to_dict('records')))


def _layout(plan, definitions):
    clocks = plan.get('clocks', [])
    if (not clocks or len(set(clocks))!=len(clocks) or plan.get('primary_clock') not in clocks
            or not plan.get('algorithm_definition_id')):
        raise ValueError('predeclare algorithm definition, all clocks and primary clock')
    expected = {(clock, p) for clock in clocks for p in PHASES}
    actual = [(c['clock'], phase(c, d)) for c, d in zip(plan['cases'], definitions, strict=True)]
    if set(actual)!=expected or len(actual)!=len(expected):
        raise ValueError('algorithm research requires every declared clock and native monthly phase exactly once')


@budgeted_research
def freeze(plan_path, directory):
    plan_path, directory = Path(plan_path).resolve(), Path(directory).resolve()
    plan = iteration.read(plan_path)
    if (plan.get('schema_version')!=SCHEMA or plan.get('purpose')!='ordinary_return_opportunity'
            or not plan.get('asset') or not plan.get('cases') or not plan.get('development_evidence')
            or not plan.get('algorithm_definition')):
        raise ValueError('explicit finite algorithm review and prior research evidence required')
    comparison = plan.get('comparison', {})
    if comparison.get('mode') not in {'initial_algorithm', 'upgrade_existing'}:
        raise ValueError('declare initial qualification or existing-algorithm upgrade comparison')
    if comparison['mode']=='upgrade_existing' and (not comparison.get('reference_model_definition_id')
            or not isinstance(comparison.get('G_tolerance'), (int,float))
            or not np.isfinite(comparison['G_tolerance']) or comparison['G_tolerance']<0):
        raise ValueError('upgrade review requires original model and preregistered G tolerance')
    definitions, loaded = [], []
    ids = [c['id'] for c in plan['cases']]
    if len(set(ids))!=len(ids) or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', v) for v in ids):
        raise ValueError('unique safe algorithm-review case IDs required')
    budget = plan['budget']
    if len(ids)>budget['max_cases'] or not isinstance(budget['max_stress_comparisons'], int) or budget['max_stress_comparisons']<=0:
        raise ValueError('finite case and deletion budget required')
    for c in plan['cases']:
        source = (plan_path.parent/c['plan']).resolve(strict=True)
        d, frames = iteration._load_case(source)
        rows = frames['outcomes']
        if (d.get('horizon_months')!=12 or d.get('return_definition')!='annualized_simple_cash_excess_return'
                or ('horizon' in rows and not rows.horizon.eq(12).all())
                or ('included_in_evaluation' in rows and not rows.included_in_evaluation.eq(True).all())):
            raise ValueError('complete one-year ordinary-return cohort required; no excluded origins')
        identity = c['sample_identity']
        from .score_meaning_v7 import policy
        if (identity.get('kind')!='native' or identity.get('subject')!=plan['asset']
                or identity.get('product_asset')!=plan['asset'] or d['asset']!=plan['asset']
                or d['clock']!=c['clock'] or d['sampling_role']!=c['role']
                or d['rank_reference']['model_definition_id']!=plan['algorithm_definition_id']
                or d['acceptance_revision']!=policy()['revision']):
            raise ValueError('algorithm scope requires matching native subject, clock, role and definition')
        definitions.append(d)
        loaded.append(source)
    _layout(plan, definitions)
    for key in ['algorithm_definition', 'development_evidence']:
        item = plan[key]
        source = (plan_path.parent/item['path']).resolve(strict=True)
        if iteration.sha(source)!=item['sha256']:
            raise ValueError('algorithm definition or prior development evidence changed')
    directory.mkdir(parents=True, exist_ok=False)
    frozen = deepcopy(plan)
    copy_tree(ROOT/'src', directory/'runtime/src')
    copy_tree(ROOT/'research/contracts', directory/'runtime/research/contracts')
    for key in ['algorithm_definition', 'development_evidence']:
        item = frozen[key]
        source = (plan_path.parent/item['path']).resolve(strict=True)
        target = directory/(key+source.suffix)
        copy_file(source, target)
        item['path'] = target.name
    for c, source in zip(frozen['cases'], loaded, strict=True):
        raw = iteration.read(source)
        folder = directory/'cases'/c['id']
        folder.mkdir(parents=True)
        for key, item in raw['inputs'].items():
            original = (source.parent/item['path']).resolve(strict=True)
            target = folder/(key+'.csv')
            copy_file(original, target)
            item.update(path=target.name, sha256=iteration.sha(target))
        iteration.write(folder/'plan.json', raw)
        c['plan'] = str((folder/'plan.json').relative_to(directory))
        if comparison['mode']=='upgrade_existing':
            item = c['prior_rank_reference']
            original = (plan_path.parent/item['path']).resolve(strict=True)
            if iteration.sha(original)!=item['sha256']:
                raise ValueError('old algorithm reference changed')
            target = folder/'prior-rank.csv'
            copy_file(original, target)
            item.update(path=str(target.relative_to(directory)))
    frozen['rule_fingerprint'] = bindings()
    frozen['source_plan_sha256'] = iteration.sha(plan_path)
    iteration.write(directory/'registration.json', frozen)
    files = [p for base in ['runtime', 'cases'] for p in (directory/base).rglob('*') if p.is_file()]
    files += [directory/'registration.json']+[directory/frozen[key]['path'] for key in ['algorithm_definition','development_evidence']]
    iteration.write(directory/'freeze.json', {str(p.relative_to(directory)): iteration.sha(p) for p in files})
    return dict(status='frozen', stage='评分算法研究阶段', directory=str(directory), changes_live_state=False)


def _verify(directory):
    plan = iteration.read(directory/'registration.json')
    if plan['rule_fingerprint']!=bindings():
        raise ValueError('algorithm rules/implementation differ; use frozen runtime for history, reassess new admission')
    for name, h in iteration.read(directory/'freeze.json').items():
        if iteration.sha(directory/name)!=h:
            raise ValueError('frozen algorithm evidence changed: '+name)
    return plan


@budgeted_research
def run(directory):
    directory = Path(directory).resolve()
    plan = _verify(directory)
    if (directory/'result.json').exists():
        result = iteration.read(directory/'result.json')
        if iteration.sha(directory/'result.json')!=iteration.read(directory/'completion.json')['result_sha256']:
            raise ValueError('algorithm review result changed')
        for name, h in result['result_files'].items():
            if iteration.sha(directory/name)!=h:
                raise ValueError('algorithm rank evidence changed')
        return result
    standard = iteration.read(ROOT/'research/contracts/score-review-standard-v6.json')
    prepared, projected = [], 0
    for case in plan['cases']:
        d, f = iteration._load_case(directory/case['plan'])
        coverage = validate_cohort(d, f['outcomes'], phase(case, d))
        dates = f['daily'].date.tolist()
        from .market_clock import sessions
        if dates!=sessions(d['daily_start'], d['daily_end'], d['market']):
            raise ValueError('complete native daily algorithm path required')
        ref = f['rank_reference']
        if (ref.date.duplicated().any() or ref.date.tolist()!=dates
                or not np.isfinite(ref.value).all()
                or not np.array_equal(f['daily'].raw_signal, ref.value)):
            raise ValueError('daily algorithm and frozen ranking reference must agree exactly')
        for key, value in [('asset',plan['asset']), ('clock',case['clock']), ('model_definition_id',plan['algorithm_definition_id'])]:
            if key not in ref or not ref[key].eq(value).all():
                raise ValueError('original algorithm reference identity differs')
        n = len(f['outcomes'])
        required = n+3+f['outcomes'].entry_date.str[:4].nunique()+len(economics.calendar_years(f['outcomes']))
        projected += required*(4 if plan['comparison']['mode']=='upgrade_existing' else 1)
        prepared.append((case, d, f, coverage))
    if projected>plan['budget']['max_stress_comparisons']:
        raise ValueError('complete algorithm deletion budget required before evaluation; no truncation')
    records, files, comparisons = [], {}, 0
    for case, d, f, coverage in prepared:
        rank = rank_review(f['outcomes'], f['rank_reference'], sampling_role=case['role'])
        comparisons += rank.get('stress_comparisons', 0)
        comparison = None
        if plan['comparison']['mode']=='upgrade_existing' and rank['full'] is not None:
            item = case['prior_rank_reference']
            old = pd.read_csv(directory/item['path'], float_precision='round_trip', dtype={'asset': str, 'clock': str, 'model_definition_id': str})
            if (iteration.sha(directory/item['path'])!=item['sha256'] or old.date.tolist()!=f['daily'].date.tolist()
                    or 'model_definition_id' not in old or not old.model_definition_id.eq(plan['comparison']['reference_model_definition_id']).all()):
                raise ValueError('complete same-window old algorithm identity required')
            if 'asset' not in old or 'clock' not in old or not old.asset.eq(plan['asset']).all() or not old.clock.eq(case['clock']).all():
                raise ValueError('old algorithm subject or clock differs')
            previous = rank_review(f['outcomes'], old, sampling_role=case['role'])
            comparisons += previous['stress_comparisons']
            cells = []
            for model_id, result, reference in [(plan['algorithm_definition_id'], rank, f['rank_reference']),
                    (plan['comparison']['reference_model_definition_id'], previous, old)]:
                rows = f['outcomes'].copy()
                rows['prediction'] = reference.set_index('date').value.reindex(rows.signal_date).to_numpy()
                if 'log_excess' not in rows:
                    cash = np.expm1(rows.log_return)-rows.simple_excess
                    rows['log_excess'] = rows.log_return-np.log1p(cash)
                rows['training_applicable'], rows['training_n'] = False, 0
                _, frame = economics.screen(rows, result['applied_support'], standard, prediction_target=economics.ORDINAL_TARGET)
                cells.append(dict(**result['full'], **result['stress'], rows=clean(frame.to_dict('records')),
                    candidate_id=model_id, clock=case['clock']))
            candidate_cell, reference_cell = cells
            comparison = economics.compare(candidate_cell, reference_cell, rank['applied_support'], plan['comparison'], standard['opportunity_review'])
            comparisons += len(comparison['tests'])
        record = dict(id=case['id'], clock=case['clock'], phase=phase(case,d),
            source_fingerprint=fingerprint(d,f), coverage=coverage, rank_status=rank['status'], comparison=comparison,
            report='reviews/'+case['id']+'.json')
        target = directory/record['report']
        iteration.write(target, rank)
        files[record['report']] = iteration.sha(target)
        records.append(record)
    if comparisons>plan['budget']['max_stress_comparisons']:
        raise ValueError('algorithm deletion budget exceeded')
    statuses = [r['rank_status'] for r in records if r['clock'] == plan['primary_clock'] and r['phase'] == 'month_end']
    pairings = [r['comparison']['overall_conclusion'] for r in records if r['comparison']]
    status = ('not_passed' if 'not_passed' in statuses or 'no_upgrade' in pairings
              else 'insufficient' if 'insufficient' in statuses or 'insufficient' in pairings else 'passed')
    result = dict(schema_version=SCHEMA, stage='评分算法研究阶段', asset=plan['asset'],
        algorithm_definition_id=plan['algorithm_definition_id'], clocks=plan['clocks'], primary_clock=plan['primary_clock'],
        status=status, mapping_eligible=status=='passed', comparison_mode=plan['comparison']['mode'],
        cases=records, stress_comparisons=comparisons, result_files=files, new_financial_candidates=0,
        independent_evidence='unverified', changes_live_state=False,
        next_stage='评分映射阶段' if status=='passed' else '评分算法研究阶段')
    _verify(directory)
    iteration.write(directory/'result.json', result)
    iteration.write(directory/'completion.json', dict(result_sha256=iteration.sha(directory/'result.json')))
    return result


def admission(path, *, asset, algorithm_definition_id, cases):
    """Reuse only exactly the admitted algorithm paths and economic cohorts."""
    path = Path(path).resolve(strict=True)
    if path.name!='result.json':
        raise ValueError('algorithm review must reference its bound result.json')
    result = run(path.parent)
    if (result['status']!='passed' or result['asset']!=asset
            or result['algorithm_definition_id']!=algorithm_definition_id):
        raise ValueError('passed matching algorithm research required before formal score mapping')
    expected = {(r['clock'],r['phase']): r for r in result['cases']}
    actual = {}
    for c, d, frames in cases:
        key = c['clock'],phase(c,d)
        if key in actual or key not in expected or fingerprint(d,frames)!=expected[key]['source_fingerprint']:
            raise ValueError('algorithm source path, outcomes or declared scope changed; return to algorithm research')
        actual[key] = iteration.read(path.parent/expected[key]['report'])
    if set(actual)!=set(expected):
        raise ValueError('all algorithm-admitted clocks/phases required for mapping')
    return result, actual


def execute_frozen(directory):
    import json
    import os
    import subprocess
    import sys

    directory = Path(directory).resolve()
    code = ('import json,sys;from investment_assistant.score_algorithm_review import run;'
            'print(json.dumps(run(sys.argv[1]),ensure_ascii=False,allow_nan=False))')
    result = subprocess.run([sys.executable, '-B', '-c', code, str(directory)], cwd=directory,
        env=dict(os.environ, PYTHONPATH=str(directory/'runtime/src'), PYTHONDONTWRITEBYTECODE='1'),
        capture_output=True, text=True, check=False)
    if result.returncode:
        raise ValueError('frozen algorithm review failed: '+result.stderr[-1800:])
    return json.loads(result.stdout)

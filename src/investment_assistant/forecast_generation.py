"""Immutable fixed or explicitly scheduled generation; evaluation stays shared."""
import shutil
from copy import deepcopy
from pathlib import Path

import numpy as np
import pandas as pd

from . import linear_forecasts as linear
from . import long_horizon_research as labels
from .score_research_workflow import clean, read, sha, write

SCHEMA = 'fixed-generation-v1'
SCHEDULED_SCHEMA = 'scheduled-generation-v1'
MULTI_SCHEMA = 'multi-horizon-generation-v1'
MULTI_CONTRACT = 'research/contracts/multi-horizon-research-v1.json'
TARGETS = ('annualized_simple_cash_excess_return', 'annualized_log_cash_excess_return')
STATE_CONTRACT = 'research/contracts/state-qualified-generation-v1.json'
CLOSE_CONTRACT = 'research/contracts/close-entry-information-v1.json'
SCHEDULED_CONTRACT = 'research/contracts/scheduled-generation-v1.json'


def holding_labels(plan, arrays, horizon):
    return labels.holding_labels(arrays, horizon,
        entry_timing=plan.get('holding_execution', 'next_session_open'))


def canonical_inputs(snapshot, calendar_csv, directory, market):
    """Convert legacy object-date archives using an explicit frozen date companion, without pickle."""
    snapshot, calendar_csv, directory = Path(snapshot), Path(calendar_csv), Path(directory)
    if directory.exists():
        raise ValueError('new immutable conversion directory required')
    days = pd.read_csv(calendar_csv, dtype={'date': str})['date'].to_numpy(dtype='U10')
    with np.load(snapshot, allow_pickle=False) as saved:
        arrays = {k: saved[k].copy() for k in ('opens','closes','cash_daily_factor','decision_dates','execution_indices','month_end_indices')}
    if arrays['opens'].shape != days.shape:
        raise ValueError('explicit date companion length differs')
    directory.mkdir(parents=True)
    np.savez(directory/'inputs.npz', dates=days, **arrays)
    try:
        labels.load_inputs(directory/'inputs.npz', market)
    except ValueError:
        # Preserve the failed conversion for diagnosis; it has no successful receipt.
        raise ValueError('date companion does not match full native calendar and frozen monthly endpoints') from None
    shutil.copyfile(snapshot, directory/'original.npz')
    shutil.copyfile(calendar_csv, directory/('dates'+''.join(calendar_csv.suffixes)))
    result = dict(schema_version='canonical-inputs-v1', market=market,
        inputs='inputs.npz', inputs_sha256=sha(directory/'inputs.npz'),
        original=dict(source=str(snapshot.resolve()), sha256=sha(snapshot)),
        calendar=dict(source=str(calendar_csv.resolve()), sha256=sha(calendar_csv)),
        conversion='dates from explicit frozen companion; numeric arrays unchanged; pickle never loaded',
        scope='technical conversion, source identity/currency and historical PIT still require provenance', changes_live_state=False)
    write(directory/'conversion.json', result, exclusive=True)
    return result


def training_diagnostic(frame, training_dates, inference_dates, states):
    """Coverage is a limitation, never an outcome-based training filter."""
    train = frame.reindex(training_dates)
    future = frame.reindex(inference_dates)
    coverage = linear.training_state_coverage(frame, training_dates, states)
    ranges = {}
    for key in frame:
        low, high = train[key].min(), train[key].max()
        values = future[key]
        ranges[key] = dict(minimum=low, maximum=high,
                           outside_n=int(((values < low) | (values > high)).sum()),
                           missing_n=int(values.isna().sum()))
    return clean(dict(training_n=len(train), states=coverage, ranges=ranges,
                      coverage_status='limited' if any(not r['sufficient'] for r in coverage) else 'reviewed',
                      interpretation='descriptive coverage; no automatic change to training or selection'))


def validate(plan):
    if plan.get('schema_version') not in (SCHEMA, SCHEDULED_SCHEMA, MULTI_SCHEMA):
        raise ValueError('unsupported generation schema')
    for key in ('asset', 'currency', 'cash', 'sample_identity', 'historical_pit'):
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            raise ValueError('explicit asset identity required: ' + key)
    if plan['market'] not in ('US', 'CN') or plan['target'] not in TARGETS:
        raise ValueError('supported market and same-unit target required')
    if plan['target'] == TARGETS[1] and plan.get('prediction_use') != 'ranking_only':
        raise ValueError('legacy log predictions require ranking_only')
    if plan['schema_version'] == MULTI_SCHEMA:
        from .multi_horizon_research import validate_definition
        validate_definition(plan)
    elif sorted(plan['horizons']) != [12, 36]:
        raise ValueError('one-year selection and three-year labels required')
    if plan['schema_version'] != MULTI_SCHEMA and (
            'minimum_n_by_horizon' in plan['training'] or 'multi_horizon' in plan):
        raise ValueError('multi-horizon settings require their explicit schema')
    if not plan['features'] or not plan['provenance_files']:
        raise ValueError('declared clocks and input availability provenance required')
    train = plan['training']
    schedule = train.get('update_schedule')
    if plan['schema_version'] == SCHEDULED_SCHEMA:
        if (not isinstance(schedule, dict) or set(schedule) != {'kind', 'every_origins'}
                or schedule['kind'] != 'expanding' or type(schedule['every_origins']) is not int
                or schedule['every_origins'] < 1 or train.get('update_contract') != SCHEDULED_CONTRACT):
            raise ValueError('scheduled generation requires explicit expanding schedule and contract')
    elif schedule is not None or train.get('update_contract') is not None:
        raise ValueError('fixed-generation-v1 cannot silently schedule refits')
    require_states = train.get('require_state_coverage', False)
    if type(require_states) is not bool or (require_states and (
            not train.get('states') or train.get('state_coverage_contract') != STATE_CONTRACT)):
        raise ValueError('state-qualified generation needs nonempty states and its explicit contract')
    entry = plan.get('holding_execution', 'next_session_open')
    if entry not in ('next_session_open', 'next_session_close'):
        raise ValueError('explicit actual open or close entry required')
    if entry == 'next_session_close' and (plan.get('purpose') != 'information_research'
            or plan.get('holding_execution_contract') != CLOSE_CONTRACT):
        raise ValueError('close generation requires explicit information-research contract')
    if type(train['minimum_n']) is not int or train['minimum_n'] < 2:
        raise ValueError('explicit training support required')
    from datetime import date
    date.fromisoformat(train['fit_not_before'])
    for key, values in [('origins', plan['origins']), ('eligible_dates', plan['eligible_dates']),
                        ('training dates', train['eligible_dates'])]:
        if not values or values != sorted(set(values)):
            raise ValueError('nonempty ordered unique ' + key + ' required')
        for day in values:
            date.fromisoformat(day)
    if not set(train['eligible_dates']) <= set(plan['eligible_dates']):
        raise ValueError('training pool must belong to declared baseline history')
    for state in train['states']:
        if (state['operator'] not in ('lt', 'ge') or not np.isfinite(state['threshold'])
                or type(state['minimum_n']) is not int or state['minimum_n'] < 1):
            raise ValueError('valid predeclared state coverage required')
    budget = plan['budget']
    for key in ('max_fits', 'max_generated_rows', 'max_trials', 'max_complexity', 'max_solver_active_sets'):
        if type(budget[key]) is not int or budget[key] < 1:
            raise ValueError('explicit positive budget required: ' + key)
    candidates = plan['candidates']
    if not candidates or len({c['id'] for c in candidates}) != len(candidates):
        raise ValueError('unique explicit candidates required')
    for candidate in candidates:
        keys = candidate['features']
        terms = linear.basis_terms(keys, candidate.get('basis'))
        if not 1 <= len(keys) <= 9 or len(set(keys)) != len(keys):
            raise ValueError('implementation supports one to nine unique raw inputs')
        if len(terms) + 1 > budget['max_complexity']:
            raise ValueError('declared coefficient/intercept complexity exceeded')
        if not np.isfinite(candidate['ridge']) or candidate['ridge'] < 0:
            raise ValueError('nonnegative fixed ridge required')
        if set(candidate) - {'id', 'features', 'ridge', 'basis', 'training_loss', 'trial_id'}:
            raise ValueError('unsupported candidate setting; no hidden fit-date overrides')
    paths = len(candidates) * len(plan['features']) * len(plan['horizons'])
    import math
    repeats = math.ceil(len(plan['origins']) / schedule['every_origins']) if schedule else 1
    fits = paths * repeats
    sets = sum(2 ** len(linear.basis_terms(c['features'], c.get('basis'))) *
               (512 if c.get('training_loss') else 1) for c in candidates) * len(plan['features']) * len(plan['horizons']) * repeats
    if fits > budget['max_fits'] or paths * len(plan['origins']) > budget['max_generated_rows'] or sets > budget['max_solver_active_sets']:
        raise ValueError('generation/solver budget insufficient; never truncate')


def freeze(plan_path, directory):
    """Resolve relative sources once, then copy exact bytes and executable dependencies."""
    plan_path, directory = Path(plan_path).resolve(strict=True), Path(directory).resolve()
    plan = read(plan_path)
    validate(plan)
    if directory.exists():
        raise ValueError('new immutable generation directory required')
    def resolved(name):
        return (plan_path.parent / name).resolve(strict=True)
    ledger = read(resolved(plan['ledger']))
    trials = ledger['trials']
    if (not ledger.get('family_id') or len(trials) > plan['budget']['max_trials']
            or len({t['trial_id'] for t in trials}) != len(trials)):
        raise ValueError('unique cumulative ledger within budget required')
    for c in plan['candidates']:
        trial: dict = next((t for t in trials if t['trial_id'] == c['trial_id']), {})
        if trial.get('candidate_id') != c['id'] or trial.get('status') not in ('planned', 'evaluated'):
            raise ValueError('every generated candidate must bind cumulative trial identity')
    sources = dict(inputs=resolved(plan['inputs']), ledger=resolved(plan['ledger']),
                   **{'features:' + k: resolved(v) for k, v in plan['features'].items()},
                   **{'provenance:' + str(i): resolved(v) for i, v in enumerate(plan['provenance_files'])})
    required_contracts = ([STATE_CONTRACT] if plan['training'].get('require_state_coverage') else [])
    if plan.get('holding_execution') == 'next_session_close':
        required_contracts.append(CLOSE_CONTRACT)
    if plan['schema_version'] == SCHEDULED_SCHEMA:
        required_contracts.append(SCHEDULED_CONTRACT)
    if plan['schema_version'] == MULTI_SCHEMA:
        required_contracts.append(MULTI_CONTRACT)
    for relative in required_contracts:
        if Path(__file__).resolve().parents[2] / relative not in sources.values():
            raise ValueError('freeze explicit generation contracts in provenance')
    # Keep a runnable package, not just hashes of the currently active workspace.
    for code in Path(__file__).parent.glob('*.py'):
        sources['code:' + code.name] = code
    data = labels.load_inputs(sources['inputs'], plan['market'])
    valid_dates = set(holding_labels(plan, data, 12).signal_date)
    if not set(plan['origins'] + plan['eligible_dates']) <= valid_dates:
        raise ValueError('origins/history must belong to own input calendar')
    preflight = []
    for clock in plan['features']:
        frame = pd.read_csv(sources['features:' + clock], index_col=0, float_precision='round_trip')
        used = {k for c in plan['candidates'] for k in c['features']} | {s['feature'] for s in plan['training']['states']}
        if not frame.index.is_unique or list(frame.index) != sorted(frame.index) or not used <= set(frame):
            raise ValueError('unique ordered feature rows and declared state/input columns required')
        for horizon in plan['horizons']:
            grid = holding_labels(plan, data, horizon).set_index('signal_date')
            for candidate in plan['candidates']:
                report = dict(candidate_id=candidate['id'], clock=clock, horizon_months=horizon,
                              status='insufficient_training', calibration_date=None)
                for day in plan['origins']:
                    if day < plan['training']['fit_not_before']:
                        continue
                    mature = grid.loc[grid.index.isin(plan['training']['eligible_dates'])
                                      & grid.exit_date.notna() & (grid.exit_date <= day)]
                    x = frame.reindex(mature.index)[candidate['features']]
                    dates = mature.index[np.isfinite(x).all(axis=1)].tolist()
                    minimum = plan['training'].get('minimum_n_by_horizon', {}).get(str(horizon), plan['training']['minimum_n'])
                    if len(dates) >= minimum:
                        diagnostic = training_diagnostic(frame[sorted(used)], dates,
                            [d for d in plan['origins'] if d>=day], plan['training']['states'])
                        if plan['training'].get('require_state_coverage') and diagnostic['coverage_status'] == 'limited':
                            report.update(status='insufficient_state_coverage', **diagnostic)
                            continue
                        report.update(status='ready', calibration_date=day, **diagnostic)
                        break
                preflight.append(report)
    if plan['schema_version'] == MULTI_SCHEMA and any(
            r['status'] != 'ready' or r['calibration_date'] != plan['training']['fit_not_before'] for r in preflight):
        raise ValueError('multi-horizon heads must all fit at the exact registered initial date; no later completion')
    directory.mkdir(parents=True)
    files = {}
    for i, (key, source) in enumerate(sources.items()):
        dst = (directory/'recovery'/'investment_assistant'/key[5:] if key.startswith('code:')
               else directory/'inputs'/(str(i)+source.suffix))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dst)
        files[key] = dict(source=str(source), path=str(dst.relative_to(directory)), sha256=sha(dst))
    write(directory/'preflight-training.json', preflight, exclusive=True)
    (directory/'recover.py').write_text(
        '"""Exact saved generation; no live database or asset-index writes."""\n'
        'from pathlib import Path\nimport json, sys\n'
        'root=Path(__file__).resolve().parent\n'
        'sys.path.insert(0,str(root/"recovery"))\n'
        'from investment_assistant.forecast_generation import run\n'
        'print(json.dumps(run(root),ensure_ascii=False,indent=2))\n')
    write(directory/'registration.json', dict(schema_version=plan['schema_version'], plan=plan, files=files,
          preflight_sha256=sha(directory/'preflight-training.json'),
          recovery_entry_sha256=sha(directory/'recover.py'),
          plan_sha256=sha(plan_path), fits_per_candidate='scheduled' if plan['schema_version'] == SCHEDULED_SCHEMA else 1, changes_live_state=False), exclusive=True)
    write(directory/'registration-receipt.json', dict(sha256=sha(directory/'registration.json')), exclusive=True)
    return dict(status='frozen', directory=str(directory), asset=plan['asset'], changes_live_state=False,
                training_preflight=preflight)


def run(directory):
    directory = Path(directory)
    if read(directory/'registration-receipt.json')['sha256'] != sha(directory/'registration.json'):
        raise ValueError('frozen generation registration differs')
    registration = read(directory/'registration.json')
    plan = registration['plan']
    validate(plan)
    if registration['recovery_entry_sha256'] != sha(directory/'recover.py'):
        raise ValueError('frozen recovery entry differs')
    if registration['preflight_sha256'] != sha(directory/'preflight-training.json'):
        raise ValueError('frozen training preflight differs')
    for key, item in registration['files'].items():
        if sha(directory/item['path']) != item['sha256']:
            raise ValueError('frozen generation input differs: ' + key)
        if key.startswith('code:') and sha(Path(__file__).with_name(key[5:])) != item['sha256']:
            raise ValueError('generation implementation changed; use exact recovery code')
    if (directory/'completion.json').exists():
        completion = read(directory/'completion.json')
        if read(directory/'completion-receipt.json')['sha256'] != sha(directory/'completion.json'):
            raise ValueError('completed generation receipt differs')
        for name, checksum in completion['outputs'].items():
            if sha(directory/name) != checksum:
                raise ValueError('completed generation output differs')
        return completion
    def source(key):
        return directory/registration['files'][key]['path']
    arrays = labels.load_inputs(source('inputs'), plan['market'])
    calibrations: list[dict]
    forecasts, audits, calibrations, diagnostics = [], [], [], []
    for clock in plan['features']:
        frame = pd.read_csv(source('features:' + clock), index_col=0, float_precision='round_trip')
        for horizon in plan['horizons']:
            target = holding_labels(plan, arrays, horizon)
            for field in ('log_return', 'log_excess'):
                target[field] = pd.to_numeric(target[field], errors='raise')
            if plan['target'] == TARGETS[0]:
                # The shared solver reads this target column; original labels stay outside generation.
                target['log_excess'] = np.expm1(target.log_return) - np.expm1(target.log_return-target.log_excess)
            candidates = [dict({k: v for k, v in c.items() if k != 'trial_id'},
                               fit_not_before=plan['training']['fit_not_before']) for c in deepcopy(plan['candidates'])]
            minimum = plan['training'].get('minimum_n_by_horizon', {}).get(str(horizon), plan['training']['minimum_n'])
            kwargs = dict(clock=clock, horizon=horizon, minimum_training=minimum,
                training_eligible_dates=plan['training']['eligible_dates'],
                required_training_states=plan['training']['states'] if plan['training'].get('require_state_coverage') else None)
            if plan['schema_version'] == SCHEDULED_SCHEMA:
                from .scheduled_forecasts import generate
                rows, trace, fitted, history = generate(frame, target, plan['origins'], plan['eligible_dates'], candidates,
                    max_fits=plan['budget']['max_fits']-len(calibrations),
                    every_origins=plan['training']['update_schedule']['every_origins'], **kwargs)
            else:
                rows, trace, fitted = linear.generate_linear(frame, target, plan['origins'], plan['eligible_dates'],
                    candidates, max_fits=len(candidates), **kwargs)
                history = [dict(candidate_id=cid, clock=clock, horizon_months=horizon, **model) for cid, model in fitted.items()]
            forecasts.extend(rows)
            audits.extend(trace)
            for model in history:
                cid = model['candidate_id']
                calibrations.append(model)
                future = [d for d in plan['origins'] if d >= model['calibration_date']]
                later = [other['calibration_date'] for other in history if other['candidate_id'] == cid and other['calibration_date'] > model['calibration_date']]
                if later:
                    future = [d for d in future if d < min(later)]
                used = list(dict.fromkeys(model['features'] + [s['feature'] for s in plan['training']['states']]))
                diagnostics.append(dict(candidate_id=cid, clock=clock, horizon_months=horizon,
                    calibration_date=model['calibration_date'], training_dates=model['training_dates'],
                    **training_diagnostic(frame[used], model['training_dates'], future, plan['training']['states'])))
    outputs = {'forecasts.json': forecasts, 'prediction-audit.json': audits,
               'calibrations.json': calibrations, 'training-diagnostics.json': diagnostics}
    for name, value in outputs.items():
        if (directory/name).exists():
            if read(directory/name) != clean(value):
                raise ValueError('partial generation output differs')
        else:
            write(directory/name, clean(value), exclusive=True)
    result = dict(status='generated', asset=plan['asset'], market=plan['market'], currency=plan['currency'],
                  target=plan['target'], prediction_use=plan.get('prediction_use', 'numeric_forecast'),
                  fits=len(calibrations), generated_rows=len(forecasts), changes_live_state=False,
                  independent_evidence='unverified', outputs={name: sha(directory/name) for name in outputs},
                  incomplete_candidates=[dict(candidate_id=c['id'], clock=clock, horizon_months=h)
                      for clock in plan['features'] for h in plan['horizons'] for c in plan['candidates']
                      if not any(m['candidate_id']==c['id'] and m['clock']==clock and m['horizon_months']==h for m in calibrations)])
    write(directory/'completion.json', result, exclusive=True)
    write(directory/'completion-receipt.json', dict(sha256=sha(directory/'completion.json')), exclusive=True)
    return result

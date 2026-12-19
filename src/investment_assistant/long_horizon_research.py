"""Common ordinal return evaluation and immutable research lifecycle, without trading."""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd

from .artifact_jobs import budgeted_registration
from .artifact_store import copy_file
from .market_clock import sessions

ROOT = Path(__file__).resolve().parents[2]
STANDARD = ROOT / 'research/contracts/long-horizon-evaluation-v3.json'
RISK_FIELDS = ('entry_loss', 'drawdown', 'entry_loss_ge20', 'recovery20_sessions',
               'censored20_sessions', 'unrecovered_at_exit')


def _w():
    from . import score_research_workflow
    return score_research_workflow


def _resolve(path, parent=ROOT):
    p = Path(path)
    return p.resolve() if p.is_absolute() else (parent / p).resolve()


def is_long(directory):
    return _w().read(Path(directory) / 'preregistration.json').get('evaluation_kind') == 'long_horizon'


def _rank_corr(x, y, minimum=5):
    x, y = np.asarray(x, float), np.asarray(y, float)
    good = np.isfinite(x) & np.isfinite(y)
    if good.sum() < minimum or np.ptp(x[good]) == 0 or np.ptp(y[good]) == 0:
        return None
    return float(np.corrcoef(pd.Series(x[good]).rank(), pd.Series(y[good]).rank())[0, 1])


def holding_risk(path):
    path = np.asarray(path, float)
    if len(path) < 2 or path[0] != 1 or not np.isfinite(path).all() or np.any(path <= 0):
        raise ValueError('complete positive holding path with entry baseline required')
    crossing = np.flatnonzero(path <= .8)
    first = int(crossing[0]) if len(crossing) else None
    recovered = None
    if first is not None:
        later = np.flatnonzero(path[first + 1:] >= 1)
        recovered = first + 1 + int(later[0]) if len(later) else None
    return dict(entry_loss=float(path.min() - 1),
                drawdown=float(np.min(path / np.maximum.accumulate(path) - 1)),
                entry_loss_ge20=int(first is not None),
                recovery20_sessions=None if first is None or recovered is None else recovered - first,
                censored20_sessions=len(path) - 1 - first if first is not None and recovered is None else None,
                unrecovered_at_exit=int(path[-1] < 1))


def load_inputs(path, market):
    with np.load(path, allow_pickle=False) as z:
        a = {k: z[k].copy() for k in ('dates', 'closes', 'cash_daily_factor',
                                      'decision_dates', 'execution_indices', 'month_end_indices')}
        if 'opens' in z:
            a['opens'] = z['opens'].copy()
    dates = a['dates'].astype(str)
    if not len(dates) or len(np.unique(dates)) != len(dates) or list(dates) != sorted(dates):
        raise ValueError('daily calendar must be ordered and unique')
    expected = sessions(str(dates[0]), str(dates[-1]), market=market)
    if list(dates) != list(map(str, expected)):
        raise ValueError('native daily calendar has missing or extra sessions')
    for key in ('closes', 'cash_daily_factor', *(['opens'] if 'opens' in a else [])):
        if a[key].shape != dates.shape or not np.isfinite(a[key]).all() or np.any(a[key] <= 0):
            raise ValueError('invalid positive daily array: ' + key)
    periods = pd.DatetimeIndex(dates).to_period('M')
    starts = np.flatnonzero(np.r_[True, periods[1:] != periods[:-1]])
    ends = np.r_[starts[1:] - 1, len(dates) - 1]
    if not np.array_equal(a['execution_indices'], starts) or not np.array_equal(a['month_end_indices'], ends):
        raise ValueError('complete monthly starts and ends required')
    if len(starts) != len(a['decision_dates']):
        raise ValueError('one original decision per complete holding month required')
    for i, end, signal in zip(starts, ends, a['decision_dates'], strict=True):
        month = periods[i]
        native = sessions(str(month.start_time.date()), str(month.end_time.date()), market=market)
        previous = month - 1
        previous_end = sessions(str(previous.start_time.date()), str(previous.end_time.date()), market=market)[-1]
        if dates[i] != str(native[0]) or dates[end] != str(native[-1]) or str(signal) != str(previous_end):
            raise ValueError('monthly endpoint/decision differs from native calendar')
    return a


def holding_labels(a, horizon, *, entry_timing='next_session_open'):
    if not isinstance(horizon, int) or horizon < 1:
        raise ValueError('positive integer holding months required')
    if entry_timing not in ('next_session_open', 'next_session_close'):
        raise ValueError('explicit supported holding entry timing required')
    field = 'opens' if entry_timing == 'next_session_open' else 'closes'
    if field not in a:
        raise ValueError('actual open prices required for next-session-open labels; never impute')
    rows = []
    for m, signal in enumerate(a['decision_dates']):
        entry = int(a['execution_indices'][m])
        row: dict = dict(origin_index=m, signal_date=str(signal), horizon=horizon,
                   entry_date=str(a['dates'][entry]), exit_date=None,
                   log_return=None, log_excess=None, annual_return=None,
                   **{key: None for key in RISK_FIELDS})
        if m + horizon <= len(a['month_end_indices']):
            end = int(a['month_end_indices'][m + horizon - 1])
            path = np.r_[1., a['closes'][entry:end + 1] / a[field][entry]]
            cash_log = float(np.log(a['cash_daily_factor'][entry + 1:end + 1]).sum())
            row.update(exit_date=str(a['dates'][end]),
                       log_return=float(np.log(path[-1]) * 12 / horizon),
                       log_excess=float((np.log(path[-1]) - cash_log) * 12 / horizon),
                       annual_return=float(np.expm1(np.log(path[-1]) * 12 / horizon)),
                       **holding_risk(path))
        rows.append(row)
    return pd.DataFrame(rows)


def evaluation_labels(a, horizon, plan, market=None):
    """Opt-in sampling affects evaluation only; original training labels stay fixed."""
    if plan.get('monthly_sampling') is None:
        return holding_labels(a, horizon, entry_timing=plan.get('holding_execution', 'next_session_open'))
    from .monthly_sampling import holding_labels as sampled_labels
    return sampled_labels(a, horizon, plan)


def descriptive_statistics(frame, minimum=5):
    good = frame.dropna(subset=['value', 'outcome']).copy()
    n = len(good)
    rho = _rank_corr(good.value, good.outcome, minimum)
    groups: list[dict] = []
    if n and good.value.nunique() > 1:
        positions = (good.value.rank(method='average') - .5) / n
        group_ids = np.where(positions < 1/3, 0, np.where(positions < 2/3, 1, 2))
    else:
        group_ids = np.full(n, -1)
    for g, label in enumerate(('low', 'middle', 'high')):
        part = good.loc[group_ids == g]
        groups.append(dict(group=label, n=len(part), mean=None if part.empty else float(part.outcome.mean()),
                           median=None if part.empty else float(part.outcome.median()),
                           origin_years=sorted(part.signal_date.str[:4].unique().tolist()),
                           annual_return_mean=None if part.empty or 'annual_return' not in part
                           else float(part.annual_return.mean())))
    gap = None if not groups[0]['n'] or not groups[2]['n'] else groups[2]['mean'] - groups[0]['mean']
    if rho is None or gap is None:
        clue = 'conflicting_or_insufficient'
    elif rho > 0 and gap > 0:
        clue = 'positive_historical_clue'
    elif rho <= 0 and gap <= 0:
        clue = 'not_supported_in_sample'
    else:
        clue = 'conflicting_or_insufficient'
    return dict(n=n, rho=rho, groups=groups, high_low_gap=gap, historical_description=clue,
                origin_years=sorted(good.signal_date.str[:4].unique().tolist()),
                reliability='unverified', independent_evidence='unverified', formal_promotion=False)


def diagnostics(frame, horizon, minimum=5):
    # Keep original origin_index: dropping missing rows must not shift modulo phases.
    good = frame.dropna(subset=['value', 'outcome'])
    phases = [dict(phase=p, **descriptive_statistics(good.loc[good.origin_index % horizon == p], minimum))
              for p in range(horizon)]
    years = sorted(good.signal_date.str[:4].unique())
    leave = [dict(omitted_year=y, **descriptive_statistics(good.loc[good.signal_date.str[:4] != y], minimum))
             for y in years]
    within = []
    for year in years:
        part = good.loc[good.signal_date.str[:4] == year]
        within.append(dict(year=year, n=len(part), rho=_rank_corr(part.value, part.outcome, minimum)))
    return dict(phases=phases, leave_origin_year_out=leave, within_origin_year=within,
                all_positive_required=False, independent_sample_count=None)


def validate_signals(signals, bundle, a, signal_dates=None):
    needed = {'signal_date', 'clock', 'candidate_id', 'value', 'available_at'}
    if not needed <= set(signals):
        raise ValueError('signal CSV missing columns: ' + str(needed - set(signals)))
    for field in ('signal_date', 'available_at'):
        values = signals[field].dropna().astype(str)
        if not values.str.fullmatch(r'\d{4}-\d{2}-\d{2}').all():
            raise ValueError('ISO dates required for signal/availability')
        pd.to_datetime(values, errors='raise')
    if signals.duplicated(['signal_date', 'clock', 'candidate_id']).any():
        raise ValueError('duplicate signal identity')
    allowed = a['decision_dates'].astype(str) if signal_dates is None else signal_dates
    if not set(signals.signal_date) <= set(allowed):
        raise ValueError('signal date outside original month grid')
    ids = {c['id'] for c in bundle['candidates']}
    if not set(signals.candidate_id) <= ids or not set(signals.clock) <= set(bundle['clocks']):
        raise ValueError('undeclared candidate or input clock')
    v = pd.to_numeric(signals.value, errors='raise')
    if np.isinf(v.to_numpy()).any():
        raise ValueError('infinite expression value')
    finite = v.notna()
    if signals.loc[finite, 'available_at'].isna().any():
        raise ValueError('finite expression requires declared availability date')
    if (signals.loc[finite, 'available_at'] > signals.loc[finite, 'signal_date']).any():
        raise ValueError('future input availability')
    for c in bundle['candidates']:
        if c.get('role') not in ('reference', 'baseline', 'candidate') or not c.get('definition'):
            raise ValueError('candidate requires role and exact expression definition')
        clock = c.get('availability', {})
        if clock.get('mode') not in ('documented', 'prealigned_frozen') or not clock.get('evidence'):
            raise ValueError('candidate needs availability mode and frozen provenance')
        if clock['mode'] == 'prealigned_frozen' and clock.get('historical_pit') != 'unverified':
            raise ValueError('assumed historical availability cannot certify PIT')


def _bundle_files(source):
    w = _w()
    bundle = w.read(source)
    parent = source.parent
    paths = dict(bundle=source, inputs=_resolve(bundle['inputs'], parent), signals=_resolve(bundle['signals'], parent))
    if bundle.get('forecasts'):
        paths['forecasts'] = _resolve(bundle['forecasts'], parent)
    for i, path in enumerate(bundle.get('provenance_files', [])):
        paths['provenance_' + str(i)] = _resolve(path, parent)
    return bundle, paths


def code_bindings(profile=None):
    w = _w()
    files = [Path(p) for p in w.code_bindings(profile or {})]
    # Preserve a runnable package, including lazily imported local dependencies.
    files += list((ROOT / 'src/investment_assistant').rglob('*.py'))
    return {str(p): w.sha(p) for p in sorted(set(files))}


def contract_path(plan):
    # Old plans retain their original default; new versions opt in explicitly.
    path = _resolve(plan.get('evaluation_contract', str(STANDARD)))
    if not path.is_relative_to(ROOT / 'research/contracts') or path.suffix != '.json':
        raise ValueError('evaluation contract must be a shared research/contracts JSON')
    rules = _w().read(path)
    if rules.get('evaluation_kind') != 'long_horizon':
        raise ValueError('long-horizon common contract required')
    return path


def frozen_contract(directory, registration):
    relative = Path(registration['plan'].get('evaluation_contract', 'research/contracts/long-horizon-evaluation-v3.json'))
    if relative.is_absolute():
        # Registration records the canonical relative name for recovery across roots.
        relative = Path(registration['evaluation_contract_relative'])
    return _w().read(Path(directory) / 'recovery' / relative)


def fixed_cohort_risk(frame, metric, minimum=5):
    cohort = frame.dropna(subset=['value', 'log_excess']).copy()
    n = len(cohort)
    if n and cohort.value.nunique() > 1:
        position = (cohort.value.rank(method='average') - .5) / n
        ids = np.where(position < 1/3, 0, np.where(position < 2/3, 1, 2))
    else:
        ids = np.full(n, -1)
    groups = []
    for i, name in enumerate(('low', 'middle', 'high')):
        part = cohort.loc[ids == i]
        observed = part[metric].dropna()
        groups.append(dict(group=name, n=len(observed), cohort_n=len(part), missing_n=len(part)-len(observed),
                           mean=None if observed.empty else float(observed.mean()),
                           median=None if observed.empty else float(observed.median()),
                           origin_years=sorted(part.signal_date.str[:4].unique().tolist())))
    return dict(n=int(cohort[metric].notna().sum()), cohort_n=n, groups=groups,
                rho_diagnostic=_rank_corr(cohort.value, cohort[metric], minimum),
                prediction_qualification='not_evaluated',
                grouping='fixed_matured_return_score_cohort')


@budgeted_registration
def register(asset, plan_path, directory, root):
    w = _w()
    plan = w.read(plan_path)
    folder = w.asset_directory(asset, root)
    profile_path = folder / 'profile.json'
    profile = w.read(profile_path)
    for field in ('hypothesis', 'new_information', 'campaign_id', 'budget', 'selection', 'stop_rule',
                  'bundle', 'scopes', 'clocks', 'horizons', 'purpose'):
        if not plan.get(field):
            raise ValueError('long-horizon plan missing ' + field)
    if plan['evaluation_kind'] != 'long_horizon' or plan['purpose'] not in ('technical_acceptance', 'information_research', 'standard_reassessment'):
        raise ValueError('long-horizon evaluation purpose required')
    if profile['asset'] != plan.get('asset') or plan['max_rounds'] < 1:
        raise ValueError('asset identity or round budget differs')
    source = _resolve(plan['bundle'])
    bundle, sources = _bundle_files(source)
    from .valuation_research_inputs import validate_registration as validate_valuation
    valuation_contracts = validate_valuation(plan, bundle, sources)
    if bundle.get('asset') != profile['asset'] or bundle.get('currency') != profile['currency']:
        raise ValueError('bundle subject/currency differs from asset profile')
    if not bundle.get('cash') or not bundle.get('sample_identity') or not bundle.get('historical_pit'):
        raise ValueError('bundle needs cash, sample identity and PIT status')
    candidates = bundle['candidates']
    ids = [c['id'] for c in candidates]
    if not ids or len(set(ids)) != len(ids) or any(not re.fullmatch(r'[A-Za-z0-9_-]+', x) for x in ids):
        raise ValueError('candidate identities must be unique')
    if len(set(plan['clocks'])) != len(plan['clocks']) or any(not re.fullmatch(r'[A-Za-z0-9_-]+', c) for c in plan['clocks']):
        raise ValueError('unique safe clock identifiers required')
    for bounds in plan['scopes'].values():
        if len(bounds) != 2 or str(bounds[0]) > str(bounds[1]):
            raise ValueError('ordered inclusive scope bounds required')
    if 'common' not in plan['scopes'] or 'native' not in plan['scopes']:
        raise ValueError('common paired and native unpaired scopes required')
    if plan['clocks'] != bundle['clocks']:
        raise ValueError('plan/bundle clocks differ')
    standard = contract_path(plan)
    rules = w.read(standard)
    from . import forecast_research as forecast
    expected_horizons = [12, 36] if forecast.annual(plan) else [rules['outcome']['primary_months'], *rules['outcome']['auxiliary_months']]
    if plan['horizons'] != expected_horizons:
        raise ValueError('horizons must bind common contract')
    a = load_inputs(sources['inputs'], profile['market'])
    holding_contracts = []
    if plan.get('holding_execution', 'next_session_open') != 'next_session_open':
        extension = ROOT / 'research/contracts/close-entry-information-v1.json'
        if (plan.get('holding_execution') != 'next_session_close'
                or plan.get('holding_execution_contract') != str(extension.relative_to(ROOT))
                or plan.get('purpose') != 'information_research'):
            raise ValueError('close entry requires an explicit information-research contract')
        holding_contracts = [extension]
    from .monthly_sampling import contracts as sampling_contracts
    sampling_files = sampling_contracts(plan)
    if sampling_files and not forecast.opportunity(plan):
        raise ValueError('month-internal sampling requires shared v6 forecast evaluation')
    labels = {h: evaluation_labels(a, h, plan) for h in plan['horizons']}
    signals = pd.read_csv(sources['signals'], dtype={'signal_date': str, 'available_at': str},
                          float_precision='round_trip')
    validate_signals(signals, bundle, a, labels[plan['horizons'][0]].signal_date if sampling_files else None)
    budget = plan['budget']
    returns = len(ids) * len(plan['clocks']) * len(plan['scopes']) * len(plan['horizons']) * 2
    risks = returns // 2 * len(RISK_FIELDS)
    for key, used in [('max_candidates', len(ids)), ('max_return_cells', returns), ('max_risk_cells', risks)]:
        if not isinstance(budget.get(key), int) or used > budget[key]:
            raise ValueError('long-horizon budget exceeded: ' + key)
    from . import forecast_research as forecast
    extra_contracts, forecast_preflight = [*valuation_contracts, *sampling_files, *holding_contracts], {}
    if forecast.enabled(plan):
        if 'forecasts' not in sources or rules['outcome']['primary_months'] != 36:
            raise ValueError('forecast v2 needs frozen forecasts and v4 labels')
        forecast_contracts, forecast_preflight = forecast.validate(
            plan, bundle, w.read(sources['forecasts']), labels, sources,
            training_labels={h: holding_labels(a, h, entry_timing=plan.get('holding_execution', 'next_session_open'))
                             for h in plan['horizons']} if sampling_files else None)
        extra_contracts += forecast_contracts
    elif 'forecasts' in sources:
        raise ValueError('frozen forecasts require explicit shared v2 evaluation_standard')
    elif any(budget.get(k, 0) for k in ('max_forecast_paths', 'max_bootstrap_draws', 'max_portfolio_replays')):
        raise ValueError('this ordinal evaluator does not implement forecasts, resampling or portfolios')
    admission = None
    if plan['purpose'] == 'information_research':
        if not plan.get('new_information_receipt'):
            raise ValueError('new information research requires source-admission receipt')
        admission = _resolve(plan['new_information_receipt'])
        evidence = w.read(admission)
        if evidence.get('qualification') != 'qualified_conditional_research' or not evidence.get('new_information'):
            raise ValueError('source-admission receipt has no qualified new information')
        if sum(c['role'] == 'candidate' for c in candidates) > budget.get('max_new_expressions', 0):
            raise ValueError('new expression budget exceeded')
        sources['source_admission'] = admission
    for c in candidates:
        evidence_path = _resolve(c['availability']['evidence'], source.parent)
        if evidence_path not in sources.values():
            raise ValueError('availability evidence must be included in frozen provenance')
    if plan['purpose'] in ('technical_acceptance', 'standard_reassessment') and any(c['role'] == 'candidate' for c in candidates):
        raise ValueError('technical acceptance or standard reassessment cannot hide new financial candidates')
    directory = Path(directory).resolve()
    if directory.is_relative_to(ROOT):
        if not directory.is_relative_to(ROOT / 'data/local-artifacts'):
            raise ValueError('research output must use data/local-artifacts, never research sources')
    elif not directory.is_relative_to(Path(root).resolve().parent):
        raise ValueError('research output outside authorized artifact/test root')
    with w.locked(folder / '.workflow.lock'):
        if forecast.finalized(plan):
            from .forecast_development import check_ledger_continuity
            check_ledger_continuity(plan, sources, [e['directory'] for e in w.events(folder)
                                                   if e.get('evaluation_kind') == 'long_horizon' and e.get('status') == 'registered'])
        old = [e for e in w.events(folder) if e.get('evaluation_kind') == 'long_horizon'
               and e.get('campaign_id') == plan['campaign_id'] and e.get('status') == 'registered']
        revision_of = plan.get('technical_revision_of')
        if revision_of:
            parents = [e for e in old if e['experiment_id'] == revision_of]
            if plan['purpose'] not in ('technical_acceptance', 'standard_reassessment') or len(parents) != 1:
                raise ValueError('technical revision requires a registered technical parent')
            parent_dir = Path(parents[0]['directory'])
            parent = w.read(parent_dir / 'preregistration.json')
            verify_results(parent_dir)
            original_plan = {k: v for k, v in parent['plan'].items() if k != 'technical_revision_of'}
            revised_plan = {k: v for k, v in plan.items() if k != 'technical_revision_of'}
            if revised_plan != original_plan:
                raise ValueError('technical revision cannot change hypothesis, inputs or budget')
            for key, path in sources.items():
                if key not in parent['inputs'] or w.sha(path) != parent['inputs'][key]['sha256']:
                    raise ValueError('technical revision cannot change consumed inputs')
            if any(w.sha(path) != digest for path, digest in parent['contracts'].items()):
                raise ValueError('technical revision cannot change the evaluation contract')
        elif len(old) >= plan['max_rounds']:
            raise ValueError('long-horizon campaign round limit reached')
        directory.mkdir(parents=True, exist_ok=False)
        frozen = {}
        for key, path in sources.items():
            dest = directory / 'frozen' / (key + path.suffix)
            dest.parent.mkdir(parents=True, exist_ok=True)
            copy_file(path, dest)
            frozen[key] = dict(source=str(path), path=str(dest.relative_to(directory)), sha256=w.sha(dest))
        files = code_bindings(profile)
        contracts = {str(p): w.sha(p) for p in [standard, *extra_contracts]}
        recovery = {}
        for path in [*map(Path, files), standard, *extra_contracts, profile_path, Path(plan_path).resolve()]:
            if path.is_relative_to(ROOT):
                relative = path.relative_to(ROOT)
                dest = directory / 'recovery' / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                copy_file(path, dest)
                recovery[str(relative)] = w.sha(dest)
        binding = dict(evaluation_kind='long_horizon', asset=profile['asset'], profile=profile,
                       profile_path=str(profile_path.resolve()), profile_sha256=w.sha(profile_path),
                       plan=plan, contracts=contracts, code=files, inputs=frozen,
                       evaluation_contract_relative=str(standard.relative_to(ROOT)),
                       recovery=recovery, asset_directory=str(folder.resolve()),
                       at=w.now(), preflight=dict(return_cells=returns, risk_cells=risks, **forecast_preflight),
                       changes_live_state=False, formal_promotion=False, independent_evidence='unverified')
        binding['experiment_id'] = w.fingerprint(binding)
        w.write(directory / 'preregistration.json', binding, exclusive=True)
        w.write(directory / 'registration-receipt.json',
                dict(preregistration_sha256=w.sha(directory / 'preregistration.json')), exclusive=True)
        w.write(directory / 'status.json', dict(status='registered', completed=[]))
        w.append(folder / 'experiments.jsonl', dict(experiment_id=binding['experiment_id'],
                 campaign_id=plan['campaign_id'], evaluation_kind='long_horizon', directory=str(directory),
                 status='registered', at=w.now()))
    return dict(experiment_id=binding['experiment_id'], directory=str(directory),
                status='registered', evaluation_kind='long_horizon', preflight=binding['preflight'])


def verify_bindings(directory, current=True):
    w = _w()
    directory = Path(directory)
    r = w.read(directory / 'preregistration.json')
    receipt = w.read(directory / 'registration-receipt.json')
    if receipt['preregistration_sha256'] != w.sha(directory / 'preregistration.json'):
        raise ValueError('long-horizon registration changed')
    recovered = Path(__file__).resolve().is_relative_to(directory.resolve() / 'recovery')
    for key, row in r['inputs'].items():
        if w.sha(directory / row['path']) != row['sha256']:
            raise ValueError('frozen long-horizon input changed: ' + key)
    for relative, digest in r['recovery'].items():
        if w.sha(directory / 'recovery' / relative) != digest:
            raise ValueError('frozen recovery code changed: ' + relative)
    if current and not recovered:
        for group in ('code', 'contracts'):
            for path, digest in r[group].items():
                if w.sha(path) != digest:
                    raise ValueError(group + ' changed; new long-horizon registration required: ' + path)
        if w.sha(r['profile_path']) != r['profile_sha256']:
            raise ValueError('registered long-horizon profile changed')
    return r


def verify_results(directory):
    w = _w()
    directory = Path(directory)
    receipt = w.read(directory / 'evidence-manifest.json')
    for name, digest in receipt['files'].items():
        if w.sha(directory / name) != digest:
            raise ValueError('long-horizon result changed: ' + name)


def _evaluate(directory, r):
    w = _w()
    plan = r['plan']
    rules = frozen_contract(directory, r)
    frozen = r['inputs']
    bundle = w.read(directory / frozen['bundle']['path'])
    a = load_inputs(directory / frozen['inputs']['path'], r['profile']['market'])
    labels = {h: evaluation_labels(a, h, plan) for h in plan['horizons']}
    signals = pd.read_csv(directory / frozen['signals']['path'], dtype={'signal_date': str, 'available_at': str},
                          float_precision='round_trip')
    validate_signals(signals, bundle, a,
                     labels[plan['horizons'][0]].signal_date if plan.get('monthly_sampling') else None)
    from . import forecast_research as forecast
    if forecast.enabled(plan):
        evaluation = w.clean(forecast.evaluate(directory, r, bundle, labels))
        return dict(evaluation_kind='long_horizon', experiment_id=r['experiment_id'],
                    contract_id=rules['contract_id'], evaluation_standard=evaluation['standard_version'],
                    primary_horizon=evaluation['primary_horizon'], auxiliary_horizons=[h for h in plan['horizons'] if h != evaluation['primary_horizon']],
                    forecast_evaluation=evaluation, completed=['frozen_forecast_evaluation'],
                    calculation_status='computed_pending_independent_verification',
                    reliability='unverified', independent_evidence='unverified',
                    formal_promotion=False, changes_live_state=False, purpose=plan['purpose'])
    # Labels once per horizon; every candidate/clock retains the original signal grid.
    returns, risks, details, checkpoints = [], [], {}, []
    minimum = rules['objective']['minimum_pairs_for_computation']
    nonconstant = [c['id'] for c in bundle['candidates'] if c['role'] != 'baseline']
    for clock in plan['clocks']:
        pivot = signals.loc[signals.clock == clock].pivot(index='signal_date', columns='candidate_id', values='value')
        pivot = pivot.reindex(a['decision_dates'].astype(str))
        common_mask = pivot.reindex(columns=nonconstant).notna().all(axis=1)
        for c in bundle['candidates']:
            for horizon, grid in labels.items():
                checkpoint = directory / 'checkpoints' / f"{c['id']}-{clock}-{horizon}.json"
                if checkpoint.exists():
                    saved = w.read(checkpoint)
                    body = saved['body']
                    if saved.get('experiment_id') != r['experiment_id'] or saved.get('sha256') != w.fingerprint(body):
                        raise ValueError('long-horizon checkpoint differs')
                    returns.extend(body['returns'])
                    risks.extend(body['risks'])
                    details.update(body['details'])
                    checkpoints.extend(body['completed'])
                    continue
                before_return, before_risk = len(returns), len(risks)
                before_details, before_completed = set(details), len(checkpoints)
                joined = grid.copy()
                joined['value'] = pivot[c['id']].to_numpy() if c['id'] in pivot else np.nan
                for scope_id, bounds in plan['scopes'].items():
                    mask = joined.signal_date.between(*bounds)
                    if scope_id != 'native':
                        mask &= common_mask.to_numpy()
                    part = joined.loc[mask].copy()
                    identity = dict(candidate_id=c['id'], clock=clock, scope=scope_id, horizon=horizon,
                                    paired=scope_id != 'native', role=c['role'])
                    for outcome in ('log_excess', 'log_return'):
                        frame = part.assign(outcome=part[outcome])
                        stat = descriptive_statistics(frame, minimum)
                        returns.append(dict(**identity, outcome=outcome, **stat))
                        key = '|'.join(map(str, [c['id'], clock, scope_id, horizon, outcome]))
                        details[key] = diagnostics(frame, horizon, minimum)
                    for metric in RISK_FIELDS:
                        frame = part.assign(outcome=part[metric])
                        if rules['holding_risk'].get('grouping'):
                            risks.append(dict(**identity, metric=metric, **fixed_cohort_risk(part, metric, minimum)))
                        else:
                            stat = descriptive_statistics(frame, minimum)
                            risks.append(dict(**identity, metric=metric,
                                              n=stat['n'], groups=stat['groups'],
                                              rho_diagnostic=stat['rho'], prediction_qualification='not_evaluated'))
                    checkpoints.append([c['id'], clock, scope_id, horizon])
                body = dict(returns=returns[before_return:], risks=risks[before_risk:],
                            details={k: v for k, v in details.items() if k not in before_details},
                            completed=checkpoints[before_completed:])
                checkpoint.parent.mkdir(parents=True, exist_ok=True)
                w.write(checkpoint, dict(experiment_id=r['experiment_id'], body=body, sha256=w.fingerprint(w.clean(body))))
                w.write(directory / 'status.json', dict(status='running', completed=checkpoints))
    ranking = {}
    for clock in plan['clocks']:
        rows = [row for row in returns if row['clock'] == clock and row['scope'] == 'common'
                and row['horizon'] == rules['outcome']['primary_months'] and row['outcome'] == 'log_excess'
                and row['role'] != 'baseline' and row['rho'] is not None]
        ranking[clock] = [row['candidate_id'] for row in sorted(rows, key=lambda x: (-x['rho'], x['candidate_id']))]
    return dict(evaluation_kind='long_horizon', experiment_id=r['experiment_id'],
                contract_id=rules['contract_id'], primary_horizon=rules['outcome']['primary_months'],
                auxiliary_horizons=rules['outcome']['auxiliary_months'],
                return_cells=returns, risk_cells=risks, diagnostics=details,
                holding_labels={str(h): f.replace({np.nan: None}).to_dict('records') for h, f in labels.items()},
                completed=checkpoints, descriptive_ranking=ranking,
                calculation_status='computed_pending_independent_verification',
                risk_interpretation='Descriptive close-path events only; recovery statistics condition on observed recovery, censored durations separately retained; no forecast probabilities.',
                data_qualification=dict(historical_pit=bundle['historical_pit'],
                                        availability=[dict(candidate_id=c['id'], **c['availability']) for c in bundle['candidates']]),
                reliability='unverified', independent_evidence='unverified', formal_promotion=False,
                changes_live_state=False, purpose=plan['purpose'])


def render_report(report):
    if 'forecast_evaluation' in report:
        from . import forecast_research
        return forecast_research.render_report(report['forecast_evaluation'])
    primary = report.get('primary_horizon', 60)
    lines = [f"# 长期吸引力：{primary}个月主目标研究报告", '',
             '排序为历史描述，不授予收益预测、独立有效性、交易或上线资格。', '',
             '| 表达 | 时钟 | 主期限成熟起点 | Spearman | 高低组年化对数超额差 | 历史描述 |',
             '|---|---|---:|---:|---:|---|']
    def fmt(x): return '未计算' if x is None else f'{x:.4f}'
    for r in report['return_cells']:
        if r['scope'] == 'common' and r['horizon'] == primary and r['outcome'] == 'log_excess':
            gap = '不适用' if r['high_low_gap'] is None else f"{100 * r['high_low_gap']:.2f}pp"
            lines.append(f"| {r['candidate_id']} | {r['clock']} | {r['n']} | {fmt(r['rho'])} | {gap} | {r['historical_description']} |")
    lines += ['', '普通年化总回报均值与对数超额均值分列在分组明细。'
              '所有相位、固定时期、去一年、风险、未成熟标签及缺档见 report.json。',
              '', f"计算状态：{report['calculation_status']}；可靠性/独立证据：unverified。"]
    return '\n'.join(lines) + '\n'


def run(directory):
    w = _w()
    directory = Path(directory).resolve()
    with w.locked(directory / '.run.lock'):
        r = verify_bindings(directory)
        if (directory / 'evidence-manifest.json').exists():
            verify_results(directory)
            return w.read(directory / 'report.json')
        result = _evaluate(directory, r)
        if (directory / 'report.json').exists() and w.read(directory / 'report.json') != w.clean(result):
            raise ValueError('interrupted unsealed report differs from resumed computation')
        w.write(directory / 'report.json', result)
        (directory / 'report.md').write_text(render_report(result))
        charts = []
        if 'forecast_evaluation' in result:
            from . import forecast_research
            charts = forecast_research.write_charts(result['forecast_evaluation'], directory)
        manifest = {str(p.relative_to(directory)): w.sha(p) for p in [directory / 'report.json', directory / 'report.md', *charts, *sorted((directory / 'checkpoints').glob('*.json'))]}
        w.write(directory / 'evidence-manifest.json', dict(files=manifest), exclusive=True)
        w.write(directory / 'status.json', dict(status='complete', completed=result['completed']))
    return result


def report(directory):
    verify_bindings(Path(directory))
    verify_results(Path(directory))
    return _w().read(Path(directory) / 'report.json')


def closeout(directory, conclusions):
    w = _w()
    directory = Path(directory).resolve()
    r = verify_bindings(directory)
    verify_results(directory)
    if set(conclusions) != {'conclusion', 'lessons', 'next_steps', 'restart_conditions'}:
        raise ValueError('long-horizon closeout requires conclusion, lessons, next_steps, restart_conditions')
    for lesson in conclusions['lessons']:
        if not all(lesson.get(k) for k in ('hypothesis', 'finding', 'scope', 'status', 'evidence')):
            raise ValueError('incomplete long-horizon lesson')
    folder = Path(r['asset_directory'])
    with w.locked(folder / '.workflow.lock'):
        close = directory / 'closeout.json'
        if close.exists():
            if w.read(close) != conclusions:
                raise ValueError('immutable long-horizon closeout differs')
            return conclusions
        w.write(close, conclusions, exclusive=True)
        current_path = folder / 'current.json'
        current = w.read(current_path)
        current['long_horizon'] = dict(contract_id=frozen_contract(directory, r)['contract_id'], status='closed',
                                      latest_experiment=r['experiment_id'], latest_report=str(directory / 'report.md'),
                                      directory=str(directory), conclusion=conclusions['conclusion'],
                                      next_steps=conclusions['next_steps'], restart_conditions=conclusions['restart_conditions'],
                                      reliability='unverified', independent_evidence='unverified', formal_promotion=False)
        w.write(current_path, current)
        w.refresh_overview(folder, current['long_horizon'])
        for lesson in conclusions['lessons']:
            if not all(lesson.get(k) for k in ('hypothesis', 'finding', 'scope', 'status', 'evidence')):
                raise ValueError('incomplete long-horizon lesson')
            item = dict(**lesson, evaluation_kind='long_horizon', experiment_id=r['experiment_id'])
            item['lesson_id'] = w.fingerprint(item)
            w.append(folder / 'lessons.jsonl', item)
        summary = folder / 'CURRENT.md'
        with summary.open('a') as stream:
            stream.write(f"\n## 长期研究 {frozen_contract(directory, r)['contract_id']}（{r['experiment_id'][:12]}）\n\n{conclusions['conclusion']}\n\n证据：{directory / 'report.md'}\n")
        w.append(folder / 'experiments.jsonl', dict(evaluation_kind='long_horizon', experiment_id=r['experiment_id'],
                 campaign_id=r['plan']['campaign_id'], directory=str(directory), status='closed', at=w.now()))
        w.write(directory / 'status.json', dict(status='closed'))
    return conclusions

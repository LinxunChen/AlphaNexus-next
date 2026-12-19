"""Bounded development declarations and diagnostic use of the same annual score."""
from pathlib import Path

import pandas as pd


def validate_protocol(plan, bundle, sources):
    from . import long_horizon_research as lh
    from . import score_research_workflow as w

    protocol = plan.get('development_protocol', {})
    if protocol.get('history_use') != 'all_available' or protocol.get('prediction_mode') != 'rolling_origin':
        raise ValueError('development protocol requires all_available history and rolling_origin predictions')
    use = protocol.get('evidence_use')
    if use not in ('development', 'untouched_declared', 'forward_declared', 'synthetic'):
        raise ValueError('declare development evidence use; independent evidence is never auto-certified')
    statuses = {s['validation_status'] for s in bundle['forecast_contracts'].values()}
    if ((use == 'development' and statuses != {'reused_history'})
            or (use == 'synthetic' and statuses != {'synthetic'})
            or (use in ('untouched_declared', 'forward_declared') and statuses != {'held_out'})):
        raise ValueError('evidence use conflicts with forecast validation status')

    def evidence(path):
        resolved = lh._resolve(path or '', sources['bundle'].parent)
        if resolved not in sources.values() or not resolved.is_file():
            raise ValueError('development evidence must be included in frozen provenance')
        return resolved

    evidence(protocol.get('evidence'))
    search = protocol.get('search', {})
    if type(plan.get('max_rounds')) is not int or plan['max_rounds'] < 1:
        raise ValueError('positive cumulative round budget required')
    for key in ('max_trials', 'max_complexity'):
        if type(search.get(key)) is not int or search[key] < 1:
            raise ValueError('positive search limit required: ' + key)
    if not search.get('family_id') or not search.get('complexity_unit'):
        raise ValueError('search family and complexity unit required')
    ledger = w.read(evidence(search.get('ledger')))
    trials = ledger.get('trials', [])
    if ledger.get('family_id') != search['family_id'] or not trials:
        raise ValueError('search ledger family or trials missing')
    if len(trials) > search['max_trials']:
        raise ValueError('cumulative trial budget exceeded')
    identities = set()
    for trial in trials:
        identity = trial.get('trial_id')
        if not isinstance(identity, str) or not identity or identity in identities:
            raise ValueError('unique trial ids required in cumulative ledger')
        identities.add(identity)
        if type(trial.get('round')) is not int or not 1 <= trial['round'] <= plan['max_rounds']:
            raise ValueError('cumulative round budget exceeded')
        if type(trial.get('complexity')) is not int or trial['complexity'] < 0:
            raise ValueError('nonnegative declared trial complexity required')
        if trial.get('status') not in ('planned', 'evaluated', 'failed', 'insufficient'):
            raise ValueError('retain every trial status including failed and insufficient')
    # Old failed trials remain in the ledger even if the new complexity cap is lower.
    current = protocol.get('current_trials', {})
    if set(current) != {c['id'] for c in bundle['candidates']}:
        raise ValueError('every imported candidate must bind a current trial')
    by_id = {t['trial_id']: t for t in trials}
    for candidate, trial_id in current.items():
        trial = by_id.get(trial_id, {})
        if trial.get('candidate_id') != candidate or trial.get('status') not in ('planned', 'evaluated'):
            raise ValueError('current trial identity or status differs')
        if trial['complexity'] > search['max_complexity']:
            raise ValueError('candidate complexity budget exceeded')
    perturbation = protocol.get('perturbation_review', {})
    if not perturbation.get('rule') or perturbation.get('status') not in ('not_evaluated', 'recorded', 'not_applicable'):
        raise ValueError('predeclare perturbation rule and explicit review status')
    if perturbation['status'] == 'recorded':
        evidence(perturbation.get('evidence'))
    if perturbation['status'] == 'not_applicable' and not perturbation.get('reason'):
        raise ValueError('perturbation not_applicable needs a reason')
    return dict(history_use='all_available', prediction_mode='rolling_origin', evidence_use=use,
                independent_evidence='unverified', constraints='declared_limits_checked',
                family_id=search['family_id'], trial_count=len(trials), max_trials=search['max_trials'],
                rounds_used=max(t['round'] for t in trials), max_rounds=plan['max_rounds'],
                complexity_unit=search['complexity_unit'], max_complexity=search['max_complexity'],
                perturbation_review=perturbation, external_trial_completeness='unverified',
                rolling_implementation='evidence_required_not_proven_by_metadata')


def check_ledger_continuity(plan, sources, previous_registrations):
    """Do not let a new campaign erase registered trials in the same research family."""
    from . import long_horizon_research as lh
    from . import score_research_workflow as w

    protocol = plan['development_protocol']
    search = protocol['search']
    ledger_path = lh._resolve(search['ledger'], sources['bundle'].parent)
    current = {t['trial_id']: t for t in w.read(ledger_path)['trials']}
    for directory in previous_registrations:
        directory = Path(directory)
        previous = w.read(directory / 'preregistration.json')
        old = previous['plan'].get('development_protocol', {})
        if old.get('search', {}).get('family_id') != search['family_id']:
            continue
        old_search = old['search']
        if (search['max_trials'] > old_search['max_trials'] or plan['max_rounds'] > previous['plan']['max_rounds']
                or search['max_complexity'] > old_search['max_complexity']
                or search['complexity_unit'] != old_search['complexity_unit']):
            raise ValueError('same research family cannot reset or expand frozen search limits')
        source = lh._resolve(old_search['ledger'], Path(previous['inputs']['bundle']['source']).parent)
        entry = next(v for v in previous['inputs'].values() if v['source'] == str(source))
        frozen = directory / entry['path']
        if w.sha(frozen) != entry['sha256']:
            raise ValueError('prior search ledger integrity differs')
        for trial in w.read(frozen)['trials']:
            updated = current.get(trial['trial_id'])
            if (updated is None or {k: v for k, v in trial.items() if k != 'status'} !=
                    {k: v for k, v in updated.items() if k != 'status'}
                    or (trial['status'] != 'planned' and trial['status'] != updated['status'])):
                raise ValueError('cumulative search ledger cannot remove or rewrite registered trials')


def same_score_holding(result, support):
    """Rank frozen 12-month predictions on the intact mature 36-month cohort.

    No refitting, cross-horizon forecast error, or dependence on 36-month predictions.
    Missing annual predictions invalidate grouping rather than shrinking the cohort.
    """
    from .forecast_research import GROUPS, SUPPORT, groups, holding
    from .score_research_workflow import clean

    secondary = {(r['candidate_id'], r['clock'], r['scope']): r
                 for r in result['auxiliary_evaluations']['36']['results']}
    cells = []
    for annual in result['results']:
        key = (annual['candidate_id'], annual['clock'], annual['scope'])
        future = secondary[key]
        predictions = {r['signal_date']: r for r in annual['rows'] if r.get('included_in_evaluation', True)}
        records = []
        for outcome in future['rows']:
            if not outcome.get('included_in_evaluation', True) or pd.isna(outcome['log_excess']):
                continue
            source = predictions.get(outcome['signal_date'], {})
            if source and source['entry_date'] != outcome['entry_date']:
                raise ValueError('same-score diagnostic entry dates differ')
            records.append({**outcome, 'prediction': source.get('prediction'),
                            'training_n': source.get('training_n'), 'group': None})
        frame = pd.DataFrame(records, columns=[
            'signal_date', 'entry_date', 'exit_date', 'prediction', 'training_n', 'group',
            'log_excess', 'log_return', 'entry_loss', 'drawdown', 'terminal_amount', 'cash_terminal_amount'])
        frame['prediction'] = pd.to_numeric(frame.prediction)
        frame['training_n'] = pd.to_numeric(frame.training_n)
        frame['group'] = groups(frame.prediction)
        checks = dict(complete=bool(len(frame) and frame.prediction.notna().all()),
                      training=bool(len(frame) and (frame.training_n >= support[SUPPORT[0]]).all()),
                      origins=len(frame) >= support[SUPPORT[1]],
                      groups=all(int((frame.group == g).sum()) >= support[SUPPORT[2]] for g in GROUPS),
                      entry_years=frame.entry_date.str[:4].nunique() >= support[SUPPORT[3]] if len(frame) else False)
        high, low = frame.loc[frame.group == 'high'], frame.loc[frame.group == 'low']
        delta = float(high.log_excess.mean() - low.log_excess.mean()) if len(high) and len(low) else None
        direction = 'insufficient' if delta is None or not all(checks.values()) else 'positive' if delta > 0 else 'non_positive'
        cells.append(dict(candidate_id=key[0], clock=key[1], scope=key[2], n=len(frame),
                          valid_n=int(frame.prediction.notna().sum()), missing_prediction_n=int(frame.prediction.isna().sum()),
                          pending_n=future['pending_n'], excluded_origins=future['excluded_origins'],
                          delta=delta, direction=direction, support=checks,
                          holding={g: holding(frame.loc[frame.group == g], 36) for g in GROUPS} | {'all': holding(frame, 36)},
                          rows=frame.rename(columns={'prediction': 'ranking_prediction_12m'}).to_dict('records')))
    return clean(dict(ranking_horizon_months=12, outcome_horizon_months=36,
                grouping='reapply_frozen_tercile_rule_on_complete_36m_cohort_using_12m_predictions',
                affects_selection=False, cross_horizon_J='not_applicable', results=cells))

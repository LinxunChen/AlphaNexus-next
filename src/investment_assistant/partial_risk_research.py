"""Observable unfinished holding paths, used only as a separate stress overlay."""
import math

import numpy as np
import pandas as pd

from .cohort_origin_research import bounds, eligible


def paths(cohorts, feature_sets):
    result, economic = [], set()
    for cohort in cohorts:
        limits = bounds(cohort)
        x = cohort.get('path_inputs')
        if x is None:
            raise ValueError('partial risk requires the bound original price paths')
        dates = np.asarray(x['dates'], str)
        packed = 'drawdowns' in x
        if packed:
            from .gold_v18_model import bundle
            if (cohort['subject'] != '518880' or cohort['id'] != 'proxy'
                    or cohort.get('holding_execution', 'next_session_open') != 'next_session_open'
                    or x != bundle()['proxy_drawdowns']):
                raise ValueError('only the frozen proxy drawdowns can replace raw paths')
        else:
            opens, closes = np.asarray(x['opens'], float), np.asarray(x['closes'], float)
            if (not len(dates) or dates.tolist() != sorted(set(dates))
                    or opens.shape != dates.shape or closes.shape != dates.shape
                    or not np.isfinite(opens).all() or not np.isfinite(closes).all()
                    or (opens <= 0).any() or (closes <= 0).any()):
                raise ValueError('complete ordered positive original holding paths required')
        features = pd.DataFrame(cohort['features'])
        timing = cohort.get('holding_execution', 'next_session_open')
        if timing not in {'next_session_open', 'next_session_close'}:
            raise ValueError('explicit supported partial entry timing required')
        for m, signal in enumerate(x['decision_dates']):
            signal = str(signal)
            if not eligible(signal, limits):
                continue
            entry = int(x['execution_indices'][m])
            if entry >= len(dates):
                continue  # No executed entry yet; never invent an opening price.
            if signal not in features.index:
                raise ValueError('every executed partial origin needs its original state')
            identity = cohort['subject'], signal, str(dates[entry])
            if identity in economic:
                raise ValueError('partial economic origin counted twice')
            economic.add(identity)
            exit_index = int(x['month_end_indices'][m+11]) if m+11 < len(x['month_end_indices']) else None
            last = exit_index if exit_index is not None else len(dates)-1
            if packed:
                lower = np.asarray(x['drawdowns'][cohort['id'] + ':' + signal], float)
                if len(lower) != last - entry + 1 or not np.isfinite(lower).all():
                    raise ValueError('incomplete proxy drawdowns')
            else:
                price = opens[entry] if timing == 'next_session_open' else closes[entry]
                values = np.r_[price, closes[entry:last+1]]
                lower = -np.minimum.accumulate(values / np.maximum.accumulate(values) - 1)[1:]
            states = {}
            for name, spec in feature_sets.items():
                values = features.loc[signal, spec['columns']].to_numpy(float)
                state = (values-np.asarray(spec['center']))/np.asarray(spec['scale'])
                if not np.isfinite(state).all():
                    raise ValueError('missing original partial states cannot shrink the pool')
                states[name] = state
            result.append(dict(case_id=cohort['id']+':'+signal, entry=str(dates[entry]),
                exit=str(dates[exit_index]) if exit_index is not None else None,
                source_end=str(dates[-1]), dates=dates[entry:last+1], lower=lower, states=states))
    return sorted(result, key=lambda row: row['case_id'])


def visible(pool, day):
    result = []
    for row in pool:
        # A pre-inception frozen cohort must not carry prices into later queries.
        if row['entry'] > day or row['source_end'] < day or row['exit'] is not None and row['exit'] <= day:
            continue
        i = int(np.searchsorted(row['dates'], day, side='right')-1)
        result.append(dict(case_id=row['case_id'], states=row['states'],
                           lower=float(row['lower'][i]), observed_at=str(row['dates'][i])))
    return result


def compose(mean, fitted, active, *, feature_set, base, mode, use_partial, amplitude, penalty, width,
            risk_basis='relative', encoding='tanh'):
    if (mode not in {'joint', 'risk_only', 'anchor'} or type(use_partial) is not bool
            or any(not np.isfinite(v) or v <= 0 for v in [amplitude, penalty, width])
            or mode == 'anchor' and (base is None or not np.isfinite(base) or not 0 <= base <= 10)):
        raise ValueError('explicit valid dual-speed composition required')
    if (risk_basis not in {'relative', 'absolute'} or encoding not in {'tanh', 'atan'}
            or mode == 'anchor' and (risk_basis != 'relative' or encoding != 'tanh')):
        raise ValueError('explicit supported risk basis and research encoding required')
    result = dict(mean, partial_case_ids=[], partial_lower_bounds=[], partial_expected_drawdowns=[],
                  partial_observed_at=[], active_pool_n=len(active), stress_gap=0.,
                  stress_drawdown=mean['predicted_drawdown'], macro_adjustment=0., stress_adjustment=0.,
                  formula_mode=mode, partial_is_mature_training=False)
    if mean['analytic_seed']:
        result.update(score=float(base) if mode == 'anchor' else 5., raw_score_before_clip=float(base) if mode == 'anchor' else 5.)
        return result
    center, beta = fitted['center'][:-2], fitted['coefficients'][:, 1]
    ids, lower, expected, observed = [], [], [], []
    if use_partial:
        for row in active:
            prediction = fitted['center'][-1] + math.fsum(float(a*b) for a,b in zip(row['states'][feature_set]-center, beta, strict=False))
            ids.append(row['case_id'])
            lower.append(row['lower'])
            expected.append(float(np.clip(prediction, 0., 1.)))
            observed.append(row['observed_at'])
    gap = math.fsum(max(a-b, 0.) for a,b in zip(lower,expected, strict=False))/len(ids) if ids else 0.
    stress = min(1., mean['predicted_drawdown']+gap)
    opportunity = mean['predicted_return']-mean['reference_return']
    risk_excess = stress-mean['reference_drawdown']
    risk_charge = stress if risk_basis == 'absolute' else risk_excess
    macro_adjustment = amplitude * float(np.tanh(opportunity/width))
    stress_adjustment = amplitude * float(np.tanh(penalty*gap/width)) if use_partial else 0.
    if mode == 'anchor':
        raw = float(base)+macro_adjustment-stress_adjustment
        utility = None
    else:
        utility = -penalty*risk_charge + (opportunity if mode == 'joint' else 0.)
        raw = float(5+5*np.tanh(utility/width) if encoding == 'tanh'
                    else 5+10/np.pi*np.arctan(utility/width))
    result.update(score=float(np.clip(raw,0.,10.)), partial_case_ids=ids, partial_lower_bounds=lower,
        partial_expected_drawdowns=expected, partial_observed_at=observed, stress_gap=float(gap),
        stress_drawdown=float(stress), macro_adjustment=macro_adjustment, stress_adjustment=stress_adjustment,
        raw_score_before_clip=raw, mature_opportunity=float(opportunity), score_utility=utility)
    if risk_basis != 'relative' or encoding != 'tanh':
        result.update(risk_basis=risk_basis, encoding=encoding, charged_drawdown=float(risk_charge))
    return result

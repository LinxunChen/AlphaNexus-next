"""Cross-asset score-meaning review and v3 quality; no fitting or strategy search."""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .forecast_opportunity import risk_compare, risk_metrics
from .market_clock import sessions
from .score_evaluation import ROOT
from .score_research_diagnostics import quality_auditor

QUALITY_ID='asset-score-quality-v3'
MEANING_ID='score-meaning-v1'


def review(definition, rows):
    required=json.loads((ROOT/'research/contracts/score-meaning-v1.json').read_text())['required_definition']
    if any(key not in definition for key in required):
        raise ValueError('score meaning definition incomplete')
    if definition['return_definition']!='annualized_simple_cash_excess_return' or definition['horizon_months']!=12:
        raise ValueError('this return-opportunity implementation requires one-year same-unit outcomes')
    if not definition['limitations'] or definition['claims']!=['relative_expected_return_opportunity']:
        raise ValueError('unsupported probability, risk-neutrality or pointwise return claims')
    ref=definition['reference']
    if ref['latest_exit']>ref['cutoff'] or not np.isfinite(ref['value']) or ref['n']<1:
        raise ValueError('noncausal or invalid reference')
    frame=pd.DataFrame(rows).copy()
    fields=['score','prediction','simple_excess','log_return','drawdown']
    if not len(frame) or frame.signal_date.duplicated().any() or not np.isfinite(frame[fields]).all().all() or not frame.score.between(0,10).all():
        raise ValueError('complete unique score-band outcomes required')
    if frame.exit_date.isna().any() or (frame.exit_date>definition['evaluation_cutoff']).any():
        raise ValueError('future or unmatured score-band labels')
    if (frame.signal_date<ref['cutoff']).any():
        raise ValueError('calibration reference was unavailable at score time')
    ordered=frame.sort_values('prediction',kind='stable').score.to_numpy()
    if (np.diff(ordered)<0).any():
        raise ValueError('return-opportunity mapping reverses forecast ordering')
    frame['horizon']=12
    rules=json.loads((ROOT/'research/contracts/score-review-standard-v6.json').read_text())['opportunity_review']
    all_risk=risk_metrics(frame)
    all_mean=float(frame.simple_excess.mean())
    bands=[]
    support=definition['support']
    for band in definition['bands']:
        part=frame.loc[frame.score.between(*band['bounds'])]
        enough=len(part)>=support['minimum_n'] and part.entry_date.str[:4].nunique()>=support['minimum_years']
        actual=float(part.simple_excess.mean()) if len(part) else None
        risk=risk_compare(risk_metrics(part),all_risk,rules)
        bands.append(dict(**band,n=len(part),entry_years=int(part.entry_date.str[:4].nunique()),sufficient=bool(enough),
            actual_mean=actual,advantage_vs_all=None if actual is None else actual-all_mean,
            risk=risk_metrics(part),risk_comparison=risk))
    neutral=next((b for b in definition['bands'] if b.get('point')==5),None)
    if neutral is None:
        raise ValueError('declare the midpoint meaning and review band')
    fixed_band=frame.score.between(*neutral['bounds'])
    year_tests=[]
    removals=[('entry_year:'+y,frame.entry_date.str[:4]==y) for y in sorted(frame.entry_date.str[:4].unique())]
    removals += [('holding_year:'+str(y),(frame.entry_date<=f'{y}-12-31')&(frame.exit_date>=f'{y}-01-01'))
        for y in range(int(frame.entry_date.min()[:4]),int(frame.exit_date.max()[:4])+1)]
    for name,removed in removals:
        part=frame.loc[~removed]
        middle=frame.loc[~removed&fixed_band]
        year_tests.append(dict(test=name,remaining_band_n=len(middle),
            supported=len(middle)>=support['minimum_remaining_n'],
            advantage_vs_all=float(middle.simple_excess.mean()-part.simple_excess.mean()) if len(middle) and len(part) else None))
    return dict(standard_id=MEANING_ID,status='completed_limited',asset=definition['asset'],horizon_months=12,
        definition=definition,n=len(frame),all_mean=all_mean,all_risk=all_risk,bands=bands,year_sensitivity=year_tests,
        verified_scope='fixed relative-return interpretation plus historical score-band audit',
        unsupported_claims=['risk_neutrality','pointwise_future_return_calibration','win_probability','independent_future_evidence'],
        independent_evidence='unverified',requires_risk_disclosure=True)


def validate_review(value):
    if (value.get('standard_id')!=MEANING_ID or value.get('status')!='completed_limited'
            or not value.get('bands') or not value.get('requires_risk_disclosure')
            or value.get('independent_evidence')!='unverified'):
        raise ValueError('missing or inconsistent score-meaning evidence')
    definition=value['definition']
    if definition.get('claims')!=['relative_expected_return_opportunity'] or not definition.get('limitations'):
        raise ValueError('claims exceed reviewed economic meaning')
    return value


def audit_file(plan_path,directory):
    """Common CLI artifact: frozen score rows -> band audit, never generates scores."""
    import shutil
    plan_path=Path(plan_path).resolve()
    directory=Path(directory).resolve()
    plan=json.loads(plan_path.read_text())
    source=(plan_path.parent/plan['rows']).resolve()
    if hashlib.sha256(source.read_bytes()).hexdigest()!=plan['rows_sha256']:
        raise ValueError('score-meaning rows changed')
    if directory.exists():
        raise ValueError('new immutable meaning-audit directory required')
    frame=pd.read_csv(source,float_precision='round_trip')
    directory.mkdir(parents=True)
    shutil.copyfile(plan_path,directory/'plan.json')
    shutil.copyfile(source,directory/source.name)
    try:
        result=review(plan['definition'],frame.to_dict('records'))
    except (ValueError,KeyError,TypeError) as exc:
        (directory/'failure.json').write_text(json.dumps({'status':'failed','reason':str(exc)})+'\n')
        raise
    (directory/'meaning-review.json').write_text(json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)+'\n')
    code=directory/'recovery'
    shutil.copytree(ROOT/'src',code/'src',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    shutil.copytree(ROOT/'research/contracts',code/'research/contracts')
    manifest={str(p.relative_to(directory)):hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.rglob('*') if p.is_file()}
    (directory/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    return dict(status='completed_limited',asset=result['asset'],meaning_review=str(directory/'meaning-review.json'),
        new_fits=0,changes_live_state=False,independent_evidence='unverified')


def audit(daily,market,continuous,meaning):
    validate_review(meaning)
    old=quality_auditor()(daily,market,continuous=continuous)
    values=daily.reindex(sessions(str(daily.index[0]),str(daily.index[-1]),market))
    finite=values.dropna()
    checks=dict(complete_native_sessions=bool(len(values) and values.notna().all()),
        finite_0_10_values=bool(len(finite) and np.isfinite(finite).all() and finite.between(0,10).all()),
        continuous_declared_mapping=continuous is True,meaning_audit_completed=True,claims_match_evidence=True)
    return dict(standard_id=QUALITY_ID,status='passed' if all(checks.values()) else 'failed',checks=checks,
        meaning=meaning,shape_diagnostics=old,
        interpretation='Necessary meaning review completed with explicitly limited claims; shape diagnostics are not a return or risk certificate')

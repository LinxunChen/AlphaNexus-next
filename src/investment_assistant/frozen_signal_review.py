"""Strict import of pre-existing scores/forecasts, preserving each source clock."""
import math
from pathlib import Path

import pandas as pd

ROOT=Path(__file__).resolve().parents[2]
CONTRACT=ROOT/'research/contracts/frozen-signal-reassessment-v1.json'
MODE='frozen_algorithm_reassessment'
ORDINAL_TARGET='frozen_ordinal_score'

def ordinal(spec):
    return isinstance(spec,dict) and spec.get('target')==ORDINAL_TARGET

def _bound(path,sources):
    p=Path(path or '')
    if not p.is_absolute():
        p=sources['bundle'].parent/p
    p=p.resolve()
    if p not in sources.values() or not p.is_file():
        raise ValueError('freeze every signal source and version evidence')
    return p

def values(spec,path):
    from .score_research_workflow import read
    if spec['kind']=='forecast_json':
        records=[r for r in read(path) if r['candidate_id']==spec['source_candidate_id']
                 and r['clock']==spec['original_clock'] and r['horizon_months']==12]
        if len({r['signal_date'] for r in records})!=len(records):
            raise ValueError('duplicate source forecast dates')
        return {r['signal_date']:r for r in records}
    if spec['kind']=='score_csv':
        frame=pd.read_csv(path,float_precision='round_trip')
        dates=spec.get('date_column')
        column=spec.get('value_column')
        if dates not in frame or column not in frame or frame[dates].duplicated().any():
            raise ValueError('unique source score dates and value column required')
        return {str(r[dates]):dict(prediction=None if pd.isna(r[column]) else float(r[column]),
                 baseline_prediction=None,training_signal_dates=[]) for r in frame.to_dict('records')}
    raise ValueError('unsupported frozen signal source kind')

def validate(plan,bundle,sources):
    from .score_research_workflow import read, sha
    if (plan.get('source_mode')!=MODE or plan.get('purpose')!='standard_reassessment'
            or plan.get('frozen_signal_contract')!=str(CONTRACT.relative_to(ROOT))
            or Path(plan.get('evaluation_standard','')).name!='score-review-standard-v6.json'):
        raise ValueError('frozen original clocks require explicit v6 standard_reassessment contract')
    if any(plan['budget'].get(k,0) for k in ['max_new_fits','max_new_expressions','max_bootstrap_draws','max_portfolio_replays','source_requests']):
        raise ValueError('frozen signal reassessment cannot create models, maps or new data')
    ids={c['id'] for c in bundle['candidates']}
    specs=bundle.get('frozen_signal_sources',{})
    if set(specs)!=ids or any(set(s)!=set(plan['clocks']) for s in specs.values()):
        raise ValueError('bind every candidate and original clock')
    if any(c.get('role') not in ['reference','baseline'] for c in bundle['candidates']):
        raise ValueError('frozen reassessment imports references only')
    imported=read(sources['forecasts'])
    checked=0
    for cid,clocks in specs.items():
        for clock,s in clocks.items():
            if not s.get('version') or not s.get('original_clock') or s.get('no_reconstruction') is not True:
                raise ValueError('declare frozen version, true source clock and no reconstruction')
            source=_bound(s.get('path'),sources)
            evidence=read(_bound(s.get('version_evidence'),sources))
            pointer=s.get('digest_pointer')
            if not isinstance(pointer,list) or not pointer or not all(isinstance(k,str) for k in pointer):
                raise ValueError('source checksum pointer required')
            try:
                for key in pointer:
                    evidence=evidence[key]
            except (KeyError,TypeError):
                raise ValueError('source version checksum missing') from None
            if evidence!=sha(source):
                raise ValueError('frozen source checksum differs from version evidence')
            original=values(s,source)
            for row in [r for r in imported if r['candidate_id']==cid and r['clock']==clock]:
                old=original.get(row['signal_date'])
                if row.get('horizon_months')!=12 or row.get('source_clock')!=s['original_clock'] or old is None:
                    raise ValueError('import differs from frozen source identity or clock')
                for field in ['prediction','baseline_prediction','training_signal_dates']:
                    if row.get(field)!=old.get(field):
                        raise ValueError('imported value differs from frozen source: '+field)
                value=row.get('prediction')
                if value is not None and (not isinstance(value,(int,float)) or not math.isfinite(value)):
                    raise ValueError('finite frozen signal or null required')
                checked+=1
    if checked!=len(imported):
        raise ValueError('unbound frozen signal row')
    return [CONTRACT]

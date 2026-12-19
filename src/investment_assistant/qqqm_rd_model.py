"""Frozen RD_SIMPLE ordinary-return model and fixed economic display anchors."""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .market_clock import sessions
from .pipeline import digest

VERSION='QQQM-RD-SIMPLE-NEUTRAL-v1'
REQUIRED_SERIES={'adj_close','DGS2'}
MEAN=.1660657524368571
CENTER=np.array([-.00010666666666666663,.03182841762924434])
SCALE=np.array([.0012731675284720215,.03252045158322542])
BETA=np.array([.013272450861088367,.02697376776264201])
NORMAL=.1710534341917589
GAP=.10
WIDTH=float(GAP/np.arctanh(.6))
BASE='initial_reference_difference'
RATE='two_year_yield_change63'
DD='drawdown252'
MAP='common_display_mapping'
COEFFICIENTS={BASE:5/WIDTH,RATE:5/WIDTH*float(BETA[0]),DD:5/WIDTH*float(BETA[1]),MAP:1.}
MAPPING={'semantics':'rd-simple-ordinary-neutral-v1','lag':{'valuation_and_rates':2,'carry_sessions':5},
    'warmup':{'own_price_sessions':252,'rate_change_sessions':63},'feature_order':['RATE2_D63','DD252'],
    'feature_definition':{'RATE2_D63':'-diff63(aligned(DGS2,lag2,carry5))/100','DD252':'-log(P/rollingMax252(P))'},
    'prediction':{'mean':MEAN,'center':CENTER.tolist(),'scale':SCALE.tolist(),'coefficient':BETA.tolist(),
        'target':'annualized_simple_cash_excess_return','fit_date':'2017-03-31','training_n':60,'ridge':.25},
    'display':{'kind':'tanh','normal_reference':NORMAL,'economic_gap':GAP,'scale':WIDTH,'reference_n':97,
        'formula':'5+5*tanh((prediction-normal_reference)/scale)','rounding':'display_only'},
    'meaning':'5分表示模型预测接近初训常态回报机会；不是50%胜率或风险中性；风险单独披露',
    'explanation':'Exact unbounded linear score terms plus explicit common nonlinear output adjustment; four arithmetic rows are not four independent factors or standalone 0-10 subscores'}


def algorithm_definition():return json.loads(json.dumps({'coefficients':COEFFICIENTS,'mapping':MAPPING,'raw_expression_count':2}))


def aligned(series,days):
    valid=series.dropna()
    positions=days.searchsorted(valid.index,side='right')+1
    inside=positions<len(days)
    updates=pd.Series(valid.to_numpy()[inside],index=days[positions[inside]])
    updates=updates[~updates.index.duplicated(keep='last')]
    values=updates.reindex(days).ffill()
    age=pd.Series(np.arange(len(days)),index=days).where(days.isin(updates.index)).ffill()
    return values.where(np.arange(len(days))-age<=5)


def map_inputs(inputs,days):
    if set(inputs)!=REQUIRED_SERIES or not isinstance(days,pd.DatetimeIndex) or days.empty:
        raise ValueError('exact own-price and DGS2 inputs required')
    if list(days.strftime('%Y-%m-%d'))!=sessions(str(days[0].date()),str(days[-1].date()),'US'):
        raise ValueError('complete native US calendar required')
    for series in inputs.values():
        if not isinstance(series.index,pd.DatetimeIndex) or series.index.has_duplicates or not series.index.is_monotonic_increasing or np.isinf(series.dropna()).any():
            raise ValueError('ordered unique finite raw observations required')
    price=inputs['adj_close'].reindex(days)
    if (price.dropna()<=0).any():
        raise ValueError('positive own adjusted prices required')
    rate=aligned(inputs['DGS2'],days)
    features=pd.DataFrame({'RATE2_D63':-rate.diff(63)/100,'DD252':-np.log(price/price.rolling(252,min_periods=252).max())})
    values=features.to_numpy()
    pred=np.full(len(values),np.nan)
    for i in np.flatnonzero(np.isfinite(values).all(axis=1)):
        pred[i]=(MEAN+((values[i:i+1]-CENTER)/SCALE)@BETA).item()
    output=features.copy()
    output['prediction']=pred
    output['score']=5+5*np.tanh((output.prediction-NORMAL)/WIDTH)
    return output


def _rate_provenance(inputs,days,index,target):
    raw=inputs['DGS2'].dropna()
    positions=days.searchsorted(raw.index,side='right')+1
    candidates=np.flatnonzero(positions<=index)
    if not len(candidates):
        raise ValueError('rate source endpoint unavailable')
    j=int(candidates[-1])
    age=int(index-positions[j])
    if age>5:
        raise ValueError('rate source carry exceeded')
    return dict(series_id='DGS2',label='两年期美债收益率',value=float(raw.iloc[j]),unit='percent',
        observation_date=str(raw.index[j].date()),adopted_session=str(days[index].date()),lag_sessions=2,carry_sessions=age)


def explain_factors(inputs,days,mapped,target):
    day=pd.Timestamp(target)
    row=mapped.loc[day]
    index=int(days.get_loc(day))
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError('complete model inputs and native warmup required')
    z=(row[['RATE2_D63','DD252']].to_numpy()-CENTER)/SCALE
    fixed=dict(series_id='fixed_model_parameter',label='冻结初训／展示参数',value=NORMAL,unit='收益小数',
        observation_date='2017-03-31',adopted_session=target,lag_sessions=0,carry_sessions=0,provenance_kind='fixed_model_parameter')
    price=inputs['adj_close'].reindex(days)
    peak=float(price.iloc[index-251:index+1].max())
    factors: list[dict] = [dict(id=BASE,label='初训收益均值与常态参照之差',subscore=5+MEAN-NORMAL,coefficient=COEFFICIENTS[BASE],
        inputs=[fixed],mapping='(初训均值-常态参照)×固定线性尺度',reference={'initial_mean':MEAN,'normal_reference':NORMAL}),
        dict(id=RATE,label='两年期利率63日变化',subscore=5+float(z[0]),coefficient=COEFFICIENTS[RATE],
            inputs=[_rate_provenance(inputs,days,index,target),_rate_provenance(inputs,days,index-63,target)],
            mapping='原固定收益系数×标准化利率下降；再进入共同S形换算',reference={'window_sessions':63,'raw_feature':float(row.RATE2_D63),'center':float(CENTER[0]),'scale':float(SCALE[0]),'return_coefficient':float(BETA[0])}),
        dict(id=DD,label='近252日高点回撤',subscore=5+float(z[1]),coefficient=COEFFICIENTS[DD],
            inputs=[dict(series_id='adj_close',label='QQQM自身复权收盘价',value=float(price.iloc[index]),unit='USD/份',observation_date=target,adopted_session=target)],
            mapping='原固定收益系数×标准化对数回撤；再进入共同S形换算',reference={'window_sessions':252,'reference_price':peak,'raw_feature':float(row.DD252),'center':float(CENTER[1]),'scale':float(SCALE[1]),'return_coefficient':float(BETA[1])})]
    linear=sum(f['coefficient']*(f['subscore']-5) for f in factors)
    factors.append(dict(id=MAP,label='共同S形换算调整（非新增因子）',subscore=5+(float(row.score)-5-linear),coefficient=1.,
        inputs=[fixed],mapping='5*tanh((预测收益-常态参照)/尺度)-线性换算项合计',
        reference={'forecast_value':float(row.prediction),'normal_reference':NORMAL,'economic_gap':GAP,'scale':WIDTH}))
    return factors


def score_metadata(mapped,target):
    return dict(forecast=float(mapped.loc[pd.Timestamp(target),'prediction']),forecast_unit='annualized_simple_cash_excess_return',
        score_meaning=MAPPING['meaning'],component_input_label='标准化计算输入，非独立0—10子分',
        explanation_note='两个真实因子；固定起点差和共同S形换算调整仅用于精确复算，不是新增因子。表中系数为线性分数换算系数，原收益系数见各项参照。')


def load_admission(path):
    from .score_meaning import validate_review
    value=json.loads(path.read_text())
    definition=algorithm_definition()
    if value.get('model_version')!=VERSION or value.get('model_definition_id')!=digest(definition) or value.get('symbol')!='QQQM':
        raise ValueError('RD observation identity mismatch')
    manifest=json.loads((path.parent/'manifest.json').read_text())
    if value.get('input_manifest_digest')!=digest(manifest):
        raise ValueError('RD observation manifest changed')
    root=Path(__file__).resolve().parents[2]
    for name,digest_value in manifest.get('implementation_files',{}).items():
        if hashlib.sha256((root/name).read_bytes()).hexdigest()!=digest_value:
            raise ValueError('RD implementation requires re-admission')
    for name,digest_value in manifest['files'].items():
        p=(path.parent/name).resolve()
        if not p.is_relative_to(path.parent.resolve()) or hashlib.sha256(p.read_bytes()).hexdigest()!=digest_value:
            raise ValueError('RD evidence changed')
    for key in ['reproduction','adaptation','meaning']:
        item=value[key]
        data=json.loads((path.parent/item['path']).read_text())
        if digest(data)!=item['digest']:
            raise ValueError('RD evidence digest differs')
        if key=='meaning':
            validate_review(data)
        elif data.get('status')!='passed':
            raise ValueError('RD reproduction/native adaptation incomplete')
    if not value.get('research_checks_passed'):
        raise ValueError('RD observation not admitted')
    return value

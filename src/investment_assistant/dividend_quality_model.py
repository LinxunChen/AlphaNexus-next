"""Unqualified PC_DD observation: index signal, own ETF execution, unchanged formula."""
import math
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .market_clock import session_close_at, sessions
from .native_score_research import align_observations
from .pipeline import digest

SYMBOL = '159209'
VERSION = '159209-PCDD-RESEARCH-OBS-v1'
MARKET, CURRENCY = 'CN', 'CNY'
HISTORY_START, SCORE_HISTORY_START, TRACKING_START = '2025-03-25', '2025-03-25', '2025-04-01'
INDEX_START = '2013-12-31'
SEED_EXCLUDE_LATEST = True
STAGE = 'research_observation_unqualified'
REFERENCE_DEFINITION_ID = 'f50420867a3218183fe1f6136e1f8136cfb9bb3db92b17adb8883868496465dd'
SOURCE_BUNDLE = Path(__file__).resolve().parents[2] / 'data/local-artifacts/159209-strategy-observation-20261028/input-prefix.json'
PREFIX_SHA256 = 'bbcff42e3332dee023c7e84b5f32e0880a03c16571aca5d21771388c6eeeff33'
CODE_DEPENDENCIES = ['dividend_quality_model.py', 'dividend_quality_sources.py', 'dividend_session.py']
COEFFICIENTS = dict(ppi=.25, funding=.25, drawdown=.5)
DEPENDENCIES = dict(price='159209自身复权行情（模拟执行）', index_total='932315CNY010全收益指数',
                    ppi='中国PPI同比及可用日期', cd1y='AAA存单一年期收益率', cn1y='中国一年期国债收益率')
SERIES = dict(index_total=('932315CNY010', 'points'), ppi=('cn_ppi_yoy', 'ratio'),
              cd1y=('CN_CD_AAA_1Y', 'ratio'), cn1y=('CN1Y', 'ratio'), cash=('cn_shibor_3m', 'percent'))
OBSERVATION_INTERPRETATION = dict(midpoint='5分为原公式计算中心，未验证普通收益含义。',
    description='PPI和融资状态各25%，932315全收益指数累计高点回撤50%；未通过正式准入。',
    lower_label='模型内吸引力较低', upper_label='模型内吸引力较高')


def definition():
    return dict(symbol=SYMBOL, version=VERSION, stage=STAGE, reference_definition_id=REFERENCE_DEFINITION_ID,
        mapping=dict(ppi='5-5*tanh(PPI/.04)', funding='5+5*tanh((CD1Y-gov1Y-.005)/.005)',
                     drawdown='10*(1-exp((TRI/cummax(TRI)-1)/.20))', missing='block; no default values'),
        coefficients=COEFFICIENTS, formula='.25*(5-5*tanh(PPI/.04))+.25*(5+5*tanh((CD1Y-gov1Y-.005)/.005))+.5*10*(1-exp((TRI/cummax(TRI)-1)/.20))',
        score_price='932315CNY010 full history from2013-12-31; includes prelaunch backcast',
        execution_price='159209 own adjusted open/close from2025-03-25; never index execution',
        availability='PPI pinned historical release dates then first actual capture of a new period; lag2/carry45 CN sessions; paired rates lag2/carry5; index close same-session',
        prefix_sha256=PREFIX_SHA256, cash='Shibor3M percent lag2/carry5 ACT365; accounts only',
        allocation='.5+.05*score; monthly next own-session open; shared0/5/10bp',
        score_qualification='not_granted', formal_promotion=False)


def series(item):
    result = pd.Series({r['date']: r['value'] for r in item['observations']}, dtype=float)
    result.index = pd.DatetimeIndex(result.index)
    return result.sort_index()


def raw_usage(item, target):
    values = series(item).loc[:target]
    if item['object'] == SERIES['index_total'][0]:
        return dict(source_date=target if target in values.index and pd.notna(values.loc[target]) else None,
                    latest_date=str(values.index[-1].date()), lag_sessions=0, carry_sessions=0)
    lag, carry = (0, 0) if item['object'] == SERIES['index_total'][0] else (2, 45 if item['object'] == SERIES['ppi'][0] else 5)
    grid = pd.DatetimeIndex(sessions(str(values.index[0].date()), target, MARKET))
    aligned = align_observations(values, grid, lag=lag, carry=carry).iloc[-1]
    day = aligned.source_date if pd.notna(aligned.source_date) else None
    delayed = int(grid.searchsorted(pd.Timestamp(day), side='left')) + lag if day else None
    return dict(source_date=day, latest_date=str(values.index[-1].date()), lag_sessions=lag,
                carry_sessions=len(grid)-1-delayed if delayed is not None else None)


def components(snapshot, target=None):
    if snapshot.get('input_scope') == 'score_only':
        day = snapshot['requested_target']
        if target is not None and target != day:
            raise ValueError('159209单日评分快照与目标日不一致')
        dates = pd.DatetimeIndex([day])
    else:
        dates = pd.DatetimeIndex([r['date'] for r in snapshot['prices'] if target is None or r['date'] <= target])
    end = dates[-1].date().isoformat()
    tri = series(snapshot['series']['index_total']).loc[:end]
    ppi = series(snapshot['series']['ppi']).loc[:end]
    cd, gov = [series(snapshot['series'][k]).loc[:end] for k in ['cd1y', 'cn1y']]
    paired = pd.concat([cd.rename('cd'), gov.rename('gov')], axis=1).dropna()
    grid = pd.DatetimeIndex(sessions(min(str(ppi.index[0].date()), str(paired.index[0].date())), end, MARKET))
    released = align_observations(ppi, grid, lag=2, carry=45)
    funding = align_observations(paired.cd-paired.gov, grid, lag=2, carry=5)
    out = pd.DataFrame(index=dates)
    out['ppi_value'] = released.value.reindex(dates)
    out['funding_spread'] = funding.value.reindex(dates)
    out['ppi_date'] = released.source_date.reindex(dates)
    out['funding_date'] = funding.source_date.reindex(dates)
    out['index_close'] = tri.reindex(dates)
    out['index_peak'] = tri.cummax().reindex(dates)
    out['ppi'] = 5-5*np.tanh(out.ppi_value/.04)
    out['funding'] = 5+5*np.tanh((out.funding_spread-.005)/.005)
    out['drawdown'] = 10*(1-np.exp((out.index_close/out.index_peak-1)/.20))
    return out


def frames(snapshot):
    return components(snapshot)[list(COEFFICIENTS)]


def raw_scores(mapped):
    return sum(weight*mapped[key] for key, weight in COEFFICIENTS.items())


def validate_account_prices(prices, target):
    if [r['date'] for r in prices] != sessions(HISTORY_START, target, MARKET):
        raise ValueError('159209原生价格缺失/重复/未来')
    for row in prices:
        if any(isinstance(row.get(k), bool) or not isinstance(row.get(k), (int, float)) or not math.isfinite(row[k]) or row[k] <= 0
               for k in ['open', 'close', 'adj_open', 'adj_close']):
            raise ValueError('159209真实开收盘与复权单位缺失')
        if not math.isclose(row['adj_open']/row['open'], row['adj_close']/row['close'], rel_tol=1e-10):
            raise ValueError('159209开收盘复权单位不一致')


def validate_snapshot(snapshot, target, now):
    if (snapshot.get('symbol'), snapshot.get('market')) != (SYMBOL, MARKET) or snapshot.get('kind') not in {'current_capture', 'historical_rebuild', 'controlled'}:
        raise ValueError('PC_DD输入主体/阶段错误')
    if snapshot.get('prefix_sha256') != PREFIX_SHA256:
        raise ValueError('PC_DD历史初始化身份不符')
    stamp = datetime.fromisoformat(snapshot['collected_at'])
    if stamp.tzinfo is None or stamp > now:
        raise ValueError('PC_DD采集时间未知或未来')
    cutoff = stamp if snapshot.get('input_scope') == 'score_only' else now
    for item in snapshot['series'].values():
        captured = datetime.fromisoformat(item['collected_at'])
        if captured.tzinfo is None or captured > cutoff:
            raise ValueError('PC_DD采集时间未知或未来')
    if snapshot.get('input_scope') == 'score_only':
        from .dividend_session import verify_session
        close = session_close_at(target, MARKET)
        if (snapshot['kind'] != 'current_capture' or snapshot.get('requested_target') != target
                or target < SCORE_HISTORY_START or close is None or close > stamp
                or 'prices' in snapshot or 'cash' in snapshot['series']):
            raise ValueError('159209单日评分快照的范围、时点或交易日错误')
        verify_session(snapshot['session_receipt'], target, stamp)
    else:
        validate_account_prices(snapshot['prices'], target)
    if not set(DEPENDENCIES)-{'price'} <= snapshot['series'].keys() or set(snapshot['series'])-SERIES.keys():
        raise ValueError('PC_DD必需序列缺失或混入未知对象')
    for key, item in snapshot['series'].items():
        if (item['object'], item['unit']) != SERIES[key]:
            raise ValueError(key+'：主体或单位错误')
        days = [r['date'] for r in item['observations']]
        if not days or days != sorted(set(days)) or days[-1] > target:
            raise ValueError(key+'：日期缺失/重复/未来')
        if key == 'index_total' and days != sessions(INDEX_START, target, MARKET):
            raise ValueError('932315累计高点必须保留完整原始日历')
        for row in item['observations']:
            v = row['value']
            if key != 'cash' and v is None:
                raise ValueError(key+'：已报告观测缺失，不以旧期替代')
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                                  or key == 'index_total' and v <= 0):
                raise ValueError(key+'：数值无效')
        if key != 'cash' and raw_usage(item, target)['source_date'] is None:
            raise ValueError(key+'：采用日期缺失或延用到期')
    row = components(snapshot).loc[pd.Timestamp(target)]
    if not np.isfinite(row[['ppi_value', 'funding_spread', 'index_close', 'index_peak', *COEFFICIENTS]].to_numpy(float)).all():
        raise ValueError('PC_DD目标期来源缺失/过期')
    return digest(definition())


def calculate(snapshot, target):
    row = components(snapshot, target).loc[pd.Timestamp(target)]
    tri = series(snapshot['series']['index_total']).loc[:target]
    factors = []
    for key, label, dependencies, mapped in [
        ('ppi', 'PPI状态', ['ppi'], '5−5×tanh(PPI同比/4个百分点)'),
        ('funding', '一年期融资溢价', ['cd1y', 'cn1y'], '5＋5×tanh((CD1Y−国债1Y−50bp)/50bp)'),
        ('drawdown', '同指数累计高点回撤', ['index_total'], '10×(1−exp(相对完整历史高点回撤/0.20))')]:
        inputs = []
        for dep in dependencies:
            item = snapshot['series'][dep]
            info = raw_usage(item, target)
            if key == 'funding':
                info['source_date'] = str(row.funding_date)
            source = next(r for r in item['observations'] if r['date'] == info['source_date'])
            value = source['value'] if dep == 'index_total' else source['value']*100
            point = dict(series_id=dep, label=DEPENDENCIES[dep], value=value,
                unit='指数点' if dep == 'index_total' else '%', observation_date=source.get('reference_date', source['date']),
                adopted_session=target, lag_sessions=info['lag_sessions'], carry_sessions=info['carry_sessions'])
            if key == 'ppi':
                point.update(release_date=source['date'], publication_basis=source.get('publication_basis'))
            inputs.append(point)
        reference = dict(source_date=min(i['observation_date'] for i in inputs),
                         carry_sessions=max(i['carry_sessions'] or 0 for i in inputs))
        if key == 'drawdown':
            inputs.append(dict(series_id='index_peak', label='完整历史累计高点', value=float(tri.max()), unit='指数点',
                observation_date=str(tri.idxmax().date()), adopted_session=target, lag_sessions=0, carry_sessions=0))
            reference.update(start=INDEX_START, end=target, peak_date=str(tri.idxmax().date()))
        factors.append(dict(id=key, label=label, subscore=float(row[key]), coefficient=COEFFICIENTS[key],
                            inputs=inputs, mapping=mapped, reference=reference))
    return factors

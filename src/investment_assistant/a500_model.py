"""Frozen MIX800, adapted to own ETF prices; qualification remains ungranted."""
import math
from datetime import datetime

import numpy as np
import pandas as pd

from .market_clock import sessions
from .pipeline import digest
from .realized_income_features import relative_total_return_gain

SYMBOL = '159361'
VERSION = 'A500-MARKET800-MIX-OBS-v1'
MARKET, CURRENCY = 'CN', 'CNY'
HISTORY_START, SCORE_HISTORY_START, TRACKING_START = '2024-11-19', '2025-11-27', '2025-12-01'
SEED_EXCLUDE_LATEST = True
STAGE = 'research_observation_unqualified'
RESEARCH_DEFINITION_ID = '81046f356442cab8f243bebfc0e8fc0c1039746487964e77a17d2c6e81606df3'
COEFFICIENTS = dict(ma_low=.25, income=.25, market800=.5)
DEPENDENCIES = dict(price='159361自身复权行情', a500_total='中证A500全收益指数000510CNY010',
                    a500_price='中证A500价格指数000510', market800_pe='中证800市值加权PE_TTM')
SERIES = dict(a500_total=('000510CNY010', 'points'), a500_price=('000510', 'points'),
              market800_pe=('000906', 'times'), cash=('cn_shibor_3m', 'percent'))


def definition():
    return dict(symbol=SYMBOL, version=VERSION, research_definition_id=RESEARCH_DEFINITION_ID,
                coefficients=COEFFICIENTS, stage=STAGE,
                mapping=dict(ma250='5-5*tanh((P/MA250-1)/.15)',
                             income='5+5*tanh(((TR_t/TR_s)/(P_t/P_s)-1)/.02); one calendar year; lag2',
                             market800='5+5*tanh((1/PE_TTM.mcw-.05)/.025);000906;lag2',
                             missing='no fills; explicit missing at adopted date blocks; no carry',
                             allocation='.5+.05*score; separate simulation rule'),
                price='own complete adjusted close; own250-session warmup',
                cash='Shibor3M percent; lag2 carry5 CN sessions; ACT365; accounts only',
                score_qualification='not_granted', formal_promotion=False)


def _series(item):
    s = pd.Series({r['date']: r['value'] for r in item['observations']}, dtype=float)
    s.index = pd.DatetimeIndex(s.index)
    return s.sort_index()


def components(snapshot, lag=2):
    own = pd.Series({r['date']: r['adj_close'] for r in snapshot['prices']}, dtype=float)
    own.index = pd.DatetimeIndex(own.index)
    total, price, pe = [_series(snapshot['series'][k]) for k in ['a500_total', 'a500_price', 'market800_pe']]
    end = own.index[-1]
    total, price, pe = total.loc[:end], price.loc[:end], pe.loc[:end]
    income = relative_total_return_gain(total, price, years=1, lag=2)
    out = pd.DataFrame(index=own.index)
    out['ma250'] = own.rolling(250, min_periods=250).mean()
    out['ma_low'] = 5 - 5*np.tanh((own/out.ma250-1)/.15)
    out['relative_gain'] = income.relative_gain.reindex(out.index)
    out['income'] = 5 + 5*np.tanh(out.relative_gain/.02)
    out['market800_pe_used'] = pe.where(pe > 0).shift(lag).reindex(out.index)
    out['market800'] = 5 + 5*np.tanh((1/out.market800_pe_used-.05)/.025)
    return out


def frames(snapshot):
    return components(snapshot)[list(COEFFICIENTS)]


def raw_scores(mapped):
    return sum(weight*mapped[key] for key, weight in COEFFICIENTS.items())


def raw_usage(item, target):
    rows = [r for r in item['observations'] if r['date'] <= target and r.get('value') is not None]
    grid = sessions(item['observations'][0]['date'], target, 'CN')
    day = grid[-3] if len(grid) >= 3 else None
    values = {r['date']: r['value'] for r in rows}
    return dict(source_date=day if day in values else None, latest_date=max(values, default=None),
                lag_sessions=2, carry_sessions=0)


def validate_snapshot(snapshot, target, now):
    if (snapshot.get('symbol'), snapshot.get('market')) != (SYMBOL, MARKET) or snapshot.get('kind') not in {
        'current_capture', 'historical_rebuild', 'controlled'}:
        raise ValueError('A500原生输入身份错误')
    for stamp in [snapshot['collected_at'], *[v['collected_at'] for v in snapshot['series'].values()]]:
        captured = datetime.fromisoformat(stamp)
        if captured.tzinfo is None or captured > now:
            raise ValueError('实际采集时间未知或未来')
    rows = snapshot['prices']
    if [r['date'] for r in rows] != sessions(HISTORY_START, target, MARKET):
        raise ValueError('A500自身行情缺失/重复/未来；禁止代理预热')
    for r in rows:
        for k in ['open', 'close', 'adj_open', 'adj_close']:
            if isinstance(r.get(k), bool) or not isinstance(r.get(k), (int, float)) or not math.isfinite(r[k]) or r[k] <= 0:
                raise ValueError('A500自身开收盘或复权单位无效')
        if not math.isclose(r['adj_open']/r['open'], r['adj_close']/r['close'], rel_tol=1e-10):
            raise ValueError('A500开收盘复权单位不一致')
    if not set(DEPENDENCIES)-{'price'} <= snapshot['series'].keys() or set(snapshot['series'])-SERIES.keys():
        raise ValueError('A500必需序列缺失或混入未登记输入')
    for key, item in snapshot['series'].items():
        if (item['object'], item['unit']) != SERIES[key]:
            raise ValueError(key + '：输入对象/单位错误')
        days = [r['date'] for r in item['observations']]
        if not days or days != sorted(set(days)) or days[-1] > target:
            raise ValueError(key + '：日期缺失/重复/未来')
        if key != 'cash' and days != sessions(days[0], target, MARKET):
            raise ValueError(key + '：原生日历不完整')
        for r in item['observations']:
            v = r['value']
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                                  or (not 0 <= v <= 100 if key == 'cash' else v <= 0)):
                raise ValueError(key + '：数值无效或非正数')
        if key != 'cash' and raw_usage(item, target)['source_date'] is None:
            raise ValueError(key + '：采用日期缺值，不隐式延用')
    row = components(snapshot).loc[pd.Timestamp(target)]
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError('自身MA250预热、完整一年A500成对窗口或采用PE缺失')
    return digest(definition())


def calculate(snapshot, target):
    own = {**snapshot, 'prices': [r for r in snapshot['prices'] if r['date'] <= target]}
    row = components(own).loc[pd.Timestamp(target)]
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError('MIX800目标期必需特征缺失')
    labels = dict(ma_low='自身年线位置反向', income='A500历史再投资贡献', market800='中证800市场估值')
    deps = dict(ma_low=['price'], income=['a500_total', 'a500_price'], market800=['market800_pe'])
    factors = []
    for key, coefficient in COEFFICIENTS.items():
        inputs = []
        for dep in deps[key]:
            if dep == 'price':
                info = dict(source_date=target, lag_sessions=0, carry_sessions=0)
                value, unit = own['prices'][-1]['adj_close'], 'CNY/份'
            else:
                item = own['series'][dep]
                info = raw_usage(item, target)
                value = next(r['value'] for r in item['observations'] if r['date'] == info['source_date'])
                unit = item['unit']
            inputs.append(dict(series_id='adj_close' if dep == 'price' else dep, label=DEPENDENCIES[dep],
                               value=value, unit=unit, observation_date=info['source_date'], adopted_session=target,
                               lag_sessions=info['lag_sessions'], carry_sessions=info['carry_sessions']))
        ref = dict(source_date=min(x['observation_date'] for x in inputs), carry_sessions=0)
        ref.update(ma250=float(row.ma250), relative_gain=float(row.relative_gain),
                   market800_pe_used=float(row.market800_pe_used))
        factors.append(dict(id=key, label=labels[key], subscore=float(row[key]), coefficient=coefficient,
                            inputs=inputs, mapping=definition()['mapping'][{'ma_low':'ma250','income':'income','market800':'market800'}[key]],
                            reference=ref))
    return factors

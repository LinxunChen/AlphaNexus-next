"""Bounded current captures; A500 indices and market800 PE retain their identities."""
import json
from datetime import UTC, date, datetime, timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from . import a500_model
from .dashboard_sources import DashboardSources
from .market_clock import sessions
from .pipeline import digest
from .x0599_sources import X0599Inputs, _TushareCN

INDEX_START = '2024-01-02'


def official_index(code, target):
    url = ('https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=' + code
           + '&startDate=20240102&endDate=' + target.replace('-', ''))
    with urlopen(Request(url, headers={'User-Agent': 'AlphaNexus personal research'}), timeout=25) as response:
        value = json.loads(response.read(8*1024*1024))
    from .a500_index_history import official_points
    return official_points(value, code, INDEX_START, target), value


class A500Inputs(X0599Inputs):
    def __init__(self, cache, *, observation_path=None, force_fresh=False, **kwargs):
        self.force_fresh = force_fresh
        self.observation_path = observation_path
        super().__init__(cache, symbol=a500_model.SYMBOL, history_start=a500_model.HISTORY_START,
                         cash_start=INDEX_START, required_series={'cash'}, **kwargs)

    def fetch(self, target):
        ts = _TushareCN(self.provider_settings())
        lx = DashboardSources(self.cache, secrets_file=self.secrets_file)
        price = self.fund_prices(ts, target)
        from .a500_index_history import (
            IndexConflict,
            accepted_pair,
            pending_conflicts,
            supplement_points,
            verify_disputes,
            verify_fresh_window,
        )
        from .cn_index_shadow import observe_close
        now = datetime.now(UTC)
        prior = accepted_pair(self.observation_path, self.cache, INDEX_START, target, now, allow_partial=True)
        disputes = pending_conflicts(self.observation_path, self.cache, INDEX_START, target, now)
        reusable = prior is not None and prior['complete'] and not disputes and not self.force_fresh
        reused = reusable and not prior['has_original']
        if not reused:
            total_raw, normal_raw, params, supplement = None, None, None, []
            try:
                total, total_raw = official_index('000510CNY010', target)
                if prior is not None:
                    verify_fresh_window(prior, 'a500_total', total)
                if self.observation_path is not None and not self.force_fresh:
                    observe_close(self.cache, lx, '000510', target, official_close=total.get(target))
                normal, normal_raw = official_index('000510', target)
                # The official price file has known historical gaps. The same-index
                # provider supplement is explicit and must agree at every overlap.
                params = dict(stockCode='000510', type='normal', startDate=INDEX_START, endDate=target)
                supplement = lx._lixinger('cn/index/candlestick', params)
                supplement_values = supplement_points(supplement, INDEX_START, target)
                overlap = set(normal) & supplement_values.keys()
                if not overlap:
                    raise ValueError('A500价格指数官方与同指数供应商无重叠')
                disagreements = [dict(key='a500_price', day=d,
                        expected=prior['values']['a500_price'].get(d) if prior else None,
                        observed=normal[d], supplement=supplement_values[d], compare_sources=True)
                    for d in sorted(overlap) if normal[d] != supplement_values[d]]
                if disagreements:
                    raise IndexConflict(disagreements)
                direct_price = dict(normal)
                supplement_dates = sorted(set(total)-normal.keys())
                for day in supplement_dates:
                    if day not in supplement_values:
                        raise ValueError('A500价格指数缺失，未用其他指数补值')
                    normal[day] = supplement_values[day]
                overlap_count = len(overlap)
                if prior is not None:
                    verify_fresh_window(prior, 'a500_price', normal)
                verify_disputes(disputes, total, normal, direct_price, supplement_values)
            except IndexConflict as exc:
                if self.observation_path is not None:
                    from .artifact_store import write_json
                    evidence = dict(target=target, symbol=self.symbol, checked_at=datetime.now(UTC).isoformat(),
                                    prior=prior['proof'] if prior else None, points=exc.evidence['points'],
                                    official_total=total_raw, official_price=normal_raw,
                                    supplement=dict(parameters=params, rows=supplement))
                    conflict_path = self.cache / 'index-conflicts' / (digest(evidence) + '.json')
                    write_json(conflict_path, evidence)
                    exc.evidence['capture_path'] = str(conflict_path)
                raise
            except OSError as exc:
                if not reusable or (isinstance(exc, HTTPError) and exc.code not in {408, 429, 500, 502, 503, 504}):
                    if self.observation_path is not None and not self.force_fresh:
                        observe_close(self.cache, lx, '000510', target, official_close=None)
                    raise
                reused = True
        if reused:
            total, normal = prior['values']['a500_total'], prior['values']['a500_price']
            supplement_dates, overlap_count = prior['supplement_dates'], prior['same_index_overlap']
            total_raw = normal_raw = None
            params, supplement = {}, []
            observe_close(self.cache, lx, '000510', target, official_close=None)
        end = (date.fromisoformat(target)+timedelta(days=1)).isoformat()
        pe_raw = lx._lixinger('cn/index/fundamental', dict(stockCodes=['000906'], metricsList=['pe_ttm.mcw'],
                                                        startDate=INDEX_START, endDate=end))
        pe = {}
        for row in pe_raw:
            day = row['date'][:10]
            if row.get('stockCode') != '000906' or day in pe or not INDEX_START <= day <= target:
                raise ValueError('中证800估值身份/日期错误')
            pe[day] = row.get('pe_ttm.mcw')
        stamp = datetime.now(UTC).isoformat()
        grid = sessions(INDEX_START, target, 'CN')

        def series(values, obj, unit, source, version):
            return dict(object=obj, unit=unit, source=source, source_version=version, collected_at=stamp,
                        observations=[dict(date=d, value=values.get(d)) for d in grid])

        series_values = dict(
            a500_total=series(total, '000510CNY010', 'points', 'csindex', 'index-perf;close;v1'),
            a500_price=series(normal, '000510', 'points', 'csindex+lixinger_same_index', 'index-perf+normal-candlestick;exact-overlap;v1'),
            market800_pe=series(pe, '000906', 'times', 'lixinger', 'cn/index/fundamental;pe_ttm.mcw;v1'),
        )
        errors = {}
        try:
            cash = ts._tushare('shibor', dict(start_date=INDEX_START.replace('-', ''), end_date=target.replace('-', '')), 'date,3m')
            series_values['cash'] = dict(object='cn_shibor_3m', unit='percent', source='tushare',
                source_version='shibor.3m;percent;v1', collected_at=datetime.now(UTC).isoformat(),
                observations=sorted([dict(date=date.fromisoformat(r['date']).isoformat(), value=r['3m']) for r in cash], key=lambda r:r['date']))
        except (OSError, ValueError, RuntimeError):
            errors['cash'] = 'Shibor3M未取得；仅影响账户，现金不填默认值'
        snap = dict(kind='current_capture', symbol=self.symbol, market='CN', requested_target=target,
                    source=price['source'], source_version=price['version'], collected_at=datetime.now(UTC).isoformat(),
                    prices=[dict(date=r['trade_date'], open=r['open'], close=r['close'], adj_close=r['adj_close'],
                                 adj_open=r['open']*r['adj_close']/r['close']) for r in price['rows']],
                    series=series_values, historical_pit='unverified', source_available_at=None,
                    source_errors=errors, supplement_dates=supplement_dates, same_index_overlap=overlap_count)
        if disputes:
            snap['reconciled_a500_conflicts'] = sorted(disputes)
        if reused:
            for key, collected_at in prior['collected_at'].items():
                series_values[key]['collected_at'] = collected_at
            snap['retained_index'] = prior['proof']
        if 'price_capture' in price:
            snap['price_capture'] = price['price_capture']
        capture = dict(snapshot=snap, official_total=total_raw, official_price=normal_raw,
                       supplement=dict(parameters=params, rows=supplement), market800_pe=pe_raw,
                       tushare_receipts=ts.receipts)
        self.cache.mkdir(parents=True, exist_ok=True)
        path = self.cache/(digest(capture)+'.json')
        if not path.exists():
            with path.open('x') as f:
                json.dump(capture, f, ensure_ascii=False, allow_nan=False)
        snap['capture_path'] = str(path)
        self.snapshot = snap
        return snap

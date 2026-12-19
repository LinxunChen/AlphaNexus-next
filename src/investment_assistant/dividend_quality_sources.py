"""Pinned CSI prefix plus current same-index and macro captures; no ETF/index stitching."""
import hashlib
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import dividend_quality_model as model
from .dashboard_sources import DashboardSources
from .dividend_index import DividendIndex
from .dividend_macro_delivery import MacroDelivery
from .market_clock import sessions
from .pipeline import digest
from .source_errors import SourceReadError, failure_detail
from .x0599_sources import X0599Inputs, _TushareCN


def ppi_by_receipt(rows):
    """Use the newest report known on each actual receipt day. Keep all original rows in the capture."""
    result = {}
    latest = ""
    for row in sorted(rows, key=lambda r: (r["date"], r["reference_date"])):
        if row["reference_date"] > row["date"]:
            raise ValueError("PPI 参考期晚于收件日期")
        if row["reference_date"] >= latest:
            result[row["date"]] = row
            latest = row["reference_date"]
    return list(result.values())


def ppi_coverage(observations, target, *, expected, scoring_model=model):
    """Collection can lag the newest release while the frozen adopted input is valid."""
    if not observations or any(type(r.get('value')) not in (float, int) or not math.isfinite(r['value']) for r in observations):
        raise ValueError('PPI已报告观测缺失或数值无效，不以旧期替代')
    item = {'object': model.SERIES['ppi'][0], 'observations': observations}
    adopted = scoring_model.raw_usage(item, target)
    if adopted['source_date'] is None:
        raise ValueError('PPI当期采用值缺失或已超过模型允许沿用期限')
    latest = max(r['reference_date'][:7] for r in observations)
    status = 'calendar_unverified' if expected is None else 'current' if latest >= expected else 'pending'
    return {'expected_period': expected, 'observed_period': latest, 'collection_status': status, 'adoption': adopted}


class DividendQualityInputs(X0599Inputs):
    def __init__(self, cache, *, first_seen_path=None, observation_path=None, scheduled_macro=False, scoring_model=None, **kwargs):
        if scoring_model is None and observation_path is not None:
            from .observation_models import model_for_path
            scoring_model = model_for_path(Path(observation_path),symbol=model.SYMBOL)
        self.scoring_model = scoring_model or model
        source_key = getattr(self.scoring_model, 'SOURCE_CACHE_KEY', self.scoring_model.VERSION)
        # Both editions read the same supplier originals and first-seen PPI calendar.
        if cache.name == self.scoring_model.VERSION + '-inputs':
            cache = cache.with_name(source_key + '-inputs')
        if first_seen_path and first_seen_path.parent.name == self.scoring_model.VERSION + '-inputs':
            first_seen_path = first_seen_path.parent.with_name(source_key + '-inputs') / first_seen_path.name
        super().__init__(cache, symbol=model.SYMBOL, history_start=model.HISTORY_START,
                         cash_start='2025-01-01', required_series={'cash'}, **kwargs)
        DividendIndex.configured_caches.add(self.cache.resolve())
        self.observation_path = observation_path
        self.scheduled_macro = scheduled_macro
        self.first_seen_path = first_seen_path or self.cache / 'ppi-first-seen.json'

    def fetch(self, target):
        return self._fetch(target, score_only=False)

    def fetch_score(self, target, *, session_receipt=None):
        if session_receipt is not None:
            from .dividend_session import verify_session
            verify_session(session_receipt, target, datetime.now(UTC))
        return self._fetch(target, score_only=True, session_receipt=session_receipt)

    def _fetch(self, target, *, score_only, session_receipt=None):
        raw = model.SOURCE_BUNDLE.read_bytes()
        if hashlib.sha256(raw).hexdigest() != model.PREFIX_SHA256:
            raise ValueError('PC_DD冻结指数/发布日期初始化资料变化')
        prefix = json.loads(raw)
        lx = DashboardSources(self.cache, secrets_file=self.secrets_file)
        end = (date.fromisoformat(target)+timedelta(days=1)).isoformat()
        parameters = dict(startDate='2025-01-01', endDate=end)
        days = sessions(parameters['startDate'], target, 'CN')
        if not days or days[-1] != target:
            raise ValueError('全收益指数目标必须为交易日')
        index_failure = None
        try:
            index = lx._lixinger('cn/index/fundamental', dict(parameters, stockCodes=['932315'], metricsList=['cp', 'r_cp']))
        except (OSError, RuntimeError) as exc:
            index, index_failure = [], failure_detail(exc)
        index_stamp = datetime.now(UTC).isoformat()
        previous, pending, disputed = DividendIndex.previous(self.observation_path, target)
        official = DividendIndex.capture(index, target, days, pending, disputed, single_day=True, cache=self.cache)
        delivery = MacroDelivery(self.cache, target, scheduled=self.scheduled_macro)
        from .market_publications import ppi_schedule
        events = {r['reference_month']: r for r in prefix['release_events']}
        events.update(ppi_schedule())
        expected = delivery.expected_ppi(events, target, datetime.now(UTC))
        rates = delivery.get('rates', 'macro/interest-rates', dict(parameters, areaCode='cn', metricsList=['cdnaaa_y1']),
                             target, lx._lixinger)
        gov = delivery.get('gov', 'macro/national-debt', dict(parameters, areaCode='cn', metricsList=['tcm_y1']),
                           target, lx._lixinger)
        ppi = delivery.get('ppi', 'macro/price-index', dict(parameters, areaCode='cn', metricsList=['m.ppi.t']),
                           expected, lx._lixinger)
        self.cache.mkdir(parents=True, exist_ok=True)
        macro_capture = dict(target=target, collected_at=datetime.now(UTC).isoformat(), index=index, rates=rates, gov=gov, ppi=ppi,
                             parameters=parameters, official_index=official, index_failure=index_failure,
                             index_collected_at=index_stamp, macro_receipts=delivery.receipts)
        if previous:
            # Freeze only the comparison points needed to replay a changed history.
            primary = DividendIndex.primary(index, days)
            csi = DividendIndex.official(official, days)
            ranges = getattr(previous, 'ranges', {})
            compared = {d:v for d,v in previous.items() if d in ranges or
                        any(d in source and source[d] != v for source in (primary,csi))}
            if compared:
                macro_capture['index_history'] = dict(observations=compared, ranges=ranges)
        if self.cache.name == model.VERSION + '-inputs':
            earlier = DividendIndex.same_day_receipts(self.cache, target, macro_capture['collected_at'])
            if earlier:
                macro_capture['earlier_official_receipts'] = earlier
        macro_path = self.cache / ('macro-'+digest(macro_capture)+'.json')
        if not macro_path.exists():
            macro_path.write_text(json.dumps(macro_capture, ensure_ascii=False, allow_nan=False)+'\n')
        capture_ref = {'path': str(macro_path.resolve()), 'sha256': hashlib.sha256(macro_path.read_bytes()).hexdigest(),
                       'kind': 'dividend_macro_v1'}
        if any(r.get('areaCode', 'cn') != 'cn' for r in ppi):
            raise ValueError('PPI查询及返回地区不一致')
        if not rates or not gov or not ppi:
            raise ValueError('PC_DD当前必需来源为空')
        if any(r.get('stockCode') != '932315' for r in index) or any(r.get('areaCode') != 'cn' for rows in [rates, gov] for r in rows):
            raise ValueError('PC_DD宏观或同指数来源身份错误')
        missing = []  # type: list[dict]
        # Only a date the model actually uses can block the current score. Keep nulls in the raw capture.
        def valid(value):
            return type(value) in (float, int) and math.isfinite(value)

        def selected_date(dates, key):
            observations = [{'date': d, 'value': 1.0} for d in sorted(set(dates)) if d <= target]
            if not observations:
                return None
            return self.scoring_model.raw_usage(dict(object=model.SERIES[key][0], observations=observations), target)['source_date']

        rate_dates = [{row['date'][:10] for row in rows} for rows in (rates, gov)]
        used = selected_date(rate_dates[0] & rate_dates[1], 'cd1y')
        for key, rows, field in [('cd1y', rates, 'cdnaaa_y1'), ('cn1y', gov, 'tcm_y1')]:
            if used and any(r['date'][:10] == used and not valid(r.get(field)) for r in rows):
                missing.append(dict(series=key, field=field, dates=[used]))
        periods = {}  # type: dict
        for row in ppi:
            observed = pd.Timestamp(row['date'])
            if observed.tzinfo is not None:
                observed = observed.tz_convert('Asia/Shanghai')
            month = observed.strftime('%Y-%m')
            value = row.get('m', {}).get('ppi', {}).get('t')
            if month in periods and value != periods[month]:
                raise ValueError('同一参考月的 PPI 原值冲突')
            periods[month] = value
        stamp = macro_capture['collected_at']
        today = datetime.fromisoformat(delivery.receipts['ppi']['received_at']).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
        from .first_observed import observe_periods
        first_seen = observe_periods(self.first_seen_path, [m for m,v in periods.items() if m > '2026-09' and valid(v)], today)
        released = []
        for month, value in sorted(periods.items()):
            event = events.get(month)
            # The prefix captures the already-used history through September2026.
            # Later periods use actual first capture, not an unverified scheduled timestamp.
            if event and month <= '2026-09':
                day = event.get('actual_ppi_date') or event['scheduled_ppi']
                basis = 'verified_official_release' if event.get('actual_release_verified') else 'pinned_historical_calendar;PIT_unverified'
            else:
                if month not in first_seen:
                    continue
                day = first_seen[month]
                basis = 'first_observed_capture;not_first_publication_certification'
            if day <= target:
                released.append(dict(date=day, value=value,
                    reference_date=str(pd.Period(month, 'M').end_time.date()), publication_basis=basis))
        released = ppi_by_receipt(released)
        ppi_used = selected_date([r['date'] for r in released], 'ppi')
        for r in released:
            if r['date'] == ppi_used and not valid(r['value']):
                missing.append(dict(series='ppi', field='m.ppi.t', dates=[r['reference_date']]))
        released = [r for r in released if valid(r['value'])]
        if self.scheduled_macro and not missing and delivery.can_reuse_inputs(rates, gov, released, scoring_model=self.scoring_model):
            delivery.remember(macro_path, capture_ref['sha256'])
        bootstrap = DividendIndex.prefix(prefix)
        try:
            values, index_delivery = DividendIndex.resolve(macro_capture, days, bootstrap, previous)
            from .cn_index_shadow import observe_close
            observe_close(self.cache, lx, '932315', target, official_close=DividendIndex.official(official, days).get(target))
        except SourceReadError as exc:
            evidence = {**exc.evidence, 'capture': capture_ref}
            if missing and evidence.get('missing'):
                evidence['missing'] = evidence['missing'] + missing
            raise SourceReadError(evidence, message=str(exc)) from None
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceReadError(dict(source='lixinger+csindex', api='cn/index/fundamental+index-perf',
                                       stage='values', classification='invalid_index_response', retryable=False,
                                       symbol=model.SYMBOL, target=target, capture=capture_ref),
                                  message='全收益指数身份、日期或来源核验失败') from exc
        index_delivery['capture'] = capture_ref
        if missing:
            labels = {'index_total': '932315全收益指数', 'cd1y': '一年期存单收益率', 'cn1y': '一年期国债收益率', 'ppi': 'PPI同比'}
            raise SourceReadError({'source': 'lixinger', 'api': 'cn/index/fundamental+macro',
                'classification': 'missing_required_values', 'stage': 'values', 'target': target,
                'symbol': model.SYMBOL, 'missing': missing, 'retryable': True,
                'capture': capture_ref},
                message='必需数据缺失：' + '、'.join(labels[r['series']] for r in missing) + '；已保留来源响应，等待数据补齐')
        grid = sessions(model.INDEX_START, target, 'CN')
        if sorted(values) != grid:
            raise ValueError('932315累计高点路径缺少原生交易日')

        def series(rows, field, obj, unit, version, received):
            result = {}  # type: dict
            for row in rows:
                day = date.fromisoformat(row['date'][:10]).isoformat()
                if day > target:
                    continue
                if day in result and result[day] != row.get(field):
                    raise ValueError('PC_DD来源存在同日期冲突')
                result[day] = row.get(field)
            return dict(object=obj, unit=unit, source='lixinger', source_version=version, collected_at=received,
                        observations=[dict(date=d, value=v) for d, v in sorted(result.items()) if valid(v)])

        try:
            ppi_status = ppi_coverage(released, target, expected=expected, scoring_model=self.scoring_model)
        except ValueError as exc:
            raise SourceReadError({'source': 'lixinger', 'api': 'macro/price-index',
                'classification': 'adopted_input_unavailable', 'stage': 'values', 'target': target,
                'symbol': model.SYMBOL, 'series': 'ppi', 'retryable': True, 'capture': capture_ref},
                message=str(exc)) from exc
        series_values = dict(
            index_total=dict(object='932315CNY010', unit='points', source='csindex+lixinger_same_index',
                source_version=DividendIndex.version, collected_at=stamp, index_delivery=index_delivery,
                observations=[dict(date=d, value=values[d]) for d in grid]),
            ppi=dict(object='cn_ppi_yoy', unit='ratio', source='lixinger+pinned_nbs_calendar',
                source_version='macro/price-index;m.ppi.t;publication-aware-v1',
                collected_at=delivery.receipts['ppi']['received_at'], observations=released),
            cd1y=series(rates, 'cdnaaa_y1', 'CN_CD_AAA_1Y', 'ratio', 'macro/interest-rates;cdnaaa_y1;v1',
                        delivery.receipts['rates']['received_at']),
            cn1y=series(gov, 'tcm_y1', 'CN1Y', 'ratio', 'macro/national-debt;tcm_y1;v1',
                        delivery.receipts['gov']['received_at']))
        snapshot = dict(kind='current_capture', requested_target=target, symbol=self.symbol, market='CN',
            prefix_sha256=model.PREFIX_SHA256, same_index_overlap=len(set(days).intersection(bootstrap)),
            index_delivery=index_delivery, series=series_values, source_errors={}, collection_freshness={'ppi': ppi_status,
                'cd1y': delivery.rate_status('rates'), 'cn1y': delivery.rate_status('gov'), 'index_total': {
                'collection_status': 'pending' if index_delivery['lixinger_dates_pending'] or index_delivery['csindex_dates_pending'] else 'current'}},
            historical_pit='unverified', source_available_at=None)
        captured = dict(snapshot=snapshot, index=index, rates=rates, gov=gov, ppi=ppi)
        if score_only:
            from .dividend_session import read_session
            snapshot['input_scope'] = 'score_only'
            if session_receipt is None:
                session_receipt = read_session(self.cache, target, price_cache=self.price_cache, observation_path=self.observation_path,
                    source=lambda: _TushareCN(self.provider_settings()))
            snapshot['session_receipt'] = session_receipt
        else:
            ts = _TushareCN(self.provider_settings())
            price = self.fund_prices(ts, target)
            snapshot.update(source=price['source'], source_version=price['version'],
                prices=[dict(date=r['trade_date'], open=r['open'], close=r['close'], adj_close=r['adj_close'],
                             adj_open=r['open']*r['adj_close']/r['close']) for r in price['rows']])
            if 'price_capture' in price:
                snapshot['price_capture'] = price['price_capture']
            try:
                cash = ts._tushare('shibor', dict(start_date='20250101', end_date=target.replace('-', '')), 'date,3m')
                series_values['cash'] = dict(object='cn_shibor_3m', unit='percent', source='tushare', source_version='shibor.3m;percent;v1',
                    collected_at=datetime.now(UTC).isoformat(), observations=sorted([
                        dict(date=date.fromisoformat(r['date']).isoformat(), value=r['3m']) for r in cash], key=lambda r: r['date']))
            except (OSError, ValueError, RuntimeError):
                snapshot['source_errors']['cash'] = 'Shibor3M未取得；相关模拟账户暂停，不填默认现金收益'
            captured['tushare_receipts'] = ts.receipts
        snapshot['collected_at'] = datetime.now(UTC).isoformat()
        path = self.cache / (digest(captured)+'.json')
        if not path.exists():
            with path.open('x') as f:
                json.dump(captured, f, ensure_ascii=False, allow_nan=False)
        snapshot['capture_path'] = str(path)
        self.snapshot = snapshot
        return snapshot

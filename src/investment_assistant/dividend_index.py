"""Exact-day source selection for the CSI All Share Dividend Quality Total Return Index."""
import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .dashboard_sources import _http_json
from .market_clock import session_close_at, sessions
from .pipeline import digest
from .source_errors import SourceReadError, failure_detail
from .storage import connection


def agreed_revision(primary, official, earlier, *, session=''):
    from decimal import Decimal
    if session >= '2026-12-15':
        # Earlier snapshots are history, not a competing current observation.
        # Previously disputed points are checked separately against both suppliers.
        return len({v for v in (primary, official) if v is not None}) == 1
    if primary is None or primary != official:
        return False
    values = [primary, *[v for v in earlier if v is not None]]
    return Decimal(str(max(values))) - Decimal(str(min(values))) <= Decimal('0.01')


class IndexHistory(dict):
    """Accepted observations with the original bounds of previously corrected points."""
    def __init__(self, observations, ranges):
        super().__init__(observations)
        self.ranges = ranges


class DividendIndex:
    code = '932315CNY010'
    data_root = Path(__file__).resolve().parents[2] / 'data'
    configured_caches: set[Path] = set()
    version = 'CSI-bootstrap+932315-r_cp+CSI-index-perf;exact-overlap;v2'

    @staticmethod
    def previous(path, target):
        if path is None or not Path(path).exists():
            return {}, [], []
        with connection(path, readonly=True) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_records'").fetchone():
                return {}, [], []
            open_dates = []
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_admissions'").fetchone():
                from .dividend_index_verdicts import disputed_dates
                open_dates = disputed_dates(conn, target)
            row = conn.execute("""SELECT s.id,s.payload FROM score_records r
                JOIN score_snapshots s ON s.id=r.snapshot_id
                WHERE r.symbol='159209' AND r.date<=? AND r.record_kind='original'
                AND r.model_version IN ('159209-PCDD-RESEARCH-OBS-v1','159209-PCDD-RESEARCH-OBS-v3')
                ORDER BY r.date DESC LIMIT 1""", (target,)).fetchone()
        if not row:
            return {}, [], open_dates
        snapshot = json.loads(row[1])
        if digest(snapshot) != row[0] or snapshot.get('symbol') != '159209':
            raise ValueError('红利质量原始快照绑定失效')
        item = snapshot['series']['index_total']
        if (item['object'], item['unit']) != (DividendIndex.code, 'points'):
            raise ValueError('红利质量历史全收益指数身份错误')
        return (IndexHistory({r['date']: r['value'] for r in item['observations']},
                             item.get('index_delivery', {}).get('revision_ranges', {})),
                item.get('index_delivery', {}).get('csindex_dates_pending', []), open_dates)

    @staticmethod
    def number(value):
        return type(value) in (int, float) and math.isfinite(value) and value > 0

    @classmethod
    def primary(cls, rows, days):
        values = {}
        grid = set(days)
        for row in rows:
            label = row['date']
            day = date.fromisoformat(label[:10]).isoformat()
            if len(label) != 10:
                stamp = datetime.fromisoformat(label)
                if not stamp.tzinfo or stamp.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat() != day:
                    raise ValueError('理杏仁全收益指数日期或时区错误')
            if row.get('stockCode') != '932315':
                raise ValueError('理杏仁红利质量指数身份错误')
            if day > days[-1]:
                if day != (date.fromisoformat(days[-1])+timedelta(days=1)).isoformat():
                    raise ValueError('理杏仁全收益指数超出查询日期')
                continue
            if day in values or day not in grid:
                raise ValueError('理杏仁红利质量指数交易日无效或重复')
            value = row.get('r_cp')
            if value is not None and not cls.number(value):
                raise ValueError('理杏仁红利质量全收益收盘值无效')
            values[day] = value
        return values

    @classmethod
    def query(cls, start, target):
        params = urlencode(dict(indexCode=cls.code, startDate=start.replace('-', ''), endDate=target.replace('-', '')))
        url = 'https://www.csindex.com.cn/csindex-home/perf/index-perf?' + params
        return _http_json(url)

    @classmethod
    def _request(cls, start, target):
        receipt = {'index_code': cls.code, 'start': start, 'target': target}
        if start == target:
            receipt['unit'] = 'points'
        try:
            receipt['response'] = cls.query(start, target)
        except (OSError, ValueError, RuntimeError) as exc:
            receipt['failure'] = failure_detail(exc)
        receipt['collected_at'] = datetime.now(UTC).isoformat()
        return receipt

    @classmethod
    def capture(cls, rows, target, days, pending, disputed=(), *, single_day=False, cache=None):
        primary = cls.primary(rows, days)
        missing = next((i for i, day in enumerate(days) if primary.get(day) is None or day in pending or day in disputed), len(days)-1)
        # The live range endpoint has returned today's entire row for both
        # dates of a two-session request. Include a second historical anchor
        # in the same request, also covering any older pending observation.
        start = days[max(0, min(missing-1, len(days)-3))] if single_day else days[max(0, missing-1)]
        capture = cls._request(start, target)
        capture.update(reconcile_dates=pending, disputed_dates=list(disputed))
        if not single_day or primary.get(target) is not None or start == target or 'failure' in capture:
            return capture
        try:
            ranged = cls._rows(capture, days)
            if target not in ranged:
                single = capture['single_day'] = cls._request(target, target)
                prior = days[-2]
                if target not in cls._rows(single, [target]) or prior in ranged:
                    return capture
            else:
                return capture
        except (ValueError, KeyError, TypeError):
            # The caller archives malformed raw replies before resolve rejects them.
            return capture
        refs = cls._anchor_refs(cache, days, single['collected_at']) if cache and not disputed else []
        if refs:
            capture['previous_session_receipt'] = refs[0]
            if len(refs) > 1:
                capture['conflicting_anchor_receipt'] = refs[1]
        else:
            capture['previous_session'] = cls._request(prior, prior)
        return capture

    @classmethod
    def _rows(cls, capture, days):
        if capture['index_code'] != cls.code or capture['target'] != days[-1] or capture['start'] not in days:
            raise ValueError('中证全收益指数查询对象或范围错误')
        if 'failure' in capture:
            return {}
        response = capture['response']
        if (not isinstance(response, dict) or str(response.get('code')) != '200'
                or response.get('success') is not True or not isinstance(response.get('data'), list)):
            raise ValueError('中证全收益指数接口响应无效')
        allowed = set(days[days.index(capture['start']):])
        values, seen = {}, set()
        for row in response['data']:
            if not isinstance(row, dict) or not re.fullmatch(r'[0-9]{8}', str(row.get('tradeDate', ''))):
                raise ValueError('中证交易日期格式错误')
            day = datetime.strptime(str(row['tradeDate']), '%Y%m%d').date().isoformat()
            if row.get('indexCode') != cls.code or day not in allowed or day in seen:
                raise ValueError('中证全收益指数身份、交易日或唯一性错误')
            seen.add(day)
            if row.get('close') is None:
                continue
            if not cls.number(row['close']):
                raise ValueError('中证全收益指数收盘点位无效')
            values[day] = row['close']
        return values

    @classmethod
    def _official_time(cls, capture):
        return capture.get('previous_session', capture.get('single_day', capture))['collected_at']

    @classmethod
    def _prior_anchor(cls, record, days, cutoff):
        """Read only the original ranged response and primary rows, never another reference."""
        target, prior = days[-1], days[-2]
        raw = record['official_index']
        if (record['target'] != target or raw.get('disputed_dates') or raw.get('failure')
                or record.get('index_failure') or raw.get('unit', 'points') != 'points'):
            return None
        closed = session_close_at(target, 'CN')
        saved, received, primary_at, as_of = (datetime.fromisoformat(stamp) for stamp in
            (record['collected_at'], raw['collected_at'], record['index_collected_at'], cutoff))
        if (not closed or not all(t.tzinfo for t in (saved, received, primary_at, as_of))
                or not closed <= received <= saved < as_of or not closed <= primary_at <= saved
                or as_of.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat() != target):
            return None
        official = cls._rows(raw, days)
        primary = cls.primary(record['index'], days)
        if any(primary.get(d) is not None and primary[d] != v for d, v in official.items()):
            return None
        point = official.get(prior)
        return point if point is not None and point == primary.get(prior) else None

    @classmethod
    def _anchor_refs(cls, cache, days, cutoff):
        # One non-recursive pass over today's files, retaining one witness per distinct value.
        found = {}  # type: dict
        for ref, record in cls._day_files(cache, days[-1], cutoff):
            try:
                point = cls._prior_anchor(record, days, cutoff)
            except (KeyError, ValueError, TypeError):
                continue
            if point is not None:
                order = (datetime.fromisoformat(record['collected_at']), ref['path'])
                if point not in found or found[point][0] < order:
                    found[point] = (order, ref)
        return [v[1] for v in sorted(found.values(), reverse=True)[:2]]

    @classmethod
    def official(cls, capture, days):
        values = cls._rows(capture, days)
        if 'single_day' not in capture:
            if any(k in capture for k in ('previous_session','previous_session_receipt','conflicting_anchor_receipt')):
                raise ValueError('中证单日回执缺失')
            return values
        day = days[-1]
        if 'failure' in capture or day in values or len(days) < 2 or capture['start'] == day:
            raise ValueError('中证单日核验与原区间回执不符')
        prior = days[-2]
        single = capture['single_day']
        if single.get('unit') != 'points':
            raise ValueError('中证单日点位单位错误')
        current = cls._rows(single, [day])
        stamps = [capture['collected_at'], single['collected_at']]
        if 'previous_session_receipt' in capture:
            if day not in current or prior in values or 'previous_session' in capture or capture.get('disputed_dates'):
                raise ValueError('中证历史锚点回执与本轮区间或争议状态不符')
            ref = capture['previous_session_receipt']
            point = cls._prior_anchor(cls.read_receipt(ref), days, single['collected_at'])
            if point is None:
                raise ValueError('中证历史锚点未取得已核验的上一交易日收盘')
            if 'conflicting_anchor_receipt' in capture:
                other = cls._prior_anchor(cls.read_receipt(capture['conflicting_anchor_receipt']), days, single['collected_at'])
                if other is None or point == other:
                    raise ValueError('中证历史锚点冲突回执无效')
                raise SourceReadError(dict(source='lixinger+csindex',api='cn/index/fundamental+index-perf',
                    stage='values',classification='source_value_conflict',retryable=False,target=day,symbol='159209',
                    index_delivery=dict(target=day,lixinger='missing',csindex='available',status='conflict'),
                    conflicts={prior:{'earlier_official':point,'other_earlier_official':other}}),
                    message='两份已核验的上一交易日收盘存在冲突，暂停采用')
            values[prior] = point
        elif 'conflicting_anchor_receipt' in capture:
            raise ValueError('中证历史锚点缺少对照回执')
        elif 'previous_session' in capture:
            if day not in current or prior in values:
                raise ValueError('中证上一交易日核验与原区间回执不符')
            anchor = capture['previous_session']
            if anchor.get('unit') != 'points':
                raise ValueError('中证上一交易日点位单位错误')
            values.update(cls._rows(anchor, [prior]))
            stamps.append(anchor['collected_at'])
        elif day in current and prior not in values:
            raise ValueError('中证单日收盘缺少上一交易日查询回执')
        times = [datetime.fromisoformat(stamp) for stamp in stamps]
        closed = session_close_at(day, 'CN')
        if (not closed or sessions(prior, day, 'CN') != [prior, day]
                or any(not stamp.tzinfo for stamp in times) or times != sorted(times) or times[0] < closed):
            raise ValueError('中证区间和单日回执的实际取得时间不符')
        values.update(current)
        return values

    @classmethod
    def _day_files(cls, cache, target, cutoff):
        tz = ZoneInfo('Asia/Shanghai')
        as_of = datetime.fromisoformat(cutoff)
        midnight = datetime.fromisoformat(target).replace(tzinfo=tz)
        if as_of.tzinfo is None or as_of.astimezone(tz).date() != midnight.date():
            return
        for path in cache.glob('macro-*.json'):
            # mtime only narrows the legacy flat directory; embedded collection times decide eligibility.
            if path.is_symlink() or path.stat().st_mtime < midnight.timestamp() or path.stat().st_size > 8*1024*1024:
                continue
            raw = path.read_bytes()
            prior = json.loads(raw)
            if prior.get('target') != target:
                continue
            saved = datetime.fromisoformat(prior['collected_at'])
            if not saved.tzinfo or not midnight <= saved < as_of:
                continue
            if path.name != 'macro-'+digest(prior)+'.json':
                raise ValueError('当日中证原始回执内容指纹变化')
            yield {'path':str(path.resolve()), 'sha256':hashlib.sha256(raw).hexdigest(), 'kind':'dividend_macro_v1'}, prior

    @classmethod
    def same_day_receipts(cls, cache, target, cutoff):
        """Find raw official deliveries captured before this attempt, including failed model runs."""
        refs = []
        for ref, prior in cls._day_files(cache, target, cutoff):
            official = prior.get('official_index') or {}
            if not official.get('response') or official.get('failure'):
                continue
            responses = (official['response'], (official.get('single_day') or {}).get('response'))
            if not any(isinstance(r, dict) and str(r.get('tradeDate')) == target.replace('-', '') and r.get('close') is not None
                       for response in responses if isinstance(response, dict) and isinstance(response.get('data'), list)
                       for r in response['data']):
                continue
            if 'single_day' in official:
                # A misidentified or malformed quote was archived for diagnosis.
                # It cannot supply a retained point to a later valid attempt.
                try:
                    cls.official(official, sessions('2025-01-01', target, 'CN'))
                except (KeyError, TypeError, ValueError, SourceReadError):
                    continue
            captured = datetime.fromisoformat(cls._official_time(official))
            saved = datetime.fromisoformat(prior['collected_at'])
            if captured.tzinfo and captured <= saved and captured.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat() == target:
                refs.append((saved, ref))
        return [ref for _, ref in sorted(refs, key=lambda item: (item[0], item[1]['path']))]

    class UnverifiedPoint(ValueError):
        """An isolated past quote cannot certify the date and cannot veto a later verified quote."""

    class RangeConflict(ValueError):
        def __init__(self, points):
            super().__init__('中证原始留样与同指数历史不一致')
            self.points = points

    @classmethod
    def checked_point(cls, ref, days, prefix, cutoff):
        prior = cls.read_receipt(ref)
        day = days[-1]
        source = prior['official_index']
        captured = datetime.fromisoformat(cls._official_time(source))
        saved = datetime.fromisoformat(prior['collected_at'])
        as_of = datetime.fromisoformat(cutoff)
        tz = ZoneInfo('Asia/Shanghai')
        index_read = datetime.fromisoformat(prior.get('index_collected_at', prior['collected_at']))
        closed = datetime.fromisoformat(day).replace(hour=15, tzinfo=tz)
        if (day != prior['target'] or not all(t.tzinfo for t in (captured, saved, as_of, index_read))
                or not closed <= captured <= saved < as_of or not index_read <= saved
                or any(t.astimezone(tz).date().isoformat() != day for t in (captured, saved, as_of))):
            raise ValueError('中证当日留样不在本轮可见时间内')
        official = cls.official(source, days)
        primary = cls.primary(prior['index'], days)
        if day not in official or source.get('disputed_dates'):
            raise cls.UnverifiedPoint('中证原始留样缺当天点位或存在未决争议')
        anchors, conflicts = {}, {}
        for d, point in official.items():
            checked = [v for v in (primary.get(d), prefix.get(d)) if v is not None]
            if any(v != point for v in checked) and not (d < day and agreed_revision(primary.get(d), point, checked, session=day)):
                if 'single_day' in source:
                    # This request failed its own anchor check. Its dispute is
                    # tracked by the model's admission ledger, not as a valid quote.
                    raise cls.UnverifiedPoint('中证单日留样的历史重叠未通过核验')
                conflicts[d] = point
            if checked and d < day:
                anchors[d] = point
        if conflicts:
            raise cls.RangeConflict(conflicts)
        if 'previous_session_receipt' in source:
            anchors[days[-2]] = official[days[-2]]
        if not anchors:
            raise cls.UnverifiedPoint('中证原始留样缺少已核验的历史重叠')
        if 'single_day' in source and days[-2] not in anchors:
            raise cls.UnverifiedPoint('中证单日留样缺少已核验的上一交易日点位')
        return {'value': official[day], 'index_code': cls.code, 'unit': 'points', 'date': day,
                'source_collected_at': cls._official_time(source), 'checked_overlap': len(anchors), 'anchors': anchors, 'capture': ref}

    @classmethod
    def resolve(cls, macro, days, prefix, previous):
        target = days[-1]
        history = macro.get('index_history', {})
        ranges = dict(history.get('ranges', {}))
        previous = {**history.get('observations', {}), **previous}
        primary = cls.primary(macro['index'], days)
        capture = macro['official_index']
        official = cls.official(capture, days)
        corrected = {d for d in capture.get('disputed_dates', ()) if d < target and previous.get(d) is not None
                     and agreed_revision(primary.get(d), official.get(d), [previous[d], prefix.get(d)], session=target)}
        for d in corrected:
            ranges.pop(d, None)
        single_day = 'single_day' in capture
        failed_query = next((part['failure'] for part in
                             (capture, capture.get('single_day', {}), capture.get('previous_session', {}))
                             if 'failure' in part), None)
        if single_day:
            saved = datetime.fromisoformat(macro['collected_at'])
            captured = datetime.fromisoformat(cls._official_time(capture))
            if not saved.tzinfo or captured > saved or saved > datetime.now(UTC):
                raise ValueError('中证单日回执晚于本轮采集时间')
        receipt = dict(target=target, lixinger='available' if primary.get(target) is not None else
                       'unavailable' if macro.get('index_failure') else 'missing',
                       csindex='available' if target in official else 'unavailable' if failed_query else 'missing')
        def reject(kind, message, bad, status, retryable):
            evidence = dict(source='lixinger+csindex', api='cn/index/fundamental+index-perf', stage='values',
                            classification=kind, retryable=retryable, target=target, symbol='159209',
                            index_delivery={**receipt, 'status': status})
            if kind == 'source_value_conflict':
                evidence['conflicts'] = bad
            else:
                evidence['missing'] = [dict(series='index_total', field='r_cp', dates=bad)]
            raise SourceReadError(evidence, message=message)
        prior_points, unresolved = [], {}
        for ref in macro.get('earlier_official_receipts', []):
            try:
                point = cls.checked_point(ref, days, prefix, macro['collected_at'])
            except cls.RangeConflict as exc:
                # Never reuse any row of a failed range. Each disputed date
                # needs two fresh, matching sources. The normal checks below
                # still enforce accepted history and cumulative revision limits.
                for day, value in exc.points.items():
                    if primary.get(day) is None or primary[day] != official.get(day):
                        unresolved[day] = dict(earlier_official=value, lixinger=primary.get(day),
                                               csindex=official.get(day), previous=previous.get(day))
                continue
            except cls.UnverifiedPoint:
                continue
            prior_points.append(point)
        if unresolved:
            reject('source_value_conflict', '中证历史重叠不一致，尚缺双源复核', unresolved, 'conflict', False)
        if prior_points:
            prior_conflicts = {}
            for point in prior_points:
                for day, val in {**point['anchors'], target:point['value']}.items():
                    live = (primary.get(day), official.get(day), previous.get(day), prefix.get(day))
                    if (day not in corrected and any(v is not None and v != val for v in live)
                            and not (target >= '2026-12-15' and live[1] is not None
                                     and live[0] in (None, live[1]) and day not in capture.get('disputed_dates', ()))
                            and not (day < target and agreed_revision(live[0], live[1],
                                [val, *live[2:], *ranges.get(day, [])], session=target))):
                        prior_conflicts[day] = {'earlier_official':val, 'lixinger':primary.get(day),
                                                'csindex':official.get(day), 'previous':previous.get(day)}
            witnessed = sorted({point['value'] for point in prior_points})
            if len(witnessed) > 1 and not (target >= '2026-12-15' and target in official
                                             and primary.get(target) in (None, official[target])):
                prior_conflicts[target] = {f'earlier_official_{i}':v for i,v in enumerate(witnessed)}
            if prior_conflicts:
                reject('source_value_conflict', '当日留样与后续来源点位不一致，暂停采用',
                       prior_conflicts, 'conflict', False)
        anchors = {day for day, value in official.items() if primary.get(day) == value or prefix.get(day) == value}
        if 'previous_session_receipt' in capture:
            anchors.add(days[-2])
        unanchored_single = single_day and target in official and days[-2] not in anchors
        reuse = (bool(prior_points) and primary.get(target) is None and (target not in official or unanchored_single)
                 and target not in capture.get('disputed_dates', [])
                 and (not failed_query or (failed_query.get('classification') in {'transport','rate_limit'}
                      and failed_query.get('retryable') is not False)))
        if reuse:
            receipt['retained_official'] = prior_points[-1]
        values = {day: value for day, value in prefix.items() if day <= target}
        gaps, conflicts, alternative = [], {}, []
        for day in days:
            lx, csi = primary.get(day), official.get(day)
            present = [v for v in (lx, csi, prefix.get(day), previous.get(day)) if v is not None]
            limits = [*ranges.get(day, []), *present]
            if (day < target or target >= '2026-12-15') and len(set(limits)) > 1 and agreed_revision(lx, csi, limits, session=target):
                ranges[day] = [min(limits), max(limits)]
            elif (day in ranges and day < target and len({v for v in (lx,csi,previous.get(day)) if v is not None}) == 1
                    and all(ranges[day][0] <= v <= ranges[day][1] for v in present)):
                pass
            elif present and any(v != present[0] for v in present):
                conflicts[day] = {'lixinger': lx, 'csindex': csi, 'previous': previous.get(day), 'prefix': prefix.get(day)}
            if day == target and reuse:
                values[day] = float(prior_points[-1]['value'])
                alternative.append(day)
            elif lx is None and csi is None:
                gaps.append(day)
            elif lx is None:
                alternative.append(day)
                values[day] = float(csi)
            else:
                values[day] = float(lx)
        if conflicts:
            reject('source_value_conflict', '全收益指数与另一来源或已留存点位不一致，暂停采用', conflicts, 'conflict', False)
        disputed = capture.get('disputed_dates', [])
        if any(primary.get(day) is None or official.get(day) != primary[day] for day in disputed):
            raise SourceReadError(dict(source='lixinger+csindex', api='cn/index/fundamental+index-perf',
                classification='index_conflict_pending', stage='values', retryable=True, target=target, symbol='159209',
                disputed_dates=disputed, index_delivery={**receipt, 'status':'conflict_pending'}),
                message='已发现的全收益指数点位争议仍待两处来源共同核实')
        if unanchored_single and not reuse:
            raise SourceReadError(dict(source='csindex', api='index-perf', stage='values',
                classification='index_anchor_unverified', retryable=not failed_query or failed_query.get('retryable', False),
                symbol='159209', target=target, index_delivery={**receipt, 'status':'anchor_unverified'},
                anchor_date=days[-2], **({'query_failure': failed_query} if failed_query else {})),
                message='已取得全收益指数当日点位，上一交易日点位尚未核验，暂停采用')
        if single_day and target in official and not reuse:
            receipt.update(official_query='single_day', anchor_date=days[-2])
        if gaps:
            if single_day and failed_query:
                raise SourceReadError(dict(source='csindex', api='index-perf', stage='fetch',
                    classification=failed_query['classification'], retryable=failed_query.get('retryable', False),
                    symbol='159209', target=target, query_failure=failed_query,
                    index_delivery={**receipt, 'status':'source_unavailable'}),
                    message='中证单日全收益指数查询失败，已保留来源回执')
            both_missing = not failed_query and not macro.get('index_failure')
            reject('missing_required_values', '必需数据缺失：932315全收益指数；已保留来源响应，等待数据补齐',
                   gaps, 'both_missing' if both_missing else 'source_unavailable', True)
        # The live series must link to the pinned historical scale.
        if not set(days).intersection(prefix):
            raise ValueError('红利质量全收益指数缺少冻结历史重叠')
        if any(day != target or not reuse for day in alternative) and not anchors:
            raise ValueError('中证全收益指数缺少与已核验点位的一致重叠')
        if ranges:
            receipt['revision_ranges'] = ranges
        receipt.update(status='retained_official' if reuse else 'fallback' if alternative else 'matched' if target in official else 'primary',
                       lixinger_dates_pending=alternative, checked_overlap=len(anchors),
                       matched_values={d:v for d,v in official.items() if primary.get(d) == v},
                       reconciled_index_dates=disputed,
                       csindex_dates_pending=sorted(set([target, *capture.get('reconcile_dates', [])])-official.keys()))
        return values, receipt

    @classmethod
    def read_receipt(cls, ref):
        from . import dividend_quality_model as model
        path = Path(ref['path'])
        roots = cls.configured_caches | {cls.data_root / (model.VERSION + suffix) for suffix in ('-inputs', '-quality-inputs')}
        if not re.fullmatch(r'macro-[0-9a-f]{64}\.json', path.name) or ref.get('kind') != 'dividend_macro_v1':
            raise ValueError('全收益指数原始回执路径无效')
        # A caller supplies a cache directory to the source constructor. A provider payload
        # cannot grant arbitrary read access. A moved cache can be registered and hash-checked.
        candidates = [root / path.name for root in roots if root == path.parent]
        if not candidates or not candidates[0].exists():
            candidates = [root / path.name for root in roots]
        raw = None
        for candidate in candidates:
            if (candidate.parent.is_symlink() or candidate.is_symlink() or not candidate.is_file()
                    or candidate.stat().st_size > 8 * 1024 * 1024):
                continue
            data = candidate.read_bytes()
            if hashlib.sha256(data).hexdigest() == ref['sha256']:
                raw = data
                break
        if raw is None:
            raise ValueError('全收益指数原始回执丢失或变化')
        macro = json.loads(raw)
        if path.name != 'macro-'+digest(macro)+'.json':
            raise ValueError('全收益指数原始回执内容指纹错误')
        return macro

    @classmethod
    def verifier(cls, item):
        """Bind every selected observation to its captured responses and pinned prefix."""
        from . import dividend_quality_model as model
        proof = item.get('index_delivery') or {}
        ref = proof.get('capture') or {}
        macro = cls.read_receipt(ref)
        target = proof['target']
        if (macro['target'] != target or macro['official_index']['target'] != target
                or ((proof.get('retained_official') or 'single_day' in macro['official_index'])
                    and (item.get('unit') != 'points' or item.get('object') != cls.code
                    or item.get('collected_at') != macro['collected_at']))):
            raise ValueError('全收益指数原始回执日期错误')
        prefix_raw = model.SOURCE_BUNDLE.read_bytes()
        if hashlib.sha256(prefix_raw).hexdigest() != model.PREFIX_SHA256:
            raise ValueError('全收益指数冻结历史变化')
        prefix = cls.prefix(json.loads(prefix_raw))
        days = sessions('2025-01-01', target, 'CN')
        values, selected = cls.resolve(macro, days, prefix, {})
        if ({**selected, 'capture': ref} != proof or not item['observations']
                or item['observations'] != [dict(date=d, value=values[d]) for d in sorted(values) if d <= target]):
            raise ValueError('全收益指数实际采用值或回执不匹配')
        return {'capture_sha256': ref['sha256'], 'target': target, 'status': selected['status']}

    @staticmethod
    def prefix(bundle):
        return {datetime.strptime(str(r['tradeDate']), '%Y%m%d').date().isoformat(): float(r['close'])
                for r in bundle['index_rows']}



def _release_receipt_caches(data_root):
    """Register the same two producer-owned directories for fresh read-only service processes."""
    primary = data_root / 'runtime.sqlite'
    bundles = data_root / 'model-bundles'
    if not (primary.is_symlink() and primary.is_file() and bundles.is_symlink() and bundles.is_dir()):
        return set()
    database = primary.resolve()
    storage = database.parent
    if database.name != 'runtime.sqlite' or bundles.resolve() != storage / 'model-bundles':
        return set()

    from .dividend_quality_model import VERSION
    caches = set()
    for suffix in ('-inputs', '-quality-inputs'):
        directory = data_root / (VERSION + suffix)
        canonical = storage / directory.name
        if directory.is_symlink() and directory.is_dir() and directory.resolve() == canonical:
            caches.add(canonical)
    return caches


DividendIndex.configured_caches.update(_release_receipt_caches(DividendIndex.data_root))

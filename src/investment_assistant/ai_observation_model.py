"""Tool-free, single-asset judgment from the published dashboard projection."""

from copy import copy
from datetime import UTC, date, datetime
from functools import partial
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import TypeGuard
from zoneinfo import ZoneInfo

from . import gold_ai_dollar
from .asset_catalog import ASSETS, DATASETS
from .core_macro_observation import note_expected_day
from .dashboard_metrics import series_freshness
from .market_clock import session_close_at
from .notification_diagnosis import CodexDiagnosis

MODEL = CodexDiagnosis.model
EFFORT = CodexDiagnosis.effort
GOLD_CITATION_CONTRACT_FROM = datetime.fromisoformat('2026-12-11T00:00:00+08:00')
SKILL = Path(__file__).resolve().parents[2] / '.agents/skills/dashboard-ai-observation/SKILL.md'
TECHNICAL = {
    'ma60': 'MA60 乖离', 'ma250': 'MA250 乖离', 'drawdown_history': '当前回撤幅度',
    'drawdown_previous': '参考上轮回撤幅度', 'rsi14': 'RSI14',
}
NDX_VALUATIONS = ('ndx_pe', 'ndx_pb')
IDENTITY_FIELDS = ('symbol', 'name', 'market', 'currency', 'index', 'index_name')
SOURCE_FIELDS = ('unit', 'source', 'source_version', 'source_available_at', 'revision', 'collected_at')
TECHNICAL_DATES = ('window_start', 'coverage_start', 'high_date', 'peak_date', 'trough_date', 'recovery_date')
TECHNICAL_FIELDS = ('price_basis', 'samples', *TECHNICAL_DATES)
PERCENTILE_FIELDS = ('value', 'unit', 'status', 'actual_start', 'start', 'end', 'samples', 'method', 'source', 'coverage_fraction')
CHANGE_FIELDS = ('value', 'unit', 'status', 'start_date', 'end_date', 'method')
FRESHNESS_FIELDS = ('lag', 'publication_state')
QUOTE_FIELDS = ('close', 'date', 'change_percent', 'previous_change_date', 'previous_change_percent',
                'previous_change_source', *SOURCE_FIELDS)
BOOK_FIELDS = ('report_date', 'filed', 'effective_date', 'vendor_updated_at', 'parent_equity_usd',
               'book_value_per_b_share_usd', 'equivalent_b_shares')
SCHEMA: dict = {
    'type': 'object', 'additionalProperties': False,
    'properties': {
        'score': {'type': ['integer', 'null'], 'enum': [3, 5, 7, None]},
        'reason': {'type': 'string'}, 'watch': {'type': 'string'},
        'evidence_ids': {'type': 'array', 'items': {'type': 'string'}},
    },
    'required': ['score', 'reason', 'watch', 'evidence_ids'],
}


def _fields(source, names):
    """Copy scalar fields only. Provider responses and nested product records stay outside the prompt."""
    result = {}
    for key in names:
        if key in source:
            value = source[key]
            if value is None or isinstance(value, str) or isinstance(value, (int, float)) and isfinite(value):
                result[key] = value
    return result


def _quote_fields(quote, session):
    fields = _fields(quote, QUOTE_FIELDS)
    previous = fields.get('previous_change_date')
    if (not _day_visible(previous, session) or previous >= session
            or not _numeric(fields.get('previous_change_percent')) or not fields.get('previous_change_source')):
        for key in ('previous_change_date', 'previous_change_percent', 'previous_change_source'):
            fields.pop(key, None)
    return fields


def _visible_at(value, as_of):
    if not value:
        return True
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.utcoffset() is not None and stamp <= as_of
    except (TypeError, ValueError):
        return False


def _numeric(value) -> TypeGuard[float]:
    return type(value) in (int, float) and isfinite(value)


def _visible_tiingo(item, subject, as_of):
    published, collected = item.get('published_at'), item.get('collected_at')
    return (item.get('source') == 'tiingo-fx' and subject == 'USDCNY' and published and collected
            and _visible_at(published, as_of) and _visible_at(collected, as_of)
            and datetime.fromisoformat(collected) <= datetime.fromisoformat(published))


def _day_visible(day, end):
    try:
        return isinstance(day, str) and date.fromisoformat(day).isoformat() == day and day <= end
    except ValueError:
        return False


def _book_basis(item, as_of):
    """Berkshire's displayed denominator is meaningful only with its own filing or quote date."""
    day = item['date']
    if item.get('source') == 'sec_edgar+yfinance':
        details = item.get('operating_details') or {}
        dates = ('report_date', 'filed', 'effective_date')
        if (not all(_day_visible(details.get(key), day) for key in dates)
                or not details['report_date'] <= details['filed'] <= details['effective_date']):
            return {}
        book = details.get('book_value_per_b_share')
        context = {key: details[key] for key in dates}
        equity = details.get('parent_equity_usd')
        if _numeric(equity) and equity > 0:
            context['parent_equity_usd'] = equity
        shares = details.get('equivalent_b_shares')
    elif item.get('source') == 'futu':
        details = item.get('vendor_details') or {}
        updated = item.get('provider_updated_at')
        if (details.get('实际PB观察日') != day or not updated or not _visible_at(updated, as_of)
                or datetime.fromisoformat(updated).astimezone(ZoneInfo('America/New_York')).date().isoformat() != day):
            return {}
        book, shares = details.get('BRK-B每股净资产（美元）'), details.get('B等价发行股数')
        context = {'vendor_updated_at': updated}
    else:
        return {}
    if not _numeric(book) or book <= 0:
        return {}
    context['book_value_per_b_share_usd'] = book
    if _numeric(shares) and shares > 0:
        context['equivalent_b_shares'] = shares
    return context


def _trend(rows, day, session):
    return [{'date': row['date'], 'value': row['value'] if _numeric(row.get('value')) else None}
            for row in rows[-60:] if _day_visible(row.get('date'), session)
            and (row['date'] <= day or row.get('value') is None)]


def _window(window, years, day):
    if any(window.get(key) and not _day_visible(window[key], day) for key in ('start', 'actual_start', 'end', 'date')):
        return {}
    return {'years': int(years), **_fields(window, PERCENTILE_FIELDS)}


def _metric(key, label, group, subject, item, session, as_of):
    metric = {'key': key, 'label': label, 'group': group, 'subject': subject,
              'date': item.get('date'), 'status': item.get('status', 'missing'), 'value': None}
    if key == 'TIINGO_USDCNY_DAILY' and item.get('date'):
        if not _visible_tiingo(item, item.get('subject_id'), as_of):
            return {**metric, 'date': None, 'status': 'not_yet_visible'}
        metric['published_at'] = item['published_at']
    if (item.get('date') and item['date'] > session
            or not _visible_at(item.get('collected_at'), as_of)
            or not _visible_at(item.get('source_available_at'), as_of)):
        return {**metric, 'date': None, 'status': 'not_yet_visible'}
    subject_default = None if key in NDX_VALUATIONS and item.get('date') else subject
    if item.get('subject_id', item.get('subject', subject_default)) != subject:
        return {**metric, 'date': None, 'status': 'wrong_subject'}
    if not item.get('date') or group == 'technical' and item['date'] != session:
        return {**metric, 'status': 'missing'}
    metric.update(_fields(item, (*SOURCE_FIELDS, 'publication_lag_sessions')))
    if key in NDX_VALUATIONS:
        # The early quote can advance before the dashboard collection clock.
        # Apply the source contract to the AI's actual target, including holidays.
        if not _day_visible(item['date'], session) or session_close_at(item['date'], 'US') is None:
            return {**metric, 'status': 'unverified_date'}
        if not _numeric(item.get('value')):
            return {**metric, 'status': 'missing'}
        contract = DATASETS[key]
        ready = series_freshness(key, contract, {}, [item], session)
        metric.update(publication_lag_sessions=contract['publication_lag_sessions'],
                      freshness=_fields(ready, FRESHNESS_FIELDS))
        if ready['lag'] is not None and not ready['current']:
            return {**metric, 'status': 'outside_publication_window'}
        # A failed refresh does not erase an already visible in-window value.
        # Keep its stale dashboard label; it cannot by itself support a rating.
        if metric['status'] not in {'current', 'stale'}:
            return metric
    elif item.get('freshness') and group != 'technical':
        metric['freshness'] = _fields(item['freshness'], FRESHNESS_FIELDS)
    if _numeric(item.get('value')):
        metric['value'] = item['value']
    if group == 'technical':
        metric.update(_fields(item, ('price_basis', 'samples')))
        metric.update({field: item[field] for field in TECHNICAL_DATES if _day_visible(item.get(field), item['date'])})
        metric['unit'] = '点' if key == 'rsi14' else '%'
        return metric
    years = str(item.get('percentile_years') or '')
    windows = item.get('display_percentiles') or item.get('percentiles') or {}
    if windows.get(years) and (percentile := _window(windows[years], years, item['date'])):
        metric['percentile'] = percentile
        other = '5' if years == '10' else '10'
        if windows.get(other) and (secondary := _window(windows[other], other, item['date'])):
            metric['other_window'] = secondary
    changes = item.get('changes') or {}
    if not changes and item.get('change'):
        changes = {str(item['change'].get('periods')): item['change']}
    if changes:
        metric['changes'] = {p: _fields(changes[p], CHANGE_FIELDS) for p in ('1', '5', '20') if p in changes
                             and all(not changes[p].get(d) or _day_visible(changes[p][d], item['date'])
                                     for d in ('start_date', 'end_date'))}
    if group == 'macro' and item.get('trend'):
        trend = _trend(item['trend'], item['date'], session)
        if trend:
            metric['trend'] = trend
            metric['trend_missing_dates'] = [d for d in (item.get('coverage') or {}).get('missing_dates', [])
                                            if _day_visible(d, trend[-1]['date']) and d >= trend[0]['date']]
    if key == 'brkb_pb' and (book := _book_basis(item, as_of)):
        metric['book_basis'] = book
    return metric


def build_snapshot(asset, session: str, as_of: datetime, *, dollar_decision=None, brk_decisions=None) -> dict:
    """Freeze only fields shown for this symbol at the observation cut; never inspect its score."""
    from . import brk_ai_inputs

    identity = next((row for row in ASSETS if row['symbol'] == asset.get('symbol')), None)
    if identity is None or as_of.utcoffset() is None:
        raise ValueError('Invalid observation asset or cutoff')
    if date.fromisoformat(session).isoformat() != session:
        raise ValueError('Invalid market session')
    close_at = session_close_at(session, identity['market'])
    if close_at is None or close_at > as_of:
        raise ValueError('Market session has not closed at cutoff')
    quote = asset.get('quote') or {}
    if (quote.get('date') != session or not _numeric(quote.get('close')) or quote['close'] <= 0
            or not _visible_at(quote.get('source_available_at'), as_of)
            or not _visible_at(quote.get('collected_at', asset.get('collected_at')), as_of)):
        raise ValueError('Current market-session quote is not available at cutoff')
    symbol = identity['symbol']
    technical = {r['key']: r for r in asset.get('technical', [])}
    dashboard = {r['key']: r for r in asset.get('dashboard', [])}
    metrics = [_metric(key, label, 'technical', symbol, technical.get(key, {}), session, as_of)
               for key, label in TECHNICAL.items()]
    for key, contract in DATASETS.items():
        if contract['kind'] == 'series' and symbol in contract['assets']:
            if key == 'brkb_pb' and brk_ai_inputs.active(symbol, session):
                if brk_decisions is None:
                    raise ValueError('Missing BRK-B closing-input decisions')
                metrics.append(brk_ai_inputs.metric(brk_decisions))
                continue
            if key == gold_ai_dollar.ICE and gold_ai_dollar.active(symbol, as_of):
                continue
            metric = _metric(key, contract['label'], contract['group'], contract['subject'],
                             dashboard.get(key, {}), session, as_of)
            note_expected_day(metric, as_of)
            metrics.append(metric)
    if gold_ai_dollar.active(symbol, as_of):
        metrics.append(gold_ai_dollar.metric(dollar_decision))
    return {**_fields(identity, IDENTITY_FIELDS),
            'session': session, 'as_of': as_of.astimezone(UTC).isoformat(),
            'quote': {**_fields(asset, ('revision', 'source_version', 'collected_at')),
                      **_quote_fields(quote, session)}, 'metrics': metrics}


def _blind_packet(snapshot, *, require_ecb_record=True):
    """Apply the same field boundary to archived input immediately before model invocation."""
    symbol = snapshot['symbol']
    permitted = set(TECHNICAL) | {key for key, spec in DATASETS.items()
                                  if spec['kind'] == 'series' and symbol in spec['assets']}
    # Existing frozen gold judgments may still use the former New York noon series.
    # The live builder always selects the currently registered asset membership.
    if symbol == '518850':
        fx_keys = {'DEXCHUS', 'CFETS_USDCNY_1630', 'TIINGO_USDCNY_DAILY'}
        if sum(row['key'] in fx_keys for row in snapshot['metrics']) > 1:
            raise ValueError('Multiple gold FX benchmarks in one observation')
        permitted.update(fx_keys)
        as_of = datetime.fromisoformat(snapshot['as_of'])
        if gold_ai_dollar.active(symbol, as_of):
            permitted.discard(gold_ai_dollar.ICE)
            permitted.add(gold_ai_dollar.FIELD)
            cards = [m for m in snapshot['metrics'] if m['key'] == gold_ai_dollar.FIELD]
            if len(cards) > 1 or (require_ecb_record and not cards):
                raise ValueError('Gold judgment must record its ECB input or omission')
            if cards:
                gold_ai_dollar.validate_metric(cards[0], snapshot['session'], as_of)
    metric_fields = ('key', 'label', 'group', 'subject', 'date', 'status', 'value',
                     *SOURCE_FIELDS, *TECHNICAL_FIELDS, 'publication_lag_sessions', 'expected_quote_date')
    metrics = []
    for row in snapshot['metrics']:
        if row['key'] not in permitted:
            raise ValueError('Unrecognized dashboard evidence')
        if (row['key'] == 'TIINGO_USDCNY_DAILY' and row.get('value') is not None
                and not _visible_tiingo(row, row.get('subject'), datetime.fromisoformat(snapshot['as_of']))):
            raise ValueError('Gold FX publication was unavailable at the observation cutoff')
        metric = _fields(row, (*metric_fields, 'published_at') if row['key'] == 'TIINGO_USDCNY_DAILY' else metric_fields)
        for field in ('percentile', 'other_window'):
            if field in row:
                metric[field] = _fields(row[field], ('years', *PERCENTILE_FIELDS))
        if 'freshness' in row:
            metric['freshness'] = _fields(row['freshness'], FRESHNESS_FIELDS)
        if 'changes' in row:
            metric['changes'] = {p: _fields(row['changes'][p], CHANGE_FIELDS)
                                 for p in ('1', '5', '20') if p in row['changes']}
        if row['group'] == 'macro' and 'trend' in row:
            metric['trend'] = _trend(row['trend'], row['date'], snapshot['session'])
            metric['trend_missing_dates'] = [d for d in row['trend_missing_dates'] if _day_visible(d, snapshot['session'])]
        if row['key'] == 'brkb_pb' and 'book_basis' in row:
            metric['book_basis'] = _fields(row['book_basis'], BOOK_FIELDS)
        metrics.append(metric)
    packet = {**_fields(snapshot, (*IDENTITY_FIELDS, 'session', 'as_of')),
              'metrics': metrics, 'quote': _quote_fields(snapshot['quote'], snapshot['session'])}
    if packet != snapshot:
        raise ValueError('Input differs from the blind dashboard projection')
    return packet


def _gold_citation_contract(snapshot):
    return (snapshot.get('symbol') == '518850'
            and datetime.fromisoformat(snapshot['as_of']) >= GOLD_CITATION_CONTRACT_FROM)


def _rated_evidence_ids(snapshot):
    # Called on the same frozen, qualified cards checked again before invocation.
    return [m['key'] for m in snapshot['metrics']
            if _numeric(m.get('value')) and m.get('status') in ('available', 'current')
            and _day_visible(m.get('date'), snapshot['session'])
            and (m.get('freshness') or {}).get('publication_state') not in ('late', 'verification_due')]


def _gold_response_schema(snapshot, available):
    def branch(name, score_type, allowed):
        properties = {name: score_type, 'reason': {'type': 'string'}, 'watch': {'type': 'string'},
                      'evidence_ids': {'type': 'array', 'minItems': 1, 'items': {'type': 'string', 'enum': allowed}}}
        if not allowed:
            properties['evidence_ids'] = {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 0}
        return {'type': 'object', 'additionalProperties': False, 'properties': properties, 'required': list(properties)}

    # Structured model outputs support alternatives inside a property. Distinct first
    # keys keep the graded and insufficient-evidence branches unambiguous to the decoder.
    cases = [branch('insufficient', {'type': 'null'}, [m['key'] for m in snapshot['metrics']])]
    if available:
        cases.append(branch('score', {'type': 'integer', 'enum': [3, 5, 7]}, available))
    return {'type': 'object', 'additionalProperties': False, 'required': ['judgment'],
            'properties': {'judgment': {'anyOf': cases}}}


def _gold_response(output):
    if not isinstance(output, dict) or set(output) != {'judgment'} or not isinstance(output['judgment'], dict):
        raise ValueError('Invalid gold judgment envelope')
    result = output['judgment']
    if 'insufficient' in result:
        if result['insufficient'] is not None or 'score' in result:
            raise ValueError('Invalid insufficient gold judgment')
        result = {key: value for key, value in result.items() if key != 'insufficient'} | {'score': None}
    elif result.get('score') is None:
        raise ValueError('Invalid rated gold judgment')
    return result


def validate_judgment(result, snapshot):
    if not isinstance(result, dict) or set(result) != set(SCHEMA['required']):
        raise ValueError('Invalid dashboard judgment shape')
    score = result['score']
    if score is not None and (type(score) is not int or score not in (3, 5, 7)):
        raise ValueError('Invalid dashboard judgment score')
    for key, limit in (('reason', 60), ('watch', 140)):
        value = result[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
            raise ValueError('Invalid dashboard judgment explanation')
    metrics = {m['key']: m for m in snapshot['metrics']}
    ids = result['evidence_ids']
    if (not isinstance(ids, list) or (not ids and (score is not None or metrics))
            or any(not isinstance(i, str) or i not in metrics for i in ids) or len(set(ids)) != len(ids)):
        raise ValueError('Invalid dashboard judgment evidence')
    if score is not None and _gold_citation_contract(snapshot) and not set(ids).issubset(_rated_evidence_ids(snapshot)):
        raise ValueError('Unavailable metric cannot support a dashboard rating')
    if score is not None and any(i in (*NDX_VALUATIONS, 'TIINGO_USDCNY_DAILY', gold_ai_dollar.FIELD) and not _numeric(metrics[i].get('value')) for i in ids):
        raise ValueError('Unavailable metric cannot support a dashboard rating')
    if score is not None and not any(_numeric(metrics[i].get('value')) and
                                     metrics[i].get('status') in ('available', 'current') for i in ids):
        raise ValueError('Rated observation requires available dashboard evidence')
    return result


class DashboardAIObservation(CodexDiagnosis):
    model = MODEL
    effort = EFFORT
    require_completed_turn = True

    def __init__(self, *, executable=None, timeout=300, skill_text=None):
        super().__init__(executable=executable, timeout=timeout)
        self.skill_text = SKILL.read_text(encoding='utf-8') if skill_text is None else skill_text
        if not self.skill_text.strip():
            raise ValueError('Dashboard AI skill is empty')
        self.skill_version = sha256(self.skill_text.encode()).hexdigest()
        self.system, self.schema, self.validator = self.skill_text, SCHEMA, validate_judgment
        # The archive retains omitted ECB evidence. Transport receives only selected cards.
        self.packet = partial(_blind_packet, require_ecb_record=False)

    def __call__(self, snapshot, cancel):
        if _gold_citation_contract(snapshot):
            invocation = copy(self)
            available = _rated_evidence_ids(snapshot)
            invocation.schema = _gold_response_schema(snapshot, available)
            invocation.system += ('\n输出 judgment。给分时使用 score，evidence_ids 只引用作为本次评分依据的可用指标：'
                                  + '、'.join(available) + '。缺少的数据只可在 watch 说明限制，不能作为给分证据。'
                                  '依据不足时用 insufficient: null，evidence_ids 可以指出缺失的指标。')
            invocation.validator = lambda output, evidence: self.validator(_gold_response(output), evidence)
            result = CodexDiagnosis.__call__(invocation, snapshot, cancel)
            self.last_status = invocation.last_status
        else:
            result = super().__call__(snapshot, cancel)
        if self.last_status.get('status') != 'completed':
            raise RuntimeError('Dashboard AI observation unavailable: ' + str(
                self.last_status.get('failure_code') or self.last_status.get('reason') or 'invocation_failed'))
        return result

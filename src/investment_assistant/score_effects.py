"""Version-bound fixed holding evidence; product reads never fit, fetch or write."""
import json
import math
from datetime import datetime, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd

from . import forecast_opportunity as opportunity
from .long_horizon_research import holding_labels
from .market_clock import calendar, sessions, timing
from .pipeline import digest
from .r006_model import _aligned
from .tracking import account_price
from .web_read_cache import snapshot_projection

SCHEMA = '''CREATE TABLE IF NOT EXISTS score_effect_archives(
 id TEXT PRIMARY KEY, created_at TEXT NOT NULL, tracking_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)'''


def effect_context(meta):
    """Only supported own-currency execution contracts; never infer cash from a ticker."""
    from .asset_catalog import ASSETS
    identity = next((a for a in ASSETS if a['symbol'] == meta['symbol']), {})
    context = meta.get('effect_contract') or dict(market=meta.get('market', identity.get('market')),
        currency=meta.get('currency', identity.get('currency')),
        cash_object='cn_shibor_3m' if meta.get('market', identity.get('market')) == 'CN' else 'DFF',
        cash_unit='percent', lag_sessions=2, carry_sessions=5, day_count=365)
    supported = {('US', 'USD', 'DFF'), ('CN', 'CNY', 'cn_shibor_3m')}
    if ((context.get('market'), context.get('currency'), context.get('cash_object')) not in supported
            or context.get('cash_unit') != 'percent' or context.get('lag_sessions') != 2
            or context.get('carry_sessions') != 5 or context.get('day_count') != 365
            or any(k in meta and context[k] != meta[k] for k in ('market', 'currency'))
            or (identity and any(context[k] != identity[k] for k in ('market', 'currency')))):
        raise ValueError('unsupported or mismatched own-currency effect contract')
    return dict(context, symbol=meta['symbol'])


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, (float, np.floating)) and not math.isfinite(value):
        return None
    return value


def install_archive(conn, tracking_id, rows, standard, support, now, source):
    """Explicit deployment writer, separate from all page reads and scoring."""
    version = conn.execute('SELECT payload FROM tracking_versions WHERE id=?', (tracking_id,)).fetchone()
    if not version:
        raise ValueError('unknown tracking version')
    meta = json.loads(version['payload'])
    effect_context(meta)
    declared = source.get('prediction_target', opportunity.ORDINAL_TARGET)
    if declared not in (opportunity.SIMPLE_TARGET, opportunity.ORDINAL_TARGET):
        raise ValueError('unsupported effect forecast unit')
    if declared == opportunity.SIMPLE_TARGET and any(
            not isinstance(row.get('return_prediction'), (float, int))
            or not math.isfinite(row['return_prediction']) for row in rows):
        raise ValueError('explicit numeric return forecasts required for error diagnostics')
    if standard.get('version') != opportunity.VERSION:
        raise ValueError('unsupported scoring evaluation contract')
    frame = pd.DataFrame(rows)
    empty_research = (frame.empty and meta.get('stage') == 'research_observation_unqualified'
                      and source.get('native_history_status') == 'insufficient'
                      and source.get('native_mature_n') == 0)
    if not empty_research and (frame.empty or frame.signal_date.duplicated().any() or (frame.horizon != 12).any()):
        raise ValueError('unique one-year historical origins required')
    if not empty_research and (frame.exit_date.isna().any() or (frame.exit_date > meta['boundary']).any()):
        raise ValueError('historical outcomes extend beyond frozen boundary')
    if not empty_research and not np.isfinite(frame[['score', 'prediction', 'log_return', 'log_excess', 'drawdown']]).all().all():
        raise ValueError('complete frozen historical predictions and outcomes required')
    if not empty_research and not frame.score.between(0, 10).all():
        raise ValueError('invalid historical score')
    payload = dict(symbol=meta['symbol'], model_version=meta['model_version'],
                   model_definition_id=meta['model_definition_id'], tracking_id=tracking_id,
                   boundary=meta['boundary'], initialized_at=meta['initialized_at'],
                   standard=standard, support=support, rows=clean(rows), source=source)
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    identity = digest(payload)
    conn.execute(SCHEMA)
    old = conn.execute('SELECT id FROM score_effect_archives WHERE tracking_id=?', (tracking_id,)).fetchone()
    if old and old['id'] != identity:
        raise ValueError('existing historical archive differs; preserve it and review a new version')
    conn.execute('INSERT OR IGNORE INTO score_effect_archives VALUES (?,?,?,?)',
                 (identity, now.isoformat(), tracking_id, encoded))
    return dict(archive_id=identity, tracking_id=tracking_id, historical_n=len(frame))


def evaluate(rows, support, standard, *, prediction_target=opportunity.ORDINAL_TARGET):
    from . import artifact_read_cache as cache
    inputs = (json.dumps(clean(rows), sort_keys=True, allow_nan=False),
              json.dumps(support, sort_keys=True), json.dumps(standard, sort_keys=True), prediction_target)
    identity = cache.key('fixed-effect-evaluation', inputs, (
        'score_effects.py', 'forecast_opportunity.py', 'forecast_research.py', 'frozen_signal_review.py'))
    saved = cache.read(identity)
    if saved is not None:
        return saved
    result = json.loads(_evaluate(*inputs))
    cache.record(identity, result)
    return result


@lru_cache(maxsize=16)
def _evaluate(encoded, support_json, standard_json, target):
    rows, support, standard = json.loads(encoded), json.loads(support_json), json.loads(standard_json)
    if not rows:
        return json.dumps(dict(status='insufficient', n=0, groups=[], rows=[], G=None,
                               order_status='insufficient', risk_status='insufficient', robustness_status='insufficient'))
    frame = pd.DataFrame(rows).sort_values('signal_date').reset_index(drop=True)
    for key in ['log_return', 'log_excess', 'prediction', 'drawdown', 'baseline_prediction']:
        frame[key] = pd.to_numeric(frame.get(key, pd.Series(index=frame.index, dtype=float)), errors='coerce')
    # Ranking predictions and numeric return forecasts have different units.
    # Only explicitly typed return archives may enter a common-unit comparison.
    if target not in (opportunity.SIMPLE_TARGET, opportunity.ORDINAL_TARGET):
        raise ValueError('unknown effect prediction target')
    if target == opportunity.SIMPLE_TARGET:
        labels = opportunity.simple_outcomes(frame)
        frame['baseline_prediction'] = [
            labels.loc[labels.exit_date <= day, 'simple_excess'].mean() for day in frame.signal_date
        ]
    # Keep group assignment on the archived opportunity ordering. Compare numeric
    # forecasts in their own column, never the ranking score.
    result, frame = opportunity.screen(frame, support, standard, prediction_target=opportunity.ORDINAL_TARGET)
    if target == opportunity.SIMPLE_TARGET:
        diagnostics = frame.assign(prediction=frame['return_prediction'])
        result.update(opportunity.prediction_diagnostics(diagnostics, target), prediction_target=target)
        result['forecast_RMSE_all'] = float(np.sqrt(np.mean((diagnostics.prediction - diagnostics.simple_excess)**2)))
        paired = diagnostics.loc[diagnostics.baseline_prediction.notna()]
        for deletion in result['leave_entry_year']:
            remaining = diagnostics.loc[diagnostics.entry_date.str[:4] != deletion['deleted_entry_year']]
            deletion.update(opportunity.prediction_diagnostics(remaining, target))
        result['paired_prediction'] = dict(
            opportunity.prediction_diagnostics(paired, target), n=len(paired), total=len(frame),
            start=paired.signal_date.min() if len(paired) else None,
            end=paired.signal_date.max() if len(paired) else None,
            baseline='expanding_mature_native_archive')
    stress = opportunity._stress(frame, support, standard['opportunity_review'])
    groups = []
    for group in ['high', 'middle', 'low', 'all']:
        part = frame if group == 'all' else frame.loc[frame.group == group]
        valid = len(part) and np.isfinite(part.log_return).all()
        groups.append(dict(group=group, n=len(part), mean_return=float(np.expm1(part.log_return).mean()) if valid else None,
                           excess=result['group_means'][group], **opportunity.risk_metrics(part)))
    result.update(groups=groups, robustness_status=stress['robustness_status'],
                  min_stress_G=stress['min_stress_G'], stress=stress,
                  rows=frame[['signal_date', 'entry_date', 'exit_date', 'score', 'simple_excess']].to_dict('records'))
    return json.dumps(clean(result), allow_nan=False)


def _native_observation(conn, record, observed):
    """Check the actual snapshot and publication decision available when this score was issued."""
    p = record['payload']
    snapshot_id = p.get('input_snapshot_id')
    if not snapshot_id or record.get('snapshot_id') != snapshot_id or p.get('record_id') != record['id']:
        return False
    snapshot = conn.execute("""
        SELECT collected_at, json_extract(payload,'$.price_receipt.prices.received_at')
          FROM score_snapshots WHERE id=?
           AND coalesce(json_extract(payload,'$.price_source'),json_extract(payload,'$.source'))='tiingo'
           AND json_extract(payload,'$.symbol')=? AND json_extract(payload,'$.requested_target')=?
           AND json_extract(payload,'$.price_receipt.provider')='tiingo'
           AND json_extract(payload,'$.price_receipt.symbol')=? AND json_extract(payload,'$.price_receipt.target')=?
        """, (snapshot_id, p['symbol'], p['date'], p['symbol'], p['date'])).fetchone()
    if not snapshot or not all(value and datetime.fromisoformat(value) <= observed for value in snapshot):
        return False
    from .score_admission import read_admission
    decision = read_admission(conn, p['date'], p['model_version'], now=observed)
    return bool(decision and decision['status'] == 'passed' and decision.get('snapshot_id') == snapshot_id
                and decision.get('record_id') == record['id'])


def _observation_floor(conn, meta):
    initialized = datetime.fromisoformat(meta['initialized_at'])
    if meta.get('history_source') != 'tiingo' or not meta.get('parent_tracking_id'):
        return initialized
    row = conn.execute('SELECT payload FROM tracking_versions WHERE id=?', (meta['parent_tracking_id'],)).fetchone()
    if row:
        parent = json.loads(row[0])
        if all(parent.get(k) == meta[k] for k in ('symbol', 'model_version', 'model_definition_id')):
            return min(initialized, datetime.fromisoformat(parent['initialized_at']))
    return initialized


def _forward_observations(conn, records, meta, now):
    """Retain original observations of this model and source across an account-only migration."""
    cal = calendar(meta.get('market', 'US'))
    last_session = cal.last_session.date().isoformat()
    native = meta.get('history_source') == 'tiingo'
    if native and conn is None:
        raise ValueError('Tiingo forward observations require stored source and admission evidence')
    floor = _observation_floor(conn, meta)
    start = datetime.fromisoformat(meta['initialized_at'])
    originals, valid_days, selected, excluded = set(), set(), {}, []
    for record in records:
        p = record['payload']
        if (p.get('symbol', meta['symbol']) != meta['symbol']
                or p.get('record_kind') != 'original' or p.get('model_version') != meta['model_version']
                or p.get('model_definition_id') != meta['model_definition_id']):
            continue
        observed = datetime.fromisoformat(record['observed_at'])
        if observed > now or observed < floor:
            continue
        day = p['date']
        if day < meta['boundary'] or not cal.is_session(day):
            continue
        close = cal.session_close(day).to_pydatetime()
        if close > now:
            continue
        score = p.get('score')
        valid = isinstance(score, (int, float)) and math.isfinite(score) and 0 <= score <= 10
        if native:
            valid = valid and not isinstance(score, bool)
            if p.get('symbol') != meta['symbol'] or observed < close or not _native_observation(conn, record, observed):
                continue
            # Evidence of an earlier source rollout moves the observation clock
            # back to its first actual session, never into the preceding Yahoo run.
            if valid:
                start = min(start, max(floor, close))
        # The legacy count includes all issued days. Its coverage monitor has
        # always required a valid score and its month-end gate also checks time.
        if not native or valid:
            originals.add(day)
        if valid:
            valid_days.add(day)
        # A recorded close remains a daily observation even when its next
        # opening (and thus its month-end admission deadline) is not known.
        if day == last_session:
            continue
        next_day = cal.next_session(day)
        if next_day.month == pd.Timestamp(day).month:
            continue
        if day in selected:
            continue
        if observed < cal.session_close(day).to_pydatetime() or observed >= cal.session_open(next_day).to_pydatetime():
            excluded.append(dict(signal_date=day, reason='late_or_before_close', record_id=record['id']))
            continue
        if not valid:
            excluded.append(dict(signal_date=day, reason='invalid_score', record_id=record['id']))
            continue
        selected[day] = dict(signal_date=day, entry_date=next_day.date().isoformat(),
                              prediction=score, score=score, horizon=12,
                              training_n=0, training_applicable=False, record_id=record['id'], observed_at=record['observed_at'])
    return list(selected.values()), sorted(originals), excluded, start, sorted(originals - valid_days)


def forward_origins(records, meta, now, *, conn=None):
    origins, days, excluded, _, _ = _forward_observations(conn, records, meta, now)
    return origins, len(days), excluded


def _outcome_prices(snapshots, meta, cutoff):
    """Use saved own-price/cash captures; keep due-but-missing records in evaluation."""
    context = effect_context(meta)
    bars, rates, source_ids = {}, {}, []
    for row in snapshots:
        snapshot = row['payload']
        if snapshot.get('symbol') != meta['symbol'] or 'rows' not in snapshot or 'dff' not in snapshot:
            continue
        if snapshot.get('currency', context['currency']) != context['currency']:
            continue
        if meta.get('history_source') == 'tiingo' and snapshot.get('source') != 'tiingo':
            continue
        source_ids.append(row['id'])
        price_snapshot = snapshot
        anchor = meta.get('price_anchor')
        anchor_resolved = anchor is None
        for bar in snapshot['rows']:
            if bar['date'] <= cutoff:
                if not anchor_resolved and any(bar.get(key) is not None for key in ('adj_open', 'adj_close')):
                    # Every bar uses the same first anchor in this capture. Keep
                    # account_price's arithmetic, but avoid rescanning all rows.
                    latest_anchor = next((r for r in snapshot['rows'] if r['date'] == anchor['date']), None)
                    price_snapshot = {'rows': [latest_anchor] if latest_anchor is not None else []}
                    anchor_resolved = True
                bars[bar['date']] = {key: account_price(meta, price_snapshot, bar, key) for key in ['adj_open', 'adj_close']}
        if snapshot['dff'].get('object') == context['cash_object'] and snapshot['dff'].get('unit') == context['cash_unit']:
            rates.update({r['date']: r['value'] for r in snapshot['dff']['observations'] if r['date'] <= cutoff})
    return bars, rates, source_ids


def forward_outcomes(origins, snapshots, meta, now, *, prices=None):
    """Use saved own-price/cash captures; keep due-but-missing records in evaluation."""
    context = effect_context(meta)
    market = context['market']
    cutoff = timing(now, market)['closed_session']
    bars, rates, source_ids = prices if prices is not None else _outcome_prices(snapshots, meta, cutoff)
    mature, pending, missing = [], [], []
    for origin in origins:
        period = pd.Period(origin['signal_date'], freq='M') + 12
        if str(period.start_time.date()) > cutoff:
            pending.append(origin)
            continue
        end = sessions(str(period.start_time.date()), str(period.end_time.date()), market)[-1]
        if end > cutoff:
            pending.append(origin)
            continue
        days = sessions(origin['entry_date'], end, market)
        # Common holding_labels handles endpoints, entry exclusion for cash and close-based risk.
        prices = pd.DataFrame([bars.get(d, {}) for d in days]).reindex(columns=['adj_open', 'adj_close'])
        values = prices.to_numpy(dtype=float)
        cash = np.full(len(days), np.nan)
        if rates:
            start = pd.Timestamp(days[0]) - pd.Timedelta(days=30)
            grid = pd.DatetimeIndex(sessions(str(start.date()), end, market))
            series = pd.Series(rates, dtype=float)
            series.index = pd.DatetimeIndex(series.index)
            aligned = _aligned(series.sort_index(), grid).reindex(pd.DatetimeIndex(days)).to_numpy()
            gaps = np.r_[0, np.diff(np.array(days, dtype='datetime64[D]')).astype(int)]
            cash = 1 + aligned / 100 * gaps / 365
            cash[0] = 1
        row = dict(origin, exit_date=end, log_return=None, log_excess=None, drawdown=None)
        if np.isfinite(values[:, 1]).all() and np.isfinite(values[0, 0]) and values[0, 0] > 0 and (values[:, 1] > 0).all() and np.isfinite(cash).all() and (cash > 0).all():
            endings = [i for i, d in enumerate(days) if i == len(days)-1 or d[:7] != days[i+1][:7]]
            arrays = dict(dates=np.array(days), opens=values[:, 0], closes=values[:, 1], cash_daily_factor=cash,
                          decision_dates=np.array([origin['signal_date']]), execution_indices=np.array([0]), month_end_indices=np.array(endings))
            row.update(holding_labels(arrays, 12).iloc[0].to_dict())
        else:
            missing.append(origin['signal_date'])
        mature.append(row)
    return clean(dict(rows=mature, pending=pending, missing=missing, source_ids=source_ids))


def _has_mature_origin(origins, market, cutoff):
    for origin in origins:
        period = pd.Period(origin['signal_date'], freq='M') + 12
        if str(period.start_time.date()) <= cutoff:
            if sessions(str(period.start_time.date()), str(period.end_time.date()), market)[-1] <= cutoff:
                return True
    return False


@snapshot_projection
def _capture_ids(conn, start, end, symbol, currency, *, source=None, include_inputs=False):
    # Pending one-year observations consume no prices or interest rates. Retain
    # the same qualifying capture IDs without transferring their large arrays.
    indexed = (' INDEXED BY read_cache_capture_metadata' if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='read_cache_capture_metadata'").fetchone() else '')
    rows = conn.execute('''SELECT id,json_extract(payload,'$.symbol') symbol,
        json_extract(payload,'$.currency') currency,json_type(payload,'$.currency') currency_type,
        json_type(payload,'$.rows') rows_type,json_type(payload,'$.dff') dff_type
        FROM tracking_inputs''' + indexed + ''' WHERE observed_at>=? AND observed_at<=?
        AND (? IS NULL OR json_extract(payload,'$.source')=?) ORDER BY observed_at,rowid''', (start,end,source,source))
    result = []
    for row in rows:
        if row['symbol'] != symbol or row['rows_type'] is None or row['dff_type'] is None:
            continue
        if row['currency_type'] is not None and row['currency'] != currency:
            continue
        if row['rows_type'] != 'array' or row['dff_type'] != 'object':
            raise ValueError('invalid tracking price/cash capture')
        result.append(row['id'])
    return result


@snapshot_projection
def _captured_prices(conn, start, end, meta_json, cutoff, *, include_inputs=False):
    # Normalize captures as a stream. Repeated overlapping histories can exceed
    # the bounded Web cache even though their merged prices/cash are small.
    captures = ({'id':row['id'], 'payload':json.loads(row['payload'])}
                for row in conn.execute('SELECT id,payload FROM tracking_inputs WHERE observed_at>=? AND observed_at<=? ORDER BY observed_at,rowid', (start,end)))
    return _outcome_prices(captures, json.loads(meta_json), cutoff)


def effect_prices(conn, tracking, now):
    start, end = tracking['initialized_at'], now.isoformat()
    cutoff = conn.execute('SELECT max(observed_at) FROM tracking_inputs WHERE observed_at>=? AND observed_at<=?', (start,end)).fetchone()[0]
    if not cutoff:
        return {}, {}, []
    meta = {key:tracking[key] for key in ('symbol','market','currency','effect_contract','price_anchor','history_source') if key in tracking}
    day = timing(now, effect_context(meta)['market'])['closed_session']
    return _captured_prices(conn,start,cutoff,json.dumps(meta,sort_keys=True),day,include_inputs=False)


def _read_effects(conn, tracking, records, now):
    if tracking.get('status') != 'active' or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_effect_archives'").fetchone():
        return dict(status='not_available', reason='尚无绑定此版本的评分效果资料')
    record = conn.execute('SELECT * FROM score_effect_archives WHERE tracking_id=? AND created_at<=?',
                          (tracking['tracking_id'], now.isoformat())).fetchone()
    if not record:
        return dict(status='not_available', reason='尚无绑定此版本的评分效果资料')
    archive = json.loads(record['payload'])
    identity = ('tracking_id', 'symbol', 'model_version', 'model_definition_id', 'boundary')
    if digest(archive) != record['id'] or any(archive[k] != tracking.get(k) for k in identity):
        return dict(status='unavailable', reason='评分效果版本或资料完整性不一致')
    source = archive['source']
    target = source.get('prediction_target', opportunity.ORDINAL_TARGET)
    rows = archive['rows']
    # These two immutable QQQM archives predate explicit forecast units. All 48
    # Tiingo predictions were reproduced from the model and its bound input snapshots.
    verified_tiingo = (
        record['id'] == '3b510c7f1da69e5e433fd73d632a826aabe727b5b8d3dd3a6a0fdd69bb589678'
        and source['price_source'] == tracking.get('history_source') == 'tiingo'
        and source['market_input_id'] == tracking.get('history_snapshot_id')
        and source['nonprice_input_id'] == tracking.get('nonprice_inputs_id')
    )
    if verified_tiingo or record['id'] == '3328c41b6fb30cd497e9b6d1c6cfe396fd47463b19735287427b38fac3314c77':
        target = opportunity.SIMPLE_TARGET
        rows = [dict(r, return_prediction=r['prediction']) for r in rows]
    historical = evaluate(rows, archive['support'], archive['standard'], prediction_target=target)
    origins, original_days, excluded, observation_start, invalid_days = _forward_observations(conn, records, tracking, now)
    from .score_admission import score_eligible
    by_id = {r['id']: r for r in records}
    accepted = []
    cal = calendar(tracking.get('market', 'US'))
    for origin in origins:
        deadline = cal.session_open(origin['entry_date']).to_pydatetime()
        if score_eligible(conn, by_id[origin['record_id']]['payload'],
                          now=min(now, deadline-timedelta(microseconds=1))):
            accepted.append(origin)
        else:
            excluded.append(dict(signal_date=origin['signal_date'], record_id=origin['record_id'], reason='not_admitted'))
    origins = accepted
    outcomes: dict[str, list] = dict(rows=[], pending=[], missing=[], source_ids=[])
    if origins:
        context = effect_context(tracking)
        cutoff = timing(now, context['market'])['closed_session']
        if _has_mature_origin(origins, context['market'], cutoff):
            outcomes = forward_outcomes(origins, [], tracking, now, prices=effect_prices(conn, tracking, now))
        else:
            outcomes = dict(rows=[], pending=origins, missing=[], source_ids=_capture_ids(
                conn, tracking['initialized_at'], now.isoformat(), tracking['symbol'], context['currency'],
                source='tiingo' if tracking.get('history_source') == 'tiingo' else None, include_inputs=False))
    forward = evaluate(outcomes['rows'], archive['support'], archive['standard'])
    forward.update(daily_records=len(original_days), daily_dates=original_days, invalid_daily_dates=invalid_days,
                   observation_start=observation_start.isoformat(),
                   monthly_cases=len(origins), pending_n=len(outcomes['pending']),
                   missing_n=len(outcomes['missing']), missing_dates=outcomes['missing'], excluded=excluded,
                   signal_dates=[r['signal_date'] for r in origins],
                   source_ids=outcomes['source_ids'])
    return dict(status='available', archive_id=record['id'], model_version=tracking['model_version'],
                historical=historical, forward=forward, boundary=archive['boundary'], context=effect_context(tracking),
                source=archive['source'], support=archive['support'], standard_version=archive['standard']['version'])


def read_effects(conn, tracking, records, now):
    """Effect evidence failure is visible, and does not hide the independent score/account page."""
    try:
        return _read_effects(conn, tracking, records, now)
    except (ValueError, KeyError, TypeError, IndexError, OverflowError):
        return dict(status='unavailable', reason='评分效果资料缺失、口径或计算不完整，待核验；原评分与账户保留')

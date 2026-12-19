"""Evidence-backed historical reconstruction, never a live score or execution."""
import json
import math
from copy import deepcopy
from datetime import datetime

import pandas as pd

from .market_clock import sessions
from .pipeline import digest

VERSION = 'historical-score-reconstruction-v1'
SCHEMA = '''CREATE TABLE IF NOT EXISTS score_history_reconstructions(
 id TEXT PRIMARY KEY,created_at TEXT NOT NULL,tracking_id TEXT NOT NULL,
 history_archive_id TEXT NOT NULL,date TEXT NOT NULL,payload TEXT NOT NULL,
 UNIQUE(tracking_id,history_archive_id,date))'''


def replay(snapshot, model, target):
    """Use the unchanged model, truncating every raw input before calculation."""
    from .qqqm_models import explain, map_inputs
    if (snapshot.get('symbol') != 'QQQM' or snapshot.get('model_version') != model.VERSION
            or snapshot.get('kind') != 'current_capture'
            or snapshot.get('price_identity', {}).get('symbol') != 'QQQM'
            or set(snapshot.get('series', {})) != model.REQUIRED_SERIES - {'adj_close'}):
        raise ValueError('reconstruction requires same-model own-asset source inputs')
    prices = [p for p in snapshot['prices'] if p['date'] <= target]
    if not prices or prices[-1]['date'] != target:
        raise ValueError('target close missing')
    days = pd.DatetimeIndex(sessions(prices[0]['date'], target, 'US'))
    if list(days.strftime('%Y-%m-%d')) != [p['date'] for p in prices]:
        raise ValueError('incomplete or duplicated native price history')
    inputs = {'adj_close': pd.Series([p['adj_close'] for p in prices], index=days, dtype=float)}
    for key, item in snapshot['series'].items():
        rows = [p for p in item['observations'] if p['date'] <= target]
        inputs[key] = pd.Series([p['value'] for p in rows], index=pd.to_datetime([p['date'] for p in rows]), dtype=float)
    if hasattr(model, 'bind_capture'):
        model.bind_capture(inputs, snapshot, target)
    mapped = map_inputs(model, inputs, days)
    value = float(mapped.loc[pd.Timestamp(target), 'score'])
    if not math.isfinite(value) or not 0 <= value <= 10:
        raise ValueError('historical inputs or warmup do not support a finite score')
    return value, explain(model, inputs, days, mapped, target)


def _replay_brkb(snapshot, model, target):
    from .observation_models import explain_model
    if snapshot.get('kind') != 'current_capture' or snapshot.get('symbol') != model.SYMBOL:
        raise ValueError('BRK-B requires an original own-asset capture')
    prices = [p for p in snapshot['prices'] if p['date'] <= target]
    if [p['date'] for p in prices] != sessions(model.HISTORY_START, target, 'US'):
        raise ValueError('incomplete native BRK-B price history')
    financials = snapshot['series']['financials']
    reports = [r for r in financials['reports'] if r['effective_date'] <= target]
    if not reports or any(r['filed'] > r['effective_date'] for r in reports):
        raise ValueError('missing or inconsistent issuer filing availability')
    cash = snapshot['series']['cash']
    inputs = dict(snapshot, prices=prices, series={
        'financials': dict(financials, reports=reports),
        'cash': dict(cash, observations=[r for r in cash['observations'] if r['date'] <= target])})
    result = explain_model(model, inputs, target)
    return result['score'], result['factors']


def _capture(conn, record_id):
    row = conn.execute('''SELECT r.payload record,s.id snapshot_id,s.payload snapshot
        FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id WHERE r.id=?''', (record_id,)).fetchone()
    if row is None:
        raise ValueError('reconstruction source record missing')
    record, snapshot = json.loads(row['record']), json.loads(row['snapshot'])
    if digest(snapshot) != row['snapshot_id'] or record.get('record_kind') != 'original':
        raise ValueError('reconstruction source identity changed')
    return record, snapshot, row['snapshot_id']


def build(conn, tracking, target, now):
    """Prepare from two real captures; replay their saved scores as controls."""
    from .qqqm_models import for_version
    from .score_history import read_history
    from .source_admission import admit_model
    if now.tzinfo is None or target >= now.date().isoformat():
        raise ValueError('only closed historical score gaps may be replayed')
    if tracking['symbol'] == 'BRK-B':
        from . import brkb_calibrated_model
        from .x0599_runtime import activation_valid
        activation = activation_valid(conn)
        model = brkb_calibrated_model
        if activation['model_version'] != model.VERSION or tracking['model_version'] != model.VERSION:
            raise ValueError('unsupported BRK-B reconstruction version')
        definition = model.definition()
        replay_target = _replay_brkb
    elif tracking['symbol'] == 'QQQM':
        qqqm_model = for_version(tracking['model_version'], strict=True)
        definition = qqqm_model.algorithm_definition()
        model = qqqm_model
        replay_target = replay
    else:
        raise ValueError('unsupported historical reconstruction model')
    if digest(definition) != tracking['model_definition_id']:
        raise ValueError('reconstruction model definition differs')
    history = read_history(conn, tracking['symbol'], now, tracking)
    missing = {p['date'] for p in history.get('points', []) if p['score'] is None}
    if target not in missing or not history.get('archive_id'):
        raise ValueError('reconstruction may only fill an actual history gap')
    rows = conn.execute('''SELECT id FROM score_records WHERE symbol=? AND model_version=?
        AND date>=? AND record_kind='original' AND observed_at<=? ORDER BY date,rowid''',
        (tracking['symbol'], tracking['model_version'], target, now.isoformat())).fetchall()
    if len(rows) < 2:
        raise ValueError('two saved source captures and original-score controls required')
    references, values, factors = [], [], None
    for row in (rows[0], rows[-1]):
        record, snapshot, snapshot_id = _capture(conn, row['id'])
        if record.get('model_definition_id') != tracking['model_definition_id']:
            raise ValueError('control score belongs to another definition')
        admit_model(snapshot)
        if tracking['symbol'] == 'BRK-B':
            if (record.get('symbol') != tracking['symbol'] or record.get('model_version') != model.VERSION
                    or record.get('record_id') != row['id'] or record.get('input_snapshot_id') != snapshot_id
                    or snapshot.get('requested_target') != record['date']):
                raise ValueError('BRK-B control differs from its original capture')
            model.validate_snapshot(snapshot, record['date'], now)
        control, _ = replay_target(snapshot, model, record['date'])
        if not math.isclose(control, record['score'], rel_tol=0, abs_tol=1e-10):
            raise ValueError('saved original score cannot be reproduced from its exact inputs')
        score, current_factors = replay_target(snapshot, model, target)
        if tracking['symbol'] == 'BRK-B' and factors is not None and current_factors != factors:
            raise ValueError('BRK-B captures disagree on target inputs or score factors')
        values.append(score)
        factors = factors or current_factors
        references.append(dict(record_id=row['id'], record_sha256=digest(record), snapshot_id=snapshot_id,
                               control_date=record['date'], control_score=record['score'], replayed_control=control))
    if references[0]['snapshot_id'] == references[1]['snapshot_id'] or not math.isclose(values[0], values[1], rel_tol=0, abs_tol=1e-10):
        raise ValueError('independent captures disagree or do not supply two distinct snapshots')
    return dict(version=VERSION, symbol=tracking['symbol'], model_version=tracking['model_version'],
                model_definition_id=tracking['model_definition_id'], seed_identity=tracking['seed_identity'],
                tracking_id=tracking['tracking_id'], history_archive_id=history['archive_id'], date=target,
                score=values[0], record_kind='reconstructed', reconstructed_at=now.isoformat(),
                input_cutoff=target, references=references, factors=factors, historical_pit='unverified',
                use='historical_curve_and_distribution_only',
                method='同版冻结模型；逐输入截断至目标日；保留原延迟及预热；两份真实快照重放及原评分对照一致')


def install(conn, tracking, value, now):
    """Explicit append-only writer; never touches score_records or accounts."""
    stamp = datetime.fromisoformat(value['reconstructed_at'])
    if stamp.tzinfo is None or stamp > now or build(conn, tracking, value['date'], stamp) != value:
        raise ValueError('reconstruction plan does not match verified replay')
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_history_reconstructions'").fetchone():
        from . import read_index
        indexed = read_index.valid(conn)
        conn.execute(SCHEMA)
        if indexed:
            read_index.install(conn)
    old = conn.execute('SELECT id,payload FROM score_history_reconstructions WHERE tracking_id=? AND history_archive_id=? AND date=?',
                       (value['tracking_id'], value['history_archive_id'], value['date'])).fetchone()
    if old:
        previous = json.loads(old['payload'])
        if digest(previous) != old['id'] or any(previous[k] != value[k] for k in value if k != 'reconstructed_at'):
            raise ValueError('existing reconstruction differs; preserve and review separately')
        return old['id']
    identity = digest(value)
    conn.execute('INSERT INTO score_history_reconstructions VALUES(?,?,?,?,?,?)',
                 (identity, value['reconstructed_at'], value['tracking_id'], value['history_archive_id'], value['date'],
                  json.dumps(value, ensure_ascii=False, allow_nan=False)))
    return identity


def apply_to_history(conn, history, tracking, now):
    """Pure display/diagnostic projection; original records remain authoritative."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_history_reconstructions'").fetchone():
        return history
    rows = conn.execute('SELECT id,payload FROM score_history_reconstructions WHERE tracking_id=? AND history_archive_id=? AND created_at<=? ORDER BY date',
                        (tracking['tracking_id'], history['archive_id'], now.isoformat())).fetchall()
    if not rows:
        return history
    result = deepcopy(history)
    points = {p['date']: p for p in result['points']}
    original_missing = [d for d, p in points.items() if p['score'] is None]
    applied = []
    verified_controls = {}
    try:
        for row in rows:
            value = json.loads(row['payload'])
            if (digest(value) != row['id'] or value.get('version') != VERSION
                    or value.get('use') != 'historical_curve_and_distribution_only'
                    or value.get('record_kind') != 'reconstructed'
                    or value.get('input_cutoff') != value.get('date')
                    or value.get('history_archive_id') != history['archive_id']
                    or any(value[k] != tracking[k] for k in ('symbol', 'model_version', 'model_definition_id', 'seed_identity', 'tracking_id'))):
                raise ValueError('reconstruction binding changed')
            for ref in value['references']:
                # Multiple days can cite the same original within this database read.
                record_id = ref['record_id']
                if record_id not in verified_controls:
                    record, _, snapshot_id = _capture(conn, record_id)
                    verified_controls[record_id] = (digest(record), snapshot_id)
                if verified_controls[record_id] != (ref['record_sha256'], ref['snapshot_id']):
                    raise ValueError('reconstruction source evidence changed')
            if value['date'] not in original_missing:
                continue  # An actual original, if present, always wins.
            if not math.isfinite(value['score']) or not 0 <= value['score'] <= 10:
                raise ValueError('invalid reconstructed score')
            points[value['date']].update(score=value['score'], raw_score=None, record_kind='reconstructed',
                reconstructed_at=value['reconstructed_at'], reconstruction_id=row['id'], historical_pit='unverified')
            applied.append(dict(date=value['date'], score=value['score'], id=row['id'], reconstructed_at=value['reconstructed_at']))
    except (ValueError, KeyError, TypeError):
        return dict(history, display_review_error='事后补算记录或来源凭据不完整，保留原始缺分。')
    if not applied:
        return history
    from .score_history import diagnostics
    result.update(points=list(points.values()), original_missing_dates=original_missing, reconstructions=applied,
                  diagnostics=diagnostics(list(points.values()), tracking['market'], history['diagnostics']['continuous_mapping']))
    return result

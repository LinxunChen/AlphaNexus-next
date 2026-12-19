"""Version-bound historical simulations and observed accounts for the selected effect view."""
import gzip
import hashlib
import json
import sqlite3
from datetime import datetime
from functools import lru_cache
from math import isfinite
from pathlib import Path

from .market_clock import sessions, timing
from .score_effects import read_effects
from .scoring import read_scores
from .storage import connection
from .tracking_statistics import interval_sharpe

DIRECTORY = Path(__file__).resolve().parents[2] / 'config/score-evidence-views'
FRICTION = 0.0005


@lru_cache(maxsize=1)
def bindings():
    return json.loads((DIRECTORY / 'bindings.json').read_text())


@lru_cache(maxsize=4)
def _frozen(symbol, version, research_id, checksum):
    raw = (DIRECTORY / (symbol + '.json.gz')).read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError('研究回测文件的指纹与发布记录不一致')
    value = json.loads(gzip.decompress(raw))
    if (value['asset'], value['version'], value['research_id']) != (symbol, version, research_id):
        raise ValueError('研究回测文件的标的、模型或研究版本不一致')
    return value['views']


def _model_account(conn, version, definition, now):
    rows = conn.execute("""SELECT id,payload FROM tracking_versions WHERE created_at<=?
            AND json_extract(payload,'$.model_version')=? AND json_extract(payload,'$.model_definition_id')=?
            ORDER BY created_at DESC,rowid DESC LIMIT 1""", (now.isoformat(), version, definition)).fetchone()
    if not rows:
        raise ValueError('缺少与该评分版本相符的模拟账户')
    return {**json.loads(rows['payload']), 'tracking_id': rows['id'], 'status': 'active'}


def _archived_database(primary, symbol, binding, now):
    with connection(primary, readonly=True) as registry:
        active = registry.execute('SELECT path FROM observation_models WHERE symbol=?', (symbol,)).fetchone()
        paths = registry.execute('SELECT path FROM observation_model_history WHERE symbol=? AND registered_at<=?',
                                 (symbol, now.isoformat())).fetchall()
    found = []
    for record in paths:
        path = Path(record['path'])
        if not path.is_file() or (active and path.resolve() == Path(active['path']).resolve()):
            continue
        with connection(path, readonly=True) as conn:
            row = conn.execute('SELECT payload FROM model_activation WHERE activated_at<=? ORDER BY rowid DESC LIMIT 1',
                               (now.isoformat(),)).fetchone()
            if not row:
                continue
            activation = json.loads(row['payload'])
            if (activation.get('symbol'), activation.get('model_version'), activation.get('model_definition_id')) == (
                    symbol, binding['archive_version'], binding['archive_definition']):
                found.append(path)
    if len(found) != 1:
        raise ValueError('旧版观察库缺少唯一的登记记录')
    return found[0]


def _metrics(points, fixed):
    result: dict[str, float | None] = {'interval_return': None, 'max_drawdown': None, 'sharpe': None}
    if len(points) < 2 or not points[0].get('nav'):
        return result
    values = [p.get('nav') for p in points]
    if any(not isinstance(v, (int, float)) or not isfinite(v) or v <= 0 for v in values):
        return result
    peak = values[0]
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    result.update(interval_return=values[-1]/values[0]-1, max_drawdown=worst,
                  sharpe=interval_sharpe(points, fixed, market='CN')['value'])
    return result


def _observed(conn, tracking, now, account_anchor=None):
    symbol, version = tracking['symbol'], tracking['model_version']
    definition, track = tracking['model_definition_id'], tracking['tracking_id']
    boundary = tracking['boundary']
    account_anchor = account_anchor or boundary
    scores, stamps = {}, {}
    for row in conn.execute("""SELECT date,observed_at,payload FROM score_records WHERE symbol=? AND model_version=?
            AND record_kind='original' AND date>? AND observed_at<=? ORDER BY date,observed_at,rowid""",
            (symbol, version, boundary, now.isoformat())):
        item = json.loads(row['payload'])
        if item['model_definition_id'] != definition or row['date'] in scores:
            raise ValueError('实盘评分的模型定义或日期不唯一')
        scores[row['date']] = item['score']
        stamps[row['date']] = row['observed_at']
    accounts: dict[str, dict] = {'model': {}, 'fixed75': {}}
    for row in conn.execute("""SELECT strategy,date,payload FROM tracking_accounts WHERE version=? AND friction=?
          AND strategy IN ('model','fixed75') AND (date=? OR (date>? AND phase='simulated')) ORDER BY date""",
          (track, FRICTION, boundary, boundary)):
        item = json.loads(row['payload'])
        if item.get('observed_at') and item['observed_at'] > now.isoformat():
            continue
        if item['tracking_id'] != track or item['model_version'] != version:
            raise ValueError('模拟账户行属于其他模型或跟踪版本')
        accounts[row['strategy']][row['date']] = item
    end = max([boundary, *scores, *accounts['model'], *accounts['fixed75']])
    days = sessions(boundary, end, 'CN')
    observed = [[d, scores.get(d)] for d in days if d > boundary]
    account_days = [d for d in days if d >= account_anchor]
    raw = {key: [series.get(d, {'date':d, 'nav':None}) for d in account_days] for key, series in accounts.items()}
    stats = {key: _metrics(points, raw['fixed75']) for key, points in raw.items()}
    def rebased(key, date):
        records = accounts[key]
        base = records.get(account_anchor, {}).get('nav')
        amount = records.get(date, {}).get('nav')
        return 100*amount/base if base and amount is not None else None
    # A handoff is the base, never a live trading day or an observed score.
    navs = [[d, rebased('model', d), rebased('fixed75', d)] for d in account_days if d in accounts['model'] or d in accounts['fixed75']]
    effects = read_effects(conn, tracking, read_scores(conn, include_snapshots=False)['records'], now)
    trades = []
    for row in conn.execute("""SELECT strategy,execution_date,payload FROM tracking_executions WHERE version=?
        AND friction=? AND strategy IN ('model','fixed75') AND execution_date>? ORDER BY execution_date,strategy""",
        (track, FRICTION, account_anchor)):
        item = json.loads(row['payload'])
        if item.get('observed_at') and item['observed_at'] <= now.isoformat():
            trades.append([row['execution_date'], row['strategy'], item['status'], item.get('reason')])
    return dict(scores=observed, accounts=navs, statistics=stats, observed_at=stamps, boundary=account_anchor,
                executions=trades, tracking_id=track, version=version, definition=definition,
                forward=effects.get('forward'), effect_context=effects.get('context'))


def attach_scope(asset, primary, now, scope='current'):
    binding = bindings().get(asset['symbol'])
    current = asset.get('tracking') or {}
    if not binding or (current.get('model_version'), current.get('model_definition_id')) != (binding['version'], binding['definition']):
        return
    options = dict(current='ETF 连续跟踪', index='指数历史回测', etf='ETF 自身回测',
                   live=binding['current_label']+'实盘观察', archive=binding['archive_label']+' 历史实盘')
    view = asset['score_evidence_scope'] = dict(selected=scope, options=options, binding=binding)
    try:
        if scope in ('index', 'etf'):
            data = _frozen(asset['symbol'], binding['version'], binding['research_id'], binding['sha256'])[scope]
            view['data'] = data
            return
        from .x0599_runtime import model_path
        active_path = model_path(primary, asset['symbol'])
        with connection(active_path, readonly=True) as conn:
            activation = conn.execute('SELECT activated_at FROM model_activation WHERE activated_at<=? '
                    "AND json_extract(payload,'$.model_definition_id')=? ORDER BY rowid DESC LIMIT 1",
                    (now.isoformat(), binding['definition'])).fetchone()
        if not activation:
            raise ValueError('缺少该版模型的实际启用时间')
        anchor = timing(datetime.fromisoformat(activation['activated_at']), 'CN')['closed_session']
        view['account_anchor'] = max(anchor, current['boundary'])
        if scope == 'current':
            return
        if scope == 'archive':
            path = _archived_database(primary, asset['symbol'], binding, now)
            version, definition = binding['archive_version'], binding['archive_definition']
        elif scope == 'live':
            path = active_path
            version, definition = binding['version'], current['model_definition_id']
        else:
            raise ValueError('该证据范围没有登记')
        with connection(path, readonly=True) as conn:
            tracking = _model_account(conn, version, definition, now)
            expected = binding['archive_tracking'] if scope == 'archive' else current['tracking_id']
            if tracking['tracking_id'] != expected or tracking['symbol'] != asset['symbol']:
                raise ValueError('模拟账户与登记身份不一致')
            view['data'] = _observed(conn, tracking, now, view['account_anchor'] if scope == 'live' else None)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        view['error'] = '所选证据暂不可用'
        if isinstance(error, ValueError):
            view['error'] += '。' + str(error)

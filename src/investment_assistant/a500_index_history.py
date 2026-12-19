"""Reuse the exact already-admitted A500 index pair for its frozen lag-two window."""
import json
import math
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from . import a500_model
from .market_clock import sessions
from .pipeline import digest
from .source_errors import SourceReadError

SOURCES = {'a500_total': ('csindex', 'index-perf;close;v1'),
           'a500_price': ('csindex+lixinger_same_index', 'index-perf+normal-candlestick;exact-overlap;v1')}


def official_points(raw, code, start, target):
    if str(raw.get('code')) != '200' or raw.get('success') is not True or not raw.get('data'):
        raise ValueError('A500官方指数响应无有效数据')
    result = {}
    for row in raw['data']:
        day = datetime.strptime(str(row['tradeDate']), '%Y%m%d').date().isoformat()
        if row.get('indexCode') != code or day in result or not start <= day <= target:
            raise ValueError('A500官方指数身份/范围/重复错误')
        close = float(row['close'])
        if not math.isfinite(close) or close <= 0:
            raise ValueError('A500官方指数点位无效')
        result[day] = close
    return result


def supplement_points(rows, start, target):
    extra = {}
    for row in rows:
        day = date.fromisoformat(row['date'][:10]).isoformat()
        close = float(row['close'])
        if (row.get('stockCode', '000510') != '000510' or not start <= day <= target or day in extra
                or not math.isfinite(close) or close <= 0):
            raise ValueError('A500留存补充来源行错误')
        extra[day] = close
    return extra


def raw_pair(raw, start, target):
    total = official_points(raw['official_total'], '000510CNY010', start, target)
    direct = official_points(raw['official_price'], '000510', start, target)
    supplement = raw['supplement']
    if supplement.get('parameters') != dict(stockCode='000510', type='normal', startDate=start, endDate=target):
        raise ValueError('A500留存补充来源请求身份或范围错误')
    extra = supplement_points(supplement['rows'], start, target)
    overlap = direct.keys() & extra.keys()
    if not overlap or any(direct[d] != extra[d] for d in overlap):
        raise ValueError('A500留存价格指数与同指数补充重叠不一致')
    needed = total.keys() - direct.keys()
    if not needed <= extra.keys():
        raise ValueError('A500留存同指数补充缺失')
    return total, {**direct, **{d:extra[d] for d in needed}}, direct, extra


def accepted_pair(path, cache, start, target, now, *, allow_partial=False):
    if not path or not Path(path).is_file():
        return None
    grid = sessions(start, target, 'CN')
    adopted = grid[-3]
    anchor_limit = (pd.Timestamp(adopted) - pd.DateOffset(years=1)).date().isoformat()
    anchors = [day for day in grid if day <= anchor_limit]
    if not anchors:
        return None
    window = {day for day in grid if anchors[-1] <= day <= adopted}
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'score_records', 'score_snapshots', 'score_admissions'} <= tables:
            return None
        has_original = bool(conn.execute("""SELECT 1 FROM score_records WHERE symbol=? AND model_version=?
            AND date=? AND record_kind='original' AND observed_at<=?""",
            (a500_model.SYMBOL, a500_model.VERSION, target, now.isoformat())).fetchone())
        rows = conn.execute("""SELECT r.id, r.date, s.id, a.id, a.payload,
            a.rowid=(SELECT max(b.rowid) FROM score_admissions b WHERE b.target=a.target
                     AND b.model_version=a.model_version AND b.checked_at<=?
                     AND NOT (b.record_id IS NULL AND b.snapshot_id IS NULL
                         AND json_extract(b.payload,'$.status') IS 'blocked'
                         AND json_array_length(b.payload,'$.reasons')=1
                         AND json_extract(b.payload,'$.reasons[0].rule') IS 'required_inputs'
                         AND json_extract(b.payload,'$.reasons[0].source_failure.stage') IS 'fetch'
                         AND json_extract(b.payload,'$.reasons[0].source_failure.classification') IS 'transport'))
            FROM score_records r
            JOIN score_snapshots s ON s.id=r.snapshot_id
            JOIN score_admissions a ON a.target=r.date AND a.model_version=r.model_version
            WHERE r.symbol=? AND r.model_version=? AND r.record_kind IN ('original','recomputed') AND r.date BETWEEN ? AND ?
            AND r.observed_at<=? AND a.record_id=r.id AND a.snapshot_id=s.id
            AND json_extract(a.payload,'$.status')='passed' AND a.checked_at<=?
            AND a.rowid=(SELECT max(b.rowid) FROM score_admissions b WHERE b.target=a.target
                         AND b.model_version=a.model_version AND b.checked_at<=?
                         AND json_extract(b.payload,'$.status') IS 'passed')
            ORDER BY r.date DESC""",
            (now.isoformat(), a500_model.SYMBOL, a500_model.VERSION, anchors[-1], target, now.isoformat(), now.isoformat(), now.isoformat())
        ).fetchall()
    partial = None
    for record_id, session, snapshot_id, admission_id, decision, active in rows:
        if not active and not allow_partial:
            continue
        with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) as conn:
            stored = conn.execute('SELECT payload FROM score_snapshots WHERE id=?', (snapshot_id,)).fetchone()
        decision, snap = json.loads(decision), json.loads(stored[0])
        if (decision['id'] != admission_id or decision['record_id'] != record_id
                or decision['snapshot_id'] != snapshot_id or decision['target'] != session
                or decision['model_version'] != a500_model.VERSION
                or digest({k: v for k, v in decision.items() if k != 'id'}) != admission_id):
            raise ValueError('A500留存准入回执与原始分不匹配')
        if (snap['symbol'], snap['market'], snap['requested_target']) != (a500_model.SYMBOL, 'CN', session):
            raise ValueError('A500留存原始快照标的/交易日错误')
        if digest(snap) != snapshot_id:
            raise ValueError('A500已保存输入快照的摘要改变')
        if snap.get('retained_index') or snap.get('kind') != 'current_capture':
            continue
        cap = Path(snap['capture_path'])
        if not cap.is_absolute() and not cap.is_file():
            cap = Path(cache) / cap.name
        if cap.resolve().parent != Path(cache).resolve() or not cap.is_file():
            continue
        raw = json.loads(cap.read_bytes())
        prior = {k: v for k, v in snap.items() if k != 'capture_path'}
        if (cap.stem != digest(raw) or raw.get('snapshot') != prior or not raw.get('official_total')
                or not raw.get('official_price') or not raw.get('supplement') or not snap.get('same_index_overlap')):
            raise ValueError('A500已采用的采集回执、来源或快照不匹配')
        values, stamps = {}, {}
        for key, identity in SOURCES.items():
            item = snap['series'][key]
            if ((item['object'], item['unit']) != a500_model.SERIES[key] or
                    (item['source'], item['source_version']) != identity):
                raise ValueError('A500留存指数的代码、单位或来源不匹配')
            stamp = datetime.fromisoformat(item['collected_at'])
            if stamp.tzinfo is None or stamp > now:
                raise ValueError('A500留存指数采集时间无效')
            stamps[key] = item['collected_at']
            observations = item['observations']
            days = [r['date'] for r in observations]
            if days != sessions(start, snap['requested_target'], 'CN'):
                raise ValueError('A500留存指数原生交易日历不完整')
            values[key] = {r['date']: r['value'] for r in observations if r['value'] is not None}
            if any(type(v) not in (float, int) or not math.isfinite(v) or v <= 0 for v in values[key].values()):
                raise ValueError('A500留存指数点位无效')
        total, price, direct, extra = raw_pair(raw, start, session)
        if (values != dict(a500_total=total, a500_price=price)
                or snap['same_index_overlap'] != len(direct.keys() & extra.keys())
                or snap['supplement_dates'] != sorted(total.keys() - direct.keys())):
            raise ValueError('A500留存原始回执与已采用点位或对照覆盖不符')
        complete = bool(active) and all(window <= v.keys() for v in values.values())
        pair = {'complete': complete, 'has_original': has_original, 'values': values, 'collected_at': stamps, 'supplement_dates': snap['supplement_dates'],
                    'same_index_overlap': snap['same_index_overlap'],
                    'proof': {'record_id': record_id, 'snapshot_id': snapshot_id, 'admission_id': admission_id,
                              'capture_path': str(cap), 'capture_digest': cap.stem,
                              'adopted_date': adopted, 'anchor_date': anchors[-1], 'covered_sessions': len(window & values['a500_total'].keys() & values['a500_price'].keys())}}
        if complete:
            return pair
        if partial is None and any(window & v.keys() for v in values.values()):
            partial = pair
        # Earlier captures cannot contain the missing new session. Its common
        # history still has to agree with the replacement, even after a long gap.
        if session < adopted:
            break
    return partial if allow_partial else None


class IndexConflict(SourceReadError, ValueError):
    def __init__(self, points):
        super().__init__({'source': 'csindex', 'stage': 'reconcile', 'classification': 'a500_index_conflict',
                          'retryable': True, 'points': points},
                         message='A500指数点位修订、缺失或同指数对照冲突：' + points[0]['day'])


def verify_fresh_window(prior, key, fresh):
    first, last = prior['proof']['anchor_date'], prior['proof']['adopted_date']
    known = prior['values'][key]
    changed = [dict(key=key, day=day, expected=known[day], observed=fresh.get(day))
               for day in sessions(first, last, 'CN') if day in known and fresh.get(day) != known[day]]
    if changed:
        raise IndexConflict(changed)


def pending_conflicts(path, cache, start, target, now):
    """Only a subsequent completed, independently fetched, bound capture can clear a dispute."""
    if not path or not Path(path).is_file():
        return {}
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'score_admissions' not in tables:
            return {}
        rows = conn.execute("""SELECT id, payload, checked_at FROM score_admissions
            WHERE target<=? AND model_version=? AND checked_at<=?
            AND json_extract(payload,'$.reasons[0].source_failure.classification')='a500_index_conflict'
            ORDER BY rowid""", (target, a500_model.VERSION, now.isoformat())).fetchall()
        disputes = {}
        for aid, raw, stamp in rows:
            a = json.loads(raw)
            if a.get('id') != aid or digest({k:v for k,v in a.items() if k!='id'}) != aid:
                raise ValueError('A500指数冲突回执指纹不符')
            disputes[aid] = (stamp, a['reasons'][0]['source_failure']['points'])
        if not disputes or 'score_attempts' not in tables:
            return disputes
        completed = conn.execute("""SELECT t.attempted_at,json_extract(t.payload,'$.capture_path') FROM score_attempts t
            JOIN score_admissions a ON a.id=json_extract(t.payload,'$.admission.id') AND a.target=t.target
            WHERE t.status='complete' AND t.target<=? AND t.attempted_at BETWEEN ? AND ?
            AND a.model_version=? AND a.checked_at<=? AND json_extract(a.payload,'$.status')='passed'
            AND json_extract(t.payload,'$.capture_path') IS NOT NULL ORDER BY t.id""",
            (target, min(stamp for stamp,_ in disputes.values()), now.isoformat(), a500_model.VERSION, now.isoformat()))
        for stamp, filename in completed:
            cap = Path(filename)
            if cap.resolve().parent != Path(cache).resolve() or not cap.is_file():
                continue
            raw = json.loads(cap.read_bytes())
            matches = raw.get('snapshot', {}).get('reconciled_a500_conflicts', [])
            candidates = [aid for aid in matches if aid in disputes and disputes[aid][0] <= stamp]
            if not candidates:
                continue
            if (cap.stem != digest(raw) or raw['snapshot'].get('retained_index')
                    or not raw.get('official_total') or not raw.get('official_price')):
                raise ValueError('A500复核快照指纹或原始来源不符')
            snap = raw['snapshot']
            if snap.get('symbol') != a500_model.SYMBOL or snap.get('market') != 'CN':
                raise ValueError('A500复核快照身份不符')
            pair = raw_pair(raw, start, snap['requested_target'])
            verify_disputes({aid:disputes[aid] for aid in candidates}, *pair)
            for aid in candidates:
                del disputes[aid]
            if not disputes:
                break
        return disputes


def verify_disputes(disputes, total, price, direct_price, supplement):
    for _, points in disputes.values():
        for p in points:
            day, key, expected = p['day'], p['key'], p['expected']
            values = total if key == 'a500_total' else price
            if (values.get(day) is None or (expected is not None and values.get(day) != expected)
                    or (p.get('compare_sources') and (day not in direct_price
                        or supplement.get(day) != direct_price[day]))):
                raise SourceReadError({'source': 'csindex', 'stage': 'reconcile',
                    'classification': 'a500_index_conflict_pending', 'retryable': True},
                    message='A500已记录指数冲突等待独立复核：' + day)

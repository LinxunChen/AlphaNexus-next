"""Explain the actual CENTER45 score and the first locally observed vintage of its adopted yield."""
import json
import math
import sqlite3
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import sg041_center45_model as model
from .history_dispositions import _read, _signature
from .market_clock import sessions
from .pipeline import digest
from .storage import connection

IDENTITY=('H30269','ratio','lixinger','cn/index/fundamental;dyr.mcw;v1')


def _point(db_path, row, adopted):
    snap=json.loads(row['body'])
    values=snap['series']['dy']
    if (digest(snap)!=row['sid'] or snap['symbol']!=model.SYMBOL or snap['requested_target']!=row['date'] or
            tuple(values[k] for k in ('object','unit','source','source_version'))!=IDENTITY):
        raise ValueError('股息率的原始评分快照身份不符')
    ref=Path(snap['capture_path'])
    if ref.parent.name!=model.SOURCE_CACHE_KEY+'-inputs':
        raise ValueError('评分输入来源目录不符')
    path=db_path.parent/ref.parent.name/ref.name
    raw=_read(str(path),_signature(path))
    if digest(raw)!=path.stem or dict(raw['snapshot'],capture_path=str(ref))!=snap:
        raise ValueError('评分当时的理杏仁原件不符')
    date=snap['collected_at']
    produced=datetime.fromisoformat(row['observed_at'])
    captured=datetime.fromisoformat(date)
    if not captured.tzinfo or not produced.tzinfo or captured>produced:
        raise ValueError('供应商原件晚于采用时间')
    original=[r['dyr.mcw'] for r in raw['index'] if r['date'][:10]==adopted and r['stockCode']=='H30269']
    saved=[r['value'] for r in values['observations'] if r['date']==adopted]
    if saved!=original or len(saved)>1 or any(type(v) not in (float,int) or not math.isfinite(v) or v<=0 for v in saved):
        raise ValueError('股息率原件/同日期值不符')
    return (saved[0] if saved else None),snap


def _ref(db_path, ref):
    path=Path(ref)
    if path.parent.name!=model.SOURCE_CACHE_KEY+'-inputs':
        raise ValueError('股息率原件目录不符')
    return _signature(db_path.parent/path.parent.name/path.name)


@lru_cache(maxsize=48)
def _confirmed(db_path, first_id, first_snapshot, current_id, current_snapshot, adopted, first_stamp, current_stamp):
    # Revalidate both canonical model snapshots against the saved provider bodies on first use.
    with connection(db_path,readonly=True) as conn:
        rows=conn.execute("""SELECT r.id,r.snapshot_id AS sid,r.date,r.observed_at,r.payload,s.payload AS body
                FROM score_records r JOIN score_snapshots s ON r.snapshot_id=s.id
                WHERE r.record_kind='original' AND r.model_version=? AND r.symbol=? AND r.id IN (?,?)""",
            (model.VERSION,model.SYMBOL,first_id,current_id)).fetchall()
    bound={r['id']:r for r in rows}
    earlier,current=bound[first_id],bound[current_id]
    if earlier['sid']!=first_snapshot or current['sid']!=current_snapshot:
        raise ValueError('股息率复核的评分或原件变动')
    first,_=_point(db_path,earlier,adopted)
    actual,snap=_point(db_path,current,adopted)
    score=json.loads(current['payload'])
    if (first is None or actual is None or first==actual or score['input_snapshot_id']!=current_snapshot or
            score['record_id']!=current_id or score['model_definition_id']!=digest(model.definition())):
        raise ValueError('评分未绑定有效的股息率修订')
    total=float(model.raw_scores(model.frames(snap)).clip(0,10).iloc[-1])
    if not math.isclose(total,score['score'],rel_tol=0,abs_tol=1e-12):
        raise ValueError('正式评分无法复算')
    old=dict(snap['series']['dy'],observations=[dict(r,value=first) if r['date']==adopted else r for r in snap['series']['dy']['observations']])
    other={**snap,'series':dict(snap['series'],dy=old)}
    return dict(day=current['date'],source_day=adopted,actual_value=actual,first_value=first,original_score=score['score'],
                first_score=float(model.raw_scores(model.frames(other)).clip(0,10).iloc[-1]),
                first_record=first_id,current_record=current_id)


def read_effect(db, db_path, score, now):
    explanation=score.get('explanation') or {}
    if score.get('model_version')!=model.VERSION or explanation.get('record_kind')!='original':
        return None
    try:
        day=score['date']
        exposed=next(inp for fac in explanation['factors'] for inp in fac['inputs'] if inp['series_id']=='dy')
        adopted=exposed['observation_date']
        # The active model adopts two sessions later and carries at most five.
        # Only those few original records can have captured the observation by this score.
        if len(sessions(adopted,day,'CN')) not in range(1,9):
            return None
        selected=db.execute("""SELECT r.id,r.snapshot_id,json_extract(s.payload,'$.capture_path') AS path
               FROM score_records r JOIN score_snapshots s ON r.snapshot_id=s.id
               WHERE r.id=? AND r.snapshot_id=? AND r.symbol=? AND r.model_version=? AND r.record_kind='original'
               AND r.date=? AND julianday(r.observed_at)<=julianday(?)""",
               (explanation['record_id'],explanation['input_snapshot_id'],model.SYMBOL,model.VERSION,day,now.isoformat())).fetchone()
        if not selected:
            return None
        first=db.execute("""SELECT r.id,r.snapshot_id,json_extract(s.payload,'$.capture_path') AS path,
               json_extract(j.value,'$.value') AS value
               FROM score_records r JOIN score_snapshots s ON r.snapshot_id=s.id, json_each(s.payload,'$.series.dy.observations') AS j
               WHERE r.symbol=? AND r.model_version=? AND r.record_kind='original' AND r.date BETWEEN ? AND ?
               AND julianday(r.observed_at)<=(SELECT julianday(observed_at) FROM score_records WHERE id=?)
               AND json_extract(j.value,'$.date')=? AND json_type(j.value,'$.value') IN ('real','integer')
               ORDER BY julianday(r.observed_at),r.id LIMIT 1""",
               (model.SYMBOL,model.VERSION,adopted,day,selected['id'],adopted)).fetchone()
        if not first or first['value']==exposed['value'] or first['id']==selected['id']:
            return None
        db_path=Path(db_path).resolve()
        result=_confirmed(db_path,first['id'],first['snapshot_id'],selected['id'],selected['snapshot_id'],
                          adopted,_ref(db_path,first['path']),_ref(db_path,selected['path']))
        if result['actual_value']!=exposed['value'] or result['original_score']!=score['value']:
            return None
        return result.copy()
    except (OSError,KeyError,TypeError,ValueError,IndexError,StopIteration,sqlite3.Error):
        return None

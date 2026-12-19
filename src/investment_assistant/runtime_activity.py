"""Distinguish an observed inspection interval from an unobserved outage.

This does not attest financial readiness. A process change additionally needs
an evidenced planned handoff between adjacent, same-target scheduled ticks.
"""
import hashlib
import json
import math
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from .worker_liveness import _continuity_fields, fresh

HANDOFF_REVIEWS = Path(__file__).resolve().parents[2] / 'config/runtime-handoff-reviews.json'


def handoff_path(primary, tick_id):
    return Path(primary).resolve().parent / 'local-artifacts/worker-reloads' / (str(UUID(tick_id)) + '.json')


def planned_handoff(conn, primary, gap, previous, following_pid):
    if not primary:
        return None
    path = handoff_path(primary, previous['id'])
    if path.exists():
        raw = path.read_bytes()
        receipt = json.loads(raw)
        if (receipt.get('schema') != 'idle-worker-reload-v1' or receipt.get('quality_command_lock_held') is not True
                or receipt.get('previous_tick') != previous['id'] or receipt.get('after_pid') != following_pid
                or receipt.get('primary') != str(Path(primary).resolve())):
            return None
        heartbeat = receipt['old_heartbeat_at']
    else:
        # Older operator receipts carried only the old PID. A reviewed pair of
        # exact tick identities and a pinned original are mandatory for these.
        review = json.loads(HANDOFF_REVIEWS.read_bytes()).get(gap['id'])
        if (not review or review['previous_tick'] != previous['id']
                or review['before_pid'] != previous['pid'] or review['after_pid'] != following_pid):
            return None
        path = Path(primary).resolve().parent / review['path']
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != review['sha256']:
            return None
        receipt = json.loads(raw)
        row = conn.execute('SELECT checked_at FROM runtime_liveness WHERE pid=?', (previous['pid'],)).fetchone()
        if not row:
            return None
        heartbeat = row[0]
    at = datetime.fromisoformat(receipt['at'])
    since, until = map(datetime.fromisoformat, (gap['since'],gap['until']))
    if (receipt['before_pid'] != previous['pid'] or not receipt.get('idle_databases') or
            Path(primary).name not in receipt['idle_databases']
            or not since <= datetime.fromisoformat(heartbeat) <= at <= until
            or not fresh(heartbeat, at) or not fresh(receipt['at'], until)):
        return None
    evidence = {'before_pid':previous['pid'], 'after_pid':following_pid, 'at':receipt['at'],
                'old_heartbeat_at':heartbeat, 'receipt_sha256':hashlib.sha256(raw).hexdigest()}
    if continuity := receipt.get('old_heartbeat_continuity'):
        if (continuity['basis'] != 'continuous_worker_heartbeat' or continuity['checked_at'] != heartbeat
                or continuity['financial_recovery_verified'] is not False):
            return None
        checked, started, maximum = _continuity_fields({'schema':1, **continuity}, previous['pid'])
        if started <= since <= checked:
            evidence['largest_heartbeat_gap_seconds'] = max(maximum, (at-checked).total_seconds(), (until-at).total_seconds())
    return evidence


def inspection_activity(conn, gap, previous, following_pid, *, primary=None):
    try:
        since,until=map(datetime.fromisoformat,(gap['since'],gap['until']))
        targets=gap['previous_targets']
        if (previous['mode'] != 'scheduled'
                or previous['finished_at'] != gap['since'] or until <= since
                or targets != gap['resume_targets'] or set(targets) != {'CN','US'}
                or gap['unobserved_targets'] != {'CN':[],'US':[]}):
            return None
        handoff = None
        if previous['pid'] != following_pid:
            handoff = planned_handoff(conn, primary, gap, previous, following_pid)
            if not handoff:
                return None
            if 'largest_heartbeat_gap_seconds' in handoff:
                return dict(basis='continuous_worker_heartbeat',adjacent_worker_pid=following_pid,reports=[],
                            largest_unobserved_seconds=handoff['largest_heartbeat_gap_seconds'],
                            planned_handoff=handoff,financial_recovery_verified=False)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
            return None
        points=[since,until]
        receipts=[]
        if handoff:
            points.extend(datetime.fromisoformat(handoff[k]) for k in ('old_heartbeat_at','at'))
        latest_end = datetime.fromisoformat(handoff['at']) if handoff else until
        progress_table = conn.execute("SELECT 1 FROM sqlite_master WHERE name='inspection_progress'").fetchone()
        for row in conn.execute("""SELECT q.payload,r.started_at,r.finished_at,r.mode,q.run_id
                FROM quality_reports q JOIN runs r ON r.id=q.run_id
                WHERE q.finished_at>=? AND q.finished_at<=? AND r.status='complete'
                ORDER BY q.rowid""",(gap['since'],gap['until'])):
            report=json.loads(row[0])
            start=datetime.fromisoformat(report['started_at'])
            end=datetime.fromisoformat(report['finished_at'])
            if (not since <= start <= end <= latest_end or report['run_id'] != row[4]
                    or report.get('execution_status') not in {'complete','partial'}
                    or {k:v.get('expected_session') for k,v in (report.get('targets') or {}).items()} != targets
                    or row[1] != report['started_at'] or row[2] != report['finished_at']
                    or row[3] != 'quality_'+report['mode']):
                continue
            checks=[c for c in report.get('checks',[]) if c.get('rule')=='heartbeat' and c.get('dataset')=='runtime'
                    and c.get('status')=='pass' and c.get('evaluated_in_run',True)]
            if len(checks)!=1:
                continue
            actual=checks[0].get('actual') or {}
            tick=actual.get('latest') or {}
            if (tick.get('id') != previous['id'] or tick.get('pid') != previous['pid']
                    or tick.get('finished_at') != gap['since'] or tick.get('mode')!='scheduled'):
                continue
            stages=list((report.get('stage_seconds') or {}).values())
            # The report timestamps its conclusion before rendering daily health.
            # Its stage timer stops later, at the persisted report_save marker.
            if not stages or any(type(v) not in (float,int) or not math.isfinite(v) or v<0 for v in stages):
                continue
            # Earlier reports already match their publication clock. Consult the
            # later marker only for the otherwise unsupported timing interval.
            stage_end = end
            if abs(sum(stages)-(end-start).total_seconds()) > 1 and progress_table:
                marker = conn.execute("SELECT changed_at FROM inspection_progress WHERE run_id=? AND stage='report_save'",
                                      (report['run_id'],)).fetchone()
                if marker:
                    stage_end = datetime.fromisoformat(marker[0])
            if not end <= stage_end <= latest_end or abs(sum(stages)-(stage_end-start).total_seconds())>1:
                continue
            cursor=start
            observed=[start,end,stage_end]
            for duration in stages:
                cursor+=timedelta(seconds=duration)
                if start<=cursor<=stage_end:
                    observed.append(cursor)
            points.extend(observed)
            receipts.append(dict(run_id=report['run_id'],started_at=report['started_at'],finished_at=report['finished_at'],
                                 payload_sha256=hashlib.sha256(row[0].encode()).hexdigest()))
        points=sorted(set(points))
        longest=max((b-a).total_seconds() for a,b in zip(points,points[1:], strict=False))
        if receipts and longest<=300:
            return dict(basis='completed_inspection_activity',adjacent_worker_pid=following_pid,
                        reports=receipts,largest_unobserved_seconds=longest,
                        financial_recovery_verified=False, **({'planned_handoff':handoff} if handoff else {}))
    except (KeyError,TypeError,ValueError,AttributeError,OSError,sqlite3.Error):
        return None
    return None


def activity_for_gap(conn,gap,*,primary=None):
    following=conn.execute("SELECT id,pid,started_at,target FROM runtime_ticks WHERE id=? AND mode='scheduled'",(gap['id'],)).fetchone()
    if not following or following['started_at']!=gap['until'] or json.loads(following['target']) != gap['resume_targets']:
        return None
    previous=conn.execute("SELECT id,pid,mode,finished_at,target FROM runtime_ticks WHERE mode='scheduled' AND started_at<? ORDER BY rowid DESC LIMIT 1",(following['started_at'],)).fetchone()
    if previous and json.loads(previous['target']) == gap['previous_targets']:
        return inspection_activity(conn,gap,previous,following['pid'],primary=primary)
    return None

"""Match an independent historical reread to a later admitted source publication."""
import json
from datetime import datetime
from math import isfinite
from pathlib import Path

from .asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS
from .display_source_admission import admit
from .pipeline import digest
from .web_read_cache import snapshot_projection


def expectation(check):
    actual = check.get('actual')
    if check.get('dataset') not in set(LIXINGER_INDEX_FIELDS)|{'DFII10','TIINGO_USDCNY_DAILY','T10YIE','BAMLH0A0HYM2','VXNCLS','DEXCHUS'}:
        return {}
    if check.get('rule') != 'source_reread' or check.get('status') != 'action' or not isinstance(actual, dict):
        return {}
    fields = actual.get('reference_values')
    if (actual.get('missing_dates') != [] or not isinstance(fields, dict) or not fields
            or set(fields) != set(actual.get('changed_dates') or []) or not check.get('comparison_basis')
            or not all(isinstance(v, dict) and set(v) == {'value'} and type(v['value']) in (int,float)
                       and isfinite(v['value']) for v in fields.values())):
        return {}
    return {day:v['value'] for day,v in fields.items()}


def _values(dbdir, key, pub, *, candidate):
    source = pub['source']
    rows = {r['date']:r['value'] for r in pub['observations']}
    if key in LIXINGER_INDEX_FIELDS and source == 'lixinger':
        from .quality_permission_followup import index_rows
        return index_rows(key,pub,pub,live=False)
    if key == 'DFII10' and source == 'us-treasury' or key == 'TIINGO_USDCNY_DAILY' and source == 'tiingo-fx':
        # The publisher's admission verifier independently rebuilds these from the official original.
        return rows
    if source != 'fred' or key not in ('DFII10','T10YIE','BAMLH0A0HYM2','VXNCLS','DEXCHUS'):
        raise ValueError('no original-response verifier')
    if not candidate:
        return rows  # signed baseline; the NEW source contents must be proven independently below
    return _fred_rows(dbdir/'dashboard-inputs',key,pub)


def _fred_rows(cache,key,pub):
    rows={r['date']:r['value'] for r in pub['observations']}
    receipt = pub['source_receipt']
    if 'transport' in receipt:
        from .fred_api import normalize
        from .source_inputs import validate_source_capture
        transport = receipt['transport']
        data = normalize(transport['raw_response'].encode(),key,transport['parameters'])
        original = validate_source_capture(data,receipt,expected_sha=receipt['receipt_sha256'])
    else:
        from .macro_source_originals import read_fred
        _,original=read_fred(cache,pub['fred_original'])
    if (original['series_id'] != key or original['raw_sha256'] != pub['raw_sha256']
            or original['receipt_sha256'] != receipt['receipt_sha256']):
        raise ValueError('FRED original not bound to publication')
    expected={r['observation_date']:r['value'] for r in original['observations']}
    expected.update(dict.fromkeys(original['missing_dates']))
    if rows != {d:v for d,v in expected.items() if pub['requested_start'] <= d <= pub['target']}:
        raise ValueError('FRED original and observations disagree')
    return rows


def _read(dbdir, row, key, source, *, candidate):
    pub=json.loads(row['payload'])
    if (pub['key']!=key or pub['source']!=source or pub['run_id']!=row['run_id']
            or pub['revision']!=row['revision'] or pub['target']!=row['target']
            or pub['published_at']!=row['published_at']
            or datetime.fromisoformat(pub['collected_at'])>datetime.fromisoformat(row['published_at'])):
        raise ValueError('inconsistent publication identity / clock')
    material={k:v for k,v in pub.items() if k!='source_admission'}
    result=admit('dashboard/'+key,material)
    if {k:v for k,v in result.items() if k!='contract_sha256'} != {
            k:v for k,v in pub['source_admission'].items() if k!='contract_sha256'}:
        raise ValueError('publisher proof mismatch')
    return pub,_values(dbdir,key,pub,candidate=candidate)


@snapshot_projection
def _times(conn, key, *, include_inputs=False):
    return sorted(((row[0],datetime.fromisoformat(row[1])) for row in conn.execute(
        'SELECT id,published_at FROM dashboard_publications WHERE key=? ORDER BY published_at,id',(key,))),key=lambda item:(item[1],item[0]))


@snapshot_projection
def _validated_publication(conn, pub_id, key, source, target, expectation_items, baseline_basis, *, include_inputs=False):
    """Cache the compact verdict against the DB's transactional generation, never cache the whole source payload."""
    from .quality import reread_basis
    row=conn.execute("""SELECT p.run_id,p.published_at,p.id,p.revision,r.target,p.payload FROM dashboard_publications p
        JOIN runs r ON r.id=p.run_id JOIN dashboard_runs d ON d.run_id=r.id AND d.key=p.key
        WHERE p.id=? AND p.key=? AND d.target=r.target AND r.status='complete' """,(pub_id,key)).fetchone()
    if not row or (row['target']!=target if baseline_basis else row['target']<target):
        return None
    dbdir=Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent
    try:
        pub,values=_read(dbdir,row,key,source,candidate=not baseline_basis)
        identity=tuple(pub.get(k) for k in ('source','source_version','source_url','subject','unit','source_metric','calendar'))
        if baseline_basis:
            if reread_basis(pub)!=baseline_basis or not all(d in values and values[d]!=v for d,v in expectation_items):
                return None
            return dict(identity=identity,dates=tuple(values),observed=tuple(d for d,v in values.items() if v is not None))
        if (not all(values.get(d)==v for d,v in expectation_items)
                or (max(d for d,v in expectation_items)==target and pub['target']<=target)):
            return None
        return dict(identity=identity,dates=tuple(values),observed=tuple(d for d,v in values.items() if v is not None),
                    start=pub['requested_start'],publication_id=row['id'],run_id=row['run_id'],
                    published_at=row['published_at'],target=target)
    except (OSError,ValueError,KeyError,TypeError,RuntimeError):
        return None


def adoption(conn, check, reported_at, until, memo=None):
    """First exact later receipt, only after reproducing the original comparison basis."""
    from bisect import bisect_right
    expected=expectation(check)
    key,source,target=check['dataset'],check.get('source'),check.get('target')
    supported=set(LIXINGER_INDEX_FIELDS)|{'DFII10','TIINGO_USDCNY_DAILY','T10YIE','BAMLH0A0HYM2','VXNCLS','DEXCHUS'}
    if not expected or key not in supported or not target or max(expected)>target:
        return None
    memo={} if memo is None else memo
    if key not in memo:
        memo[key]=_times(conn,key)
    clock=memo[key]
    start=bisect_right(clock,datetime.fromisoformat(reported_at),key=lambda item:item[1])
    end=bisect_right(clock,datetime.fromisoformat(until),key=lambda item:item[1])
    if not start or start==end:
        return None
    items=tuple(sorted(expected.items()))
    term=(key,source,target,items,check['comparison_basis'],start,end)
    if term in memo:
        return memo[term]
    # For ordinary rereads the preceding publication must reproduce the explicitly bound original.
    # A different snapshot or an overlapping writer requires its separate verified linkage.
    original=_validated_publication(conn,clock[start-1][0],key,source,target,items,check['comparison_basis'])
    memo[term]=None
    if original:
        for number,_stamp in clock[start:end]:
            later=_validated_publication(conn,number,key,source,target,items,None)
            if not later or original['identity']!=later['identity']:
                continue
            observed=set(later['observed'])
            dates=set(later['dates'])
            if (all(d in observed for d in original['observed'] if later['start']<=d<=target)
                    and all(d in dates for d in original['dates'] if later['start']<=d<=target)):
                memo[term]={k:later[k] for k in ('publication_id','run_id','published_at','target')}
                memo[term]['reviewed_values_sha256']=digest(expected)
                break
    return memo[term]


def apply_adoptions(checks, issues):
    """Drop only the exact dated read that the later verified publication resolved."""
    evidence={}
    for issue in issues:
        if issue.get('type') != 'revision':
            continue
        for event in issue.get('events',[]):
            fact=event.get('actual') or {}
            if not fact.get('adopted_check') or not fact.get('publication_id'):
                continue
            evidence[(event['dataset'],event['target'],fact['adopted_check'],fact['comparison_basis'],
                      fact['reviewed_values_sha256'])]=event
    for check in checks:
        ref=expectation(check)
        if not ref:
            continue
        event=evidence.get((check['dataset'],check.get('target'),check['key'],check['comparison_basis'],digest(ref)))
        if event and check.get('checked_at') and datetime.fromisoformat(check['checked_at'])<=datetime.fromisoformat(event['at']):
            check['adoption_receipt']=event['actual']['publication_id']


def verified_history_only(key, before, fresh, changed, missing, impact, cache):
    """An unchanged current score/display is conclusive only with exact original evidence on both sides."""
    if (impact is not False or missing or not changed or key not in {'ndx_pe','ndx_pb','T10YIE'}
            or set(DATASETS[key]['assets']) != {'QQQM'} or not isinstance(fresh,dict)):
        return False
    try:
        series = before['observations']
        if not series or max(changed)>=series[-1]['date']:
            return False
        old={r['date']:r['value'] for r in series}
        proof=before['source_admission']
        material={k:v for k,v in before.items() if k!='source_admission'}
        rebuilt=admit('dashboard/'+key,material)
        if {k:v for k,v in proof.items() if k!='contract_sha256'} != {k:v for k,v in rebuilt.items() if k!='contract_sha256'}:
            return False
        if key in LIXINGER_INDEX_FIELDS:
            from .quality_permission_followup import index_rows
            previous=index_rows(key,before,before)
            incoming=index_rows(key,fresh,before)
        else:
            if before['source']!='fred' or fresh['source']!='fred' or not cache:
                return False
            # CSV rereads and direct API replies have distinct original-evidence stores.
            previous=_values(Path(cache).parent,key,before,candidate=True)
            item={**before,**fresh}
            incoming=_fred_rows(Path(cache),key,item)
        return (previous==old and set(incoming)==set(old)
                and all(incoming[d]==old[d] for d in incoming if d not in changed)
                and all(d in incoming and incoming[d]!=old[d] and type(incoming[d]) in (int,float)
                        and type(old[d]) in (int,float) for d in changed))
    except (OSError,ValueError,TypeError,KeyError,RuntimeError):
        return False


def display_wait(key, before, fresh, changed, missing, checked_at):
    """Recognise a verified revision awaiting normal publication, never a successful adoption."""
    from datetime import date, time, timedelta
    from zoneinfo import ZoneInfo

    from .dashboard_schedule import valid_statistic
    from .dashboard_store import _validate
    from .factor_catalog_values import _verify_source_values
    from .quality_permission_followup import index_rows
    from .refresh_policy import CHECK_HOURS, due_at
    from .source_calendars import dxy_probe_at

    try:
        target = before['target']
        if key == 'DX-Y.NYB' and missing == [target] and not changed:
            # Some Yahoo responses carry an empty row before the final daily close, others omit it.
            day = date.fromisoformat(target)
            end = datetime.combine(day + timedelta(days=1), time(0, 15), ZoneInfo('America/New_York'))
            if (before['source'] == fresh['source'] == 'yahoo-chart' and dxy_probe_at(day) <= checked_at < end
                    and [r['value'] for r in before['observations'] if r['date'] == target] == [None]
                    and not any(r['date'] == target for r in fresh['observations'])):
                return dict(reason='目标日原值为空，等待美元指数收盘日线', until=end.isoformat())
            return None
        if (key not in LIXINGER_INDEX_FIELDS or DATASETS[key]['market'] != 'CN' or not changed or missing
                or before['source'] != 'lixinger' or fresh.get('target', target) != target):
            return None
        # Allow the regular last recheck plus one worker interval. A new audit cannot reset this clock.
        end = due_at(target, 'CN') + timedelta(hours=CHECK_HOURS[-1], minutes=30)
        received = datetime.fromisoformat(fresh['collected_at'])
        if not datetime.fromisoformat(before['published_at']) < received <= checked_at < end:
            return None
        prior = index_rows(key, before, before)
        revised = index_rows(key, fresh, before)
        if (prior.keys() != revised.keys() or set(changed) != {d for d in prior if prior[d] != revised[d]}
                or any(type(values[d]) not in (int, float) or values[d] <= 0
                       or (before['unit'] == 'ratio' and values[d] > 1) for values in (prior, revised) for d in changed)):
            return None
        material = {k: v for k, v in before.items() if k != 'source_admission'}
        proof = admit('dashboard/' + key, material)
        if any(before['source_admission'].get(k) != v for k, v in proof.items() if k != 'contract_sha256'):
            return None
        if not _validate(fresh, DATASETS[key], target, checked_at)['complete']:
            return None
        _verify_source_values(fresh, checked_at)
        if not all(valid_statistic(fresh['provider_percentiles'][y], fresh, key, y) for y in ('5', '10')):
            return None
        return dict(reason='供应商原件修订已核对，等待定时更新后比对', until=end.isoformat(),
                    received_at=fresh['collected_at'], previous_revision=before['revision'],
                    previous_values={d: prior[d] for d in sorted(changed)})
    except (OSError, KeyError, ValueError, TypeError, IndexError, RuntimeError, OverflowError, AttributeError):
        return None


def expire_wait(check, now):
    """A carried check must escalate even when the scheduled publication never happened."""
    pending = (check.get('evidence') or {}).get('display_wait') if isinstance(check.get('evidence'), dict) else None
    if check.get('rule') == 'source_reread' and check.get('status') == 'wait' and pending:
        try:
            if now < datetime.fromisoformat(pending['until']):
                return check
        except (TypeError, KeyError, ValueError):
            pass
        return {**check, 'status': 'action', 'evidence': {**check['evidence'], 'display_wait_expired': True}}
    return check

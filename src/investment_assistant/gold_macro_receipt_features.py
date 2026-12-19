"""Point-in-time, read-only gold macro feature extraction from source publications."""
import json
import math
import sqlite3
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .market_clock import sessions
from .pipeline import digest
from .source_admission import _hash as source_fingerprint
from .treasury_real_yield import verify as verify_treasury

_VERSIONS = {'fred': 'investment-assistant-fred-capture-v1',
             'us-treasury': 'daily-par-real-yield-10y-v1',
             'yahoo-chart': 'chart-v8;ICE-DXY-close-v1'}
_ENVELOPE = {'key','target','run_id','revision','previous_revision','published_at','coverage',
             'quality','collected_at','source_available_at','source_admission'}
_CN = ZoneInfo('Asia/Shanghai')


def _observation_pair(rows, days):
    """Select the latest dated finite value strictly before the previous CN session."""
    values = {}
    for row in rows:
        day, value = row['date'], row['value']
        if day in values or date.fromisoformat(day).isoformat() != day:
            raise ValueError('invalid macro observation date')
        if value is not None and (type(value) not in (float,int) or not math.isfinite(value)):
            raise ValueError('invalid macro observation')
        values[day] = value
    valid = sorted(d for d,v in values.items() if v is not None)
    result = []
    for index in (len(days)-1,len(days)-61):
        eligible_before = days[index-1]
        position = bisect_left(valid,eligible_before)-1
        if position < 0:
            return None
        day = valid[position]
        effective = bisect_right(days,day)+1
        age = index-effective
        if age > 5:
            return None
        result.append({'date':day,'value':values[day],'carry_cn_sessions':age,
                       'effective_cn_day':days[effective],
                       'eligible_before':eligible_before,
                       'explicit_nulls_skipped':sorted(d for d in values
                           if day < d < eligible_before and values[d] is None)})
    return result


def _fred_rows(doc):
    if doc['source'] == 'fred':
        ref = doc['source_receipt']
        if (ref.get('series_id') != 'DFII10' or ref.get('fetched_at') != doc['collected_at']
                or not ref.get('receipt_sha256') or ref.get('raw_sha256') != doc.get('raw_sha256')
                or len(ref.get('raw_sha256') or '') != 64 or len(ref['receipt_sha256']) != 64
                or doc.get('raw_bytes', 0) <= 0):
            raise ValueError('incomplete FRED receipt')
        return doc['observations'],ref,'direct_fred'
    if doc['source'] != 'us-treasury':
        raise ValueError('unrecognized real yield source')
    verify_treasury(doc)
    ref = doc['treasury_crosscheck']
    if ref.get('status') != 'matched':
        return [], {}, 'fred_crosscheck_unavailable'
    if ref.get('reference') != 'FRED:DFII10' or ref.get('through') != ref.get('reference_date'):
        return [], {}, 'incomplete_fred_crosscheck_range'
    # verify_treasury reconstitutes the Treasury curve AND the original FRED
    # values/date hash. Rows after 'through' belong solely to the Treasury.
    common = [r for r in doc['observations'] if ref['from'] <= r['date'] <= ref['through']]
    return common, ref, 'fred_matched_with_treasury'


def _yahoo_values(doc):
    raw = doc['raw_response']
    def closes(response):
        result = response['chart']['result'][0]
        meta = result['meta']
        if (meta['symbol'] != 'DX-Y.NYB' or meta['instrumentType'] != 'INDEX'
                or meta['exchangeTimezoneName'] != 'America/New_York'):
            raise ValueError('Yahoo DXY raw series identity mismatch')
        zone = ZoneInfo(meta['exchangeTimezoneName'])
        return {datetime.fromtimestamp(t,zone).date().isoformat():v
                for t,v in zip(result['timestamp'],result['indicators']['quote'][0]['close'],strict=True)}
    values = closes(raw)
    probe = doc.get('dxy_close_probe')
    if probe:
        value = closes(probe['raw_response']).get(probe['target'])
        if value is not None:
            values[probe['target']] = value
    return values


def gold_macro_receipt_feature(conn: sqlite3.Connection, series: str, scoring_day: str, cutoff: datetime) -> dict:
    """Read the last eligible retained packet for a CN day at its aware knowledge time.

    DFII10 always uses the FRED-observed range, including verified dual-source
    packets. DX-Y.NYB always uses its own Yahoo index packet. Exposes level,
    60-CN-session change and both receipt-bound endpoints; never writes a score.
    """
    if series not in ('DFII10','DX-Y.NYB'):
        raise ValueError('unsupported gold macro series')
    if cutoff.tzinfo is None or cutoff.astimezone(_CN).date().isoformat() != scoring_day:
        raise ValueError('supply an aware cutoff on the scoring day in China')
    start = (date.fromisoformat(scoring_day)-timedelta(days=365)).isoformat()
    days = sessions(start,scoring_day,'CN')
    if len(days)<68 or days[-1] != scoring_day:
        raise ValueError('scoring day must be a supported CN session')
    # Normalize explicit offsets at microsecond resolution. Scan the small
    # publication index, then load only the winning immutable payload.
    stamps = ((datetime.fromisoformat(t),i) for i,t in conn.execute(
        'SELECT id,published_at FROM dashboard_publications WHERE key=?',(series,)))
    winner = max((entry for entry in stamps if entry[0] <= cutoff),default=None)
    result = {'series':series,'scoring_day':scoring_day,'cutoff':cutoff.isoformat(),'status':'missing'}
    if winner is None:
        return {**result,'reason':'no_prior_publication'}
    row = conn.execute('SELECT id,revision,published_at,payload FROM dashboard_publications WHERE id=?',
                       (winner[1],)).fetchone()
    ident, revision, published_at, payload = row
    doc = json.loads(payload)
    if (doc['subject'] != series or doc['key'] != series or doc['revision'] != revision
            or doc['published_at'] != published_at or doc['source_version'] != _VERSIONS.get(doc['source'])
            or doc['unit'] != ('percent' if series == 'DFII10' else 'points')
            or not datetime.fromisoformat(doc['collected_at']) <= datetime.fromisoformat(published_at) <= cutoff
            or (doc.get('source_available_at') and datetime.fromisoformat(doc['source_available_at']) > cutoff)
            or digest({k:v for k,v in doc.items() if k not in _ENVELOPE}) != revision):
        raise ValueError('macro publication provenance mismatch')
    if proof := doc.get('source_admission'):
        binding = 'dashboard/DFII10/treasury' if doc['source']=='us-treasury' else 'dashboard/'+series
        if (proof.get('binding') != binding or proof.get('payload_sha256') !=
                source_fingerprint({k:v for k,v in doc.items() if k!='source_admission'})):
            raise ValueError('macro publication source admission fingerprint mismatch')
    result.update(publication_id=ident, revision=revision, published_at=published_at,
                  provider=doc['source'],provider_version=doc['source_version'])
    if series == 'DFII10':
        rows, reference, route = _fred_rows(doc)
        if not rows:
            return {**result,'reason':route}
        result.update(logical_source='FRED:DFII10',route=route,
                      source_version=_VERSIONS['fred'],fetched_at=reference['fetched_at'],
                      raw_sha256=reference['raw_sha256'],receipt_sha256=reference['receipt_sha256'])
    else:
        if doc['source'] != 'yahoo-chart':
            raise ValueError('unexpected ICE dollar index source')
        rows = doc['observations']
        result.update(logical_source='Yahoo:DX-Y.NYB',route='direct_yahoo',
                      source_version=doc['source_version'],fetched_at=doc['collected_at'])
    pair = _observation_pair(rows,days)
    if pair is None:
        return {**result,'reason':'missing_endpoint_or_carry_exceeds_5_cn_sessions'}
    recent,prior = pair
    level,base = recent['value'],prior['value']
    if series == 'DX-Y.NYB':
        raw_values = _yahoo_values(doc)
        if (min(level,base)<=0 or raw_values.get(recent['date']) != level
                or raw_values.get(prior['date']) != base):
            raise ValueError('Yahoo DXY endpoints lack matching source closes')
    return {**result,'status':'available','latest':recent,'lookback':prior,'level':level,
            'change_60cn':level-base if series=='DFII10' else math.log(level/base)}

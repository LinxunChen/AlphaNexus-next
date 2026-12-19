"""Read actual acquisition and scoring journals independently of inspection reports."""

import json
import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .asset_catalog import ASSETS, DATASETS, LIXINGER_INDEX_FIELDS
from .market_clock import sessions
from .refresh_policy import CHECK_HOURS, due_at
from .source_release import publication_wait
from .web_read_cache import snapshot_projection

COLUMNS = ('cn_price', 'cn_indicators', 'us_price', 'us_indicators', 'score')


def _exists(conn, table):
    return conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone() is not None




def _records(conn, start, end, now):
    records, first = _record_history(conn, start, end, include_inputs=False)
    return [r for r in records if datetime.fromisoformat(r['completed_at']) <= now], first


@snapshot_projection
def _record_history(conn, start, end, *, include_inputs=False):
    records = []
    first = {}
    price_index = ' INDEXED BY read_cache_publication_tail' if _exists(conn, 'read_cache_publication_tail') else ''
    dashboard_index = ' INDEXED BY read_cache_dashboard_tail' if _exists(conn, 'read_cache_dashboard_tail') else ''
    for key, target in conn.execute("SELECT 'price:QQQM',min(target) FROM runs WHERE mode IN ('manual','scheduled')"):
        if target:
            first[key] = target
    for row in conn.execute(f'''SELECT 'price:QQQM' key,r.id run_id,r.target,r.mode,r.status,r.started_at,
            r.finished_at completed_at,json_extract(p.payload,'$.rows[#-1].date') actual_date,
            json_extract(p.payload,'$.rows[#-1].adj_close') value,
            json_extract(p.payload,'$.source') source FROM publications p{price_index} JOIN runs r ON r.id=p.run_id
            WHERE r.target BETWEEN ? AND ? ORDER BY p.rowid''', (start, end)):
        records.append(dict(row))
    if _exists(conn, 'dashboard_runs'):
        first.update({r[0]: r[1] for r in conn.execute('SELECT key,min(target) FROM dashboard_runs GROUP BY key')})
        # A weekend activation can acquire Friday's quote. Friday's gold report
        # and its real update history still belong to the preceding FX contract.
        first_fx = conn.execute("""SELECT min(r.started_at) FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
            WHERE d.key='TIINGO_USDCNY_DAILY'""").fetchone()[0]
        if first_fx:
            first['TIINGO_USDCNY_DAILY'] = datetime.fromisoformat(first_fx).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
        # Read all tail fields in one JSON parse. Most series have a valid last
        # observation; only a null tail needs the historical non-null search.
        for row in conn.execute(f'''SELECT p.id publication_id,p.key,r.id run_id,r.target,r.mode,r.status,r.started_at,
                r.finished_at completed_at,json_extract(p.payload,'$.rows[#-1].date','$.rows[#-1].adj_close',
                '$.observations[#-1].date','$.observations[#-1].value','$.source','$.release_evidence') tail
                FROM dashboard_publications p{dashboard_index} JOIN runs r ON r.id=p.run_id
                WHERE r.target BETWEEN ? AND ? ORDER BY p.id''', (start, end)):
            record = dict(row)
            price_day, price_value, day, value, source, proof = json.loads(record.pop('tail'))
            publication_id = record['publication_id']
            if (price_day is None or price_value is None) and value is None:
                previous = conn.execute('''SELECT json_extract(j.value,'$.date'),json_extract(j.value,'$.value')
                    FROM dashboard_publications p,json_each(p.payload,'$.observations') j WHERE p.id=?
                    AND json_extract(j.value,'$.value') IS NOT NULL ORDER BY CAST(j.key AS INTEGER) DESC LIMIT 1''', (publication_id,)).fetchone()
                day, value = tuple(previous) if previous else (None, None)
            record.update(actual_date=price_day if price_day is not None else day,
                          value=price_value if price_value is not None else value,
                          source=source, release_evidence=json.dumps(proof) if proof is not None else None)
            records.append(record)
    if _exists(conn, 'score_attempts') and _exists(conn, 'score_records'):
        row = conn.execute("SELECT min(target) FROM runs WHERE mode IN ('score-scheduled','score-manual')").fetchone()
        if row and row[0]:
            first['score:QQQM'] = row[0]
        for row in conn.execute('''SELECT DISTINCT 'score:QQQM' key,r.id run_id,r.target,r.mode,r.status,r.started_at,
                s.observed_at completed_at,s.date actual_date,json_extract(s.payload,'$.score') value,
                'QQQM模型' source,s.id record_id,s.record_kind
                FROM runs r JOIN score_attempts a ON a.target=r.target
                 AND a.attempted_at>=r.started_at AND a.attempted_at<=r.finished_at
                JOIN score_records s ON s.id=json_extract(a.payload,'$.record_id')
                WHERE r.mode IN ('score-scheduled','score-manual') AND a.status='complete'
                 AND s.observed_at>=r.started_at AND s.observed_at<=r.finished_at
                 AND r.target BETWEEN ? AND ? ORDER BY s.observed_at''', (start, end)):
            records.append(dict(row))
    joined = 'LEFT JOIN dashboard_runs d ON d.run_id=r.id' if _exists(conn, 'dashboard_runs') else ''
    dataset = 'd.key' if joined else 'NULL'
    for row in conn.execute(f'''SELECT CASE WHEN r.mode IN ('manual','scheduled') THEN 'price:QQQM'
                WHEN r.mode IN ('score-scheduled','score-manual') THEN 'score:QQQM' ELSE {dataset} END key,
                r.id run_id,r.target,r.mode,r.status,r.started_at,coalesce(r.finished_at,r.started_at) completed_at,
                NULL actual_date,NULL value,NULL source,r.reason FROM runs r {joined}
                WHERE r.status IN ('failed','interrupted') AND r.target BETWEEN ? AND ?''', (start, end)):
        if row['key']:
            records.append(dict(row))
    return records, first


def _dated_values(rows, day_key, value_key, wanted):
    """Require one finite value per date. Conflicting or duplicate rows prove nothing."""
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get(day_key), str):
            continue
        day = row[day_key][:10]
        if day in wanted:
            value = row.get(value_key)
            result[day] = value if day not in result and value is not None and type(value) in (int, float) and math.isfinite(value) else None
    return result


@snapshot_projection
def _acquired_days(conn, publication_id, key, run, days, *, include_inputs=False):
    """Bind late observations to this original acquisition and its admitted publication."""
    from .display_source_admission import TREASURY, admit
    from .source_admission import _hash
    row = conn.execute("""SELECT p.payload, d.attempt_log FROM dashboard_publications p JOIN dashboard_runs d
        ON d.run_id=p.run_id AND d.key=p.key WHERE p.id=? AND p.key=? AND p.run_id=?""",
        (publication_id, key, run)).fetchone()
    if not row:
        return {}
    try:
        saved = json.loads(row[0])
        gate = saved.pop('source_admission', None)
        attempts = json.loads(row[1] or '[]')
        attempt = attempts[-1] if attempts else {}
        captured = attempt.get('payload')
        if not isinstance(gate, dict) or not isinstance(captured, dict) or gate.get('payload_sha256') != _hash(saved):
            return {}
    except (ValueError, TypeError, IndexError, KeyError, AttributeError):
        return {}
    contract = DATASETS[key]
    identity = 'symbol' if contract['kind'] == 'price' else 'subject'
    treasury = key == 'DFII10' and saved.get('source') == 'us-treasury'
    if (not captured or attempt.get('status') != 'complete' or saved.get('key') != key or saved.get('run_id') != run
            or gate.get('binding') != (TREASURY if treasury else 'dashboard/' + key)
            or not captured.get('source') or captured['source'] != saved.get('source')
            or any(r.get(identity) != contract[identity] for r in (saved, captured))):
        return {}
    if treasury:
        try:
            if len(bytes.fromhex(gate['contract_sha256'])) != 32:
                return {}
            proof = admit(TREASURY, captured)
        except (ValueError, TypeError, KeyError):
            return {}
        # The stored publication adds writer metadata; a different source may have
        # changed the global contract since then. All scoped proofs must still match.
        excluded = {'contract_sha256', 'payload_sha256'}
        if (any(saved.get(k) != v for k, v in captured.items())
                or saved.get('target') != captured.get('treasury_target')
                or {k: v for k, v in gate.items() if k not in excluded}
                != {k: v for k, v in proof.items() if k not in excluded}):
            return {}
    series = contract['kind'] == 'series'
    field, bucket = ('value', 'observations') if series else ('adj_close', 'rows')
    published = _dated_values(saved.get(bucket, []), 'date', field, days)
    original = _dated_values(captured.get(bucket, []), 'date', field, days)
    if key in LIXINGER_INDEX_FIELDS:
        metric = LIXINGER_INDEX_FIELDS[key]
        if captured.get('source') != 'lixinger' or captured.get('source_metric') != metric:
            return {}
        rows = (captured.get('raw_response') or {}).get('data', [])
        remote = _dated_values((r for r in rows if isinstance(r, dict) and r.get('stockCode') == contract['subject']), 'date', metric, days)
    elif key == 'brkb_pb':
        source = captured.get('provider_response') or {}
        listing = (source.get('identity', {}).get('data') or {}).get('basic_list') or []
        valuation = source.get('valuation') or {}
        data = valuation.get('data') or {}
        if (captured.get('source') != 'futu' or captured.get('source_metric') != 'PB'
                or len(listing) != 1 or listing[0].get('code') != 'US.BRK.B'
                or valuation.get('ret_code') != 0 or data.get('valuation_type') != 2):
            return {}
        remote = _dated_values((data.get('trend') or {}).get('historical_items', []), 'time_str', 'value', days)
    else:
        remote = original
    return {d: v for d, v in published.items() if v is not None and original.get(d) == remote.get(d) == v}


def _recovery_records(conn, records, dates, first):
    # Only inspect later acquisitions for visible days with a genuine failed
    # attempt and no equally early full observation. Normal tiles use tail indexes.
    failures: dict[tuple[str, str], str] = {}
    for r in records:
        if r['target'] in dates and r['status'] in {'failed', 'interrupted'} and r['key'] in DATASETS:
            ident = (r['key'], r['target'])
            failures[ident] = min(failures.get(ident, r['completed_at']), r['completed_at'])
    result = []
    ordered = sorted((r for r in records if r.get('publication_id') and r['status'] == 'complete'
                      and r['mode'] in {'dashboard_manual', 'dashboard_scheduled'}), key=lambda r: r['completed_at'])
    for r in ordered:
        key = r['key']
        if not r.get('actual_date'):
            continue
        wanted = {day for (k,day), failed_at in failures.items() if k == key and first.get(key, r['target']) <= day
                  and day <= r['target'] and day <= r['actual_date'] and r['completed_at'] >= failed_at}
        if not wanted:
            continue
        verified = _acquired_days(conn, r['publication_id'], key, r['run_id'], tuple(sorted(wanted)), include_inputs=False)
        for day,value in verified.items():
            failures.pop((key,day))
            result.append({**r, 'recovered_day': day, 'value': value, 'actual_date': day})
    return result


def _component(key, day, records, first, now):
    market = 'US' if key in {'price:QQQM', 'score:QQQM'} else DATASETS[key]['market']
    calendar = DATASETS.get(key, {}).get('calendar')
    planned = due_at(day, market, native_source=calendar == 'US_FED', source_calendar=calendar)
    if key == 'DFII10' and any(r.get('source') == 'us-treasury' and r['target'] <= day for r in records):
        from .treasury_real_yield import real_yield_due
        planned = real_yield_due(day)
    if key == 'CFETS_USDCNY_1630':
        from .cfets_usdcny import closing_at
        planned = closing_at(day)
    if key == 'TIINGO_USDCNY_DAILY':
        from .tiingo_fx import first_check
        planned = first_check(day)
    values = sorted((r for r in records if r['key'] == key and r['target'] == day and not r.get('recovered_day')), key=lambda r: r['completed_at'])
    # A later execution can really obtain this observation period. It cannot
    # prove an execution before the dataset was connected, or on-time delivery.
    if first.get(key, day) <= day and key in first:
        values += [r for r in records if r['key'] == key and r['target'] > day and r['actual_date'] == day and not r.get('recovered_day')]
        values.sort(key=lambda r: r['completed_at'])
    recovered = next((r for r in records if r['key'] == key and r.get('recovered_day') == day), None)
    if recovered:
        values.append(recovered)
        values.sort(key=lambda r: r['completed_at'])
    valid = []
    for record in values:
        if record['status'] != 'complete':
            continue
        value, actual = record['value'], record['actual_date']
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not actual:
            continue
        if actual >= day:
            valid.append(record)
            continue
        contract = DATASETS.get(key, {})
        lag = contract.get('publication_lag_sessions', 0)
        try:
            within_cadence = lag and len(sessions(actual, day, contract['market']))-1 <= lag
        except ValueError:
            within_cadence = False
        proof = json.loads(record.get('release_evidence') or 'null')
        proof_at = max(datetime.fromisoformat(record['completed_at']), datetime.fromisoformat(proof['checked_at'])) if proof and proof.get('checked_at') else None
        release = publication_wait({'release_evidence':proof,'observations':[{'date':actual,'value':value}]}, key,
                                   proof_at, actual) if proof_at and proof_at <= now else None
        if within_cadence or release:
            valid.append({**record, 'publication_wait':True})
    result = {'key': key, 'target': day, 'planned_at': planned.isoformat() if planned else None,
              'state': 'not_started' if key not in first or day < first[key] else 'no_record',
              'mode': None, 'run_id': None, 'timeliness': 'unknown', 'runs': list(dict.fromkeys(r['run_id'] for r in values))}
    if not valid and not values:
        if planned and now < planned:
            result['state'] = 'waiting_window'
        return result
    caught_up = [r for r in valid if not r.get('publication_wait')]
    chosen = caught_up[0] if caught_up else valid[0] if valid else values[-1]
    if recovered and chosen['run_id'] == recovered['run_id']:
        chosen = recovered
    result.update({k: chosen.get(k) for k in ('source', 'started_at', 'completed_at', 'actual_date', 'run_id', 'record_id', 'record_kind', 'reason')})
    if chosen.get('publication_id'):
        result['publication_id'] = chosen['publication_id']
    result['execution_target'] = chosen['target']
    result['mode'] = 'scheduled' if chosen['mode'] in {'scheduled', 'dashboard_scheduled', 'score-scheduled'} else 'manual'
    result['state'] = 'publication_wait' if chosen.get('publication_wait') else 'updated' if valid else 'source_pending'
    value = chosen['value']
    invalid = isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
    if not valid and (chosen['status'] in {'failed', 'interrupted'} or invalid):
        result['state'] = 'failed'
    result['raw_current'] = bool(chosen['actual_date'] and chosen['actual_date'] >= day)
    if valid and planned:
        start = datetime.fromisoformat(chosen['started_at'])
        # This describes a trigger in the existing minute tick, not an invented
        # latest publication deadline. Exact acquisition times remain visible.
        result['timeliness'] = 'scheduled_window' if result['mode'] == 'scheduled' and planned <= start < planned+timedelta(minutes=1) else 'later'
        if first.get(key) == day and chosen['target'] == day and result['timeliness'] == 'later':
            result['timeliness'] = 'initial_connection'
    if chosen.get('recovered_day'):
        previous = next((r for r in reversed(values) if r['status'] in {'failed', 'interrupted'}
                         and r['completed_at'] <= chosen['completed_at']), None)
        if previous:
            result.update(state='recovered', recovery={
                'publication_id': chosen['publication_id'], 'value': chosen['value'],
                'failed_at': previous['completed_at'], 'failed_run_id': previous['run_id'], 'reason': previous.get('reason')})
    return result


def _group(keys, day, records, first, now):
    components = [_component(key, day, records, first, now) for key in sorted(keys)]
    states = {c['state'] for c in components}
    if 'failed' in states:
        state, label = 'abnormal', '异常'
    elif 'recovered' in states and states <= {'updated', 'publication_wait', 'recovered'}:
        state, label = 'recovered', '已补齐'
    elif states <= {'updated', 'publication_wait'}:
        state, label = 'normal', '正常'
    elif 'waiting_window' in states and 'updated' in states and states <= {'updated', 'publication_wait', 'waiting_window'}:
        state, label = 'waiting', '—'
    elif states <= {'updated', 'publication_wait', 'source_pending', 'recovered'}:
        state, label = 'waiting', '—'
    elif states == {'not_started'}:
        state, label = 'not_started', '—'
    elif states == {'waiting_window'}:
        state, label = 'waiting', '—'
    else:
        state, label = 'partial', '—'
    return {'state': state, 'label': label, 'components': components,
            'basis': '持久采集/评分记录及实际来源观察日；不以库中存在历史值推断当日执行'}


def market_members(market):
    symbols = {a['symbol'] for a in ASSETS if a['market'] == market}
    prices = {'price:' + symbol for symbol in symbols}
    metrics = {key for key, item in DATASETS.items() if item['kind'] == 'series' and symbols.intersection(item['assets'])}
    return prices, prices | metrics


def _first_scheduled_window(conn, day, market, opening, now):
    """Keep a just-opened regular market batch pending while its worker is active."""
    from .market_notifications import session_brief_time

    end = min(opening + timedelta(hours=CHECK_HOURS[0]), session_brief_time(market, day))
    if not opening <= now < end or not _exists(conn,'runtime_ticks'):
        return None
    stamps = (opening.isoformat(), now.isoformat())
    completed = conn.execute("""SELECT 1 FROM runtime_ticks WHERE mode='scheduled' AND json_extract(target,?)=?
        AND julianday(started_at)>=julianday(?) AND julianday(finished_at)<=julianday(?) LIMIT 1""",
        ('$.'+market,day,*stamps)).fetchone()
    if completed:
        return None
    # The previous tick can close after this opening, before the new tick's
    # first model or dataset starts. Use only activity visible at the read time.
    tick = conn.execute("""SELECT id,pid,status,started_at,finished_at FROM runtime_ticks WHERE mode='scheduled'
        AND julianday(started_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1""",(now.isoformat(),)).fetchone()
    if not tick or tick['status']=='interrupted' and (
            not tick['finished_at'] or datetime.fromisoformat(tick['finished_at']) <= now):
        return None
    activity = [tick['started_at'],tick['finished_at']]
    for table, key, value in (('runtime_progress','tick_id',tick['id']), ('runtime_liveness','pid',tick['pid'])):
        if _exists(conn,table):
            row = conn.execute(f'SELECT checked_at FROM {table} WHERE {key}=?',(value,)).fetchone()
            if row:
                activity.append(row[0])
    # Runtime health uses the same ten-minute stale threshold.
    if any(stamp and now-timedelta(minutes=10) <= datetime.fromisoformat(stamp) <= now for stamp in activity):
        return end
    return None


def read_update_calendar(conn, now):
    start, end = (now-timedelta(days=45)).date().isoformat(), now.date().isoformat()
    by_market, unavailable = {}, set()
    for market in ('CN', 'US'):
        try:
            by_market[market] = set(sessions(start, end, market))
        except ValueError:
            by_market[market] = set()
            unavailable.add(market)
    dates = sorted(set.union(*by_market.values()))[-7:]
    records, first = _records(conn, start, end, now)
    records += _recovery_records(conn, records, set(dates), first)
    memberships = {}
    for market in ('CN', 'US'):
        memberships[market.lower()+'_price'], memberships[market.lower()+'_indicators'] = market_members(market)
    memberships['score'] = {'score:QQQM'}
    inspections = []
    if dates and _exists(conn, 'quality_reports'):
        placeholders = ','.join('?' for _ in dates)
        for row in conn.execute(f'''SELECT run_id,mode,finished_at,json_extract(payload,'$.execution_status') status,
                json_extract(payload,'$.targets.CN.expected_session') cn,
                json_extract(payload,'$.targets.US.expected_session') us,
                json_extract(payload,'$.targets.CN.eligible') cn_eligible,
                json_extract(payload,'$.targets.US.eligible') us_eligible
                FROM quality_reports WHERE finished_at>=? AND (
                    json_extract(payload,'$.targets.CN.expected_session') IN ({placeholders}) OR
                    json_extract(payload,'$.targets.US.expected_session') IN ({placeholders}))
                ORDER BY rowid''', (start, *dates, *dates)):
            if datetime.fromisoformat(row['finished_at']) <= now:
                inspections.append(dict(row))
    result = []
    for day in dates:
        cells: dict[str, dict] = {}
        first_windows = {}
        for col in COLUMNS:
            market = 'CN' if col.startswith('cn_') else 'US'
            if market in unavailable:
                cells[col] = {'state': 'unchecked', 'label': '—', 'components': [], 'reason': '日历未公布'}
            elif day not in by_market[market]:
                cells[col] = {'state': 'closed', 'label': '—', 'components': [], 'reason': '休市，无当日更新任务'}
            else:
                members = memberships[col]
                if 'TIINGO_USDCNY_DAILY' in members and day < first.get('TIINGO_USDCNY_DAILY', end):
                    members = (members - {'TIINGO_USDCNY_DAILY'}) | {'DEXCHUS'}
                if 'CFETS_USDCNY_1630' in members and day < first.get('CFETS_USDCNY_1630', end):
                    # Daily evidence before the first onshore run used the FRED series.
                    members = (members - {'CFETS_USDCNY_1630'}) | {'DEXCHUS'}
                cells[col] = _group(members, day, records, first, now)
                cell = cells[col]
                cutoff = due_at(day, market)
                if cell['state'] in {'waiting','partial','abnormal'} and cutoff and now >= cutoff:
                    due = [i for i in cell['components'] if i['state'] in {'no_record','source_pending'}
                           and i.get('planned_at') and datetime.fromisoformat(i['planned_at']) <= now]
                    for item in due:
                        contract = DATASETS.get(item['key'], {})
                        if (item['state'] != 'no_record' or datetime.fromisoformat(item['planned_at']) != cutoff
                                or contract.get('calendar') not in {None,market} or contract.get('market',market) != market):
                            continue
                        if market not in first_windows:
                            first_windows[market] = _first_scheduled_window(conn,day,market,cutoff,now)
                        if first_windows[market]:
                            item['first_batch_until'] = first_windows[market].isoformat()
                    if cell['label'] == '—' and any(not i.get('first_batch_until') for i in due):
                        cell.update(state='abnormal', label='异常', reason='该期尚无可核验的收件记录，或来源仍未更新到目标日期。')
                    elif cell['label'] == '—' and due:
                        cell.update(state='waiting', reason='已到首批采集时间，正在等候当期收件。')
        seen = [r for r in inspections if day in (r['cn'], r['us'])]
        seen.sort(key=lambda r: (r['finished_at'], r['run_id']))
        last = seen[-1] if seen else None
        inspection: dict = {'state': 'complete' if last and last['status'] == 'complete' else 'partial' if last else 'not_checked',
                      'label': '完成' if last and last['status'] == 'complete' else '异常' if last else '—',
                      'run_id': last['run_id'] if last else None, 'checked_at': last['finished_at'] if last else None,
                      'mode': last['mode'] if last else None}
        # CN and US targets change at different times. A later US-only recheck
        # cannot stand in for the last completed check of the Chinese market.
        inspection['market_reports'] = {}
        for market in ('cn', 'us'):
            bound = next((r for r in reversed(seen) if r[market] == day and r[market+'_eligible'] == 1
                          and r['status'] == 'complete'), None)
            if bound:
                inspection['market_reports'][market.upper()] = bound['run_id']
        if last and last['status'] in {'failed', 'partial'}:
            markets = [m for m in ('cn', 'us') if last[m] == day]
            completed = next((r for r in reversed(seen) if r['status'] == 'complete' and any(r[m] == day for m in markets)), None)
            inspection.update(state=last['status'], label='失败' if last['status'] == 'failed' else '部分完成')
            if completed:
                inspection.update(label='完成后复查失败' if last['status'] == 'failed' else '完成后复查未完',
                                  previous_complete={'run_id':completed['run_id'], 'checked_at':completed['finished_at'],
                                                     'mode':completed['mode'], 'markets':[m.upper() for m in markets if completed[m] == day]})
        inspection['execution_label'] = inspection['label']
        inspection['label'] = (datetime.fromisoformat(inspection['checked_at']).astimezone(ZoneInfo('Asia/Shanghai'))
                               .strftime('%m-%d %H:%M') if inspection['checked_at'] else '—')
        result.append({'date': day, 'cells': cells, 'inspection': inspection})
    return result

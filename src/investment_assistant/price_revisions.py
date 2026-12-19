"""Classify source revisions before allowing a new adjusted-price consumer."""
import hashlib
import json
import math


def _row_hash(rows):
    return hashlib.sha256(json.dumps([{k: r[k] for k in ('date', 'close', 'adj_close')} for r in rows], sort_keys=True).encode()).hexdigest()


def _near(a, b):
    return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-8)


def _reference_rows(rows, dates):
    return [{k:rows[d][k] for k in ('date','close','adj_close','open','adj_open','adj_factor','dividend','split') if k in rows[d]}
            for d in sorted(dates)]


def _original_rows(old, new, unresolved):
    """Reconstruct the last accepted prices, including rows first seen during the incident."""
    dates = unresolved.get('reference_dates', sorted(old))
    fingerprint = unresolved.get('reference_rows_hash')
    if not fingerprint:
        return None
    # Older receipts retain only the original hash. When all of its dates
    # have returned, independently check prices added to the series since then.
    for base in (old, new):
        rows = dict(old)
        rows.update({r['date']:r for r in unresolved.get('reference_changes', ())})
        if base is new:
            if not all(d in new for d in dates):
                continue
            rows.update({d:new[d] for d in dates if d in new})
        if all(d in rows for d in dates) and _row_hash([rows[d] for d in dates]) == fingerprint:
            return rows
    return None


def _verified_adjusted_history(previous, current):
    """QQQM publications omit opening prices. Compare the source bars consumed by its account as well."""
    import zlib
    from datetime import datetime

    from .tiingo_prices import CACHE, VERSION, normalize, raw_response, verify
    fields = ('adj_close','adj_open','open','dividend','split')
    def source_rows(pub):
        receipt = pub['source_receipt']
        day = receipt['target']
        if (pub['source_version'] != VERSION or pub['source'] != 'tiingo' or pub['symbol'] != 'QQQM'
                or pub['market'] != 'US' or pub['currency'] != 'USD' or pub['rows'][-1]['date'] != day
                or receipt.get('history_through', day) != day
                or any(not datetime.fromisoformat(receipt[k]['started_at']) <= datetime.fromisoformat(receipt[k]['received_at'])
                           <= datetime.fromisoformat(pub['collected_at']) or receipt[k]['http'] != 200 for k in ('identity','prices'))
                or verify(pub) != receipt['prices']['raw_sha256']):
            raise ValueError('缺少同一期的 Tiingo 原始行情')
        bars = normalize('QQQM', day, raw_response(CACHE, receipt['prices']))
        return bars
    try:
        old = source_rows(previous)
        new = {r['date']:r for r in source_rows(current)}
        if (not previous.get('run_id') or not current.get('run_id') or not previous.get('revision') or
                not all(r['date'] in new and all(new[r['date']][k] == r[k] for k in fields) for r in old)):
            return None
        differences = [[r['date'],r['close'],new[r['date']]['close']] for r in old if new[r['date']]['close'] != r['close']]
        if any(day >= current['rows'][-1]['date'] for day,_,_ in differences):
            return None
        return dict(prior_run=previous['run_id'], current_run=current['run_id'], prior_revision=previous['revision'],
                    prior_raw_sha256=previous['source_receipt']['prices']['raw_sha256'],
                    current_raw_sha256=current['source_receipt']['prices']['raw_sha256'],
                    covered=len(old), through=old[-1]['date'], fields=list(fields), differences=differences)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError, IndexError, EOFError, zlib.error):
        return None


def checked_qqqm_revision(conn, publication):
    """Re-read the actual preceding publication and both original bodies, independently of the producer's verdict."""
    from .pipeline import digest
    verdict = (publication or {}).get('revision_assessment') or {}
    proof = verdict.get('qqqm_raw_close_review') or {}
    if (verdict.get('classification') != 'unexplained_revision' or verdict.get('blocked') is not False
            or verdict.get('current_calculation_affected') is not False or verdict.get('missing_dates') != []
            or not proof or not proof.get('differences')):
        return None
    current = conn.execute('SELECT id,revision,payload FROM publications WHERE run_id=? ORDER BY id DESC LIMIT 1',
                           (publication.get('run_id'),)).fetchone()
    if not current or current['revision'] != publication.get('revision') or json.loads(current['payload']) != publication:
        return None
    prior = conn.execute('SELECT payload FROM publications WHERE run_id=? AND id<? ORDER BY id DESC LIMIT 1',
                         (proof.get('prior_run'), current['id'])).fetchone()
    if not prior:
        return None
    prior = json.loads(prior['payload'])
    original = {r['date']:r for r in prior['rows']}
    if (any(day not in original for day in verdict.get('changed_dates', ()))
            or sorted(original) != verdict.get('reference_dates')
            or _row_hash([original[d] for d in sorted(original)]) != verdict.get('reference_rows_hash')):
        return None
    if (proof != _verified_adjusted_history(prior, publication)
            or [v[0] for v in proof['differences']] != verdict.get('changed_dates')
            or digest({'rows':publication['rows'],'source':publication['source'],'version':publication['source_version']})
               != publication['revision']):
        return None
    return proof


def assess_prices(previous, current):
    """Compare matching dates; new dates alone are not historical revisions.

    An unexplained common scale change is not proof of a corporate action.
    China uses the explicitly captured target factor; Yahoo needs the action
    and its economically matching multiplier. Never splice adjusted bases.
    """
    if current.get('source') == 'tiingo' and previous and previous.get('source') != 'tiingo':
        from .tiingo_prices import approved_transition
        accepted = approved_transition(previous, current)
        if accepted is not None:
            return accepted
    old = {r['date']: r for r in (previous or {}).get('rows', [])}
    new = {r['date']: r for r in current['rows']}
    unresolved = (previous or {}).get('revision_assessment', {})
    pending = unresolved.get('classification') == 'unexplained_revision'
    identity = ('symbol','market','source','source_version')
    origin = unresolved.get('reference_identity') or {k:(previous or {}).get(k) for k in identity}
    if pending:
        baseline = _original_rows(old, new, unresolved)
        same_source = (all(origin.get(k) == current.get(k) for k in identity)
                       and all(origin.get(k, previous.get(k)) == current.get(k) for k in ('currency','unit')))
        if baseline is None or not same_source:
            pending_changes = {d for d in old.keys() & new.keys() if any(old[d][f] != new[d][f] for f in ('close','adj_close'))}
            pending_removals = old.keys() - new.keys()
            uncertain = bool(pending_changes or pending_removals or new.keys() - old.keys() or not same_source)
            prior = {r['date']:r for r in unresolved.get('reference_changes', ())}
            extra = (pending_changes | pending_removals) - set(unresolved.get('reference_dates', old)) - prior.keys()
            prior.update({d:old[d] for d in extra})
            return {**unresolved, 'blocked':unresolved.get('blocked', True) or uncertain,
                    'current_calculation_affected':unresolved.get('current_calculation_affected', True) or uncertain,
                    'changed_dates':sorted(set(unresolved.get('changed_dates', ())) | pending_changes),
                    'missing_dates':sorted(set(unresolved.get('missing_dates', ())) | pending_removals),
                    'reference_identity':origin,'reference_changes':_reference_rows(prior, prior),
                    'reason':'原修订的完整基线尚未核实；保留已知差异并重新检查本批变化'}
        old = baseline
    changed = [d for d in old.keys() & new.keys()
               if any(old[d][f] != new[d][f] for f in ('close', 'adj_close'))]
    actions_changed = {d for d in old.keys() & new.keys()
                       if any((old[d].get(f) or 0) != (new[d].get(f) or 0) for f in ('dividend','split'))}
    removed = sorted(old.keys() - new.keys())
    result = {'classification': 'initial' if not old else 'unchanged', 'blocked': False,
              'changed_dates': sorted(set(changed) | actions_changed), 'missing_dates': removed,
              'previous_revision': (previous or {}).get('revision'),
              'current_calculation_affected': bool(changed or removed or actions_changed)}
    # A fresh complete publication can replace the scoring view. Keep an independent
    # baseline for account-sensitive revisions until corrected, even across unchanged reads.
    session = current['rows'][-1]['date'] if new else ''
    market = current.get('market')
    active = session >= ('2026-12-14' if market == 'US' else '2026-12-15')
    if (active and old and not removed and current.get('symbol') in
            {'QQQM','BRK-B','159209','159361','563020','518850'}
            and all(current.get(k) and origin.get(k) == current[k] for k in identity)
            and all(previous.get(k) == current.get(k) for k in ('currency', 'unit'))
            and len(new) == len(current['rows']) and all(
                type(r[k]) in (int,float) and math.isfinite(r[k]) and r[k] > 0
                for r in new.values() for k in ('close','adj_close'))):
        from .revision_review import account_differences
        held = account_differences(previous, new)
        if changed or actions_changed or held or pending:
            result.update(classification='latest_valid', account_baseline=held,
                          revised_values=_reference_rows(old, set(changed) | actions_changed))
            if pending:
                result['resolved_reference_hash'] = unresolved.get('reference_rows_hash')
            return result
    precision = dict(unresolved.get('precision_ranges') or {})
    if precision:
        result['precision_ranges'] = precision
    if (changed and current.get('symbol') == 'QQQM' and current.get('source') == 'tiingo'
            and current.get('market') == 'US' and current.get('source_version')
            and previous.get('currency') == current.get('currency') == 'USD'
            and previous.get('unit') == current.get('unit')
            and all(origin.get(k) == current.get(k) for k in identity)
            and not removed and not actions_changed
            and all(d < current['rows'][-1]['date'] for d in changed)
            and all(old[d].get(k) == new[d].get(k) for d in old.keys() & new.keys()
                    for k in ('open', 'adj_open', 'adj_factor', 'dividend', 'split'))):
        # After a rejected delivery the reconstructed baseline is the last accepted series.
        # Fresh corrections start from it. Ordinary accepted revisions retain their running bounds.
        baseline_ranges = {} if pending and unresolved.get('blocked') else precision
        ranges = dict(baseline_ranges)
        for day in changed:
            ranges[day] = {}
            for field in ('close', 'adj_close'):
                observed = [old[day][field], new[day][field], *baseline_ranges.get(day, {}).get(field, [])]
                ranges[day][field] = [min(observed), max(observed)]
        if all(_near(lo, hi) for fields in ranges.values() for lo, hi in fields.values()):
            return {**result, 'classification':'precision', 'precision_ranges':ranges,
                    **({'resolved_reference_hash':unresolved['reference_rows_hash']} if pending else
                       {k:unresolved[k] for k in ('resolved_reference_hash',) if k in unresolved}),
                    'reason':'同一来源的历史价格变化在记录精度内，按新版本重算'}
    if not changed and not removed and not actions_changed:
        if pending:
            return {**result, 'classification':'restored', 'resolved_reference_hash':unresolved['reference_rows_hash'],
                    'reason':'已逐行核对原基线和等待期间新收的行情，修订已恢复'}
        if unresolved.get('resolved_reference_hash') and all(previous.get(k)==current.get(k) for k in (*identity,'currency','unit')):
            result['resolved_reference_hash'] = unresolved['resolved_reference_hash']
        return result
    close_equal = all(old[d]['close'] == new[d]['close'] for d in old.keys() & new.keys())
    if not removed and not actions_changed and close_equal and not precision and all(_near(old[d]['adj_close'], new[d]['adj_close']) for d in changed):
        return {**result, 'classification': 'precision', 'current_calculation_affected': False}
    factor_before = (unresolved.get('reference_base_factor') if pending else (previous or {}).get('adjustment_base_factor'))
    factor_after = current.get('adjustment_base_factor')
    if (not removed and not actions_changed and close_equal and factor_before and factor_after and factor_before != factor_after
            and all(old[d].get('adj_factor') == new[d].get('adj_factor') for d in old.keys() & new.keys())
            and all(_near(new[d]['adj_close'] / old[d]['adj_close'], factor_before / factor_after)
                    for d in old.keys() & new.keys())):
        return {**result, 'classification': 'corporate_action', 'reason': '目标日复权因子变化；同历史因子及整体重标一致'}
    actions = [r for r in current['rows'] if any(r.get(f, 0) > 0
               and r.get(f) != old.get(r['date'], {}).get(f, 0) for f in ('dividend', 'split'))]
    previous_event_amended = any((old[d].get(f) or 0) != 0 and (old[d].get(f) or 0) != (new[d].get(f) or 0)
                                 for d in actions_changed for f in ('dividend','split'))
    if actions and not removed and not previous_event_amended:
        days = sorted(new)
        verified = all(any(d < e['date'] for d in old.keys() & new.keys()) for e in actions)
        for day in old.keys() & new.keys():
            multiplier = 1.0
            close_multiplier = 1.0
            for event in actions:
                if event['date'] > day:
                    i = days.index(event['date'])
                    if i == 0:
                        verified = False
                        break
                    split = event.get('split') or 1.
                    if split <= 0:
                        verified = False
                        break
                    close_multiplier /= split
                    multiplier /= split
                    multiplier *= 1 - event.get('dividend', 0) / new[days[i-1]]['close']
            if (not _near(new[day]['adj_close'] / old[day]['adj_close'], multiplier)
                    or not _near(new[day]['close'] / old[day]['close'], close_multiplier)):
                verified = False
        if verified:
            return {**result, 'classification': 'corporate_action', 'reason': '来源分红/拆股事件与历史调整乘数一致'}
    affected = True
    review = None
    if current.get('symbol') == 'QQQM' and not removed and not actions_changed:
        # QQQM's scoring series, displayed change, and simulated marks use adjusted prices.
        # A historical unadjusted close alone cannot change today's close or those inputs.
        if (current.get('source') == 'tiingo' and all(origin[k] == current.get(k) for k in identity)
                and all(d < current['rows'][-1]['date'] for d in changed)
                and all(old[d].get(k) == new[d].get(k) for d in old.keys() & new.keys()
                        for k in ('adj_close','adj_open','open','dividend','split'))
                and (not pending or unresolved.get('qqqm_raw_close_review'))):
            review = _verified_adjusted_history(previous, current)
            if review:
                prior_proof = unresolved.get('qqqm_raw_close_review') if pending else None
                if prior_proof:
                    old_changes = {d:(v,w) for d,v,w in prior_proof['differences']}
                    for d,v,w in review['differences']:
                        old_changes[d] = (old_changes.get(d,(v,v))[0],w)
                    review.update({k:prior_proof[k] for k in ('prior_run','prior_revision','prior_raw_sha256','covered','through')})
                    review['differences'] = [[d,v,w] for d,(v,w) in sorted(old_changes.items()) if v!=w]
                if ([v[0] for v in review['differences']] == sorted(changed)
                        and all(d <= review['through'] for d in changed)):
                    affected = False
                else:
                    review = None
    elif current.get('symbol') and not removed and not actions_changed:
        from .technical import indicators
        baseline = [old.get(d, new[d]) for d in sorted(new)]
        start = current.get('history_start', baseline[0]['date'])
        affected = (baseline[-1]['close'] != current['rows'][-1]['close'] or
                    indicators(baseline, start, symbol=current['symbol'], market=current['market']) !=
                    indicators(current['rows'], start, symbol=current['symbol'], market=current['market']))
    return {**result, 'classification': 'unexplained_revision', 'blocked': affected,
            'current_calculation_affected': affected,
            'reference_rows_hash': unresolved['reference_rows_hash'] if pending else _row_hash([old[d] for d in sorted(old)]),
            'reference_dates': unresolved['reference_dates'] if pending else sorted(old),
            'reference_changes':_reference_rows(old, set(changed) | set(removed) | actions_changed),
            'reference_identity':{**{k:previous.get(k) for k in ('currency','unit')}, **origin},
            'reference_base_factor':factor_before,
            **({'qqqm_raw_close_review':review} if review else {}),
            'reason': '历史收盘或复权数据变化尚无足够依据；暂停采用新结果，需定向核验'}

"""What the dashboard could reasonably have delivered when an observation was frozen."""

from .source_calendars import source_target


def expected_day(key, now):
    if key == 'TIINGO_USDCNY_DAILY':
        from .tiingo_fx import target_day
        return target_day(now)
    if key == 'CFETS_USDCNY_1630':
        from .cfets_usdcny import target_session
        return target_session(now)
    if key == 'DFII10':
        from .treasury_real_yield import real_yield_target
        return real_yield_target(now)
    if key == 'DX-Y.NYB':
        return source_target(now, 'ICE_DXY_WEEKDAYS')
    return None


def note_expected_day(metric, now):
    target = expected_day(metric['key'], now)
    if target:
        metric['expected_quote_date'] = target
        if metric['date'] != target and metric['status'] == 'current':
            metric['status'] = 'stale'


def limitation_text(metrics):
    notes = []
    for metric in metrics:
        target, observed = metric.get('expected_quote_date'), metric.get('date')
        if not target or (observed == target and metric.get('value') is not None):
            continue
        if observed and metric.get('value') is not None:
            notes.append(f"生成AI评分时，{metric['label']}应到 {target}，可见值截至 {observed}。")
        else:
            notes.append(f"本次AI评分未使用 {target} 的{metric['label']}。")
    return ''.join(notes)

"""The five shared quality dimensions, independent of scheduling frequency."""
from datetime import date, timedelta

from .dxy_quote_calendar import DXY_CHANGE_POLICY, dxy_change_days, is_us_thanksgiving

DIMENSIONS = {'timeliness': '时效', 'completeness': '完整', 'accuracy': '准确',
              'consistency': '一致', 'protection': '可追溯与保护'}


def inactive_check(check):
    if check.get('applicability') in {'retired_model', 'superseded_monitor', 'retired_display'}:
        return True
    if (check.get('rule') != 'ai_factor_input' or check.get('status') != 'limit'
            or check.get('dataset') != 'BRK-B:ai' or check.get('assets') != ['BRK-B']
            or check.get('current_impact') or check.get('new_evidence')):
        return False
    # A carried block has two historical keys. Retire both without emitting a recovery for the missed day.
    from .pipeline import digest

    try:
        day, field = check['target'], check['field']
        receipt = check['evidence']['ai_recovery']
        return (check['source'] == 'BRK-B AI评分输入核验' and check['impact'] == 'BRK-B AI评分'
                and check['key'] == digest(['BRK-B:ai', field, 'ai_factor_input'])
                and field in ('brkb_pb.value', 'brkb_pb.value:' + day)
                and check['evidence']['original_status'] == 'action' and receipt['day'] == day
                and date.fromisoformat(day) < date.fromisoformat(receipt['restored']) <= date.fromisoformat(receipt['target'])
                and bool(receipt['record_id'] and receipt['model_version'] and receipt['reason'])
                and check['actual'] == dict(session=day, field='brkb_pb.value', status='blocked',
                                            record_id=None, reason=receipt['reason']))
    except (KeyError, ValueError, TypeError):
        return False


def checked_dxy_quote_days(item, target, periods, *, allow_legacy=False):
    """Verify the stored calendar contract before using its dates as evidence."""
    if item.get('method') != 'calendar_endpoints' or item.get('periods') != periods or periods not in (5, 20):
        return []
    try:
        day = date.fromisoformat(target)
    except (TypeError, ValueError):
        return []
    if day.isoformat() != target:
        return []
    if item.get('calendar_policy') == DXY_CHANGE_POLICY:
        days = dxy_change_days(target, periods)
        first = date.fromisoformat(days[0])
        interval = (first + timedelta(days=i) for i in range((day - first).days + 1))
        excluded = [d.isoformat() for d in interval if is_us_thanksgiving(d)]
        if item.get('target_date') != target or item.get('excluded_dates') != excluded:
            return []
    elif allow_legacy and not {'calendar_policy', 'target_date', 'excluded_dates'}.intersection(item):
        from .dashboard_metrics import expected_dates
        days = expected_dates((day - timedelta(days=periods * 2 + 7)).isoformat(), target, 'ICE_DXY_WEEKDAYS')[-periods - 1:]
        if not days or days[-1] != target:
            return []
    else:
        return []
    return days if (item.get('start_date'), item.get('end_date')) == (days[0], days[-1]) else []


def window_gap_kind(check):
    """Classify the current endpoint contract without reinterpreting a stored strict-window report."""
    if (check.get('rule') != 'observation_window' or check.get('dataset') != 'DX-Y.NYB'
            or check.get('field') not in {'change:5', 'change:20'}):
        return ''
    actual = check.get('actual')
    if isinstance(actual, dict) and actual.get('method') == 'calendar_endpoints':
        if actual.get('status') == 'unavailable' and actual.get('value') is None:
            return 'unverified'
        if actual.get('missing_endpoint_dates') and actual.get('value') is None:
            return 'endpoint'
        if actual.get('missing_dates') and actual.get('status') == 'available' and actual.get('value') is not None:
            return 'internal'
        return ''
    return check.get('window_gap_kind', '')


def window_endpoint_roles(check):
    if window_gap_kind(check) != 'endpoint':
        return {}
    actual = check.get('actual')
    if not isinstance(actual, dict) or actual.get('method') != 'calendar_endpoints':
        return check.get('window_endpoint_roles') or {}
    missing = actual['missing_endpoint_dates']
    return {actual[name]: role for name, role in (('start_date', 'start'), ('end_date', 'end'))
            if actual.get(name) in missing}


def window_endpoint_label(checks):
    roles = {role for c in checks for role in window_endpoint_roles(c).values()}
    return '和'.join(label for role, label in (('start', '期初'), ('end', '期末')) if role in roles)


def unavailable_window(check):
    """Keep the same display consequence in full reports and compact incident members."""
    if check.get('rule') != 'observation_window' or check.get('status') not in {'limit', 'unknown'}:
        return False
    if kind := window_gap_kind(check):
        return kind in {'endpoint', 'unverified'}
    actual = check.get('actual')
    if isinstance(actual, dict):
        return actual.get('value') is None and actual.get('status') not in {'available', 'insufficient_history'}
    return bool(check.get('window_missing_dates') or check.get('window_unavailable'))


def window_gap_dates(check):
    if not unavailable_window(check):
        return []
    if window_gap_kind(check) == 'endpoint':
        return sorted(window_endpoint_roles(check))
    # A projected list can exclude dates with an already verified disposition.
    dates = check.get('window_missing_dates')
    if dates is None:
        dates = (check.get('actual') or {}).get('missing_dates')
    return sorted({day for day in dates if isinstance(day, str)}) if isinstance(dates, list) else []


def incorporated_revision(check):
    """The archived discrepancy remains actionable when its current impact is unverified."""
    if check.get('rule') != 'source_reread' or check.get('status') != 'action':
        return False
    evidence = check.get('evidence') or {}
    actual = check.get('actual')
    return (isinstance(actual, dict) and isinstance(evidence, dict)
            and bool(actual.get('changed_dates')) and actual.get('missing_dates') == []
            and bool(evidence.get('current_publication_id'))
            and evidence.get('revision_already_in_current_publication') is True
            and evidence.get('current_calculation_affected') is False)


def superseded_monitor(check, current, run_id):
    """Retire only a missing old verdict with an exactly bound positive successor."""
    versions = {'score_quality_v2': 2, 'score_quality_v3': 3, 'score_quality_v5': 5, 'score_quality_v6': 6, 'score_quality_v7': 7, 'score_quality_v8': 8}
    old = check.get('actual')
    if (check.get('rule') not in versions or check.get('field') != 'score_history'
            or check.get('status') != 'unknown' or not isinstance(old, dict)):
        return {}
    bindings = ('model_version', 'model_definition_id', 'tracking_id', 'archive_id')
    for candidate in current:
        value = candidate.get('actual')
        newer = (value or {}).get('quality') or {} if isinstance(value, dict) else {}
        gap_explained = (candidate.get('status') == 'unknown' and newer.get('status') == 'unverified'
                         and newer.get('original_acceptance_status') == 'passed'
                         and bool((newer.get('current_distribution') or {}).get('missing_dates')))
        positive = candidate.get('status') == 'pass' and newer.get('status') == 'passed' and old.get('quality') is None
        if (versions.get(candidate.get('rule'), 0) <= versions[check['rule']]
                or candidate.get('dataset') != check.get('dataset') or candidate.get('field') != 'score_history'
                or not (positive or gap_explained) or not candidate.get('evaluated_in_run', True)
                or not isinstance(value, dict)
                or value.get('version_binding') is not True or value.get('current_coverage') is not True
                or not all(old.get(key) and old[key] == value.get(key) for key in bindings)
                or not check.get('target') or not candidate.get('target') or candidate['target'] < check['target']):
            continue
        return {'applicability': 'superseded_monitor',
                'applicability_reason': ('同模型原验收已核实；当前缺分单列，旧版未完成提示归档，不改记通过' if gap_explained else
                                         '同模型、同历史档案的新版质量核验已通过；旧版未完成事实保留，不改记通过'),
                'superseded_by': {'run_id': run_id, 'check_key': candidate['key'], 'rule': candidate['rule'],
                                  'target': candidate['target'], **{key: value[key] for key in bindings}}}
    return {}


def accepted_check(check):
    """A generic limit is not success; only explicitly accepted reread limits are."""
    if inactive_check(check):
        return False
    if (check.get('rule') == 'source_reread' and check['status'] == 'wait'
            and isinstance(check.get('evidence'), dict) and check['evidence'].get('display_wait')):
        return False
    if check['status'] in {'pass', 'wait'}:
        return True
    actual = check.get('actual')
    if (check['status'] == 'limit' and check['rule'] == 'numeric_verification'
            and check.get('field', '').startswith('provider_percentile:') and isinstance(actual, dict)
            and actual.get('status') == 'incomplete_history'
            and (actual.get('verification') or {}).get('matched') is True):
        return True  # Numeric comparison passed; the historical coverage limit remains.
    if (check['status'] != 'limit' or check['rule'] != 'source_reread'
            or not isinstance(actual, dict) or actual.get('changed_dates') != []
            or actual.get('missing_dates') != [] or not actual.get('checked_rows', 0)):
        return False
    if actual.get('precision_drift_count', 0) > 0 and actual.get('precision_relative_tolerance') == 1e-6:
        return True
    window = actual.get('source_window') or {}
    rolled = actual.get('rolled_out_dates') or []
    return bool(rolled and window.get('kind') == 'rolling' and window.get('lower_bound_exclusive')
                and all(day <= window['lower_bound_exclusive'] for day in rolled))


def dimension(rule):
    rule = rule.split(':')[0]
    if rule in {'raw_catchup', 'lag_carry', 'heartbeat', 'current_score', 'freshness'}:
        return 'timeliness'
    if rule in {'presence', 'history', 'finite_values', 'unique_order', 'evaluation', 'read'}:
        return 'completeness'
    if rule in {'source_reread', 'source_revision', 'source_values'}:
        return 'accuracy'
    if rule in {'append_only', 'provenance'}:
        return 'protection'
    return 'consistency'

"""Business consequences available to Web and Push, derived only from bound records."""
from datetime import date, datetime
from math import isfinite

from .asset_catalog import ASSETS, DATASETS
from .quality_dimensions import (
    unavailable_window,
    window_endpoint_label,
    window_endpoint_roles,
    window_gap_dates,
    window_gap_kind,
)

SCOPES = {'score': '影响量化评分', 'ai_score': '影响AI评分', 'dashboard': '影响仪表盘', 'simulation': '影响模拟账户'}
NAMES = {asset['symbol']: asset['name'] for asset in ASSETS}
NAMES.update({'BRK-B': '伯克希尔', 'QQQM': 'QQQM'})
SCORE_RULES = {'current_score', 'publication_admission', 'research_observation_integrity'}
INPUT_NAMES = {'index_total': '全收益指数收盘值', 'cd1y': '一年期存单收益率',
               'cn1y': '一年期国债收益率', 'ppi': 'PPI同比'}
FIELD_NAMES = {'brkb_pb:value': '市净率', 'brkb_pb:percentile_10y': '十年分位'}
BRK_CHECK_NAMES = {
    ('value', 'numeric_verification'): '市净率原值',
    ('value', 'display_eligibility'): '市净率展示状态',
    ('value', 'finite_values'): '市净率历史数值',
    ('percentile:5', 'numeric_verification'): '五年 PB 分位',
    ('percentile:5', 'window'): '市净率五年窗口',
    ('percentile:10', 'window'): '市净率十年窗口',
    ('coverage', 'history'): '市净率历史覆盖',
    ('date', 'unique_order'): '市净率历史日期',
    ('observation_date', 'raw_catchup'): '市净率更新日期',
}


def coverage_only(check):
    actual = check.get('actual') or {}
    if check.get('rule') != 'research_observation_integrity' or not isinstance(actual, dict):
        return False
    conditions = actual.get('preconditions') or {}
    return ((actual.get('quality') or {}).get('standard_id') == 'research-observation-integrity-v1'
            and set(conditions) == {'identity','valid_history','current_score','current_history'}
            and conditions['identity'] is True and conditions['valid_history'] is True
            and conditions['current_score'] is False)


def date_label(value):
    day = date.fromisoformat(value)
    return f'{day.month} 月 {day.day} 日'


def authorization_refused(receipt):
    return bool(receipt and receipt.get('source') == 'futu'
                and receipt.get('stage') == 'oauth_refresh'
                and receipt.get('provider_code') == 'invalid_grant')


def display_name(key):
    if key in FIELD_NAMES:
        return FIELD_NAMES[key]
    if key.startswith('price:'):
        return '收盘行情'
    return DATASETS.get(key, {}).get('label') or '展示数据'


def _damaged_consumers(group):
    """A display re-fetch or a similarly named series is not a model input receipt."""
    result = set()
    for check in group.get('checks', []):
        if check.get('status') != 'action' or group.get('kind') not in {'quality', 'history'}:
            continue
        actual = check.get('actual')
        if isinstance(actual, dict):
            dates = set(actual.get('missing_dates', []) + actual.get('changed_dates', []))
        else:
            dates = {v for v in (actual if isinstance(actual, list) else [actual or check.get('target')]) if isinstance(v, str)}
        for dependency in group.get('dependencies', []):
            symbol = dependency['symbol']
            # Names appearing in both the dashboard and a model are insufficient.
            # A model check or the scoring quote is explicitly bound to that model.
            dataset = check.get('original_dataset') or check.get('dataset', '')
            bound = (dataset in {'model' if symbol == 'QQQM' else symbol + ':model', 'price:' + symbol}
                     or dataset.startswith(symbol + ':') or
                     symbol == 'QQQM' and dataset in dependency.get('datasets', [])
                     and dataset not in {'ndx_pe', 'ndx_pb'})
            if bound and (check.get('field') in dependency.get('feature_ids', []) or any(
                    u.get('observation_date') in dates for u in dependency.get('usage', []))):
                result.add(symbol)
    return result


def incident_facts(group, *, brk_ten_year_omitted=False):
    """Project bounded labels and sentences; legacy snapshots may lack some facts."""
    if notice := group.get('source_notice'):
        return {'scopes':['dashboard'],'pending':False,'visible':bool(notice['open_fields']),
                'title':notice['title'],'assets':notice['assets'],'score_assets':[],
                'dashboard_fields':notice['open_fields'],'summary':notice['summary'],
                'action':notice['action'] or None,'action_id':None,'action_generation':notice['generation'],
                'first_seen':notice['first_seen']}
    checks = group.get('checks') or []
    kind = group.get('kind')
    affected = sorted(set(group.get('assets') or []))
    active = group.get('status') != 'recovered'
    from .history_dispositions import score_block_scope
    wait = group.get('index_close_wait') or {}
    if wait and wait.get('scope_sha256') == score_block_scope(group):
        return {'scopes': [], 'pending':False,'visible':False,'title':'等待全收益指数收盘值',
                'assets':['159209'],'score_assets':[],'dashboard_fields':[],
                'summary':'理杏仁和中证尚未发布当日全收益指数收盘值，后台将按原计划补查。',
                'action':None,'action_id':None,'action_generation':None,'first_seen':group.get('first_seen')}
    due = group.get('index_close_due') or {}
    if due and due.get('scope_sha256') == score_block_scope(group):
        return {'scopes':['score'],'pending':False,'visible':True,'title':'全收益指数收盘值待发布',
                'assets':['159209'],'score_assets':['159209'],'dashboard_fields':[],
                'summary':date_label(due['target']) + '，理杏仁和中证都还没给出红利质量指数的全收益收盘值，当天的研究用量化评分仍未生成。',
                'action':None,'action_id':None,'action_generation':None,
                'first_seen':group.get('observed_since') or group.get('first_seen')}
    review = group.get('score_block_review') or {}
    if review and review.get('scope_sha256') == score_block_scope(group):
        return {'scopes': [], 'pending': False, 'visible': False, 'title': date_label(review['day']) + '研究用量化评分未生成',
                'assets': [review['symbol']], 'score_assets': [], 'dashboard_fields': [], 'summary': review['summary'],
                **({'dated_input_checks':checks} if review.get('basis')=='frozen_input_recheck' else {}),
                'action': None, 'action_id': None, 'action_generation': None, 'first_seen': group.get('first_seen')}
    refusal = next((c for c in checks if c.get('rule') == 'ai_input_qualification'), None)
    shared_pb = group.get('grouping', {}).get('basis') == 'shared_pb_publication'
    if refusal and refusal['actual'].get('closed_at'):
        from .ai_score_brief import _required_input_label
        actual = refusal['actual']
        # Keep an independent integrity finding visible. Only a confirmed audit
        # of this same zero-call decision belongs solely in the dated history.
        reason = (actual.get('pb_failure') or {}).get('reason')
        independent = [c for c in checks if c is not refusal and not (
            c.get('rule') == 'ai_factor_input' and c.get('status') == 'action'
            and c.get('target') == refusal['target'] and c.get('field') in actual['missing_required']
            and isinstance(c.get('actual'), dict) and c['actual'].get('session') == refusal['target']
            and c['actual'].get('status') == 'blocked' and reason and c['actual'].get('reason') == reason)]
        gap = actual.get('current_gap')
        facts = {'scopes':['ai_score'] if gap else [], 'pending':False, 'visible':bool(gap) and active,
                 'title':'AI评分所需数据尚未获准使用', 'assets':affected, 'score_assets':[], 'dashboard_fields':[],
                 'summary':'', 'action':None, 'action_id':None, 'action_generation':None, 'first_seen':refusal['checked_at']}
        if gap:
            required_labels = '、'.join(dict.fromkeys(_required_input_label(f[0]) for f in gap['fields']))
            if gap.get('unverified'):
                facts.update(title='AI评分的数据使用资格待核验', pending=True, scopes=[],
                             summary=required_labels + '的现行资格暂时无法核实。')
            else:
                facts['summary'] = required_labels + '尚未获准用于本项AI评分，下次评分前仍缺这项资格就无法出分。'
                problem = gap.get('review_problem') or {}
                if problem:
                    # These checks are reconstructed as of the report. The prior
                    # decision's timestamp is not the onset of a newer source fault.
                    facts['first_seen'] = None
                if problem.get('reason') == 'source':
                    facts.update(title='实际利率原件待核验', summary=date_label(problem['day']) + '核验时，尚未确认收到美国财政部 '
                                 + date_label(problem['expected']) + '的10年期实际利率原件。')
                elif problem.get('reason') == 'freeze':
                    facts.update(title='实际利率的截止记录待核验', summary=date_label(problem['day']) +
                                 '的财政部利率原件已收到，还需核对黄金18:00的评分输入记录是否保存了同一期、同一版本。')
                elif problem.get('reason') == 'decision_overdue':
                    facts.update(title='黄金AI评分的截止核验未完成', summary=date_label(problem['day']) +
                                 '的美国10年期实际利率已按时收到。18:00前已核查评分输入，截止后的结果仍未保存。')
                elif problem.get('reason') == 'required_inputs':
                    absent_inputs = '、'.join(dict.fromkeys(_required_input_label(f) for f in problem['fields']))
                    facts.update(title=date_label(problem['day']) + ' AI评分暂停',
                                 summary=problem.get('detail') or (absent_inputs + '未在评分截止前取得合格原值。'))
                elif gap.get('holiday_required'):
                    facts['summary'] += '核验要比对美国财政部的发布日期、境内18:00前收到并保存的原件，还要覆盖美债休市但A股开市的日子。'
        if independent:
            other = incident_facts({**group, 'checks': independent}, brk_ten_year_omitted=brk_ten_year_omitted)
            if not gap:
                return other
            if other['visible']:
                facts['summary'] += other['summary']
                facts['scopes'] = list(dict.fromkeys([*facts['scopes'], *other['scopes']]))
        elif not gap and actual.get('receipt') and actual.get('in_daily_history'):
            facts['dated_input_checks'] = [{k: c.get(k) for k in ('key', 'dataset', 'field', 'rule', 'target', 'status')}
                                          for c in checks if c is not refusal]
        return facts
    if refusal and not shared_pb:
        return {'scopes': ['ai_score'], 'pending': False, 'visible': active, 'assets': affected,
                'score_assets': [], 'dashboard_fields': [], 'title': date_label(refusal['target']) + 'AI评分暂停',
                'summary': refusal['actual']['detail'], 'action': None, 'action_id': None,
                'action_generation': None, 'first_seen': refusal['checked_at']}
    if checks and all(c.get('rule') == 'ai_factor_input' for c in checks):
        from .brk_ai_inputs import LABELS
        if recovery := group.get('ai_recovery'):
            return dict(scopes=[], pending=False, visible=False, title=date_label(recovery['day']) + 'AI评分暂停',
                        assets=['BRK-B'], score_assets=[], dashboard_fields=[], action=None, action_id=None,
                        action_generation=None, first_seen=group.get('first_seen'),
                        summary=('当日程序按四舍五入比对市净率，与富途原件的三位小数处理方式不一致，AI评分暂停。'
                                if recovery.get('reason') == '收盘价除以富途每股净资产与三位小数 PB 不符'
                                else str(recovery.get('reason') or '当日必需输入缺失') + '。')
                                + date_label(recovery['restored']) + '起恢复出分。')
        confirmed = any(c.get('status') == 'action' for c in checks)
        target = max((c['target'] for c in checks if c.get('target')), default=None)
        title = (date_label(target) if target else '') + 'AI评分缺少可比对的市净率收件记录'
        unverified_labels = dict.fromkeys(LABELS.get(c.get('field', '').partition(':')[0], '市净率输入') for c in checks)
        specific = []
        for c in checks:
            actual = c.get('actual') or {}
            if isinstance(actual,dict) and actual.get('reason') and c.get('target'):
                title = date_label(c['target']) + ('已发AI评分的市净率输入有误' if actual.get('record_id')
                         and actual.get('status')=='invalid' else 'AI评分暂停使用这笔市净率' if actual.get('status')=='blocked' else 'AI评分缺少可比对的市净率收件记录')
                specific.append(str(actual['reason']))
        return {'scopes': ['ai_score'] if confirmed else [], 'pending': not confirmed, 'visible': active,
                'title': title, 'assets': ['BRK-B'], 'score_assets': [], 'dashboard_fields': [],
                'summary': ('。'.join(dict.fromkeys(specific)) + '。后台将比对本期富途收件与评分使用的数值。'
                            if specific else '最近一次检查没有留下可比对的富途'+'、'.join(unverified_labels)+'原件和评分回执。'),
                'action': None, 'action_id': None, 'action_generation': None, 'first_seen': group.get('first_seen')}
    score_checks = [c for c in checks if c.get('rule') in SCORE_RULES]
    score_assets = set(group.get('blocking') or []) | _damaged_consumers(group)
    if group.get('role') == 'score_context' and group.get('score_symbol'):
        score_assets.add(group['score_symbol'])
    if any(c.get('status') == 'action' for c in score_checks):
        score_assets.update(affected)
    history_only = bool(checks) and all(c.get('field') == 'score_history' and
                                        c.get('rule', '').startswith('score_quality_v') for c in checks)
    if history_only:
        score_assets.clear()
    missing_target = next((c.get('target') for c in score_checks if isinstance(c.get('actual'), dict)
                           and c['actual'].get('result_status') == 'missing' and c.get('target')), None)
    verified = group.get('verified_scores') or {}
    targets = {c.get('target') for c in checks if c.get('target')}
    # Only a same-session, qualified original may supersede an older missing-score
    # check. Explicit integrity failures remain visible until rechecked.
    if score_checks and all(c.get('rule') in {'current_score', 'publication_admission'} or coverage_only(c)
                            for c in score_checks):
        score_assets -= {s for s, item in verified.items() if item.get('date') in targets}
    score_assets = sorted(score_assets)
    is_inspection = group.get('grouping', {}).get('basis') == 'same_inspection' or kind == 'inspection'
    fields = group.get('open_dashboard_fields')
    brk_ten_year = False
    brk_checks = set()
    general_fields = set()
    if fields is None:
        fields = []
        for c in checks:
            key = c.get('dataset', '')
            known = key in DATASETS or key == 'price:QQQM' or key.startswith('technical:')
            # source_reread "unknown" alone does not invalidate a saved field.
            if known and (c.get('status') == 'action' or unavailable_window(c)) and c.get('rule') not in SCORE_RULES:
                fields.append(key)
                if (key == 'brkb_pb' and c.get('field') == 'provider_percentile:10'
                        and c.get('rule') == 'numeric_verification'):
                    brk_ten_year = True
                elif key == 'brkb_pb' and kind in {'quality', 'history'}:
                    check_name = BRK_CHECK_NAMES.get((c.get('field'), c.get('rule')))
                    brk_checks.add(check_name or ('市净率历史记录' if kind == 'history' else '市净率数据检查'))
                else:
                    general_fields.add(key)
        if group.get('history_open_revision'):
            fields.extend(k for k in group.get('datasets', []) if k in DATASETS or k == 'price:QQQM')
            general_fields.update(k for k in group.get('datasets', []) if k != 'brkb_pb')
            if 'brkb_pb' in group.get('datasets', []):
                brk_checks.add('市净率历史修订')
    else:
        general_fields.update(fields)
    fields = sorted(set(fields))
    retained = group.get('retained_dashboard_fields') or {}
    scopes = [scope for scope, present in [('score', score_assets), ('dashboard', fields or retained)] if present]
    inspection_pending = group.get('inspection_pending_assets', [])
    pending = (history_only or any(c.get('status') == 'unknown' for c in score_checks) or
               bool(inspection_pending) or group.get('history_pending') and not fields or
               any(c.get('status') == 'unknown' and c.get('dataset') in DATASETS
                   and c.get('rule') in {'freshness','raw_catchup','display_eligibility'} for c in checks))
    action = None
    action_id = group.get('user_action_id')
    field_names = list(dict.fromkeys(display_name(key) for key in sorted(fields, key=lambda k:k.endswith('percentile_10y'))
                                     if key in general_fields))
    rank_summary = '伯克希尔十年 PB 分位' + ('未采用' if brk_ten_year_omitted else '未通过核验')
    asset_names = '、'.join(NAMES.get(s, s) for s in affected)
    summary = []
    windows = [c for c in checks if unavailable_window(c)]
    window_issue = bool(windows and field_names) and len(windows) == len(checks) and len(fields) == 1
    failure = group.get('grouping', {}).get('failure') or {}
    missing_names = list(dict.fromkeys(INPUT_NAMES[item['series']] for item in failure.get('missing', [])
                                      if item.get('series') in INPUT_NAMES))
    if action_id == 'futu_authorize':
        title = '富途行情需重新授权'
        action = '请在运行 AlphaNexus 的电脑上重新授权富途行情。'
    elif group.get('program_review_pending') or group.get('grouping', {}).get('basis') == 'implementation_change':
        title = '程序更新后的量化评分尚未核对'
    elif history_only:
        failed = any(c.get('status') == 'action' for c in checks)
        title = '历史量化评分质量检查发现异常' if failed else '历史量化评分质量报告待核对'
    elif missing_target and score_assets:
        title = date_label(missing_target) + '量化评分尚未生成'
    elif score_assets:
        title = '缺少' + '、'.join(missing_names) if missing_names else '本期量化评分暂不可用'
    elif window_issue and all(window_gap_kind(c) == 'unverified' for c in windows):
        title = field_names[0] + '收盘口径待核实'
    elif window_issue:
        label = window_endpoint_label(windows) if all(window_endpoint_roles(c) for c in windows) else ''
        title = field_names[0] + ('缺少' + label + '点位' if label else '缺少历史观察值')
    elif brk_ten_year or brk_checks:
        labels = [*field_names, *sorted(brk_checks)]
        if brk_ten_year:
            labels.append('十年 PB 分位')
        title = rank_summary if brk_ten_year and len(labels) == 1 else '、'.join(labels) + '待核验'
    elif fields:
        title = '、'.join(field_names[:2]) + ('有数值需要核对' if kind in {'quality', 'history'} else '暂时无法更新')
    elif group.get('history_pending'):
        name = '、'.join(dict.fromkeys(display_name(k) for k in group.get('datasets', [])))
        title = name + ('采集失败' if group.get('collection_failed') else '复取未完成')
    elif is_inspection or score_checks:
        title = '当期量化评分记录待核对' if score_checks else '本轮数据检查未完成'
    else:
        title = '数据更新情况待核实'
    if retained:
        # The quote publication binds both metrics to the same close.
        names = '和'.join(FIELD_NAMES[k] for k in FIELD_NAMES if k in retained)
        date_text = date_label(max(retained.values()))
        summary.append(f'{date_text}{names}已发布' + ('。' if fields else '，后续更新需重新授权。'))
    if window_issue:
        periods = sorted({int(c['field'][7:]) for c in windows if c.get('field', '').startswith('change:')
                          and c['field'][7:].isdecimal()})
        if all(window_gap_kind(c) == 'unverified' for c in windows):
            span = '、'.join(map(str, periods))
            summary.append(f'{asset_names}的{field_names[0]}收盘来源或采集时间待核实，{span} 期变化暂不可用。')
        elif all(window_endpoint_roles(c) for c in windows):
            by_endpoint: dict[tuple[str, str], set[int]] = {}
            for check in windows:
                for endpoint in window_endpoint_roles(check).items():
                    by_endpoint.setdefault(endpoint, set()).add(int(check['field'][7:]))
            for (day, role), affected_periods in sorted(by_endpoint.items()):
                span = '、'.join(map(str, sorted(affected_periods)))
                label = '期初' if role == 'start' else '期末'
                summary.append(f'{asset_names}的{field_names[0]}缺少 {day} 的{label}点位，{span} 期变化暂不可用。')
        else:
            dates = sorted({day for c in windows for day in window_gap_dates(c)})
            span = '、'.join(map(str, periods)) + ' 期变化' if periods else '区间变化'
            gap = ('缺少 ' + '、'.join(dates[:3]) + (' 等日期' if len(dates) > 3 else '') + ' 的观察值'
                   if dates else '尚缺核算所需的日历或观察依据')
            summary.append(f'{asset_names}的{field_names[0]}{gap}，{span}暂不可用。')
    elif field_names:
        field_text = '和'.join(field_names) if len(field_names) <= 2 else f'{len(fields)} 项展示数据'
        revisions = set(group.get('revision_dates') or [])
        for c in checks:
            if c.get('rule') == 'source_reread' and isinstance(c.get('actual'), dict):
                revisions.update(c['actual'].get('changed_dates') or [])
        if revisions:
            dates = sorted(revisions)
            span = '、'.join(dates[:2]) + (f' 等 {len(dates)} 天' if len(dates) > 2 else '')
            summary.append(f'数据商修订了 {span} 的{field_text}，这些日期的展示值需重新核对。')
        else:
            result = '的数值需要核对。' if kind in {'quality', 'history'} else '暂时无法更新。'
            summary.append((asset_names + '的' if asset_names and not retained else '') + field_text + result)
    if active and fields == ['DFII10']:
        attempts = [a for a in group.get('attempts', []) if a.get('dataset') == 'DFII10']
        latest: dict = max(attempts, key=lambda a: a.get('finished_at') or '', default={})
        failure = latest.get('source_failure') or {}
        point = failure.get('last_mismatch') or {}
        if (latest.get('status') == 'failed' and failure.get('source') == 'us-treasury'
                and failure.get('classification') == 'same_date_mismatch' and failure.get('target') == latest.get('target')
                and isinstance(point.get('date'), str) and point['date'] <= (latest.get('target') or '')
                and all(type(point.get(k)) in (float, int) and isfinite(point[k]) for k in ('treasury', 'fred'))):
            summary.append(f"{point['date']} 美国财政部给出 {point['treasury']:g}%，FRED 给出 {point['fred']:g}%。"
                           "这一批实际利率暂缓采用，页面沿用上次核实的数值。")
    precision_check = (brk_ten_year and brk_checks == {'市净率原值'} and all(
        c.get('dataset') == 'brkb_pb' and c.get('rule') == 'numeric_verification'
        and isinstance(c.get('actual'), dict) and c['actual'].get('reason') == '收盘价除以富途每股净资产与三位小数 PB 不符'
        for c in checks))
    if precision_check:
        summary.append('用收盘价和每股净资产复算的市净率，与富途给出的三位小数未能对上，十年分位也暂停采用。')
    elif brk_checks:
        summary.append('伯克希尔' + '、'.join(sorted(brk_checks)) + '未通过核验。')
    if brk_ten_year and not precision_check:
        summary.append(rank_summary + '。')
    if shared_pb and refusal:
        scopes.append('ai_score')
        summary.append(date_label(refusal['target']) + 'AI评分暂停。')
    if score_assets:
        scores = '、'.join(NAMES.get(s, s) for s in score_assets)
        market = group.get('market_status') or {}
        if missing_names and market and market['current'] + len(score_assets) == market['total']:
            where = 'A 股' if market['market'] == 'CN' else '美股'
            summary.append(f"{where} {market['total']} 只标的中，{scores}尚无量化评分，其余 {market['current']} 只已有量化评分。")
        else:
            admission = group.get('admission') or {}
            details = []
            if (group.get('role') == 'score_context' and score_assets == [group.get('score_symbol')]
                    and admission.get('id') and admission.get('status') == 'blocked'
                    and targets == {admission.get('target')}):
                from .notification_evidence import quant_input_failure_reason
                for reason in admission.get('reasons', []):
                    if reason.get('rule') == 'required_inputs':
                        detail = quant_input_failure_reason(score_assets[0], admission.get('model_version'),
                            (reason.get('source_failure') or {}).get('classification'), reason.get('reason'))
                        if detail and detail not in details:
                            details.append(detail)
            if details and len(targets) == 1:
                target = admission['target']
                research = any(c.get('rule') == 'research_observation_integrity'
                               and c.get('dataset') == score_assets[0] and c.get('target') == target
                               and isinstance(c.get('actual'), dict)
                               and c['actual'].get('model_version') == admission['model_version']
                               and c['actual'].get('stage') == 'research_observation_unqualified'
                               for c in checks)
                impact = '少了一次研究用的量化评分，不影响实际持仓。' if research else '没有生成新的量化评分。'
                summary.append(date_label(target) + impact)
            if candidate := group.get('cutoff_receipts'):
                from zoneinfo import ZoneInfo
                local = ZoneInfo('Asia/Shanghai')
                arrivals = candidate['arrivals']
                first = min(datetime.fromisoformat(r.get('received_at',r['at'])) for r in arrivals).astimezone(local).strftime('%H:%M')
                count = {1:'一', 2:'两', 3:'三'}.get(len(arrivals), str(len(arrivals)))
                title = date_label(admission['target']) + '研究用量化评分暂停'
                summary = [f'{first} 已收到市净率，18:00 前{count}次收件均能用完整五年数据复算。'
                           '当时的规则要求先完成五天观察，当天因此没有出分。']
                if candidate.get('other_attempts'):
                    summary.append(f"另有 {len(candidate['other_attempts'])} 次班次未取得可复算的完整输入。")
                summary.append('12 月 14 日起，数据齐全、修订在容差内就按最新值出分。五天观察在后台同时进行。')
            elif group.get('unverified_scheduled_inputs'):
                title = date_label(admission['target']) + '研究用量化评分暂停'
                summary.append('当天没有生成原分。后台未找到能把 18:00 前的市净率收件与完整五年复算对应起来的记录。下一步核对定时作业的收件时间、输入版本和复算回执。')
            elif group.get('missing_scheduled_score'):
                summary.append('已到 18:00，仍未查到当天的研究用量化评分，也没有评分回执说明停算原因。')
            elif rejection := group.get('score_source_rejection'):
                title = date_label(rejection['day']) + '缺少一次研究用量化评分'
                summary.append(rejection['summary'])
            else:
                summary.extend(details or [f'{scores}本期尚无量化评分。' if missing_names else f'{scores}的本期量化评分暂不可用。'])
    for symbol, item in verified.items():
        if symbol in affected and symbol not in score_assets and item.get('date') and item.get('score') is not None:
            name = NAMES.get(symbol, symbol) + '的' if len(affected) != 1 else ''
            summary.append(f"{date_label(item['date'])}{name}量化评分 {item['score']:.2f} 分仍有效。")
    if history_only:
        missing = sorted({day for c in checks for day in ((c.get('actual') or {}).get('missing_dates') or [])})
        if missing:
            summary.append('历史曲线缺少 ' + '、'.join(missing[:3]) + ' 等交易日的量化评分。' if len(missing)>3
                           else '历史曲线缺少 ' + '、'.join(missing) + ' 的量化评分。')
        elif not any(c.get('status') == 'action' for c in checks):
            summary.append('本次巡检缺少与当期模型、行情及目标日相符的历史质量核验记录。')
    elif pending and not score_assets:
        if group.get('history_pending') and group.get('pending_targets'):
            summary.append(date_label(max(group['pending_targets'])) + '的数据能否使用仍待核对。')
        else:
            summary.append('本轮检查尚未核实' + ('、'.join(NAMES.get(s,s) for s in inspection_pending) + '的量化评分。'
                           if inspection_pending else '这些标的的量化评分。' if score_checks else '这项数据能否继续更新。'))
        if inspection_pending:
            affected = inspection_pending
    close = group.get('simulation_close') or {}
    dated_closes = []
    if close:
        from .pipeline import digest
        matched = [c for c in checks if c.get('rule')=='current_accounts' and c.get('target')==close.get('target')
                   and close.get('check_sha256')==digest([c.get(k) for k in ('key','target','status','source','actual')])]
        if len(matched)==1:
            if close.get('missing',0) or close.get('invalid',0):
                if not scopes:
                    title = date_label(close['target'])+'模拟账户收盘记录待补齐'
                scopes = list(dict.fromkeys([*scopes,'simulation']))
                summary.append(close['summary'])
            elif close.get('total')==9 and close.get('missing')==0 and close.get('invalid')==0 and close.get('tracking_version'):
                dated_closes = [{k:matched[0].get(k) for k in ('key','dataset','field','rule','target','status')}]
    stamps = [group.get('first_seen')]
    stamps.extend(c.get('checked_at') for c in checks)
    stamps.extend((c.get('evidence') or {}).get('attempted_at') for c in checks if isinstance(c.get('evidence'), dict))
    stamps.extend(a.get('finished_at') for a in group.get('attempts', []) if a.get('status') in {'failed', 'interrupted'})
    stamps = [stamp for stamp in stamps if isinstance(stamp, str)]
    first_seen = group.get('observed_since') or (min(stamps, key=datetime.fromisoformat) if stamps else None)
    if scopes==['simulation']:
        # Episodes can span multiple sessions. The current card names one dated close.
        first_seen = (close.get('origin') or {}).get('first_seen')
    return {'scopes': scopes, 'pending': bool(pending and not scopes), 'visible': bool(active and (scopes or pending)),
            'title': title, 'assets': affected, 'score_assets': score_assets, 'dashboard_fields': fields,
            'summary': ''.join(summary), 'action': action, 'action_id': action_id,
            'action_generation': group.get('action_generation'), 'first_seen': first_seen,
            **({'dated_input_checks':dated_closes} if dated_closes else {})}

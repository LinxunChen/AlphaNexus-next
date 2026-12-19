"""Problem-first Web and Push views of the same four factual fields."""

import re
from datetime import datetime
from html import escape

from .asset_labels import asset_label, name_assets
from .time_presentation import beijing_time


def e(value):
    return escape(str(value or ''), quote=True)


def _rule(rule):
    actual = '实际 ' + str(rule['actual']) + ' / 应有 ' + str(rule.get('expected') or '待核实') if rule.get('actual') else '当前期数见绑定检查'
    return ('<strong>' + e(name_assets(rule['label'])) + '</strong><span>' + e(actual) + '<br>' +
            e(rule['calendar']) + '；' + e(rule['source_rule']) +
            ''.join('<br>' + e(name_assets(text)) for text in rule['model_rules']) + '</span>')


def _attempt(item):
    from .issue_explanations import dataset_name, human_reason
    states = {'complete': '采集完成', 'failed': '采集失败', 'deferred': '冷却或排队，未实际请求',
              'interrupted': '采集中断'}
    interface = '；已使用FRED同口径备用API' if item.get('interface') == 'fred-observations-api' else ''
    return (dataset_name(item['dataset']) + '：' + states.get(item.get('status'), str(item.get('status', '待确认'))) + interface +
            ('；本批采集尝试' + str(item['attempts']) + '次' if item.get('attempts') is not None else '') +
            ('；' + human_reason(item['reason']) if item.get('reason') else ''))


def _failure_facts(record):
    """Only known metadata values, never arbitrary captured bodies or headers."""
    primary = record.get('primary', record)
    facts = []
    api = primary.get('api')
    if isinstance(api, str) and re.fullmatch(r'[A-Za-z0-9_./-]{1,160}', api):
        facts.append('接口 ' + api)
    if type(primary.get('provider_code')) is int:
        facts.append('来源错误码 ' + str(primary['provider_code']))
    status = primary.get('http_status')
    if type(status) is int and 100 <= status <= 599:
        facts.append('HTTP ' + str(status))
    mime = primary.get('content_type')
    if mime in {'text/html', 'application/csv', 'text/csv', 'text/plain', 'application/octet-stream', 'other'}:
        facts.append('响应类型 ' + mime)
    if type(primary.get('raw_bytes')) is int:
        facts.append('响应大小 ' + str(primary['raw_bytes']) + '字节')
    fingerprint = primary.get('raw_sha256', '')
    if isinstance(fingerprint, str) and re.fullmatch('[0-9a-f]{64}', fingerprint):
        facts.append('内容指纹 ' + fingerprint)
    return '；'.join(facts)


def _asset_name(symbol):
    return asset_label(symbol).split('（', 1)[0]


def _impact(group):
    from .asset_catalog import DATASETS
    from .issue_explanations import implementation_files
    blocked = sorted(set(group['blocking']))
    if (implementation_files(group['checks']) or group.get('program_review_pending')) and group['status'] != 'recovered':
        return '、'.join(_asset_name(s) for s in blocked) + '的本期量化评分暂时停用；原有分数和模拟账户记录保留。', []
    dependencies = group['dependencies']
    parts = ['、'.join(_asset_name(s) for s in blocked) + '暂停当期量化评分。'] if blocked else []
    if dependencies and not blocked:
        parts.append('量化评分输入需复核；是否可出分以上方当期结果为准。')
    extra_assets = sorted(set(group['assets']) - {d['symbol'] for d in dependencies})
    if any(k.startswith('price:') for k in group['datasets']) and extra_assets:
        if group['kind'] == 'history':
            labels = {'ma60': 'MA60乖离', 'ma250': 'MA250乖离', 'drawdown_history': '当前回撤幅度', 'drawdown_previous': '参考上轮回撤幅度', 'rsi14': 'RSI14'}
            affected = list(dict.fromkeys(labels[c['field']] for c in group['checks'] if c.get('field') in labels))
            parts.append(('缺日使' + '、'.join(affected) + '暂不可用。') if affected else '历史窗口有缺口，相关技术指标需复核。')
        else:
            parts.append('、'.join(_asset_name(s) for s in extra_assets) + '的行情及技术展示待更新。')
    if extra_assets and not any(k.startswith('price:') for k in group['datasets']) and dependencies:
        parts.append('、'.join(_asset_name(s) for s in extra_assets) + '仅展示待更新，当前量化评分不依赖这些数据。')
    if not parts:
        if any(c.get('rule') == 'score_quality_v2' for c in group['checks']):
            parts.append('量化评分核验尚未完成，不代表已确认算法错误。')
        elif '评分影响待核验' in group['impact']:
            parts.append('部分模型依赖尚未读全，量化评分影响待核验。')
        elif group['datasets'] and all(DATASETS.get(k, {}).get('group') == 'valuation' for k in group['datasets']):
            valuation_labels = list(dict.fromkeys(DATASETS[k]['label'] for k in group['datasets']))
            parts.append('、'.join(valuation_labels) + '需复核；未发现当前模型出分依赖。')
        else:
            parts.append(group['impact'])
    features = []
    for dep in dependencies:
        dimension = re.sub(r'（合计[^）]*）', '', dep['dimension'])
        state = '受阻项' if dep['symbol'] in blocked else '需核验项'
        inputs = dep.get('datasets', [])
        used = '（输入：' + '、'.join(DATASETS.get(k, {}).get('label') or k for k in inputs) + '）' if inputs and len(inputs) < len(group['datasets']) else ''
        features.append(_asset_name(dep['symbol']) + state + '：' + dimension + '中的' + '、'.join(dep['features']) + used + '。')
    if group['status'] == 'recovered':
        return name_assets(group['impact']), []
    return name_assets(''.join(parts)), list(dict.fromkeys(features))


def _cause(group):
    dates = [r.get('actual') for r in group['thresholds'] if isinstance(r.get('actual'), str)]
    targets = [r.get('expected') for r in group['thresholds'] if isinstance(r.get('expected'), str)]
    period = ('保存原值为' + dates[0] + '，应核对至' + targets[0] + '；'
              if dates and targets and len(set(dates)) == len(set(targets)) == 1 else '')
    from .alert_policy import confirmed_failure
    from .issue_explanations import human_reason, implementation_files
    if (implementation_files(group['checks']) or group.get('program_review_pending')) and group['status'] != 'recovered':
        return '量化评分程序与上次核验的版本不同，更新后的分数尚未完成核对，所以暂时停用本期量化评分。'
    failures = [a for a in group['attempts'] if a.get('status') in {'failed', 'interrupted'}]
    if group['kind'] == 'quality' and any(c.get('rule') == 'source_reread'
            and isinstance(c.get('actual'), dict) and c['actual'].get('changed_dates') for c in group['checks']):
        return human_reason(group['cause'])
    if confirmed_failure(group):
        from .issue_grouping import failure_label
        signature = confirmed_failure(group)
        boundary = ('；尚不能区分来源服务与连接链路故障。' if signature[0] == 'exception' and signature[1] != 'YFRateLimitError' else '。')
        return period + '已确认：' + failure_label(signature) + boundary
    if failures:
        reasons = list(dict.fromkeys(human_reason(a.get('reason')) or '具体失败原因未留存' for a in failures))
        return '已确认采集未成功：' + '；'.join(reasons)
    if group['status'] == 'recovered':
        return human_reason(group['cause'])
    if group['kind'] in {'compatibility', 'protection'}:
        return '待核验：' + human_reason(group['cause'])
    if group['kind'] == 'history':
        return human_reason(group['cause'])
    if group['kind'] == 'inspection':
        return human_reason(group['cause'])
    if group['kind'] == 'freshness' and group['attempts'] and all(a.get('status') == 'complete' for a in group['attempts']):
        return period + '请求已完成，但返回数据尚未追上；具体发布时间未确认。'
    if group['kind'] == 'freshness' and group['checks'] and all(c.get('status') == 'unknown' for c in group['checks']):
        return period + '发布依据尚待核实，不能据此断言供应商迟到。'
    return '尚未确认：' + human_reason(group['cause'])


def _handling(group):
    from .inspection_failure import failure_from_checks
    from .issue_explanations import implementation_files
    if implementation_files(group['checks']):
        return '已定位到具体变更文件，当前保持版本保护。' + group['next_step']
    if (failure_from_checks(group['checks']) or any(c.get('rule') == 'resume_verification' or
            isinstance(c.get('actual'), dict) and c['actual'].get('display_review_failure') for c in group['checks'])):
        return group['next_step']
    progress = next((c.get('actual') for c in group['checks'] if c.get('rule') == 'inspection_status'), None)
    if progress:
        from .issue_explanations import human_reason
        last = progress.get('last_success_at')
        return (('最后完整检查：' + human_reason(last) + '。') if last else '暂无可确认的完整检查记录。') + group['next_step']
    attempts = group['attempts']
    # A collection record is not necessarily a repair, and a deferred record
    # is not a network request. Never infer an LLM invocation from its budget.
    executed = [a for a in attempts if a.get('status') != 'deferred']
    count = sum(a['attempts'] for a in executed if isinstance(a.get('attempts'), int))
    counts = [a['attempts'] for a in executed if isinstance(a.get('attempts'), int)]
    if len(executed) > 1 and len(counts) == len(executed):
        first = ('本批' + str(len(executed)) + '项各尝试采集' + str(counts[0]) + '次。' if len(set(counts)) == 1 else
                 '本批各项分别尝试采集' + '、'.join(str(n) for n in counts) + '次，逐项记录见明细。')
    elif count:
        first = '本批尝试采集' + str(count) + '次。'
    elif executed and any(a.get('attempts') is None for a in executed):
        first = '已执行采集，尝试次数未留存。'
    elif attempts:
        first = '本轮未实际请求；当前为冷却、排队或已有数据复核。'
    else:
        first = '暂无可绑定的采集执行记录。'
    handling = group.get('handling', [])
    repair = next((v for v in reversed(handling) if v.startswith('修复结果')), '')
    suggestion = next((v for v in reversed(handling) if v.startswith('后续建议')), '')
    next_step = group['next_step']
    if '剩余预算' in next_step:
        next_step = '有剩余重试次数时再补取，复核前保留原值和日期。'
    elif next_step == '保留待核验项，等待后续复核。':
        next_step = '等待后续复核。'
    diagnosis = next((v for v in reversed(handling) if v.startswith('LLM诊断：') and '未形成完整诊断' not in v), '')
    notes = [first, diagnosis, repair,
             group.get('handling_gap', ''), suggestion, next_step]
    return name_assets(' '.join(dict.fromkeys(n for n in notes if n)))


def present_group(group):
    """The sole narrative schema, shared by both channels."""
    from .asset_catalog import DATASETS
    from .incident_facts import SCORE_RULES
    from .issue_explanations import dataset_name, source_name
    if group.get('grouping', {}).get('basis') == 'same_inspection':
        source = '本地数据检查'
    elif group['kind'] in {'inspection', 'calculation'}:
        score_check = any(c.get('rule') in SCORE_RULES or c.get('rule') == 'score_quality_v2' for c in group['checks'])
        source = '本地量化评分核验' if score_check else '本地数据检查'
    elif group['source'] in {'yfinance', 'yahoo'}:
        source = 'Yahoo Finance'
    else:
        source = source_name(group['source'])
    datasets = list(dict.fromkeys('日行情' if k.startswith('price:') else DATASETS.get(k, {}).get('label') or dataset_name(k) for k in group['datasets'] if k))
    contracts = [DATASETS.get(k, {}) for k in group['datasets']]
    if contracts and all(c.get('group') == 'valuation' for c in contracts) and len({c.get('subject') for c in contracts}) == 1:
        datasets = [contracts[0]['subject_name'] + ' ' + '、'.join(dict.fromkeys(c['label'] for c in contracts))]
    source += (' · ' + '、'.join(datasets)) if (datasets and group['kind'] not in {'inspection', 'calculation'}
                                             and group.get('grouping', {}).get('basis') != 'implementation_change') else ''
    impact, features = _impact(group)
    dependent = {d['symbol'] for d in group['dependencies']}
    assets = sorted(group['assets'], key=lambda s: (s not in group['blocking'], s not in dependent, s))
    if group.get('unchanged') and not group['blocking']:
        impact = '已知问题持续中，无新变化。' + impact
    from .alert_policy import SCOPES, concrete_title, policy_for
    policy = policy_for(group)
    executed = [a for a in group['attempts'] if a.get('status') != 'deferred']
    count = sum(a.get('attempts', 0) or 0 for a in executed)
    handled = ('已执行采集' + str(count) + '次，结果尚未恢复。' if count else
               '已执行采集，次数未留存；结果尚未恢复。' if executed else
               '本轮未实际请求，处于冷却或等待计划重试。' if group['attempts'] else
               '尚无可绑定的采集或数据修复记录。')
    repair = [h for h in group.get('handling', []) if h.startswith('修复结果')]
    if repair:
        handled = '；'.join(repair)
    from .inspection_failure import failure_from_checks
    if failure_from_checks(group['checks']):
        handled = '已记录具体失败步骤及错误证据；尚未确认数据修复完成。'
    if group.get('grouping', {}).get('basis') == 'implementation_change' or group.get('program_review_pending'):
        handled = '已暂时停用本期量化评分，保留原有分数与记录。'
    next_step = group['next_step']
    if group.get('grouping', {}).get('basis') == 'implementation_change' or group.get('program_review_pending'):
        next_step = '核对更新前后的历史分数和最新一期分数；确认结果一致或完成必要修复后恢复。'
    if next_step.startswith('由既有流程在剩余预算内'):
        next_step = ('按原采集计划补取量化评分所需数据，校验合格后重新计算本期量化评分。' if policy['scope'] == 'score' else
                     '按原采集计划复查来源数据，更新并校验通过后替换页面旧值。')
    fields = [('影响', impact), ('原因', name_assets(_cause(group))),
              ('已处理', name_assets(handled)), ('下一步', name_assets(next_step))]
    return {'title': concrete_title(group), 'source': name_assets(source), 'features': features, 'fields': fields,
            'assets': '、'.join(asset_label(s) for s in assets) or '本批数据检查',
            'label': SCOPES.get(policy['scope'], '后台处理')}


def _repair(group, report_id, historical):
    if (historical or not report_id or group.get('quant_review_fields') or group['status'] == 'recovered'
            or group['kind'] in {'compatibility', 'protection'}):
        return ''
    eligible = [m for m in group['members'] if set(m.get('repair_keys', [])) & set(group['datasets'])]
    ids = sorted({m['incident_id'] for m in eligible or group['members'] if m.get('repair_keys')})
    return ''.join('<button type="button" class="subtle-button" data-quality-action="repair" data-incident="' +
                   e(identity) + '" data-report="' + e(report_id) + '">安全补取</button>' for identity in ids)


def _score_review_details(group):
    if proof := group.get('cutoff_receipts'):
        body = '<p>采用理杏仁的中证800总市值加权市净率（000906 / pb.mcw），每次复算覆盖 1,260 个交易日。以下为截止前的自然班次。</p>'
        for receipt in proof['arrivals']:
            body += ('<p>' + beijing_time(receipt.get('received_at',receipt['at']))
                     + '，观察日 ' + e(receipt.get('observation_date','')) + '，市净率 '
                     + e(receipt.get('pb','')) + ' 倍，候选计算值 ' + e(format(receipt['value'],'.8f'))
                     + '。原件 <code>' + e(receipt['capture_id']) + '</code></p>')
        latest = (group.get('admission') or {}).get('checked_at')
        if latest and datetime.fromisoformat(latest)>datetime.fromisoformat(proof['cutoff']):
            body += '<p>' + beijing_time(latest) + ' 又执行了一次重试，结果归入截止后的处理记录。</p>'
    elif fields := group.get('quant_review_fields'):
        labels = {'market800_pb': '中证800市净率', 'pb_cycle': '估值周期指标'}
        admission = group['admission']
        body = ('<p>新的量化评分需要一段完整的历史市净率。' + e('、'.join(labels[k] for k in fields)) +
                '尚未通过核验。要先核清这段历史数据，再检查后续交易日能否准时收到。重复补取一次不能恢复评分。</p>')
        if admission.get('checked_at'):
            body += '<p>本期评分核验时间 ' + beijing_time(admission['checked_at']) + '。</p>'
        for repair in group.get('dated_repairs', ()):
            result = ('补取中断。' if repair['state'] == 'interrupted' else
                      '补取通过当次复核。' if repair['outcome'] == 'verified' else '补取未确认恢复。')
            report = repair.get('requested_report_id')
            body += ('<p>历史补取记录 · ' + beijing_time(repair['finished_at']) + '，' + result +
                     (' <a href="/?tab=data&amp;report=' + e(report) + '">查看当时的检查</a>' if report else '') + '</p>')
    elif 'rate_receipts' in group:
        receipts = group['rate_receipts']
        latest, earlier = receipts['latest'], receipts['at_cutoff']
        body = ''
        if latest:
            body += ('<p>美国财政部10年期实际利率，最近收件为美国 ' + e(latest['date']) + ' 的 ' +
                     e(format(latest['percent'], '.2f')) + '%，' + beijing_time(latest['received']) +
                     ' 收到，收件编号 ' + e(latest['publication_id']) + '。</p>')
        else:
            body += '<p>截至这次检查，最新一笔收件尚未通过美国财政部原件核验。</p>'
        if earlier and (not latest or earlier['publication_id'] != latest['publication_id']):
            body += ('<p>截至 ' + beijing_time(receipts['cutoff']) + '，当时已收到的是美国 ' + e(earlier['date']) +
                     ' 的 ' + e(format(earlier['percent'], '.2f')) + '%，收件编号 ' + e(earlier['publication_id']) + '。</p>')
        body += '<p>黄金AI评分还需核对美国债市休市、A股开市的交易日，看北京时间18:00前实际收到并保存了哪一期利率。通过这项核验后才能批准评分使用。</p>'
    else:
        return ''
    return '<details class="current-problem-fields"><summary>报警条件与处理记录</summary>' + body + '</details>'


def _details(group, report_id, historical):
    if group.get('details_url'):
        from .presentation import lazy_details
        return lazy_details(group['details_url'], '报警条件与处理记录', '', 'current-problem-fields')
    if reviewed := _score_review_details(group):
        return reviewed
    if notice := group.get('source_notice'):
        from .issue_explanations import dataset_name
        stages = {'observed': '首次拒绝请求，回执未说明是否到期', 'brief': '超过允许延迟，复查仍缺',
                  'persistent': '连续两期超过期限且均已复查', 'action': '接口权限需处理',
                  'partial': '本项已补齐，其他指标仍缺', 'recovered': '全部指标已补齐'}
        details = []
        for event in notice['transitions']:
            description = stages[event['stage']]
            if event.get('http_status'):
                description += f" · HTTP {event['http_status']}"
            if event.get('provider_reason') == 'expired':
                description += ' · 供应商确认该接口已到期'
            elif event.get('provider_reason') == 'entitlement':
                description += ' · 供应商确认现有权限不含该接口'
            details.append(f"{beijing_time(event['at'], markup=False)} · {dataset_name(event['dataset'])} · {description} · {event['run_id']}")
        for dataset, receipt in notice['failure_evidence'].items():
            reason = {'expired': '接口已到期', 'entitlement': '接口权限范围不足'}.get(receipt.get('provider_reason'), '回执未细分原因')
            code = (f"HTTP {receipt['http_status']} · " if receipt.get('http_status') else '') + (f"业务码 {receipt['provider_code']} · " if receipt.get('provider_code') is not None else '')
            details.append(f"{beijing_time(receipt['at'], markup=False)} · {dataset_name(dataset)} · {code}{reason} · {receipt['run_id']}")
        for dataset, proof in notice['recovery_evidence'].items():
            if proof.get('complete'):
                details.append(f"{beijing_time(proof['at'], markup=False)} · {dataset_name(dataset)} · 观察日期 {proof['date']} · 正式发布 {proof['publication_id']}")
        for event in notice['ai_evidence']:
            rows = '、'.join(f"{dataset_name(k)}（{v['date']}，{v['value']:.4f}）" for k,v in event['fields'].items())
            details.append(f"{event['session']} {event['symbol']} AI 快照 · {rows}")
        return ('<details class="current-problem-fields"><summary>报警条件与处理记录</summary><ul>' +
                ''.join('<li>'+e(text)+'</li>' for text in details)+'</ul></details>')
    from .alert_policy import source_failures
    rules = ''.join('<li>' + _rule(t) + '</li>' for t in group['thresholds'])
    logs = [*[_attempt(a) for a in group['attempts']],
            *[_failure_facts(a['source_failure']) for a in group['attempts'] if a.get('source_failure')],
            *[_failure_facts(r) for r in source_failures(group)],
            *group.get('handling', []), *group.get('processing_details', []),
            *[n['summary'] for n in _batch_notes([group])], group.get('handling_gap', '')]
    for check in group['checks']:
        if check.get('rule') == 'ai_input_qualification' and not check['actual'].get('in_daily_history'):
            logs.extend([beijing_time(check['checked_at'], markup=False) + ' · 必需输入未通过，模型调用 0 次。',
                         '冻结资格回执 ' + check['actual']['receipt']])
    if group['grouping'].get('basis') == 'shared_pb_publication':
        proof = group['grouping']
        logs.extend([f"两项检查使用同一份富途市净率原件，发布编号 {proof['publication_id']}。",
                     '市净率原件指纹 ' + proof['payload_sha256'],
                     '巡检快照指纹 ' + proof['inspection_snapshot_sha256']])
    from .issue_explanations import implementation_files
    if implementation_files(group['checks']):
        logs.append('程序变更检查：' + group['cause'])
    records = ''.join('<li>' + e(name_assets(v)) + '</li>' for v in dict.fromkeys(logs))
    timeline = ''.join('<li><span class="event-time">' + beijing_time(v.get('at')) +
                       '</span><span>' + e(v.get('message')) + '<small>' + e(v.get('dataset')) +
                       ' · 目标 ' + e(v.get('target')) + '</small></span></li>' for v in group['timeline'])
    return ('<details class="current-problem-fields"><summary>报警条件与处理记录</summary>' +
            ('<ul>' + rules + '</ul>' if rules else '<p class="muted">本项按检查完成情况判定，不按过期天数判断。</p>') +
            '<p class="muted">来源发布时间、展示时效和模型采用上限分别判断。</p>' +
            ('<ol class="problem-handling-records">' + records + '</ol>' if records else '') +
            ('<ol class="source-problem-timeline">' + timeline + '</ol>' if timeline else '') +
            _repair(group, report_id, historical) + '</details>')


def _batch_notes(groups, *, include_agent=True):
    return list({n['id']: n for g in groups for n in
                 ((g.get('agent_notes') if include_agent else None) or g.get('batch_notes', []))}.values())


def _score_context(group, report_id=None, historical=False):
    title = asset_label(group['score_symbol']) + ' · 当期评分暂停'
    facts = ''.join('<li>' + e(c.get('rule')) + ' · ' + e(c.get('target')) + ' · ' + e(c.get('status')) + '</li>'
                    for c in group['checks'])
    facts += ''.join('<li>' + e(_failure_facts(r['source_failure'])) + '</li>'
                     for r in group.get('admission', {}).get('reasons', []) if r.get('source_failure'))
    return ('<div class="problem-score-context"><strong>' + e(title) + '</strong><p>' +
            e(group['cause']) + '；保留上一有效评分，未作为当期结果。</p>' +
            '<details><summary>评分暂停与核验记录</summary><ul>' + facts + '</ul>' + _repair(group, report_id, historical) + '</details></div>')


def _first_seen(value, now=None):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    if not value:
        return ''
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ''
    if stamp.tzinfo is None:
        return ''
    zone = ZoneInfo('Asia/Shanghai')
    local = stamp.astimezone(zone)
    reference = now.astimezone(zone).date() if now and now.tzinfo else None
    if local.date() == reference:
        day = '今天'
    elif reference and local.date() == reference - timedelta(days=1):
        day = '昨天'
    else:
        year = '' if reference and local.year == reference.year else f'{local.year} 年 '
        day = f'{year}{local.month} 月 {local.day} 日'
    return f'<time datetime="{e(value)}">{day} {local:%H:%M} 首次发现</time>'


def render_groups(groups, *, report_id=None, historical=False, now=None):
    from .alert_policy import SCOPES, incident_anchor, visible_groups
    from .incident_facts import NAMES
    from .issue_explanations import source_name

    rows = []
    for group in visible_groups(groups):
        facts = group['incident']
        assets = facts['assets']
        subject = (NAMES.get(assets[0], assets[0]) if len(assets) == 1 else
                   f'{len(assets)} 只标的' if assets else '')
        title = ' · '.join(filter(None, [subject, facts['title']]))
        badges = ''.join(f'<span class="incident-label">{label}</span>'
                         for key, label in SCOPES.items() if key in facts['scopes'])
        if not badges and facts['pending']:
            badges = '<span class="incident-label pending">影响待核</span>'
        source = group.get('root_cause', {}).get('source') or group.get('source')
        # Source identities coming from old reports may be free-form diagnostics.
        source = source_name(source) if source in {'yfinance', 'yahoo', 'yahoo-chart', 'fred', 'futu', 'lixinger', 'tushare'} else ''
        meta = ' · '.join(filter(None, [e(source), _first_seen(facts['first_seen'], now)]))
        action = '<p>' + e(facts['action']) + '</p>' if facts['action'] else ''
        if facts.get('action_id') == 'futu_authorize':
            action += '<p><code>.venv/bin/python scripts/run_qqqm.py futu-authorize</code></p>'
        rows.append(
            '<article class="source-problem" id="' + e(incident_anchor(group)) +
            '" data-issue-group="' + e(group.get('stable_id', group['id'])) + '">'
            '<details class="incident-evidence"><summary>'
            '<span class="source-problem-heading"><strong>' + e(title) + '</strong>' + badges + '</span>'
            '<span class="source-problem-impact">' + e(facts['summary']) + '</span>' +
            ('<small class="source-problem-source">' + meta + '</small>' if meta else '') +
            '</summary>' + action + _details(group, report_id, historical) + '</details></article>')
    return ('<details class="recent-source-problems" open><summary><span class="recent-problems-heading">'
            '<strong>近期数据问题</strong></span><span class="recent-problems-count">' +
            (str(len(rows)) + ' 个问题' if rows else '暂无待处理问题') + '</span></summary>' +
            ''.join(rows) + '</details>')


def push_groups(groups, *, exception=False):
    from .alert_policy import SCOPES, incident_anchor, visible_groups
    groups = visible_groups(groups, exception=exception)
    content = ''
    for scope, label in SCOPES.items():
        items = [g for g in groups if g['alert']['scope'] == scope]
        if not items:
            continue
        content += '<h3 style="margin:18px 0 10px;font-size:18px;">' + label + ' · ' + str(len(items)) + '项</h3>'
        for group in items:
            view = present_group(group)
            body = '<strong style="font-size:17px;">' + e(view['title']) + '</strong><p style="color:#61717b;">' + e(view['assets']) + ' · ' + e(view['source']) + '</p>'
            fields = view['fields'] if scope == 'score' else view['fields'][:3]
            for field, text in fields:
                body += '<p style="margin:0 0 10px;"><span style="color:#61717b;">' + field + '　</span>' + e(text) + '</p>'
            if scope == 'score':
                body += ''.join('<p style="color:#61717b;">' + e(f) + '</p>' for f in view['features'])
            body += '<a href="http://127.0.0.1:8767/?tab=data&amp;incident=' + e(incident_anchor(group)) + '#' + e(incident_anchor(group)) + '">查看事件详情（运行电脑打开） →</a>'
            content += '<div style="margin:0 0 14px;padding:18px;background:#fff;border:1px solid #e2e8eb;border-radius:11px;">' + body + '</div>'
    return content

"""Compact data-health summary, evidence disclosures and immutable report links."""

import hashlib
import json
import re
from html import escape
from typing import Any

from .asset_catalog import ASSETS, DATASETS
from .quality_dimensions import DIMENSIONS, dimension
from .time_presentation import beijing_time

LABELS = {'pass': '已核验', 'action': '需处理', 'unknown': '依据未覆盖', 'wait': '等待发布', 'limit': '依据/覆盖限制',
          'new': '新增', 'worsened': '加重', 'persistent': '持续', 'recovered': '已恢复'}
STATES = {'complete': '完成', 'partial': '部分完成', 'failed': '失败', 'current': '在检查时限内',
          'overdue': '已超期', 'issues': '存在问题', 'unverified': '待核验', 'limited': '有已知限制', 'clear': '已核验范围正常'}


def _name(symbol):
    return next((a.get('display_name', symbol) for a in ASSETS if a['symbol'] == symbol), symbol)


def _e(value):
    return escape(str(value))


def _detail(check):
    contract = DATASETS.get(check['dataset'], {})
    dataset = contract.get('label') or (_name(check['dataset'][6:]) + '行情' if check['dataset'].startswith('price:') else check['dataset'])
    field = {'source_available_at': '来源可用时刻', 'source_version': '来源版本', 'collected_at': '实际取得时刻',
             'observation_date': '原始观察日', 'history': '同源历史', 'coverage': '历史覆盖', 'kind': '数据类型',
             'unit': '单位', 'currency': '币种', 'symbol': '标的代码', 'subject': '数据对象', 'score': '量化评分',
             'originals_accounts': '原始记录与账户', 'dataset': '数据集', 'close': '原始收盘价', 'adj_close': '前复权行情'}.get(check['field'], check['field'])
    if check['field'] == 'value':
        field = '历史数值/缺值' if check['rule'].startswith('finite_values') else '当前点位'
    actual = check['actual']
    actual_date = None
    if isinstance(actual, str) and re.match(r'^\d{4}-\d{2}-\d{2}', actual):
        actual_date = actual
    elif isinstance(actual, dict):
        actual_date = actual.get('date') or actual.get('end')
    elif isinstance(actual, list) and actual and all(isinstance(d, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', d) for d in actual):
        actual_date = '、'.join(actual[:2]) + ('等' if len(actual) > 2 else '')
    expected = check['expected']
    expected_date = expected if isinstance(expected, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', expected) else check['target'] if re.fullmatch(r'\d{4}-\d{2}-\d{2}', check['target']) else '依据待核验'
    return f'''<details class="quality-item" data-quality-status="{_e(check['status'])}"><summary>
<span><strong>{_e(dataset)} · {_e(field)}</strong><span class="quality-state">{_e(check.get('disposition_label', LABELS[check['status']]))} · {LABELS.get(check.get('lifecycle'), '')}</span></span>
<span>实际 {_e(actual_date or '未知/见详情')} / 应有 {_e(expected_date)} · {_e(check['impact'])}</span></summary><dl><dt>规则 / 目标期</dt><dd>{_e(check['rule'])} / {_e(check['target'])}</dd>
<dt>质检维度</dt><dd>{_e(DIMENSIONS[check.get('dimension', dimension(check['rule']))])}</dd>
<dt>实测</dt><dd><pre>{_e(json.dumps(check['actual'], ensure_ascii=False, indent=2))}</pre></dd>
<dt>应有</dt><dd><pre>{_e(json.dumps(check['expected'], ensure_ascii=False, indent=2))}</pre></dd>
<dt>资产 / 来源</dt><dd>{_e('、'.join(check['assets']))} / {_e(check.get('source') or '未取得')}</dd>
<dt>证据</dt><dd>{_e(check.get('evidence') or '绑定本报告快照及字段核验记录')} · 问题 {_e(check['issue_id'])}</dd></dl></details>'''


def _root(check):
    key, rule = check['dataset'], check['rule']
    name = DATASETS.get(key, {}).get('label') or (_name(key[6:]) + '行情' if key.startswith('price:') else 'QQQM模型输入' if key == 'model' else key)
    if check['field'] == 'source_available_at':
        return 'publication-time', '精确发布时间未提供', '来源未声明历史首次可用时刻；取得时间和版本更新时间分别保留。'
    if check['status'] == 'wait':
        return 'scheduled-release', '等待来源正常发布', '已核对来源发布节奏。当前原始日期保持不变，未将等待当成数据追上。'
    actual = check.get('actual') or {}
    if rule == 'source_reread' and isinstance(actual, dict):
        if actual.get('precision_drift_count') and not actual.get('changed_dates') and not actual.get('missing_dates'):
            return 'precision:' + key, name + ' · 复权精度差异', '低于披露的数值容差；原始行情、量化评分和账户没有改写。'
        if actual.get('rolled_out_dates') and not actual.get('changed_dates') and not actual.get('missing_dates'):
            return 'rolling:' + key, name + ' · 来源窗口滚动', '旧记录仍保留；供应商当前窗口之外的前缀不当作内部丢数。'
        return 'revision:' + key, name + ' · 同源修订核对', '对照绑定快照及本次真实复取，区分精度、窗口变化和实际修订。'
    if rule.startswith(('finite_values', 'history')) or check['field'] == 'coverage':
        return 'history:' + key, name + ' · 历史覆盖与缺值', '历史缺口与当期可用性分别判断；未核验的休市原因保持待核验。'
    if rule in {'raw_catchup', 'display_eligibility'}:
        return 'freshness:' + key, name + ' · 更新进度', '同一来源的原始日期与展示资格合并排查，全部规则项仍可展开。'
    if check.get('status') == 'limit':
        return 'known-limits', '历史与独立核验边界', '短历史、缺少独立互校源及历史PIT限制持续保留。'
    return key + ':' + rule, name + ' · 字段核验', check.get('impact', '逐字段保留核验依据')


def _runtime_note(runtime):
    runtime_note = {'complete': '运行已完成', 'degraded': '运行有缺口', 'running': '运行中',
                    'interrupted': '运行中断', 'overdue': '运行超期', 'unverified': '运行待核验'}.get(runtime.get('status'), '运行待核验')
    if runtime.get('health_status') == 'abnormal':
        runtime_note = '后台异常' if runtime.get('status') == 'abnormal' else '后台异常 · ' + runtime_note
    elif runtime.get('health_status') == 'degraded':
        runtime_note = '后台降级'
    elif runtime.get('health_status') == 'normal':
        runtime_note = '后台正常' + (' · 运行中' if runtime.get('status') == 'running' else '')
    return runtime_note


def render_quality(quality, runtime):
    report = quality.get('latest')
    runtime_note = _runtime_note(runtime)
    if not report:
        return '<section class="quality-overview"><h3>数据巡检</h3><p>尚未取得巡检报告。</p></section>'
    from .history_dispositions import project_report
    historical = project_report(report)
    checks = historical['checks']
    counts = {**report['counts'], 'action': historical['action']}
    registered_note = f"历史已登记{len(historical['inactive_keys'])}项"
    dispositions = {d['key']: d for d in historical['registered']}
    registered_blocks = ''.join(_detail({**c, 'disposition_label': '历史已登记',
        'evidence': {'original': c.get('evidence'), 'disposition': dispositions[c['key']]}})
        for c in report['checks'] if c['key'] in historical['inactive_keys'])
    in_time = quality.get('status') == 'current' and quality.get('deep_status') == 'complete'
    audit_note = ('日常检查与深度巡检均已完成' if in_time else '日常检查结果已过期' if quality.get('status') == 'overdue'
                  else {'partial': '深度巡检有项目未完成', 'failed': '深度巡检执行失败', 'overdue': '深度巡检已超期'}.get(quality.get('deep_status'), '深度巡检尚无完成记录'))
    pending = [c for c in checks if c['status'] in {'action', 'unknown', 'wait'}]
    def groups(items):
        grouped: dict[str, dict[str, Any]] = {}
        for check in items:
            key, title, reason = _root(check)
            group = grouped.setdefault(key, {'title': title, 'reason': reason, 'checks': []})
            group['checks'].append(check)
        return grouped
    roots = groups(pending)
    def root_id(key):
        return 'quality-root-' + hashlib.sha256(key.encode()).hexdigest()[:12]
    root_blocks = ''
    for key, group in sorted(roots.items(), key=lambda pair: (min({'action': 0, 'unknown': 1, 'wait': 2}[c['status']] for c in pair[1]['checks']), pair[0])):
        items = group['checks']
        state = min((c['status'] for c in items), key=lambda v: {'action': 0, 'unknown': 1, 'wait': 2}[v])
        assets = list(dict.fromkeys(_name(a) for c in items for a in c['assets']))
        root_blocks += f'<details class="quality-root" id="{root_id(key)}"><summary><span><strong>{_e(group["title"])}</strong><small>{_e("、".join(assets))}</small></span><span class="quality-pill {state}">{LABELS[state]} · {len(items)}项</span></summary><p class="quality-reason">{_e(group["reason"])}</p>{"".join(_detail(c) for c in items)}</details>'
    asset_summary, asset_groups = [], []
    for symbol in dict.fromkeys(s for c in checks for s in c['assets']):
        affected = [c for c in pending if symbol in c['assets']]
        keys = list(dict.fromkeys(_root(c)[0] for c in affected))
        asset_summary.append(f'<a href="#quality-{_e(symbol)}"><span>{_e(_name(symbol))}</span><b>{len(keys)}类</b></a>')
        links = ''.join(f'<a href="#{root_id(k)}">{_e(roots[k]["title"])} →</a>' for k in keys)
        asset_groups.append(f'<details class="quality-asset" id="quality-{_e(symbol)}"><summary>{_e(_name(symbol))} · {len(affected)}项核验记录</summary><div class="quality-root-links">{links or "无当前待处理字段。"}</div></details>')
    limit_blocks = ''.join(f'<details class="quality-root"><summary><strong>{_e(g["title"])}</strong><span>{len(g["checks"])}项</span></summary>{"".join(_detail(c) for c in g["checks"])}</details>' for g in groups([c for c in checks if c['status'] == 'limit']).values())
    recovered = [c for c in checks if c.get('lifecycle') == 'recovered']
    history = ''.join(f'<li><a href="/?tab=data&amp;report={_e(r["run_id"])}">{_e(r["target"])} · {"日常检查" if r["mode"] == "light" else "深度巡检"}</a><span>{STATES.get(r["conclusion"], _e(r["conclusion"]))}</span></li>' for r in quality['history'])
    receipts = ''.join(f'<li><span>报告 {_e(r["run_id"])}</span><small>服务{_e((r.get("receipt") or {}).get("acceptance", "未提交"))} · 渠道{_e((r.get("receipt") or {}).get("channel_status", "未知"))} · 用户收到：{"已确认" if (r.get("receipt") or {}).get("human_receipt") == "confirmed" else "未核验"} · 尝试{r["attempts"]}/3</small></li>' for r in quality['notifications'])
    receipts += ''.join(f'<li><span>量化评分 {_e(r["event"]["date"])} · {_e(r["event"]["score"])}分</span><small>服务{_e((r.get("receipt") or {}).get("acceptance", "未提交"))} · 状态{_e(r["status"])} · 尝试{r["attempts"]}/3</small></li>' for r in quality.get('score_notifications', []))
    market = quality.get('market_notifications', {})
    if market.get('runtime', {}).get('error'):
        receipts += f'<li>自动简报最近一轮未完成：{_e(market["runtime"]["error"])}；旧即时推送保持停用。</li>'
    for batch in market.get('batches', []):
        diagnosis = batch.get('diagnosis') or {}
        label = {'US': '美股', 'CN': 'A股'}.get(batch['market'], batch['market'])
        receipts += f'<li><span>{label}评估 {_e(batch["session"])} · {_e(batch["phase"])} · 诊断{batch["rounds"]}/2轮</span><small>{_e(diagnosis.get("summary", "按程序检查结果处理"))}</small></li>'
        for item in batch.get('diagnosis_history', []):
            from .notification_diagnosis import stage_label
            runtime = '已完成' if item['status'] == 'completed' else '未完成'
            detail = item.get('error') or item.get('reason') or item.get('stage') or '详细原因未记录'
            receipts += f'<li><span>第{item["round"]}轮诊断 · {runtime} · {_e(stage_label(item.get("stage")))}</span><small>{_e(detail)}</small></li>'
    for message in market.get('messages', []):
        from .notification_receipts import receipt_view
        delivery = message.get('delivery') or receipt_view(message['status'], message.get('receipt'), message['attempts'])
        kind = message.get('payload', {}).get('kind')
        label, limit = {'exception': ('数据异常提醒', 3), 'score_supplement': ('评分补报', 1)}.get(kind, ('市场简报', 3))
        title = message.get('payload', {}).get('title') or label
        receipts += f'<li><span>{_e(title)} {_e(message["day"])}</span><small>{_e(delivery["summary"])} · 尝试{message["attempts"]}/{limit}</small></li>'
    dimensions = ''
    for key, label in DIMENSIONS.items():
        items = [c for c in checks if c.get('dimension', dimension(c['rule'])) == key]
        covered = sum(c.get('evaluated_in_run', True) for c in items)
        problems = sum(c['status'] == 'action' for c in items)
        fields = ''.join(f'<li>{_e(DATASETS.get(c["dataset"], {}).get("label") or c["dataset"])} · {_e(c["field"])}：{LABELS[c["status"]]} · {_e(c["target"])}{"（沿用，未在本次重检）" if not c.get("evaluated_in_run", True) else ""}</li>' for c in items)
        # Full field evidence stays in the immutable report and existing root
        # disclosures; do not duplicate every large raw value in this overview.
        dimensions += f'<details class="quality-section"><summary><span>{label}</span><small>本次核验依据</small></summary><p>本次执行{covered}项，需处理{problems}项；沿用及历史限制另有标记。</p><ul style="overflow-wrap:anywhere">{fields}</ul><a href="/api/quality?run_id={_e(report["run_id"])}">查看绑定报告的完整字段证据 →</a></details>'
    return f'''<section class="quality-overview"><header class="quality-heading"><div><span class="eyebrow">DATA HEALTH</span><h3>数据巡检</h3></div><span class="quality-runtime {'needs-check' if not in_time else ''}">{runtime_note} · {audit_note}</span></header>
{'' if in_time else '<p class="quality-reason">以下为最近保存报告，巡检超期或尚未完整完成，不表示当前数据已核验。</p>'}
<div class="quality-counts"><div class="quality-stat action"><span>需处理</span><strong>{counts['action']}<small>项</small></strong></div><div class="quality-stat wait"><span>正常等待</span><strong>{counts['wait']}<small>项</small></strong></div><div class="quality-stat unknown"><span>依据未覆盖</span><strong>{counts['unknown']}<small>项</small></strong></div></div>
<p class="quality-coverage">已核验 {report['coverage']['checked']}/{report['coverage']['planned']} 项 · 通过 {counts['pass']} 项 · {STATES.get(report['execution_status'], '待核验')}<span>最近深度巡检 {beijing_time(quality.get('last_deep_at'))}</span></p>
<p class="quality-reason">以下是完整核验档案，不是人工待办清单。日常更新结论与需处理问题以上方总览为准；历史依据缺口不代表今日数据异常。</p>
<details class="quality-section quality-problems" {'open' if counts['action'] else ''}><summary><span>按根因排查</span><small>{len(roots)}类 · {len(pending)}项规则记录</small></summary>{root_blocks or '<p>已核验范围无待处理字段。</p>'}</details>
<details class="quality-section quality-by-asset"><summary><span>按资产查看</span><small>共享问题只保留一份字段证据</small></summary>{''.join(asset_groups)}</details>
<details class="quality-section"><summary><span>已知限制</span><small>{counts['limit']}项 · {registered_note}</small></summary><p>已登记历史原始记录未恢复；责任、具体日期及证据按当前处理登记保留，原报告判定不变。</p>{registered_blocks}{limit_blocks}</details>
<details class="quality-section"><summary><span>五维质检依据</span><small>时效 · 完整 · 准确 · 一致 · 保护</small></summary>{dimensions}</details>
<details class="quality-section"><summary><span>本次恢复记录</span><small>{len(recovered)}项</small></summary>{''.join(_detail(c) for c in recovered) or '<p>本次没有经复核的数据恢复事件。</p>'}</details>
<details class="quality-section"><summary><span>报告与通知</span><small>快照、版本、回执及历史</small></summary><dl class="quality-report-meta"><dt>报告</dt><dd>{_e(report['run_id'])}</dd><dt>目标期</dt><dd>{_e(report['target'])}</dd><dt>快照 SHA-256</dt><dd>{_e(report['snapshot_sha256'])}</dd><dt>实现 / 模型</dt><dd>{_e(report['code_sha256'])} / {_e(report['model_definition_id'])}</dd><dt>真实外部复核</dt><dd>{report['coverage']['external_checked']}/{report['coverage']['external_planned']}</dd><dt>最近日常检查</dt><dd>{beijing_time(quality.get('last_light_at'))}</dd></dl><a href="/api/quality?run_id={_e(report['run_id'])}">查看全部字段与原始核验记录 →</a><ul class="quality-log">{receipts or '<li>尚无通知回执。</li>'}</ul><p class="muted">服务接受、渠道结果和用户收悉分别记录。本机报告链接需在运行电脑打开。</p><ul class="quality-log">{history}</ul></details></section>'''

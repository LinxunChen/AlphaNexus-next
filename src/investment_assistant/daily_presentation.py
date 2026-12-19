"""Quiet daily overview with exceptions only when something needs attention."""
from datetime import datetime
from html import escape

from .time_presentation import beijing_time


def _inspection_details(daily, checked_label, *, historical=False):
    """One existing metadata line; operational detail stays collapsed."""
    state = daily.get('inspection') or {'daily': daily.get('execution_status', 'pending'), 'notes': [daily['reason']] if daily.get('reason') else []}
    labels = {'complete': '已完成', 'running': '检查中', 'pending': '待核验', 'partial': '部分未完成', 'failed': '检查失败'}
    label = labels.get(state['daily'], '待检查')
    deep = state.get('deep')
    open_items = state.get('open_items', [])
    deep_label = {'overdue': '深度巡检超期', 'failed': '深度巡检失败', 'partial': '深度巡检待补齐', 'not_run': '尚无深度巡检记录'}.get(deep or '')
    if deep_label:
        label = ('日常已完成 · ' if state['daily'] == 'complete' else label + ' · ') + deep_label
    elif open_items and state['daily'] == 'complete':
        label += f' · {len(open_items)}项待核'
    pending = state['daily'] != 'complete' or bool(deep_label or open_items)
    notes = ['日常检查：核对最新数据和量化评分计算。' + ('本次已完成。' if state['daily'] == 'complete' else '')] + list(state.get('notes', []))
    if open_items:
        from .issue_explanations import dataset_name
        names = dict.fromkeys('运行恢复记录' if (c['dataset'], c['rule']) == ('runtime', 'resume_verification')
                              else dataset_name(c['dataset']) for c in open_items)
        notes.append('本次报告仍待核验的项目：' + '、'.join(names) + '。')
    if pages := daily.get('tracking_page_checks'):
        from .incident_facts import NAMES
        failed = list(dict.fromkeys(NAMES.get(p['symbol'],p['symbol']) for p in pages if p['unreachable']))
        other = list(dict.fromkeys(NAMES.get(p['symbol'],p['symbol']) for p in pages if not p['unreachable']))
        if failed:
            notes.append(f'检查时有 {len(failed)} 个标的的策略跟踪页面打不开，需复检。涉及'+'、'.join(failed)+'。')
        if other:
            notes.append('、'.join(other)+'的策略跟踪页面未核验完成，需复检。')
    if deep == 'complete':
        notes.append('深度巡检（历史数据比对）：' + ('补检完成' if state.get('followup_count') else '已完成') + '，' + beijing_time(state.get('deep_at'), markup=False) + '。')
    elif deep_label:
        notes.append(deep_label + '；不影响已完成的日常检查结论。')
    if state.get('pending_checks'):
        from .issue_explanations import dataset_name
        pending_names = list(dict.fromkeys(dataset_name(c['dataset']) for c in state['pending_checks']))
        notes.append('尚未完成：' + '、'.join(pending_names) + '。')
    if state.get('unaccounted_external'):
        notes.append(str(state['unaccounted_external']) + '项外部检查缺少可核对的完成记录。')
    notes.append('检查完成表示已执行核验；数据是否可用，以各项结果为准。')
    detail = ''.join('<p>' + escape(note) + '</p>' for note in notes if note)
    running = state.get('running_id') if state['daily'] == 'running' and not historical else None
    watch = ' data-running-inspection="' + escape(running, quote=True) + '"' if running else ''
    prior = '上次核验 ' if running else '最近核验 '
    return ('<details class="inspection-status"' + watch + '><summary class="muted">' + prior + checked_label +
            ' · <span class="inspection-label' + (' pending' if pending else '') + '">' + escape(label) +
            '</span></summary><div class="inspection-explanation">' + detail + '</div></details>')


def render_daily(daily, *, historical=False, recent=(), report=None, now=None, model_monitors=()):
    def e(value):
        return escape(str(value), quote=True)
    state = daily.get('status', 'unchecked')
    display_state = 'issues' if daily.get('data_status') == 'issues' else state
    heading = {'normal': '正常', 'issues': '异常'}.get(display_state, '')
    conclusion = f'<span class="daily-conclusion {e(display_state)}">{heading}</span>' if heading else ''
    checked_label = beijing_time(daily.get('checked_at')) if daily.get('checked_at') else '暂无检查记录'
    now = now or (datetime.fromisoformat(daily['checked_at']) if daily.get('checked_at') else None)
    markets = ''
    for market in daily.get('markets', []):
        name = 'A股' if market['market'] == 'CN' else '美股'
        complete = market.get('completed_session')
        text = ('最近完成 ' + complete if complete else '已检查 ' + market['checked_session']
                if market.get('checked_session') else '目标 ' + (market.get('target') or '待核验') + ' · 待检查')
        markets += f'<div class="daily-market"><strong>{name}</strong><span>{e(text)}</span><small>{e(market.get("note") or "")}</small></div>'
    rows = ''
    evidence_blocks = ''
    for row in reversed(daily.get('calendar', [])):
        values = ''
        for key in ('cn_price', 'cn_indicators', 'us_price', 'us_indicators'):
            cell = row['cells'][key]
            components = cell.get('components', [])
            times = [c.get('completed_at') for c in components if c.get('completed_at')]
            description = cell.get('reason') or '更新记录；' + ('最早取得 '+min(times)+'，最后一个依赖取得 '+max(times) if times else '无当日执行依据，见日期详情')
            status = cell['label']
            if status not in {'正常', '已补齐', '异常', '—'}:
                status = '—' if cell['state'] in {'waiting','not_started'} else '异常'
            label = f'<a href="#update-evidence-{e(row["date"])}" title="{e(description)}">{e(status)}</a>' if components else e(status)
            css = {'正常': 'normal', '已补齐': 'recovered', '异常': 'abnormal', '—': 'neutral'}[status]
            values += f'<td><span class="daily-cell {css}">{label}</span></td>'
        inspection = row.get('inspection', {'label':'—'})
        inspection_mode = {'light': '日常检查', 'deep': '深度巡检'}.get(inspection.get('mode'), '程序检查')
        execution = inspection.get('execution_label', inspection['label'])
        inspection_note = f'{inspection_mode} · {beijing_time(inspection["checked_at"], markup=False)} · {execution}' if inspection.get('checked_at') else '暂无该数据期的检查记录'
        prior_inspection = ''
        if previous := inspection.get('previous_complete'):
            stamp = beijing_time(previous['checked_at'], markup=False)
            market = '、'.join({'US':'美股','CN':'A股'}[m] for m in previous.get('markets', []))
            earlier_mode = {'light':'日常检查', 'deep':'深度巡检'}.get(previous.get('mode'), '程序检查')
            inspection_note = f'{market}{earlier_mode}于 {stamp} 完成，后续{inspection_mode}于 {beijing_time(inspection["checked_at"], markup=False)} ' + ('失败' if inspection['state']=='failed' else '部分未完成')
            prior_inspection = f' · <a href="/?tab=data&amp;report={e(previous["run_id"])}">查看此前完成的检查</a>'
        checked = beijing_time(inspection.get('checked_at'), markup=False)[5:16] if inspection.get('checked_at') else '—'
        inspection_label = f'<a href="/?tab=data&amp;report={e(inspection["run_id"])}" title="{e(inspection_note)}">{e(checked)}</a>' if inspection.get('run_id') else e(checked)
        values += f'<td class="inspection-cell">{inspection_label}</td>'
        rows += f'<tr><th scope="row"><a href="#update-evidence-{e(row["date"])}">{e(row["date"][5:])}</a><span class="sr-only"> · {e(row["date"][:4])}年</span></th>{values}</tr>'
        facts = ''
        labels = {'cn_price':'A股行情','cn_indicators':'A股指标','us_price':'美股行情','us_indicators':'美股指标','score':'QQQM量化评分'}
        for key, label in labels.items():
            from .daily_details import render_details
            cell = row['cells'][key]
            facts += f'<details><summary>{label} · {e(cell["label"])}</summary>{render_details(cell)}</details>'
        summaries = dict.fromkeys(item['summary'] for key in ('research_score_checks', 'dated_score_gaps')
                                  for item in row.get(key, ()))
        for summary in summaries:
            facts += '<p>' + e(summary) + '</p>'
        for page in row.get('tracking_page_checks', []):
            from .incident_facts import NAMES
            result = '策略跟踪页面打不开，需复检。' if page['unreachable'] else '策略跟踪页面未核验完成，需复检。'
            facts += '<p>'+e(NAMES.get(page['symbol'],page['symbol'])+' · '+result)+'</p>'
        reviewed = {(r['report_id'],r['symbol']) for r in row.get('research_score_checks', [])}
        for item in row.get('research_score_findings', []):
            if not item.get('kind') and (item['report_id'],item['symbol']) in reviewed:
                continue
            labels = {'score':'当期量化评分','market800_pb':'评分采用的中证 800 市净率',
                      'factor:pb_cycle':'由市净率算出的估值指标','research_observation':'研究评分记录完整性',
                      'accounts':'模拟账户收盘记录','index_total':'评分采用的全收益指数收盘值'}
            notes = []
            for check in item['checks']:
                result = '检查未通过' if check['status']=='action' and check['evaluated_in_run'] else '待核实'
                if check['rule']=='resume_verification':
                    notes.append(f'<li>运行恢复检查 · {e(check["field"])} · {result}</li>')
                else:
                    notes.append(f'<li>{e(labels.get(check["field"],check["field"]))} · {e(check["target"] or "日期待核实")} · {result}</li>')
            facts += f'<details><summary>{e(item["summary"])}</summary><ul>{"".join(notes)}</ul></details>'
        gold_brief = row.get('gold_brief_gap')
        brief_note = (beijing_time(gold_brief['accepted_at'], markup=False) + ' 发出的简报中缺少黄金AI评分。'
                      if gold_brief else '')
        for item in row.get('ai_input_blocks', []):
            from .incident_facts import NAMES
            name = NAMES.get(item['symbol'], item['symbol'])
            cutoff = beijing_time(item['cutoff'], markup=False)
            note = brief_note if item['symbol'] == '518850' else ''
            facts += (f'<p>{e(name)}当日未生成AI评分。{e(cutoff)} 截止时，{e(item["detail"])}'
                      f'模型调用 0 次。{e(note)}冻结回执 <code>{e(item["receipt"])}</code></p>')
            if note:
                brief_note = ''
        if brief_note:
            facts += f'<p>{e(brief_note)}</p>'
        evidence_blocks += f'<details id="update-evidence-{e(row["date"])}"><summary>{e(row["date"])} · 更新与巡检分开记录</summary>{facts}<p>数据检查：{e(inspection_note)}{prior_inspection}</p></details>'
    check_button = '<a class="subtle-button" href="/?tab=data">返回当前</a>' if historical else '<button type="button" class="subtle-button" data-quality-action="check">立即检查</button>'
    inspection = _inspection_details(daily, checked_label, historical=historical)
    model_html = ''
    for model in model_monitors:
        fields = ''
        for item in model.get('checks', []):
            label = ('采用有效，原值待追平' if item.get('raw_current') is False else '通过') if item['status'] == 'pass' and model['status'] != 'overdue' else '待更新/核验'
            fields += f"<tr><td>{e(item['label'])}</td><td>{e(item.get('latest_date') or '缺失')}</td><td>{e(item.get('source_date') or '缺失')}</td><td>{e(item.get('lag_sessions') if item.get('lag_sessions') is not None else '按依赖')}</td><td>{e(item.get('carry_sessions') if item.get('carry_sessions') is not None else '未知')}</td><td>{label}</td></tr>"
        score = model.get('score', {})
        label = '已完成' if model['status'] == 'normal' and score.get('status') == 'current' else '需要关注'
        model_html += f'<section class="panel model-monitor daily-calendar"><h3>{e(model.get("symbol") or "563020")} · {e(model.get("model_version") or score.get("model_version") or "待准入")} 每日量化评分与特征监控</h3><p>目标交易日 {e(model.get("target"))} · {label} · 检查于 {beijing_time(model.get("checked_at"))}</p><p>{e(model.get("reason") or "按A股交易日收盘后两小时检查；必需特征缺失/过期暂停出分，有限重试。")}</p><details><summary>查看全部必需输入与模型特征</summary><div class="daily-table-scroll" role="region" aria-label="{e(model.get("symbol") or "563020")}特征时效，可横向滚动" tabindex="0"><table><thead><tr><th>数据/特征</th><th>最新原值/特征日期</th><th>实际采用源日期</th><th>固定延迟/交易日</th><th>额外沿用/交易日</th><th>状态</th></tr></thead><tbody>{fields}</tbody></table></div><p>历史当时可见性未验证；本表记录当前实际取得时间与采用日期。现金Shibor3M按同一延迟与有限沿用监控。</p></details></section>'
    if model_html:
        evidence_blocks += '<details class="evidence-disclosure"><summary>量化评分与输入监控</summary>' + model_html + '</details>'
        model_html = ''
    from .issue_group_presentation import render_groups
    groups = daily.get('issue_groups')
    if groups is None:
        from .issue_explanations import build_groups
        groups = build_groups(daily.get('incidents', []), checks=(report or {}).get('checks', []),
                              recent=recent, now=now)
    source_history = render_groups(groups, report_id=daily.get('run_id'), historical=historical, now=now)
    snapshot = daily.get('requested_incident')
    if snapshot:
        from .issue_group_presentation import render_groups
        source_history += ('<details class="notification-incident-snapshot" open><summary>通知发送时记录 · ' +
            e(snapshot['day']) + '</summary><p>当前列表未匹配到该事故。以下为发送时快照，不能据此确认当前仍异常或已经恢复。</p>' +
            render_groups([snapshot['group']], historical=True) + '</details>')
    check_attributes = ''
    if not historical and daily.get('run_id'):
        from .quality_commands import check_feedback
        _, feedback = check_feedback(daily, daily['run_id'])
        check_attributes = f' data-check-report="{e(daily["run_id"])}" data-check-feedback="{e(feedback)}"'
    return f'''<section class="daily-overview" aria-label="日常数据更新情况"{check_attributes}><header class="daily-heading"><div><div class="daily-title-line"><h2>{'历史检查' if historical else '数据情况总览'}</h2>{conclusion}</div>{inspection}</div>{check_button}</header>
<p id="quality-command-status" class="daily-command-status" role="status" aria-live="polite"></p>
<div class="daily-markets">{markets}</div>
<section class="daily-calendar"><header><h3>近7天数据情况</h3><span>最近7个交易日 · 中美合并</span></header>
<div class="daily-table-scroll" role="region" aria-label="7日更新记录，可横向滚动" tabindex="0"><table class="daily-update-table"><thead><tr><th scope="col">交易日</th><th scope="col"><span>A股</span>行情</th><th scope="col"><span>A股</span>指标</th><th scope="col"><span>美股</span>行情</th><th scope="col"><span>美股</span>指标</th><th scope="col" title="程序轻检/深检的执行记录，不含Codex独立审阅"><span>检查</span>时间</th></tr></thead><tbody>{rows}</tbody></table></div>
<p class="daily-calendar-note">已补齐表示后来取得数据或复原缺失的展示值。点日期可查原件、失败原因和检查时间。</p><details class="update-evidence evidence-disclosure"><summary><span class="disclosure-title">逐日运行依据</span></summary><p>日常检查由常驻程序自动执行：有新数据即检查，无变化时每6小时补检；每周二北京时间10:30起深度巡检，完成后由Codex于13:30起独立审阅。上表只记录程序检查，点击可查看类型与实际时间；按所检查的交易日归档，不表示当日准时运行。</p><p>指标包含适用技术、估值、情绪和宏观输入；技术值随行情按固定公式计算，无独立落库时间。更新记录不代替数值核验。</p>{evidence_blocks}</details></section>{model_html}{source_history}</section>'''

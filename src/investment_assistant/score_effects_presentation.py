"""Compact evidence cards, with each definition and limitation beside its result."""
import math
from html import escape

from .tracking_presentation import render_tracking

STATUS = {'passed': '通过', 'not_passed': '未通过', 'stable': '通过', 'dependent': '未通过', 'insufficient': '待积累'}
GROUPS = {'high': '高分组', 'middle': '中分组', 'low': '低分组', 'all': '不筛选月份'}


def pct(value, signed=False, suffix='%'):
    if value is None:
        return '—'
    return f'{value*100:+.2f}{suffix}' if signed else f'{value*100:.2f}{suffix}'


def disclosure(key, label, status, content, warning=''):
    style = 'good' if status in {'passed', 'stable'} else 'caution'
    return (f'<div class="effect-check"><details class="effect-{key}"><summary><span>{label}</span>'
            f'<strong class="{style}">{STATUS.get(status, "待积累")}</strong></summary>{content}</details>'
            f'{f"<p class=\"effect-warning\">{warning}</p>" if warning else ""}</div>')


def stress_note(result):
    stress = result.get('stress', {})
    tests = stress.get('tests', [])
    failed = next((r for r in tests if r['status'] == 'dependent'), None)
    if not failed:
        return ('部分删除检查剩余样本不足，暂不能判断稳健性。' if result.get('robustness_status') == 'insufficient' else '')
    part = failed['candidate']
    name, year = failed['test'].split(':', 1)
    prefix = {'holding_year': f'排除持有期经过{year}年的记录后', 'entry_year': f'排除{year}年买入记录后',
              'single': f'排除{year}信号后', 'influential': '排除少数影响较大的记录后'}.get(name, '删除检查后')
    gap = part['adjacent_gaps']['high_minus_middle']
    if 'high_minus_middle_not_positive' in failed['failures']:
        outcome = (f'高、中分收益基本持平（高中收益差 {pct(gap, True, "个百分点")}）' if abs(gap) < .00025 else f'高分低于中分（{pct(gap, True, "个百分点")}）')
    elif 'G_not_positive' in failed['failures']:
        outcome = '高分组没有跑赢全部买点'
    elif 'high_cash_excess_not_positive' in failed['failures']:
        outcome = '高分组没有跑赢同期现金'
    elif 'middle_minus_low_not_positive' in failed['failures']:
        outcome = '中分组没有跑赢低分组'
    else:
        outcome = '收益优势或分组顺序未保持'
    return f'{prefix}，{outcome}；剩余高分样本{part["group_counts"]["high"]}个。'


def forward_counts(result):
    title = f'上线后有 {result["n"]} 个买点已满一年'
    parts = []
    if result.get('missing_n'):
        parts.append(f'其中 {result["valid_n"]} 个有完整收益，{result["missing_n"]} 个到期结果缺资料')
    if result.get('pending_n'):
        parts.append(f'还有 {result["pending_n"]} 个买点未满一年')
    elif not result.get('monthly_cases') and not result['n']:
        parts.append('尚无合格的月末买点')
    return title, '。'.join(parts)


def forward_progress(result):
    if result.get('not_started'):
        return '尚未上线观察'
    days, mature = result.get('daily_records'), result.get('n')
    days_text = f'{days} 个评分日' if days is not None else '评分日数待核'
    mature_text = f'{mature} 个买点满一年' if mature is not None else '到期买点数待核'
    return f'上线后 {days_text} · {mature_text}'


def forward_data_warnings(result, context):
    warnings = []
    missing = context.get('missing_month_ends', [])
    if missing:
        warnings.append('月末评分缺失或未能及时使用：' + '、'.join(missing))
    excluded = [row for row in result.get('excluded', []) if row.get('signal_date') not in missing]
    if excluded:
        warnings.append(f'有 {len(excluded)} 条月末评分记录因迟到或未通过核验而排除')
    daily = context.get('missing_daily_scores')
    if daily:
        warnings.append(f'有 {len(daily)} 个其他交易日缺少有效的原始评分')
    return warnings


def performance_note(result, note):
    """Explain the existing evaluation flags without deriving a new verdict."""
    reasons = []
    if not result.get('sufficient'):
        reasons.append('样本或数据不足，暂时无法判断高分是否持续有效')
    failures = result.get('failures', [])
    if 'high_cash_excess_not_positive' in failures:
        reasons.append('高分组平均没有跑赢同期现金')
    if 'order_status' in failures:
        for key, text in [('high_minus_middle', '高分组没有跑赢中分组'),
                          ('middle_minus_low', '中分组没有跑赢低分组')]:
            gap = result['adjacent_gaps'].get(key)
            if gap is not None and gap <= 0:
                reasons.append(text)
        if all(v is not None and v > 0 for v in result['adjacent_gaps'].values()):
            reasons.append('相邻分组的平均收益基本持平')
    if 'delta_below_minimum' in failures:
        reasons.append('高低分组收益差不到 2 个百分点')
    risk = result.get('risk') or {}
    for key, text in [('principal_loss_frequency', '高分组更常亏本金'),
                      ('mean_principal_shortfall', '高分组的平均本金损失更大'),
                      ('mean_holding_drawdown', '高分组持有期间的平均最大回撤更深')]:
        if key in risk.get('failures', []):
            reasons.append(f'{text}（{pct(risk["high"][key])}，全部买点 {pct(risk["all"][key])}）')
    if result.get('robustness_status') == 'dependent':
        reasons.append(note.rstrip('。'))
    elif result.get('sufficient') and result.get('robustness_status') == 'insufficient':
        reasons.append('部分月份或行情剔除后，剩余买点太少，还要继续观察')
    return '。'.join(reasons) + '。' if reasons else ''


def forward_warning_on_history(result, context):
    if result.get('not_started'):
        return ''
    warnings = forward_data_warnings(result, context)
    if result.get('missing_n'):
        warnings.append(f'{result["missing_n"]} 个到期买点缺少完整收益')
    failures = result.get('failures', [])
    high = next((row for row in result.get('groups', []) if row['group'] == 'high'), None)
    if high and 0 < high['n'] < result['n']:
        if 'G_not_positive' in failures and result.get('G') is not None:
            gap = result['G']
            warnings.append(f'高分组平均超现金收益比全部买点低 {pct(-gap, suffix=" 个百分点")}'
                            if gap < 0 else '高分组平均超现金收益与全部买点持平或接近')
        robustness = result.get('robustness_status')
        if failures or robustness == 'dependent' or (result.get('sufficient') and robustness == 'insufficient'):
            note = performance_note(result, stress_note(result))
            if note:
                warnings.append(note.rstrip('。'))
    if not warnings:
        return ''
    return '<p class="effect-warning">上线后观察：' + escape('。'.join(warnings)) + '。</p>'


def time_chart(rows):
    valid = [r for r in rows if r['score'] is not None and r['simple_excess'] is not None]
    if not valid:
        return ''
    n = len(rows)
    low = min(0, *(r['simple_excess'] for r in valid))
    high = max(.01, *(r['simple_excess'] for r in valid))
    step = .2
    low, high = math.floor(low/step)*step, math.ceil(high/step)*step
    if high == low:
        high = low + step
    def x(i):
        return 42 + 470*i/max(1, n-1)
    def sy(v):
        return 178 - 140*v/10
    def ry(v):
        return 178 - 140*(v-low)/(high-low)
    paths = []
    for key, y, color in [('score', sy, '#236c66'), ('simple_excess', ry, '#c27731')]:
        run: list
        parts, run = [], []
        for i, row in enumerate(rows):
            if row[key] is None:
                if run:
                    parts.append(run)
                    run=[]
            else:
                run.append(f'{x(i):.1f},{y(row[key]):.1f}')
        if run:
            parts.append(run)
        paths += [f'<polyline points="{" ".join(p)}" stroke="{color}" stroke-width="2" fill="none"/>' for p in parts]
    ticks = ''.join(f'<text x="32" y="{sy(v)+4:.1f}" text-anchor="end">{v}</text>' for v in [0, 5, 10])
    ticks += ''.join(f'<text x="524" y="{ry(v)+4:.1f}">{v*100:.0f}%</text>' for v in [low, (low+high)/2, high])
    ticks += ''.join(f'<text x="{x(i):.1f}" y="199" text-anchor="{a}">{escape(rows[i]["signal_date"][:7])}</text>'
                     for i, a in [(0, 'start'), (n-1, 'end')])
    return f'<svg class="effect-time-chart" viewBox="0 0 572 210" role="img" aria-label="量化评分与各买入月份随后一年超现金收益；左右轴单位不同"><text x="42" y="19" fill="#236c66">量化评分（左轴0—10）</text><text x="512" y="19" text-anchor="end" fill="#c27731">随后一年超现金收益（右轴）</text>{ticks}{"".join(paths)}</svg><p>横轴为信号月份；两条线单位不同，不要求数值重合。月度取样不能判断每日评分是否平滑。</p>'


def render_result(result, *, forward=False, context=None, progress_in_heading=False):
    context = context or dict(symbol='QQQM', currency='USD')
    symbol = escape(context['symbol'])
    money = {'USD': '美元', 'CNY': '人民币'}.get(context['currency'], escape(context['currency']))
    n = result.get('n', 0)
    warnings = forward_data_warnings(result, context) if forward else []
    warning_html = '<p class="effect-warning">' + escape('。'.join(warnings)) + '。</p>' if warnings else ''
    support = context.get('effect_support', {})
    support_note = ''
    if support:
        support_note = (f' 本效果档案最低要求 {support["minimum_common_evaluation_origins"]} 例，'
                       f'每组 {support["minimum_origins_per_group"]} 例，覆盖 {support["minimum_entry_year_coverage"]} 个买入年份。')
    standard_note = f' 效果标准 {context["effect_standard"]}。' if context.get('effect_standard') else ''
    if not n:
        if forward and result.get('not_started'):
            title = '' if progress_in_heading else '<strong>尚未上线观察</strong>'
            return f'<div class="effect-empty">{title}<p>当前为研究参考快照，尚无上线后原始评分和到期结果。</p></div>'
        if forward:
            if result.get('n') is None:
                return '<div class="effect-empty"><p>上线后到期买点数待核验。</p></div>'
            title, progress = forward_counts(result)
            title = '' if progress_in_heading else f'<strong>{title}</strong>'
            days = (f'已留存 {result["daily_records"]} 个交易日的原始评分。'
                    if result.get('daily_records') is not None and not progress_in_heading else '')
            return (f'<div class="effect-empty">{title}'
                    f'<p>{progress}。暂无一年收益可比较。</p>{warning_html}</div>'
                    f'<details class="effect-forward-method"><summary>上线后如何跟踪</summary><p>{days}只取下一交易日开盘前可用的月末评分，每个买点独立持有 12 个完整月份。{escape(support_note + standard_note)}</p></details>')
        return (f'<p class="effect-empty" title="{escape(standard_note.strip(), quote=True)}">冻结的标的自身档案中，持满一年的案例为 0。'
                f'{escape(support_note)}</p>')
    def group_rows(groups):
        return ''.join(f'<tr><th scope="row">{GROUPS[r["group"]]} <small>{r["n"]}次</small></th>'
                   f'<td>{pct(r["mean_return"], True)}</td><td>{pct(r["principal_loss_frequency"])}</td>'
                   f'<td>{pct(r["mean_holding_drawdown"])}</td></tr>' for r in groups)
    high = next(r for r in result['groups'] if r['group'] == 'high')
    all_rows = next(r for r in result['groups'] if r['group'] == 'all')
    note = stress_note(result)
    advantage = result['G']
    if advantage is None or not 0 < high['n'] < n:
        headline = '<strong>尚不能比较高分组与全部买点的一年收益</strong>'
    elif advantage == 0:
        headline = '<strong>高分组与全部买点的平均超现金收益持平</strong>'
    else:
        direction = '高于' if advantage > 0 else '低于'
        headline = (f'<span>高分组的平均超现金收益{direction}全部买点</span>'
                    f'<strong>{pct(abs(advantage), suffix="")}<small> 个百分点</small></strong>')
    header = f'<div class="effect-metric"><div>{headline}</div></div>'
    g_note = (f'<details class="effect-g-method"><summary>G 怎么算</summary><p><strong>G＝高分组平均超现金收益－不筛选月份的平均超现金收益。</strong>'
              f'每笔超现金收益＝{symbol}一年总回报－同期{money}现金回报。本次 {pct(high["excess"])}－{pct(all_rows["excess"])}＝{pct(result["G"], suffix="个百分点")}。</p>'
              '<p>高分组取按当时评分排序的约前三分之一；并列分数不拆分。它不是固定买入门槛，G也不是策略账户多赚的收益。</p></details>')
    def table(groups):
        return f'<div class="effect-table-wrap"><table class="effect-table"><thead><tr><th>评分分组</th><th>平均一年回报</th><th>一年后亏损比例</th><th>平均持有最大回撤</th></tr></thead><tbody>{group_rows(groups)}</tbody></table></div>'
    def display_status(status):
        return 'insufficient' if status == 'passed' and not result.get('sufficient', False) else status
    checks = disclosure('order', '单调性', display_status(result['order_status']),
        f'<p>低、中、高三组平均超现金收益须依次提高；不保证每提高1分收益就提高。</p><p>中分比低分 {pct(result["adjacent_gaps"]["middle_minus_low"], True, "个百分点")}；高分比中分 {pct(result["adjacent_gaps"]["high_minus_middle"], True, "个百分点")}。收益区分差 Δ {pct(result["delta"], suffix="个百分点")}，门槛2个百分点。</p>')
    checks += disclosure('risk', '风险检查', display_status(result['risk_status']),
        f'<p>高分组的三项风险须均不高于“不筛选月份”。平均本金亏损幅度：高分组 {pct(high["mean_principal_shortfall"])}，不筛选月份 {pct(all_rows["mean_principal_shortfall"])}；赚钱的月份按零亏损计入平均。</p>'
        '<p>一年后亏损比例看最终有没有亏本金；平均持有最大回撤看中途从高点最多跌多少，再对各次持有取平均。例如10万先跌至8万、最后11万：最终未亏本金，途中回撤20%。</p>')
    stress = result.get('stress', {})
    failed = next((r for r in stress.get('tests', []) if r['status'] == 'dependent'), None)
    detail = '' if failed is None else f'<p>该次删除后 G {pct(failed["candidate"]["G"], True, "个百分点")}；高中收益差 {pct(failed["candidate"]["adjacent_gaps"]["high_minus_middle"], True, "个百分点")}。</p>'
    checks += disclosure('robustness', '稳健性', result['robustness_status'],
        '<p>分别删除单笔、影响最大的少数记录、每个买入年份，以及持有期间经过每个行情年份的记录。保留原评分和原分组，不重新训练；检查G、高分超现金收益及相邻组收益差是否仍为正。</p>'
        f'<p>{note}</p><p>通过 {sum(r["status"] == "stable" for r in stress.get("tests", []))} 项；未通过 {len(stress.get("failed_tests", []))} 项；不足 {len(stress.get("insufficient_tests", []))} 项。这不等于统计显著性证明。</p>{detail}')
    dates = result['rows']
    extra = ''
    if forward:
        extra = f' · 原始评分 {result.get("daily_records", 0)} 个交易日 · 合格月末信号 {result["monthly_cases"]} 个'
    entry = escape(context.get('holding_entry_label', '下一交易日开盘'))
    scope = f'<p>{escape(context["evidence_scope"])}</p>' if context.get('evidence_scope') else ''
    diagnostic = context.get('diagnostic_note') or (
        '本评分是固定排序分数，未提供数值收益预测，J/RMSE不适用。预测改善率（J）需要同口径数值收益预测，不能用排序优势替代。'
        if result.get('prediction_diagnostic_status') == 'not_applicable_ordinal_score'
        else 'J/RMSE缺同口径事前均值基准，不借用其他标的结果。')
    paired = result.get('paired_prediction')
    if paired and paired['J'] is None:
        diagnostic = '原生档案缺少可比较的已成熟基准，J 无法计算。'
    if paired and paired['J'] is not None:
        diagnostic = (f'全 {paired["total"]} 个月预测 RMSE {pct(result["forecast_RMSE_all"], suffix="个百分点")}。'
                      f'限本标的冻结档案，同口径预测比较 {paired["n"]}/{paired["total"]} 个月（{paired["start"]} 至 {paired["end"]}）。'
                      f'J {pct(paired["J"])}，预测 RMSE {pct(paired["RMSE"], suffix="个百分点")}，'
                      f'基准 RMSE {pct(paired["baseline_RMSE"], suffix="个百分点")}。'
                      '基准逐月取本档案当时已到期的一年超现金收益均值；没有已到期样本的月份不进入这项比较。')
    diagnostic += support_note + standard_note
    method = (f'<details class="effect-holding-method"><summary>持有口径与证据范围</summary><p>每月末取评分，{entry}独立买入，持有12个完整月份；不是定投账户。收益含分红复权、不计交易摩擦，以{money}计价。各组收益是逐次持有结果的平均，不是账户复合收益。</p>'
              f'<p>一年持有期互相重叠，月份数量不等于独立行情数量。低、中、高按这批成熟月份评分排序；未来分组随样本增加更新，删除检查仍保留当次原分组。历史可见性与独立未来证据未认证。{escape(diagnostic)}</p>{scope}</details>')
    limitations = context.get('research_limitations', [])
    if limitations and not forward:
        method += ('<details class="effect-research-limits"><summary>与历史参照比较及研究限制</summary><p>上方稳健性评价本评分自身的高分排序，不代表已稳定优于历史参照。</p><ul>'
                   + ''.join(f'<li>{escape(note)}</li>' for note in limitations) + '</ul></details>')
    auxiliary = result.get('auxiliary')
    if auxiliary and auxiliary.get('n'):
        aux_rows=''.join(f'<tr><th>{GROUPS[r["group"]]} <small>{r["n"]}次</small></th><td>{pct(r["mean_return"],True)}</td><td>{pct(r["principal_loss_frequency"])}</td><td>{pct(r["mean_holding_drawdown"])}</td></tr>' for r in auxiliary['groups'])
        method += ('<details class="effect-auxiliary"><summary>三年持有（辅助）</summary>'
                   f'<p>沿用同一年评分独立持有三年，{auxiliary["n"]}个成熟起点；G {pct(auxiliary["G"],True,"个百分点")}。不参与一年选型，也不能覆盖一年失败。</p>'
                   '<div class="effect-table-wrap"><table class="effect-table"><thead><tr><th>评分分组</th><th>平均年化回报</th><th>三年后亏损比例</th><th>平均持有最大回撤</th></tr></thead><tbody>'+aux_rows+'</tbody></table></div></details>')
        if auxiliary.get('reference'):
            other = auxiliary['reference']
            comparison = f'<p>历史参照 {escape(other["candidate_id"])} 同口径G {pct(other["G"],True,"个百分点")}；这是历史开发比较，未认证独立前瞻。</p>'
            method = method.removesuffix('</details>') + comparison + '</details>'
    core = table(result['groups'])
    details = (f'<div class="effect-footers"><details class="effect-full-detail"><summary>指标说明与检验明细</summary>'
               f'{g_note}{checks}<p class="effect-basis">信号 {escape(dates[0]["signal_date"])} — {escape(dates[-1]["signal_date"])}{extra}</p>{method}</details>'
               f'<details class="effect-chart-detail"><summary>量化评分与随后一年收益</summary>{time_chart(dates)}</details></div>')
    evidence_label = f'{escape(context["evidence_label"])} · ' if context.get('evidence_label') else ''
    if forward:
        title, progress = forward_counts(result)
        label = '' if progress_in_heading else f'<strong>{title}</strong>'
        period = f'<p class="effect-period">{" · ".join(filter(None, (label, progress)))}</p>' if label or progress else ''
    else:
        period = f'<p class="effect-period">{evidence_label}信号 {escape(dates[0]["signal_date"][:7])} — {escape(dates[-1]["signal_date"][:7])} · {n} 个买入月份 · 持有一年</p>'
    conclusion = performance_note(result, note)
    summary = f'<p class="effect-conclusion">{escape(conclusion)}</p>' if conclusion else ''
    return period + header + warning_html + summary + core + details


def render_effect_tracking(asset, *, view='QQQM', window='all', friction='0'):
    from .score_scope_presentation import render_scope, scope_menu
    scope = asset.get('score_evidence_scope')
    if scope and scope['selected'] != 'current':
        return render_scope(asset)
    menu = scope_menu(asset['symbol'], scope) if scope else ''
    effects = asset.get('score_effects', {})
    if effects.get('status') != 'available':
        tracking = render_tracking(asset, view=view, window=window, friction=friction, embedded=bool(scope))
        if effects.get('status') in {'not_available', 'unavailable'}:
            reason = escape(effects.get('reason') or '本版评分效果资料暂时无法读取')
            warning = (f'<section class="score-effects"><h3>量化评分效果</h3>'
                       f'<p class="effect-warning">{reason}，暂不能核对上线后的买点和收益。</p></section>')
            if not scope:
                return f'<div id="effect-tracking">{warning}{tracking}</div>'
            tracking = f'<div class="effect-columns">{warning}{tracking}</div>'
        if scope:
            return f'<section id="effect-tracking" class="panel effect-tracking"><h2>效果跟踪</h2>{menu}{tracking}</section>'
        return tracking
    supplement_error = (f'<p>{escape(effects["display_review_error"])}</p>' if effects.get('display_review_error') else '')
    monitor_checks = (asset.get('score_effect_monitor') or {}).get('checks', [])
    missing: list[str] = next((c['actual']['missing_dates'] for c in monitor_checks if c['field'] == 'month_end_signals'), [])
    daily_missing: list[str] = next((c['actual']['missing_dates'] for c in monitor_checks if c['field'] == 'daily_originals'), [])
    context = dict(effects.get('context') or {}, effect_support=effects.get('support'),
                   effect_standard=effects.get('standard_version'), missing_month_ends=missing,
                   missing_daily_scores=set(daily_missing) - set(missing))
    context.setdefault('symbol', asset.get('symbol', 'QQQM'))
    context.setdefault('currency', asset.get('currency', 'USD'))
    forward = effects['forward']
    left = ('<section class="score-effects" aria-label="量化评分效果"><div class="effect-subhead"><h3>量化评分效果</h3>'
            f'<span class="effect-count">{escape(forward_progress(forward))}</span></div>'
            '<div class="effect-tabs" role="group" aria-label="量化评分证据范围"><button type="button" data-score-effect-mode="historical" aria-pressed="true">历史回测</button><button type="button" data-score-effect-mode="forward" aria-pressed="false">上线后观察</button></div>'
            f'<div data-score-effect-panel="historical">{forward_warning_on_history(forward, context)}{render_result(effects["historical"], context=context)}{supplement_error}</div>'
            f'<div data-score-effect-panel="forward" hidden>{render_result(forward, forward=True, context=context, progress_in_heading=True)}</div></section>')
    right = render_tracking(asset, view=view, window=window, friction=friction, embedded=True)
    return f'<section id="effect-tracking" class="panel effect-tracking"><h2>效果跟踪</h2>{menu}<div class="effect-columns">{left}{right}</div></section>'

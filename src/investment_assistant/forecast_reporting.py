"""Human iteration reports over frozen evaluation results; no fitting or selection."""
import math

from .forecast_visuals import diagnostics

STATUSES = {'passed': '通过', 'not_passed': '未通过', 'insufficient': '不足'}
GROUP_NAMES = {'high': '高预测组', 'middle': '中预测组', 'low': '低预测组', 'all': '全部月份参照'}


def pct(value):
    return '不足' if value is None else f'{value * 100:.2f}%'


def pp(value):
    return '不足' if value is None else f'{value * 100:.2f} 个百分点'


def amount(value):
    return '不足' if value is None else f'{value:,.0f}'


def table(headers, rows):
    def line(cells):
        return '| ' + ' | '.join(str(c).replace('|', r'\|').replace('\n', ' ') for c in cells) + ' |'
    return [line(headers), line(['---'] * len(headers)), *(line(row) for row in rows)]


def check_status(row, key, delta_min):
    """Expose each existing gate, retaining failures even when another year is missing."""
    if key.startswith('min_leave_year_'):
        metric = 'J' if key.endswith('J') else 'delta'
        deletions = row['leave_entry_year']
        if any(d[metric] is not None and d[metric] <= 0 for d in deletions):
            return 'not_passed'
        if not deletions or any(d[metric] is None or not all(d['support'].values()) for d in deletions):
            return 'insufficient'
        return 'passed'
    value = row[key]
    if value is not None and (value < delta_min if key == 'delta' else value <= 0):
        return 'not_passed'
    if value is None or not all(row['support'].values()):
        return 'insufficient'
    return 'passed'


def conclusion(result, clock, rows):
    counts = '、'.join(f'{sum(r["status"] == s for r in rows)} 个算法{STATUSES[s]}' for s in STATUSES)
    if result['purpose'] == 'technical_acceptance':
        return f'本轮为技术验收，只核验计算与展示，不作算法选型决定。历史筛查：{counts}。'
    ranking = result['eligible_ranking'][clock]
    if not ranking:
        return f'本轮无通过全部必要检查的候选，不形成升级结论。历史筛查：{counts}。'
    best = next(r for r in rows if r['candidate_id'] == ranking[0])
    text = f'按冻结选优规则，保留 {best["candidate_id"]} 为下一阶段候选（预测改善率 J：{pct(best["J"])}）。'
    others = [r for r in rows if r['candidate_id'] != best['candidate_id'] and r['status'] == 'passed']
    if others:
        other = max(others, key=lambda r: r['J'])
        gap = best['J'] - other['J']
        tolerance = result['report_context']['selection']['J_tolerance']
        if abs(gap) <= tolerance:
            text += f'与 {other["candidate_id"]} 的 J 差在预定容差内，按简单方案优先；不宣称预测能力更强。'
        else:
            text += f'相比 {other["candidate_id"]}，J 提高 {pp(gap)}。'
    return text + '此为本轮条件性历史比较，独立验收尚未核验。'


def dimension_verdict(values, higher=True):
    """Describe one dimension, never turn a partial comparison into a winner."""
    if any(v is None for _, v in values) or len(values) < 2:
        return '不足，不能横向判优'
    numbers = [v for _, v in values]
    if math.isclose(max(numbers), min(numbers), rel_tol=0, abs_tol=1e-12):
        return '各算法相同'
    best = (max if higher else min)(numbers)
    names = '、'.join(name for name, v in values if math.isclose(v, best, rel_tol=0, abs_tol=1e-12))
    return names + ('较高' if higher else '较低')


def algorithm_verdict(result, rows):
    if len(rows) < 2 or rows[0]['scope'] != 'common':
        return '仅展示本算法／本范围检查结果，不作跨范围或单算法的横向判优。'
    ids = {r['candidate_id'] for r in rows}
    ranking = [name for name in result['eligible_ranking'][rows[0]['clock']] if name in ids]
    if not ranking:
        return '没有算法通过全部必要检查，本模块不能推荐优胜算法。'
    best = next(r for r in rows if r['candidate_id'] == ranking[0])
    others = [r for r in rows if r['status'] == 'passed' and r != best]
    text = f'{best["candidate_id"]} 通过全部检查，按冻结选优规则比较优先。'
    if any(abs(best['J'] - r['J']) <= result['report_context']['selection']['J_tolerance'] for r in others):
        text += 'J 差在预定容差内，依据简单方案优先，不宣称预测更准。'
    else:
        text += '其他算法未通过检查、资料不足或 J 更低。' if len(ranking) == 1 else '其 J 优于其他通过检查的算法。'
    if result['purpose'] == 'technical_acceptance':
        text += '本轮仅作技术样例判读，不执行算法选型。'
    return text


def comparison(result, rows):
    term = '一年' if result.get('primary_horizon', 36) == 12 else '三年'
    threshold = result['report_context']['delta_min']
    metrics = [('**预测改善率 J**，要求 > 0', 'J', pct),
               (f'收益区分差 Δ，要求 ≥ {pp(threshold)}', 'delta', pp),
               ('删买入年后最小 J，要求 > 0', 'min_leave_year_J', pct),
               ('删买入年后最小 Δ，要求 > 0', 'min_leave_year_delta', pp)]
    values = [[label, *(f'{fmt(r[key])} · {STATUSES[check_status(r, key, threshold)]}' for r in rows),
               dimension_verdict([(r['candidate_id'], r[key] if check_status(r, key, threshold) != 'insufficient' else None) for r in rows])]
              for label, key, fmt in metrics]
    values.append(['历史筛查结论', *(STATUSES[r['status']] for r in rows), '全部必要检查通过后才按 J 选优'])
    lines = table(['指标', *(r['candidate_id'] for r in rows), '比较结论'], values)
    lines += ['', '**本模块结论：**' + algorithm_verdict(result, rows)]
    rmse = '；'.join(f'{r["candidate_id"]}：评分预测 RMSE {pp(r["RMSE"])}，基准 RMSE {pp(r["baseline_RMSE"])}' for r in rows)
    lines += ['', f'配套误差披露：{rmse}。', '',
              f'J 比较相对基准的平方误差改善，不是投资收益率；RMSE 披露绝对误差，不重复判优。RMSE 与 Δ 均采用{term}年化对数超现金收益口径。', '',
              '收益区分差 Δ 为高、低预测组实际平均收益之差。删买入年检查逐一删除全部买入年份，原预测、基准和分组保持不变；最差值不能替代逐年支持量检查。']
    return lines


def holding_verdict(rows):
    def values(key, statistic=None, risk=False):
        out = []
        for row in rows:
            h = row['holding']['high']
            value = h[key][statistic] if statistic else h[key]
            if not h['valid_n'] or (risk and any(h['risk_missing'].values())):
                value = None
            out.append((row['candidate_id'], value))
        return out
    lines = ['**回报比较结论：**平均期末金额' + dimension_verdict(values('terminal_amount', 'mean'))
             + '；中位期末金额' + dimension_verdict(values('terminal_amount', 'median'))
             + '；跑赢同期现金比例' + dimension_verdict(values('cash_outperformance_frequency')) + '。', '',
             '**风险比较结论：**到期亏本金比例' + dimension_verdict(values('principal_loss_frequency'), higher=False)
             + '；最大浮亏' + dimension_verdict(values('entry_loss', 'maximum', risk=True), higher=False)
             + '；最大回撤' + dimension_verdict(values('holding_drawdown', 'maximum', risk=True), higher=False)
             + '。回报与风险分别判断，有取舍时不合成为“全面更好”。']
    references = []
    for row in rows:
        h, all_h = row['holding']['high'], row['holding']['all']
        value = h['terminal_amount']['mean']
        if value is None:
            references.append(row['candidate_id'] + ' 高预测组不足，无法与参照比较')
            continue
        def relation(reference, value=value):
            if reference is None:
                return '无法比较'
            return '相同' if math.isclose(value, reference, abs_tol=1e-8) else '更高' if value > reference else '更低'
        references.append(f'{row["candidate_id"]} 高预测组平均期末金额比全部月份参照{relation(all_h["terminal_amount"]["mean"])}，'
                          f'比该组同期现金{relation(h["cash_terminal_amount"]["mean"])}')
    return lines + ['', '**参照比较结论：**' + '；'.join(references) + '。这些结论仅描述本批持有案例。']


def visual_review(rows):
    entries = [(r['candidate_id'], r.get('visual_diagnostics') or diagnostics(r['rows'])) for r in rows]
    lines = ['#### 曲线与形态诊断（辅助）', '',
             '同一图中按买入日期对齐评分／预测与随后三年收益。收益曲线不是当月涨跌；描述性相关不证明独立预测能力，也不能替代 J。有评分时固定 0—10 轴并与收益上下对齐；只有预测时直接与实际收益同轴对照。', '']
    values = []
    for name, d in entries:
        score = d['field'] == 'display_score'
        fmt = (lambda x: '不足' if x is None else f'{x:.2f} 分') if score else pp
        level = fmt if score else pct
        correlation = '不足' if d['correlation'] is None else f'{d["correlation"]:.3f}'
        values.append([name, '冻结展示评分' if score else '收益预测（未提供展示评分）',
                       f'{correlation}（{d["paired_n"]} 对）',
                       level(d['minimum']) + ' 至 ' + level(d['maximum']),
                       fmt(d['median_abs_change']) + ' / ' + fmt(d['max_abs_change'])])
    lines += table(['算法', '诊断对象', '描述性相关系数 r', '使用范围', '相邻月绝对变化中位数 / 最大值'], values)
    for name, d in entries:
        association = ('不足，常数或有效配对不足时不计算相关' if d['correlation'] is None else
                       '正相关' if d['correlation'] > 0 else '负相关' if d['correlation'] < 0 else '相关系数为零')
        lines += ['', f'**形态结论（{name}）：**与随后三年实际收益{association}；'
                  f'{"存在常数化，无法区分机会" if d["constant"] else "未常数化" if d["n"] else "无有效路径"}，'
                  f'共 {d["unique_n"]} 个不同取值、缺失 {d["missing_n"]} 个；可比较相邻月 {d["adjacent_pairs"]} 对。'
                  + (f'边界 0／10 分占比 {pct(d["endpoint_fraction"])}。' if d['field'] == 'display_score'
                     else '未提供冻结展示评分，不能评价 0—10 分的分布或平滑程度。')]
    if len({d['field'] for _, d in entries}) > 1:
        smooth = '对象／单位不同，不能横向比较评分与预测的变化幅度'
    else:
        smooth = '相邻月变化中位数' + dimension_verdict([(name, d['median_abs_change']) for name, d in entries], higher=False)
    lines += ['', '**平滑程度比较结论：**' + smooth + '。变化更小不等于预测更好；月度路径不能证明日频平滑，不事后平滑或移动曲线。']
    for row in rows:
        lines += ['', f'![{row["candidate_id"]} 评分或预测与随后三年收益、分布和月度变化](forecast-{row["candidate_id"]}-{row["clock"]}.png)']
    return lines


def loss_count(holding):
    n = holding['valid_n']
    return f'{holding["terminal_loss"]["n"]}／{n}' if n else '不足'


def holding_table(result, rows):
    term = '一年' if result.get('primary_horizon', 36) == 12 else '三年'
    first = rows[0]
    shared = first['holding']['all']
    principal = result['principal']
    currency = '人民币' if result['currency'] == 'CNY' else result['currency']
    capital = f'{principal / 10000:g} 万元人民币' if result['currency'] == 'CNY' else f'{amount(principal)} {currency}'
    start, end = shared['first_entry'], shared['last_entry']
    period = f'{start[:7]} 至 {end[:7]}' if start and end else f'尚无完整{term}案例的评价区间'
    n = shared['valid_n']
    lines = [f'**这张表怎么看：**在 {period}，每个月做一次“买入后持有{term}”的计算；本表纳入其中已持满{term}的 {n} 个案例。每个案例单独投入 {capital}，**不是每月追加投资的定投账户**。', '']
    for row in rows:
        high = row['holding']['high']
        text = (f'预测收益最高的 {high["valid_n"]} 个买入月份。'
                if high['valid_n'] else '不足，无法形成有效高预测组。')
        lines.append(f'- **{row["candidate_id"]} 高预测组**：{text}')
    lines += ['- 各算法高预测组的月份可能不同；并列值不拆分，数量不必恰好各占三分之一。',
              f'- **全部月份参照**：全部 {n} 个案例的平均结果，代表不按评分筛选月份的表现。这里只指同一预声明评价集，不含事前排除和未成熟月份。',
              f'- **跑赢同期现金比例**：这些案例中，有多少次比同一天把钱放进现金类资产、同样持有{term}赚得更多。', '',
              '对比要回答的是：**评分认为更值得买的月份，后来是否回报更好？**', '']
    values = []
    for label, h in [(r['candidate_id'] + ' 高预测组', r['holding']['high']) for r in rows] + [('全部月份参照', shared)]:
        values.append([label, h['valid_n'], amount(h['terminal_amount']['mean']), amount(h['terminal_amount']['median']),
                       loss_count(h), pct(h['cash_outperformance_frequency'])])
    cash_values = [r['cash_terminal_amount'] for r in first['rows']
                   if r.get('included_in_evaluation', True) and r['log_excess'] is not None
                   and r['cash_terminal_amount'] is not None]
    cash_losses = f'{sum(v < principal for v in cash_values)}／{len(cash_values)}' if cash_values else '不足'
    values.append(['同期现金参照', len(cash_values), amount(shared['cash_terminal_amount']['mean']),
                   amount(shared['cash_terminal_amount']['median']), cash_losses, '不适用（比较基准）'])
    lines += table(['比较对象', '案例数', f'平均期末金额（{currency}）', f'中位期末金额（{currency}）',
                    f'{term}到期亏本金次数', '跑赢同期现金比例'], values)
    lines += [''] + holding_verdict(rows)
    spec = result['conventions']
    lines += ['', f'期末金额包含本金。分红：{spec["dividends"]}；费用：{spec["fees"]}；现金：{result["cash"]}。', '',
              '案例的持有期相互重叠，不能串成连续账户；组间金额差不是按评分交易多挣的钱，历史比例不是未来概率。']
    # Keep risk limits visible even though the full distributions live in the appendix.
    for row in rows:
        h = row['holding']['high']
        lines += ['', f'高预测组风险（{row["candidate_id"]}）：到期最差累计总回报 {pct(h["total_return"]["minimum"])}；'
                  f'持有期间最大浮亏（相对本金）{pct(h["entry_loss"]["maximum"])}，最大回撤（相对此前高点）{pct(h["holding_drawdown"]["maximum"])}；'
                  f'浮亏／回撤缺失 {h["risk_missing"]["entry_loss"]}／{h["risk_missing"]["drawdown"]} 个案例。']
    return lines


def appendix(result):
    lines = ['## 附录：完整证据', '', '以下保留全部范围；主比较只使用 common。同一时钟的其他范围不能替换共同样本选优。']
    for row in result['results']:
        lines += ['', f'### {row["candidate_id"]} / {row["clock"]} / {row["scope"]}', '',
                  f'历史筛查：{STATUSES[row["status"]]}；失败：{", ".join(row["failures"]) or "无"}；不足：{", ".join(row["missing_requirements"]) or "无"}。', '']
        lines += comparison(result, [row])
        values = []
        for group in ['high', 'middle', 'low', 'all']:
            h = row['holding'][group]
            def pair(key, fmt, holding=h):
                return ' / '.join(fmt(holding[key][s]) for s in ('mean', 'median'))
            values.append([GROUP_NAMES[group], h['valid_n'], pair('total_return', pct),
                           pair('annualized_log_excess', pp), pair('terminal_amount', amount),
                           loss_count(h), pct(h['cash_outperformance_frequency'])])
        lines += [''] + table(['组别', '案例数', '累计总回报均值 / 中位数', '年化对数超现金收益均值 / 中位数',
                               f'期末金额均值 / 中位数（{result["currency"]}）', '亏本金次数', '跑赢同期现金比例'], values)
        lines += [''] + table(['删除买入年', '剩余案例数', 'J', 'Δ', '低 / 中 / 高组数', '支持量完整'],
                              [[d['deleted_entry_year'], d['n'], pct(d['J']), pp(d['delta']),
                                ' / '.join(str(d['group_counts'][g]) for g in ['low', 'middle', 'high']),
                                '是' if all(d['support'].values()) else '否（不足）'] for d in row['leave_entry_year']])
        lines += ['', f'**删买入年检查结论：**最小 J 检查{STATUSES[check_status(row, "min_leave_year_J", result["report_context"]["delta_min"])]}；'
                  f'最小 Δ 检查{STATUSES[check_status(row, "min_leave_year_delta", result["report_context"]["delta_min"])]}。只判断对买入年份的依赖，不证明行情周期独立。']
    lines += ['', '### 一年／五年持有披露', '', '各期限使用各自成熟样本；未提供对应期限预测，J 未评价。', '']
    lines += table(['期限（月）', '案例数', '平均累计总回报', f'平均期末金额（{result["currency"]}）', '亏本金次数'],
                   [[h, d['valid_n'], pct(d['total_return']['mean']), amount(d['terminal_amount']['mean']), loss_count(d)]
                    for h, d in result['auxiliary_holding'].items()])
    lines += ['', '**辅助期限结论：**这里是标的固定持有披露，没有对应期限预测，不能据此比较评分算法优劣。']
    lines += ['', '完整金额分布、持有风险、条件损失、组别日期与年份覆盖、排除日期及逐起点明细见 [结构化证据](report.json)。']
    return lines


def render_report(result):
    context = result['report_context']
    purposes = {'technical_acceptance': '技术验收', 'standard_reassessment': '标准重评', 'information_research': '开发比较'}
    lines = [f'# 评分算法迭代实验报告｜{context["asset"]}', '',
             f'实验：`{context["experiment_id"]}` · 用途：{purposes[result["purpose"]]} · 模板：`{context["version"]}`', '']
    clocks = list(result['eligible_ranking'])
    for clock in clocks:
        rows = [r for r in result['results'] if r['clock'] == clock and r['scope'] == 'common']
        if not rows:
            raise ValueError('iteration report requires the common evaluation cohort')
        # A shared reference must never silently stand in for another cohort.
        def cohort(row):
            return [(r['signal_date'], r['entry_date'], r['log_excess'], r['cash_terminal_amount'])
                    for r in row['rows'] if r.get('included_in_evaluation', True) and r['log_excess'] is not None]
        if any(cohort(r) != cohort(rows[0]) for r in rows[1:]):
            raise ValueError('iteration report candidates do not share the same cohort')
        if len(clocks) > 1:
            lines += [f'## 时钟：{clock}', '']
        decision = conclusion(result, clock, rows)
        lines += [f'**本轮结论：**{decision}', '', '### 1. 实验设置', '']
        h = rows[0]['holding']['all']
        selection = context['selection']
        lines += table(['项目', '本轮口径'], [
            ['预测目标', '未来三年年化对数超现金收益'],
            ['评价样本', f'{h["valid_n"]} 个已持满三年的共同买入起点；{h["first_entry"] or "不足"} 至 {h["last_entry"] or "不足"}；覆盖 {len(h["entry_years"])} 个买入年份'],
            ['取样频率', '每月一次：月末生成预测，下一原生交易日开盘作为买入起点；第 36 个完整持有月末退出'],
            ['预测基准', '预测时已经成熟的合格历史收益均值'],
            ['选优规则', f'全部必要检查通过后按 J 选优；J 容差 {pp(selection["J_tolerance"])}，简单顺序：' + '、'.join(selection['simplicity_order'])],
            ['比较身份', f'时钟 {clock}；范围 common；使用真实算法 ID，不推定上一版身份'],
        ])
        for row in rows:
            lines += ['', f'{row["candidate_id"]}：未成熟 {row["pending_n"]} 个；成熟案例缺预测 {row["missing_prediction_n"]} 个；'
                      f'事前排除 {len(row["excluded_origins"])} 个起点；支持量检查：'
                      + ('通过。' if all(row['support'].values()) else '不足（' + '、'.join(k for k, v in row['support'].items() if not v) + '）。')]
        lines += ['', '### 2. 算法效果比较', ''] + comparison(result, rows)
        lines += [''] + visual_review(rows)
        lines += ['', '### 3. 投资结果：三年固定持有', ''] + holding_table(result, rows)
        spec = result['conventions']
        lines += ['', '### 4. 本轮决定与证据边界', '', decision, '',
                  f'数据资格：历史 PIT `{result["historical_pit"]}`；样本性质 `{spec["validation_status"]}`。'
                  f'独立验收：未核验（{result["independent_evidence"]}）；交易策略：未评价（{result["strategy"]}）。', '',
                  '历史筛查通过不等于统计显著、独立预测能力或上线资格；本报告不改变研究或线上模型。', '']
    lines += appendix(result)
    return '\n'.join(lines) + '\n'


def selected_primary_row(result):
    clock = result['decision_clock']
    ranking = result['eligible_ranking'][clock]
    if not ranking:
        return None
    return next(r for r in result['results'] if r['scope'] == 'common' and r['clock'] == clock
                and r['candidate_id'] == ranking[0] and r['status'] == 'passed')


def _paired_rows(result, clock):
    rows = [r for r in result['results'] if r['scope'] == 'common' and r['clock'] == clock]
    def cohort(row):
        return [(r['signal_date'], r['entry_date'], r['log_excess'], r['cash_terminal_amount'])
                for r in row['rows'] if r.get('included_in_evaluation', True) and r['log_excess'] is not None]
    if any(cohort(r) != cohort(rows[0]) for r in rows[1:]):
        raise ValueError('iteration report candidates do not share the same cohort')
    return rows


def _compact_verdict(result, rows):
    ranking = result['eligible_ranking'][rows[0]['clock']]
    if not ranking:
        return '无合格优胜者。'
    best = next(r for r in rows if r['candidate_id'] == ranking[0])
    tied = any(r['candidate_id'] != best['candidate_id'] and r['status'] == 'passed'
               and abs(r['J'] - best['J']) <= result['report_context']['selection']['J_tolerance'] for r in rows)
    if 'comparison_review' in result:
        if result['purpose'] == 'technical_acceptance':
            return '技术验算，不作算法选型决定。'
        upgrades = result['comparison_review']['upgrade_ranking'][rows[0]['clock']]
        return (f'{upgrades[0]}：整体升级证据支持。' if upgrades else
                f'暂不认定整体升级；{best["candidate_id"]} 仅为预测指标比较优先。')
    return (f'{best["candidate_id"]} 优先：检查全通过；J 差在预定容差内，按简单方案优先。' if tied else
            f'{best["candidate_id"]} 较优：检查全通过，合格算法中 J 最高。')


def _compact_comparison(result, rows):
    # Keep the same metric values and gate statuses; omit repeated methodological prose.
    lines = comparison(result, rows)
    end = next(i for i, line in enumerate(lines) if not line)
    rmse = '；'.join(f'{r["candidate_id"]} {pp(r["RMSE"])} / {pp(r["baseline_RMSE"])}' for r in rows)
    if result['report_context']['version'] == 'score-iteration-report-v6':
        rmse = '；'.join(f'{r["candidate_id"]} {pp(r["RMSE"])}' for r in rows)
        baseline = rows[0]['baseline_RMSE']
        return lines[:end] + ['', '**结论：' + _compact_verdict(result, rows) + '**', '',
                             'RMSE：' + rmse + '；共同基准 ' + pp(baseline) + '。']
    return lines[:end] + ['', '**结论：' + _compact_verdict(result, rows) + '**', '',
                         'RMSE（评分预测 / 基准）：' + rmse + '。']


def _compact_holding(result, rows):
    full = holding_table(result, rows)
    lines = [line for line in full if line.startswith('|')]
    conclusions = []
    # Conclusions follow the dimensions actually displayed; detailed path risks live in diagnostics.
    for label, key, statistic, higher in [('平均期末金额', 'terminal_amount', 'mean', True),
                                         ('中位期末金额', 'terminal_amount', 'median', True),
                                         ('跑赢现金比例', 'cash_outperformance_frequency', None, True),
                                         ('到期亏本金比例', 'principal_loss_frequency', None, False)]:
        values = []
        for row in rows:
            h = row['holding']['high']
            value = h[key][statistic] if statistic else h[key]
            values.append((row['candidate_id'], value if h['valid_n'] else None))
        conclusions.append(f'**{label}：{dimension_verdict(values, higher)}。**')
    refs = []
    for row in rows:
        high, all_h = row['holding']['high'], row['holding']['all']
        a, b = high['terminal_amount']['mean'], all_h['terminal_amount']['mean']
        relation = '不足' if a is None or b is None else ('相同' if math.isclose(a, b) else '更高' if a > b else '更低')
        refs.append(f'{row["candidate_id"]} {relation}')
    conclusions.append('**高预测组平均金额 vs 全部月份：' + '；'.join(refs) + '。**')
    if result['report_context']['version'] == 'score-iteration-report-v6':
        if all(not r['holding']['high']['valid_n'] for r in rows):
            return lines + ['', '**结论：高预测组不足，无法比较。**']
        replacements = {'平均期末金额': '均值', '中位期末金额': '中位数', '跑赢现金比例': '跑赢现金',
                        '到期亏本金比例': '亏本金'}
        concise = []
        for statement in conclusions[:4]:
            for old, new in replacements.items():
                statement = statement.replace(old, new)
            concise.append(statement)
        all_higher = all(r['holding']['high']['terminal_amount']['mean'] is not None and
                         r['holding']['high']['terminal_amount']['mean'] > r['holding']['all']['terminal_amount']['mean']
                         for r in rows)
        concise.append('**各算法高组平均金额均高于全部月份参照。**' if all_higher else conclusions[-1])
        return lines + ['', ' '.join(concise)]
    return lines + ['', ' '.join(conclusions)]


REVIEW_PREDICTION = {'improved': '改善', 'tied': '相近', 'worse': '退步',
                     'not_qualified': '原必要检查未通过', 'insufficient': '不足'}
REVIEW_RETURN = {'supported': '一致改善', 'limited': '有限改善', 'unchanged': '相同',
                 'tradeoff': '有取舍', 'not_improved': '未改善', 'insufficient': '不足'}
REVIEW_OVERALL = {'overall_upgrade_supported': '整体升级证据支持', 'prediction_only': '仅预测改善',
                  'prediction_return_tradeoff': '预测改善、收益有取舍',
                  'no_robust_upgrade': '暂不认定稳健升级', 'no_prediction_upgrade': '未体现预测升级',
                  'insufficient': '资料不足'}


def comparison_review_table(result, clock):
    review = result['comparison_review']
    pairs = [r for r in review['results'] if r['clock'] == clock]
    lines = [f'**参照算法：{review["reference_candidate"]}。** 历史收益均值仍是J的计算基准。', '']
    lines += table(['算法', 'J优势', '预测改善', '投资结果', '稳健性', '整体结论'], [
        [r['candidate_id'], pp(r['full']['J_gain']), REVIEW_PREDICTION[r['prediction_conclusion']],
         REVIEW_RETURN[r['investment_conclusion']], STATUSES[r['robustness_conclusion']],
         REVIEW_OVERALL[r['overall_conclusion']]] for r in pairs])
    upgrades = review['upgrade_ranking'][clock]
    verdict = ('技术验算，不作算法选型决定。' if result['purpose'] == 'technical_acceptance' else
               f'{upgrades[0]} 获得整体升级证据支持。' if upgrades else '本轮没有获得整体升级证据支持的算法。')
    lines += ['', '**结论：' + verdict + '**']
    improved = [r for r in pairs if r['prediction_conclusion'] == 'improved']
    if improved:
        lines += ['', '删后最小J优势：' + '；'.join(
            f'{r["candidate_id"]} {pp(r["min_stress_J_gain"])}（{r["weakest_test"]}）' for r in improved) + '。']
    lines += ['', '收益仅均值变好记有限改善；关键案例／共同行情删除后，J优势须仍超过原比较容差。数值排名第一不自动代表整体升级。']
    return lines


def render_annual_report(result):
    context, clock = result['report_context'], result['decision_clock']
    auxiliary = result['auxiliary_evaluations']['36']
    primary_rows, auxiliary_rows = _paired_rows(result, clock), _paired_rows(auxiliary, clock)
    winner = selected_primary_row(result)
    technical = result['purpose'] == 'technical_acceptance'
    synthetic = result['conventions']['validation_status'] == 'synthetic'
    lines = [f'# 评分算法实验报告｜{context["asset"]}', '',
             '**' + ('合成演示 · 非真实研究效果。' if synthetic else '技术验收 · 不作算法选型。' if technical else '一年主决策。')
             + ' ' + _compact_verdict(result, primary_rows) + '**', '',
             f'`{context["experiment_id"]}` · `{context["version"]}` · 主时钟 `{clock}`', '',
             '### 1. 实验设置', '']
    if context.get('valuation_policy'):
        lines += ['**估值时钟：1交易日为主，2交易日为延迟对照；T日收盘出分使用T−1及更早估值。5日仅作压力检查。**', '']
    values = []
    for name, rows in [('一年（主）', primary_rows), ('三年（辅）', auxiliary_rows)]:
        h = rows[0]['holding']['all']
        counts = ' / '.join(f'{r["candidate_id"]} {r["valid_n"]}' for r in rows)
        if 'comparison_review' in result and len({r['valid_n'] for r in rows}) == 1:
            counts = f'各算法均 {rows[0]["valid_n"]}'
        values.append([name, f'{h["first_entry"] or "不足"} 至 {h["last_entry"] or "不足"}', h['valid_n'],
                       counts, rows[0]['pending_n']])
    lines += table(['期限', '成熟买入日期', '成熟案例', '完整预测案例', '待成熟'], values)
    if 'comparison_review' in result:
        lines += ['', '### 三类比较结论', ''] + comparison_review_table(result, clock)
    lines += ['', '按各自期限独立判成熟；同一期限 A/B 用相同月份。缺预测不缩小评价集。', '',
              '### 2. 算法效果', '', '#### 一年主评价', ''] + _compact_comparison(result, primary_rows)
    lines += ['', '#### 三年辅助评价', ''] + _compact_comparison(auxiliary, auxiliary_rows)
    if winner:
        other = next(r for r in auxiliary_rows if r['candidate_id'] == winner['candidate_id'])
        qualifier = '预测指标' if 'comparison_review' in result else ''
        lines += ['', f'**一年{qualifier}比较优先的是 {winner["candidate_id"]}；其三年检查{STATUSES[other["status"]]}。三年不改变选优。**']
    else:
        lines += ['', '**三年结果不能替代一年形成优胜结论。**']
    alerts = []
    for rows, term in [(primary_rows, '一年'), (auxiliary_rows, '三年')]:
        for row in rows:
            d = row['visual_diagnostics']
            flags = []
            if row['missing_prediction_n']:
                flags.append(f'缺预测 {row["missing_prediction_n"]}')
            if row['excluded_origins']:
                flags.append(f'事前排除 {len(row["excluded_origins"])}')
            if d['constant']:
                flags.append('常数预测')
            if d['correlation'] is not None and d['correlation'] < 0:
                flags.append('负相关')
            if flags:
                alerts.append(f'{term}/{row["candidate_id"]}：' + '、'.join(flags))
    if alerts:
        lines += ['', '**异常：**' + '；'.join(alerts) + '。']
    if winner:
        qualification = ' 预测指标比较图，不代表通过整体升级。' if 'comparison_review' in result else ''
        lines += ['', '**主图：每个买入月份 → 随后12个月的预测与实际收益。**'+qualification, '',
                  f'![一年主评价较优算法](forecast-main-{winner["candidate_id"]}-{clock}.png)']
    else:
        lines += ['', '**主图：无一年合格优胜者，暂不展示。**']
    capital = f'{result["principal"]/10000:g} 万元人民币' if result['currency'] == 'CNY' else f'{amount(result["principal"])} {result["currency"]}'
    lines += ['', '### 3. 固定持有结果', '',
              f'每月一个独立买入案例，各投 {capital}，持有一年或三年；**不是定投账户**。', '',
              '**高预测组**＝各算法预测最高的约1/3月份，月份可能不同；**全部月份**＝不筛选。'
              '**跑赢现金比例**＝同日买入、同期限持有，比现金赚得更多的案例比例。', '',
              '#### 一年持有', ''] + _compact_holding(result, primary_rows)
    lines += ['', '#### 三年持有', ''] + _compact_holding(auxiliary, auxiliary_rows)
    if 'same_score_three_year' in result:
        cells = [r for r in result['same_score_three_year']['results'] if r['clock'] == clock and r['scope'] == 'common']
        labels = {'positive': '高预测组收益更高', 'non_positive': '高预测组未体现收益优势', 'insufficient': '不足'}
        same_score_line = '**同一评分三年诊断：**' + '；'.join(
            f'{r["candidate_id"]} {labels[r["direction"]]}' + (f'（Δ {pp(r["delta"])}）' if r['direction'] != 'insufficient' else '')
            for r in cells) + '。不参与选优，明细见附录。'
        if 'comparison_review' in result and cells and all(r['direction'] == 'positive' for r in cells):
            same_score_line = '**同一评分三年诊断：**各算法高组收益均更高，Δ '+pp(min(r['delta'] for r in cells))+' 至 '+pp(max(r['delta'] for r in cells))+'。仅作辅助。'
        lines += ['', same_score_line]
    if 'development_review' in result:
        review = result['development_review']
        evidence = {'development': '历史开发', 'synthetic': '合成验算', 'untouched_declared': '声明未触碰、待核验',
                    'forward_declared': '声明前瞻记录、待核验'}[review['evidence_use']]
        perturbation = {'not_evaluated': '未评价', 'recorded': '已记录、待核验', 'not_applicable': '不适用'}[review['perturbation_review']['status']]
        lines += ['', f'研究方式：全量历史滚动开发；证据：{evidence}；参数扰动：{perturbation}。']
    lines += ['', '**金额含本金；组间差额不代表按评分交易能多赚的钱。**', '',
              f'证据：PIT `{result["historical_pit"]}`；独立预测能力未核验；交易策略未评价。', '',
              'J 是预测改善率，不是投资收益率；RMSE、Δ 为年化对数超现金收益的百分点。', '',
              '[附录：分红费用、完整风险、评分分布、其他算法与三年图](diagnostics.md) · [结构化结果](report.json)']
    return '\n'.join(lines) + '\n'


def render_annual_diagnostics(result):
    clock, auxiliary = result['decision_clock'], result['auxiliary_evaluations']['36']
    lines = ['# 附录：完整诊断', '', '[返回简报](report.md)', '', conclusion(result, clock, _paired_rows(result, clock)), '']
    if 'comparison_review' in result:
        lines = ['# 附录：完整诊断', '', '[返回简报](report.md)', '',
                 _compact_verdict(result, _paired_rows(result, clock)), '']
        for review_clock in result['eligible_ranking']:
            lines += [f'## 三类比较与删除场景：{review_clock}', ''] + comparison_review_table(result, review_clock)
            for pair in result['comparison_review']['results']:
                if pair['clock'] != review_clock:
                    continue
                lines += ['', f'### {pair["candidate_id"]} 相对 {pair["reference_id"]}', '']
                high = pair['full']
                lines += [f'高组共有 {high["high_group_overlap"]} 个月；新增 {len(high["high_group_added"])}／移出 {len(high["high_group_removed"])}。', '']
                lines += table(['删除检验', '删除数', '剩余数', 'J优势', 'Δ优势', '投资比较', '结论'], [
                    [r['test'], len(r['removed']), r['candidate']['n'], pp(r['J_gain']), pp(r['delta_gain']),
                     REVIEW_RETURN[r['investment']['status']], STATUSES[r['status']]] for r in pair['tests']])
        lines += ['', '全部删除日期、双方数值和支持量见report.json；原预测／基准／分组保持，未重训。各行是压力场景，不是独立样本或显著性检验。', '']
    if 'development_review' in result:
        review = result['development_review']
        lines += ['## 开发约束与证据边界', '', '不永久划出历史验证集；滚动预测的拟合与校准只使用当时可见且已成熟的标签。'
                  '反复参与因子、模型及参数选择的历史仍是开发证据；删年、扰动和预算约束均不能认证独立性。', '']
        lines += table(['项目', '本轮记录'], [
            ['研究族', review['family_id']], ['累计试验 / 上限', f'{review["trial_count"]} / {review["max_trials"]}'],
            ['已用轮次 / 上限', f'{review["rounds_used"]} / {review["max_rounds"]}'],
            ['复杂度上限', f'{review["max_complexity"]}（{review["complexity_unit"]}）'],
            ['扰动状态', review['perturbation_review']['status']], ['预定扰动规则', review['perturbation_review']['rule']]])
        lines += ['', '**约束结论：声明台账在限额内；外部试验是否漏记、滚动实现及独立证据仍需核验。**', '']
    if 'same_score_three_year' in result:
        lines += ['## 同一评分的三年持有诊断', '',
                  '在三年已成熟的共同月份中，按当时冻结的一年最终预测重新应用同一三分组规则；并列不拆。'
                  '不使用三年预测，不计算跨期限 J／RMSE，不改变一年选优。Δ 是三年年化对数超现金收益差。', '']
        for diagnostic_clock in result['eligible_ranking']:
            cells = [r for r in result['same_score_three_year']['results'] if r['clock'] == diagnostic_clock and r['scope'] == 'common']
            labels = {'positive': '高组收益更高', 'non_positive': '未体现高组收益优势', 'insufficient': '不足'}
            lines += [f'### 时钟 {diagnostic_clock}', ''] + table(
                ['算法', '三年成熟案例', '缺一年预测', '高低组收益差 Δ', '诊断结论'],
                [[r['candidate_id'], r['n'], r['missing_prediction_n'], pp(r['delta']), labels[r['direction']]] for r in cells])
            lines += ['', '**区分比较：' + dimension_verdict([(r['candidate_id'], r['delta'] if r['direction'] != 'insufficient' else None) for r in cells]) + '。仅为辅助诊断。**', '']
            lines += _compact_holding(auxiliary, cells) + ['']
    for evaluation in [result, auxiliary]:
        term = '一年' if evaluation['primary_horizon'] == 12 else '三年'
        lines += [f'## {term}持有口径与风险', ''] + holding_table(evaluation, _paired_rows(evaluation, clock)) + ['']
    for h, evaluation in [(12, result), (36, auxiliary)]:
        term = '一年' if h == 12 else '三年'
        lines += [f'### {term}诊断', '']
        # Reuse the same diagnostics and evidence tables; qualify filenames and horizon wording.
        for other_clock in evaluation['eligible_ranking']:
            rows = _paired_rows(evaluation, other_clock)
            lines += [f'#### 时钟 {other_clock}', '']
            if other_clock != clock:
                lines += comparison(evaluation, rows) + ['', '该时钟仅作诊断，不改变预声明主时钟的决定。', '']
            rendered = '\n'.join(visual_review(rows)).replace('三年', term).replace('(forecast-', f'(forecast-h{h}-')
            lines += [rendered, '']
        detail = '\n'.join(appendix(evaluation)).split('### 一年／五年持有披露')[0]
        lines += [detail.replace('## 附录：完整证据', f'### {term}完整证据'), '']
    lines += ['完整结构化结果见 [report.json](report.json)；各期限训练证据与预测身份分别保留。']
    return '\n'.join(lines) + '\n'

"""Concise v6 opportunity reports; frozen rankings never become new forecasts."""
import json
import math
from pathlib import Path

import numpy as np

from .forecast_reporting import amount, dimension_verdict, table
from .forecast_visuals import finite, limits, month

STATUSES = {
    'passed': '通过', 'not_passed': '未通过', 'insufficient': '不足',
    'stable': '较稳定', 'dependent': '案例／行情依赖',
    'improved': '改善', 'tied': '相近', 'worse': '退步',
    'upgrade_supported': '支持升级', 'no_upgrade': '不升级',
    'positive': '高组更高', 'non_positive': '未体现优势',
}
GROUP_NAMES = {'low': '低分组', 'middle': '中分组', 'high': '高分组', 'all': '全部月份'}
RISK_NAMES = {
    'principal_loss_frequency': '到期亏本金比例',
    'mean_principal_shortfall': '平均亏损负担',
    'mean_holding_drawdown': '平均持有最大回撤',
}
SIMPLE_TARGET = 'annualized_simple_cash_excess_return'


def pp(value):
    return '不足' if not finite(value) else f'{value * 100:.2f}pp'


def pct(value):
    return '不足' if not finite(value) else f'{value * 100:.2f}%'


def state(value):
    return STATUSES.get(value, '未评价' if value is None else str(value))


def pair_stability(pair):
    gain = pair.get('full', {}).get('G_gain')
    if finite(gain) and gain <= 1e-12:
        return '未形成正优势'
    return state(pair.get('robustness_conclusion'))


def cells(evaluation, clock):
    """A common reference must mean exactly the same realized cases."""
    result = [r for r in evaluation.get('results', [])
              if r['clock'] == clock and r['scope'] == 'common']

    def number(value):
        return value if finite(value) else None

    def cohort(cell):
        return [(r['signal_date'], r['entry_date'], r.get('exit_date'),
                 number(r.get('log_return')), number(r.get('log_excess'))) for r in cell.get('rows', [])
                if r.get('included_in_evaluation', True)]

    if result and any(cohort(row) != cohort(result[0]) for row in result[1:]):
        raise ValueError('opportunity report candidates do not share the same cohort')
    return result


def selected_primary_row(result):
    clock = result['decision_clock']
    ranking = result.get('eligible_ranking', {}).get(clock, [])
    if not ranking:
        return None
    found = next((r for r in cells(result, clock) if r['candidate_id'] == ranking[0]), None)
    if found and found.get('status') == 'passed' and found.get('robustness_status') == 'stable':
        return found
    return None


def conclusion(result):
    if result.get('purpose') == 'technical_acceptance':
        return '技术验算，不作算法选型决定。'
    if result.get('report_context', {}).get('monthly_sampling'):
        passed = selected_primary_row(result) is not None
        return ('本取样日的一年完整检查与自身稳健性通过；' if passed else
                '本取样日的一年检查未全部通过；') + '固定模型诊断，不选择最优交易日。'
    clock = result['decision_clock']
    upgrades = result.get('opportunity_review', {}).get('upgrade_ranking', {}).get(clock, [])
    if upgrades:
        return f'{upgrades[0]} 的高分收益优势改善，支持本轮历史开发升级。'
    winner = selected_primary_row(result)
    if winner:
        return f'本轮不升级；{winner["candidate_id"]} 按 G 与预定简单顺序比较优先。'
    return '本轮无稳健合格优胜者，不升级。'


def _metric_table(rows, auxiliary=False, delta_min=.02):
    values = []
    for row in rows:
        adjacent = row.get('adjacent_gaps', {})
        delta = row.get('delta')
        delta_status = ('不足' if not finite(delta) or not all(row.get('support', {}).values()) else
                        '通过' if delta+1e-12 >= delta_min else '未通过')
        values.append([
            row['candidate_id'], '**' + pp(row.get('G')) + '**',
            pp(delta) if auxiliary else pp(delta) + ' · ' + delta_status,
            pp(adjacent.get('middle_minus_low')), pp(adjacent.get('high_minus_middle')),
            state(row.get('order_status')), state(row.get('risk_status')),
            '仅辅助' if auxiliary else ('完整样本未通过' if row.get('status') == 'not_passed'
                                      else state(row.get('robustness_status'))),
        ])
    return table(['算法', 'G', 'Δ', '中−低', '高−中', '顺序', '风险', '稳健性'], values)


def _holding_table(result, rows):
    values = []
    for row in rows:
        h = row['holding']['high']
        values.append([row['candidate_id'] + ' 高分组', h['valid_n'],
                       amount(h['terminal_amount']['mean']), amount(h['terminal_amount']['median']),
                       pct(h['cash_outperformance_frequency']), pct(h['principal_loss_frequency'])])
    if rows:
        h = rows[0]['holding']['all']
        values.append(['全部月份参照', h['valid_n'], amount(h['terminal_amount']['mean']),
                       amount(h['terminal_amount']['median']), pct(h['cash_outperformance_frequency']),
                       pct(h['principal_loss_frequency'])])
    lines = table(['案例', '数量', '平均期末金额', '中位金额', '跑赢现金', '亏本金'], values)
    if len(rows) == 1:
        row = rows[0]
        high, all_cases = row['holding']['high'], row['holding']['all']

        def compare(high_value, all_value):
            if not high['valid_n'] or not all_cases['valid_n'] or not finite(high_value) or not finite(all_value):
                return '不足'
            if math.isclose(high_value, all_value, rel_tol=0, abs_tol=1e-12):
                return '相近'
            return '更高' if high_value > all_value else '更低'

        detail = ('平均期末金额' + compare(high['terminal_amount']['mean'], all_cases['terminal_amount']['mean'])
                  + '；亏本金比例' + compare(high['principal_loss_frequency'], all_cases['principal_loss_frequency']))
        if not all(row.get('support', {}).values()):
            detail += '；支持量不足，仅作描述'
        return lines + ['', f'**持有结论：**{row["candidate_id"]} 高分组相对全部月份：' + detail + '。']
    means, losses = [], []
    for row in rows:
        h = row['holding']['high']
        means.append((row['candidate_id'], h['terminal_amount']['mean'] if h['valid_n'] else None))
        losses.append((row['candidate_id'], h['principal_loss_frequency'] if h['valid_n'] else None))
    lines += ['', '**持有结论：**平均金额' + dimension_verdict(means)
              + '；亏本金比例' + dimension_verdict(losses, higher=False) + '。']
    return lines


def _auxiliary_conclusion(rows):
    if len(rows) != 1:
        return 'G ' + dimension_verdict([(r['candidate_id'], r.get('G')) for r in rows])
    row = rows[0]
    gain = row.get('G')
    detail = f'{row["candidate_id"]} G {pp(gain)}'
    if finite(gain):
        direction = '接近' if abs(gain) <= 1e-12 else '高于' if gain > 0 else '低于'
        detail += f'（高分组平均超现金收益{direction}全部月份）'
    detail += f'；顺序{state(row.get("order_status"))}、风险{state(row.get("risk_status"))}'
    if not all(row.get('support', {}).values()):
        detail += '；支持量不足，仅作描述'
    return detail


def _comparison_table(result):
    clock = result['decision_clock']
    review = result.get('opportunity_review', {})
    pairs = [p for p in review.get('results', []) if p['clock'] == clock and p.get('scope', 'common') == 'common']
    if result.get('report_context', {}).get('monthly_sampling') and not pairs:
        return ['**比较边界：**同一模型的取样日诊断；不同取样日的实际买入／退出日期不同，不作同日期算法升级比较。']
    lines = [f'参照算法：**{review.get("reference_candidate", "未声明")}**。', '']
    lines += table(['候选', '相对参照 G 差', '机会价值', '风险', '稳健性', '结论'], [
        [p['candidate_id'], pp(p.get('full', {}).get('G_gain')), state(p.get('opportunity_conclusion')),
         state(p.get('risk_conclusion')), pair_stability(p),
         state(p.get('overall_conclusion'))] for p in pairs])
    lines += ['', '**比较结论：' + conclusion(result) + '**']
    return lines


def _setting_row(term, rows):
    if not rows:
        return [term, '不足', 0, '不足', '不足']
    h = rows[0]['holding']['all']
    complete = [r['n'] - r.get('missing_prediction_n', 0) for r in rows]
    counts = str(complete[0]) if len(set(complete)) == 1 else ' / '.join(
        f'{r["candidate_id"]} {n}' for r, n in zip(rows, complete, strict=True))
    return [term, f'{h["first_entry"] or "不足"} 至 {h["last_entry"] or "不足"}',
            h['valid_n'], counts, rows[0].get('pending_n', '不足')]


def render_report(result):
    """Use one-year G for decisions; never claim a legacy log mean is a simple mean."""
    clock = result['decision_clock']
    primary = cells(result, clock)
    secondary = cells(result.get('same_score_three_year', {}), clock)
    context = result['report_context']
    synthetic = result.get('conventions', {}).get('validation_status') == 'synthetic'
    lines = [f'# 评分研究｜{context["asset"]}', '',
             '**' + ('合成验算，非真实研究效果。' if synthetic else '') + conclusion(result) + '**', '',
             f'`{context["experiment_id"]}` · `{context["version"]}` · 主时钟 `{clock}`', '',
             '## 实验设置', '']
    if context.get('monthly_sampling'):
        sampling = context['monthly_sampling']
        day = '最后一个' if sampling['ordinal'] == 'last' else f'第{sampling["ordinal"]}个'
        lines += [f'**取样：每月{day}交易日收盘；次交易日开盘买入，12／36个月后同位置收盘退出。**', '']
    lines += table(['持有期', '成熟买入日期', '成熟案例', '完整一年评分', '待成熟'], [
        _setting_row('一年（主）', primary), _setting_row('三年（辅，同一评分）', secondary)])
    if context.get('frozen_original_sources'):
        lines += ['', '**来源时钟：冻结原版重评，分析时钟不代表各算法具有相同估值延迟。**', '']
        lines += table(['算法','保留的原来源时钟'],[[cid,', '.join(clocks.values())] for cid,clocks in context['frozen_original_sources'].items()])
    if result.get('report_context', {}).get('holding_execution') == 'next_session_close':
        lines += ['**信息研究口径：次交易日真实收盘进入，固定持有至到期收盘；没有构造开盘价，不授予开盘成交策略资格。**', '']
    lines += ['', '评分每日更新；本次按月取样。一年与三年各自判成熟，缺预测不缩小评价集。', '',
              '## 一年主评价', ''] + _metric_table(primary, delta_min=context['delta_min'])
    lines += ['', f'G、Δ及相邻差均为年化普通超现金收益差（pp＝百分点）；Δ要求≥{pp(context["delta_min"])}。', '',
              '**顺序／风险结论：**' + '；'.join(
                  f'{r["candidate_id"]} 顺序{state(r.get("order_status"))}、风险{state(r.get("risk_status"))}'
                  for r in primary) + '。', ''] + _comparison_table(result)
    if any(r.get('prediction_diagnostic_status') == 'available' for r in primary):
        lines += ['', '**预测数值诊断（不决定排名）：**', ''] + table(
            ['算法', 'J', '预测 RMSE', '基准 RMSE'], [
                [r['candidate_id'], pct(r.get('J')), pp(r.get('RMSE')), pp(r.get('baseline_RMSE'))]
                for r in primary])
        lines += ['', '**诊断结论：**J ' + dimension_verdict([(r['candidate_id'], r.get('J')) for r in primary])
                  + '；RMSE ' + dimension_verdict([(r['candidate_id'], r.get('RMSE')) for r in primary], higher=False) + '。']
    if any(r.get('prediction_diagnostic_status') == 'not_available_target_mismatch' for r in primary):
        lines += ['', '**J／RMSE：旧对数收益预测仅用于排序，新普通收益口径诊断缺失；不能直接指数转换为平均普通收益预测。**']
    elif not any(r.get('prediction_diagnostic_status') == 'available' for r in primary):
        lines += ['', '**J／RMSE：有效普通收益预测或基准不足，未形成诊断结论。**']
    if any(r.get('prediction_diagnostic_status')=='not_applicable_ordinal_score' for r in primary):
        lines += ['', '**原冻结评分只用于排序，J／RMSE不适用；固定公式没有收益标签训练量，不编造训练名单。**']
    winner = selected_primary_row(result)
    if winner:
        lines += ['', f'![{winner["candidate_id"]} 一年主图](opportunity-main-{winner["candidate_id"]}-{clock}.png)', '',
                  ('每点对应一个买入月及随后一年结果；预测、实际和基准使用同一普通收益单位。'
                   if plot_series(winner, result.get('conventions', {}).get('target'))['mode'] == 'ordinary_forecast' else
                   '每点对应一个买入月及随后一年结果；旧预测只以低／中／高组颜色表达，不冒充普通收益预测值。')]
        if context.get('report_options', {}).get('score_return_chart') is True:
            signal = score_return_series(result, winner)
            stem = f'opportunity-score-return-{winner["candidate_id"]}-{clock}'
            lines += ['', f'![{winner["candidate_id"]} 评分信号与随后一年收益]({stem}.png)', '',
                      ('上图为原冻结0—10展示评分，下图为随后一年实际普通超现金收益。'
                       if signal['mode'] == 'display_score' else
                       '没有冻结0—10展示分：上图保留原始评分信号（冻结收益预测），下图为随后一年实际普通超现金收益。'),
                      '两轴分别标注单位，不据此比较数值拟合误差；未成熟区间保留信号、收益留空。'
                      '这是月度取样，只能观察月间变化，不能证明每日平滑。'
                      f'[图中原始数值]({stem}.json)。']
    else:
        lines += ['', '**主图：无稳健合格优胜者，其他算法诊断见附录。**']
    lines += ['', '## 三年辅助评价', ''] + _metric_table(secondary, auxiliary=True)
    lines += ['', '**辅助结论：**' + _auxiliary_conclusion(secondary)
              + '；使用同一年评分，不计算跨期 J／RMSE，不改变一年决定。', '', '## 固定持有结果', '',
              f'每月一个独立案例，各投 **{amount(result["principal"])} {result["currency"]}**，持有一年或三年；**不是定投账户**。', '',
              '高分组＝各自评分最高的约1/3案例；全部月份＝不筛选；跑赢现金＝比同日起持有同一期限现金赚得更多。', '',
              '**一年持有**', ''] + _holding_table(result, primary)
    lines += ['', '**三年持有（同一年评分）**', ''] + _holding_table(result, secondary)
    lines += ['', '**边界：**G受极值影响；行情依赖不等于因子无效。上述为历史开发证据，独立预测能力未核验；'
              '未来收益顺序不作保证；月度抽样不证明日频稳定，交易策略未评价，组间差额不是账户增益。', '',
              '[附录：完整分组、风险、删除检查和其他图](diagnostics.md) · [结构化结果](report.json)']
    return '\n'.join(lines) + '\n'


def _group_table(cell):
    values = []
    for group in ('low', 'middle', 'high', 'all'):
        h = cell['holding'][group]
        values.append([GROUP_NAMES[group], h['valid_n'], pct(cell.get('group_means', {}).get(group)),
                       amount(h['terminal_amount']['mean']), amount(h['terminal_amount']['median']),
                       pct(h['principal_loss_frequency']), pct(h['cash_outperformance_frequency']),
                       pct(h['holding_drawdown']['mean']), pct(h['holding_drawdown']['maximum'])])
    return table(['组别', '案例', '平均普通超现金收益', '平均金额', '中位金额', '亏本金', '跑赢现金',
                  '平均持有最大回撤', '最差持有回撤'], values)


def _stress_table(tests, pair=False):
    values = []
    for test in tests:
        metric = test.get('candidate', test.get('metrics', test))
        if not isinstance(metric, dict):
            metric = {}
        adjacent = metric.get('adjacent_gaps', {})
        removed = test.get('removed', test.get('removed_dates', []))
        values.append([test.get('test', test.get('name', '未命名')), len(removed), metric.get('n', '不足'),
                       pp(metric.get('G')), pp(adjacent.get('middle_minus_low')), pp(adjacent.get('high_minus_middle')),
                       pp(test.get('G_gain')) if pair else '—', state(test.get('status')),
                       '、'.join(map(str, removed))])
    return table(['删除场景', '删除数', '剩余数', 'G', '中−低', '高−中', 'G优势', '结论', '删除买入起点'], values)


def render_diagnostics(result):
    lines = ['# 附录：机会价值、风险与稳健性', '', '[返回简报](report.md)', '',
             'G、Δ和分组均值统一为年化普通超现金收益；三年先逐笔将标的和现金各自年化，再相减。'
             '金额是实际持满相应期限的期末金额，未将平均对数收益指数化。', '',
             '删除保留原预测和原分组；案例窗口重叠，压力场景不是独立样本，也不是显著性检验。', '']
    conventions = result.get('conventions', {})
    lines += table(['持有口径', '声明'], [
        ['币种／现金', f'{result["currency"]} / {result.get("cash", "未声明")}'],
        ['价格', conventions.get('price_convention', '未声明')],
        ['分红', conventions.get('dividends', '未声明')],
        ['费用', conventions.get('fees', '未声明')],
        ['原预测目标', conventions.get('target', '未声明')],
        ['历史可见性 PIT', result.get('historical_pit', 'unverified')],
    ]) + ['']
    for horizon, evaluation in [(12, result), (36, result.get('same_score_three_year', {}))]:
        for cell in evaluation.get('results', []):
            label = f'{cell["candidate_id"]} / {cell["clock"]} / {cell["scope"]}'
            lines += [f'## {horizon}个月｜{label}', ''] + _group_table(cell)
            lines += ['', '**结论：**顺序' + state(cell.get('order_status')) + '；风险' + state(cell.get('risk_status'))
                      + ('；稳健性' + state(cell.get('robustness_status')) if horizon == 12 else '；三年仅辅助') + '。', '']
            risk = cell.get('risk', {})
            lines += table(['风险指标', '高分组', '全部案例', '高组−全部'], [
                [label, pct(risk.get('high', {}).get(key)), pct(risk.get('all', {}).get(key)),
                 pp(risk.get('differences', {}).get(key))] for key, label in RISK_NAMES.items()])
            lines += ['', '支持量：`' + str(cell.get('support', {})) + '`；缺预测 '
                      + str(cell.get('missing_prediction_n', 0)) + '；待成熟 ' + str(cell.get('pending_n', 0)) + '。', '',
                      '未通过项：`' + str(cell.get('failures', [])) + '`；不足项：`'
                      + str(cell.get('missing_requirements', [])) + '`。', '']
            if cell['scope'] == 'common':
                lines += [f'![诊断图](opportunity-h{horizon}-{cell["candidate_id"]}-{cell["clock"]}.png)', '']
    review = result.get('opportunity_review', {})
    for cell in review.get('candidate_reviews', []):
        lines += [f'## 自身稳健性｜{cell["candidate_id"]} / {cell["clock"]}', '',
                  '**结论：' + state(cell.get('robustness_status')) + '**；删后最小 G '
                  + pp(cell.get('min_stress_G')) + '；最弱场景 `' + str(cell.get('weakest_test')) + '`。', '']
        lines += _stress_table(cell.get('tests', [])) + ['']
    for pair in review.get('results', []):
        lines += [f'## 相对参照｜{pair["candidate_id"]} vs {pair["reference_id"]} / {pair["clock"]}', '',
                  '**结论：' + state(pair.get('overall_conclusion')) + '**；机会价值'
                  + state(pair.get('opportunity_conclusion')) + '；风险' + state(pair.get('risk_conclusion'))
                  + '；稳健性' + pair_stability(pair) + '。', '',
                  '删后最小 G 优势：' + pp(pair.get('min_stress_G_gain')) + '；最弱场景 `'
                  + str(pair.get('weakest_test')) + '`。', '']
        lines += _stress_table(pair.get('tests', []), pair=True) + ['']
    protocol = result.get('development_review', {})
    if protocol:
        lines += ['## 开发证据', ''] + table(['项目', '值'], [
            ['证据用途', protocol.get('evidence_use')], ['累计试验', protocol.get('trial_count')],
            ['累计上限', protocol.get('max_trials')], ['参数扰动', protocol.get('perturbation_review')],
            ['独立证据', result.get('independent_evidence', 'unverified')]])
    lines += ['', '原三年预测、全部逐例标签、完整风险与所有删除后的数值保留在 [report.json](report.json)。'
              '新口径 J／RMSE不能与旧对数口径直接横比；本附录仅呈现已提供的评估结果。']
    return '\n'.join(lines) + '\n'


def plot_series(cell, target=None, horizon=12):
    """Expose precisely what a chart draws for tests and unit review."""
    native = horizon == 12 and (cell.get('prediction_target') or target) == SIMPLE_TARGET
    rows = sorted(cell.get('rows', []), key=lambda r: r['entry_date'])
    series = []
    for row in rows:
        included = row.get('included_in_evaluation', True)
        actual = row.get('simple_excess')
        if actual is None and finite(row.get('log_return')) and finite(row.get('log_excess')):
            actual = float(np.expm1(row['log_return']) - np.expm1(row['log_return'] - row['log_excess']))
        series.append(dict(entry_date=row['entry_date'], group=row.get('group'),
                           actual=actual if included else None,
                           prediction=row.get('prediction') if included and native else None,
                           baseline=row.get('baseline_prediction') if included and native else None))
    return dict(mode='ordinary_forecast' if native else 'ranking_only', rows=series)


def score_return_series(result, cell):
    """Keep the frozen score, or its original ranking signal, without a new mapping."""
    rows = sorted(cell.get('rows', []), key=lambda row: row['entry_date'])
    contract = result.get('report_context', {}).get('display_score_contract')
    ordinal=cell.get('prediction_target')=='frozen_ordinal_score'
    display = bool(contract and contract.get('mapping') == 'fixed_strictly_increasing'
                   and any(finite(row.get('display_score')) for row in rows))
    target = cell.get('prediction_target') or result.get('conventions', {}).get('target')
    legacy = target == 'annualized_log_cash_excess_return'
    actuals = plot_series(cell, target)['rows']
    plotted = []
    for row, actual in zip(rows, actuals, strict=True):
        signal = row.get('display_score') if display else row.get('prediction')
        plotted.append(dict(
            signal_date=row['signal_date'], entry_date=row['entry_date'],
            signal=float(signal) if finite(signal) else None,
            actual=float(actual['actual']) if finite(actual['actual']) else None,
            pending=row.get('exit_date') is None,
            included_in_evaluation=row.get('included_in_evaluation', True)))
    return dict(
        mode='display_score' if display or ordinal else 'frozen_prediction_signal',
        signal_field='display_score' if display else 'prediction',
        signal_unit='score_0_10' if display or ordinal else target,
        signal_label=('冻结展示评分（0—10分）' if display or ordinal else
                      '原始评分信号（对数超现金收益预测，%）' if legacy else
                      '原始评分信号（普通超现金收益预测，%）'),
        signal_scale=1 if display or ordinal else 100,
        actual_unit=SIMPLE_TARGET,
        sampling='monthly', smoothing='none', independent_daily_quality='not_evaluated',
        rows=plotted)


def _write_score_return_chart(result, cell, path, plotted):
    """Separate value scales share entry dates; pending outcomes never hide signals."""
    from PIL import Image, ImageDraw, ImageFont

    font_path = next((p for p in [Path('/System/Library/Fonts/Hiragino Sans GB.ttc'),
                                 Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'),
                                 Path('C:/Windows/Fonts/msyh.ttc')] if p.exists()), None)
    font = ImageFont.truetype(str(font_path), 18) if font_path else ImageFont.load_default(size=18)
    title_font = ImageFont.truetype(str(font_path), 23) if font_path else ImageFont.load_default(size=23)
    def tr(zh, en):
        return zh if font_path else en
    rows = plotted['rows']
    xvalues = [month(row['entry_date']) for row in rows]
    xmin, xmax = (min(xvalues)-.5, max(xvalues)+.5) if xvalues else (0, 1)
    image = Image.new('RGB', (1200, 680), 'white')
    draw = ImageDraw.Draw(image)
    title = f'{result["report_context"]["asset"]} | {cell["candidate_id"]}'
    title += tr(' | 评分信号与随后一年收益', ' | Frozen score signal and subsequent one-year return')
    if result.get('conventions', {}).get('validation_status') == 'synthetic':
        title += tr(' | 合成验算', ' | Synthetic')
    draw.text((28, 14), title, fill='#222222', font=title_font)
    draw.text((28, 52), tr('G比较优先，不代表升级；共享买入日期，两轴各自标单位。灰色区域：一年收益尚未成熟。',
                          'G priority, not an upgrade verdict. Shared entry dates; separate units. Gray: pending outcomes.'),
              fill='#555555', font=font)
    display = plotted['mode'] == 'display_score'
    signal_label = tr(plotted['signal_label'],
                      'Frozen display score (0-10)' if display else
                      'Frozen ranking signal: log cash-excess return forecast (%)'
                      if plotted['signal_unit'] == 'annualized_log_cash_excess_return' else
                      'Frozen ranking signal: simple cash-excess return forecast (%)')
    panels = [
        ('signal', plotted['signal_scale'], '#176ca6', (95, 130, 1160, 300), signal_label),
        ('actual', 100, '#db7723', (95, 375, 1160, 545),
         tr('随后一年实际普通超现金收益（%）', 'Subsequent one-year actual simple cash-excess return (%)')),
    ]
    for key, scale, color, box, label in panels:
        left, top, right, bottom = box
        values = [row[key]*scale for row in rows if finite(row[key])]
        ymin, ymax = (0, 10) if key == 'signal' and display else limits(values)

        def xy(m, value, *, bottom=bottom, left=left, right=right, top=top, ymax=ymax, ymin=ymin):
            return (left+(m-xmin)/(xmax-xmin)*(right-left),
                    bottom-(value-ymin)/(ymax-ymin)*(bottom-top))

        draw.text((left, top-32), label, fill=color, font=font)
        for row in rows:
            if row['pending']:
                m = month(row['entry_date'])
                x0, _ = xy(m-.5, ymin)
                x1, _ = xy(m+.5, ymin)
                draw.rectangle((x0, top, x1, bottom), fill='#f0f0f0')
        for value in np.linspace(ymin, ymax, 5):
            _, y = xy(xmin, value)
            draw.line((left, y, right, y), fill='#e2e2e2')
            draw.text((left-12, y), f'{value:.1f}', fill='#555555', font=font, anchor='rm')
        previous, previous_month = None, None
        for row in rows:
            m, value = month(row['entry_date']), row[key]
            point = xy(m, value*scale) if finite(value) else None
            if previous is not None and point is not None and m-previous_month == 1:
                draw.line((*previous, *point), fill=color, width=2)
            if point is not None:
                draw.ellipse((point[0]-2.5, point[1]-2.5, point[0]+2.5, point[1]+2.5), fill=color)
            previous, previous_month = point, m
        draw.rectangle(box, outline='#aaaaaa')
        if key == 'actual':
            for i, m in enumerate(np.linspace(math.ceil(xmin), math.floor(xmax), 5)):
                x, _ = xy(m, ymin)
                date = f'{(round(m)-1)//12:04d}-{(round(m)-1)%12+1:02d}'
                draw.text((x, bottom+9), date, fill='#555555', font=font,
                          anchor='la' if i == 0 else 'ra' if i == 4 else 'ma')
    draw.text((628, 585), tr('买入月份（评分取买入前的冻结信号；收益取此后完整一年）',
                            'Entry month: frozen pre-entry signal; actual return over the following full year'),
              fill='#555555', font=font, anchor='ma')
    note = ('直接使用冻结0—10评分，不重新映射。' if display else '没有冻结0—10分；原始信号保持原数值，不重新映射。')
    draw.text((28, 620), tr(note + '不平滑、不跨缺口连接；两轴不能用于比较数值拟合误差。',
                          'Frozen values only; no remapping, smoothing or bridging gaps. Separate scales do not measure fit error.'),
              fill='#555555', font=font)
    draw.text((28, 648), tr('月度取样只能显示月间变化，不能证明每日评分的平滑程度；每点是独立持有案例。',
                          'Monthly samples show month-to-month changes, not daily smoothness. Each point is a separate holding case.'),
              fill='#555555', font=font)
    image.save(path)


def _write_chart(result, cell, path, peers, horizon=12):
    from PIL import Image, ImageDraw, ImageFont

    font_path = next((p for p in [Path('/System/Library/Fonts/Hiragino Sans GB.ttc'),
                                 Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'),
                                 Path('C:/Windows/Fonts/msyh.ttc')] if p.exists()), None)
    font = ImageFont.truetype(str(font_path), 18) if font_path else ImageFont.load_default(size=18)
    title_font = ImageFont.truetype(str(font_path), 23) if font_path else ImageFont.load_default(size=23)
    def tr(zh, en):
        return zh if font_path else en
    target = result.get('conventions', {}).get('target')
    plotted = plot_series(cell, target, horizon)
    peers_data = [p for peer in peers for p in plot_series(peer, target, horizon)['rows']]
    xvalues = [month(r['entry_date']) for r in peers_data]
    xmin, xmax = (min(xvalues)-.5, max(xvalues)+.5) if xvalues else (0, 1)
    ymin, ymax = limits([r.get(k)*100 for r in peers_data for k in ('actual', 'prediction', 'baseline') if finite(r.get(k))])
    image = Image.new('RGB', (1200, 460), 'white')
    draw = ImageDraw.Draw(image)
    synthetic = result.get('conventions', {}).get('validation_status') == 'synthetic'
    native = plotted['mode'] == 'ordinary_forecast'
    main = path.name.startswith('opportunity-main-')
    title = f'{result["report_context"]["asset"]} | {cell["candidate_id"]}'
    title += (tr(' | G比较优先，非升级结论', ' | G priority, not an upgrade verdict') if main
              else f' / {cell["clock"]}')
    if not native:
        title += tr(' | 旧预测仅排序', ' | Ranking only')
    if synthetic:
        title += tr(' | 合成验算', ' | Synthetic')
    draw.text((28, 14), title, fill='#222222', font=title_font)
    term = tr('一年' if horizon == 12 else '三年', '1 year' if horizon == 12 else '3 years')
    legend = tr('预测（蓝）／实际（橙）／成熟历史均值基准（灰）', 'Forecast (blue) / actual (orange) / historical baseline (gray)') if native else tr(
        '实际收益；颜色仅表示冻结评分分组：低（灰）／中（蓝）／高（橙）',
        'Actual return; color = frozen rank group: low (gray), middle (blue), high (orange)')
    draw.text((28, 51), legend, fill='#444444', font=font)
    draw.text((95, 88), tr(f'随后{term}年化普通超现金收益（%）', f'Next {term} annualized simple cash-excess return (%)'), fill='#555555', font=font)
    box = (95, 120, 1160, 350)
    left, top, right, bottom = box

    def xy(m, value):
        return left+(m-xmin)/(xmax-xmin)*(right-left), bottom-(value-ymin)/(ymax-ymin)*(bottom-top)

    for value in np.linspace(ymin, ymax, 5):
        _, y = xy(xmin, value)
        draw.line((left, y, right, y), fill='#e2e2e2')
        draw.text((left-12, y), f'{value:.1f}', fill='#555555', font=font, anchor='rm')
    for i, m in enumerate(np.linspace(math.ceil(xmin), math.floor(xmax), 3)):
        x, _ = xy(m, ymin)
        label = f'{(round(m)-1)//12:04d}-{(round(m)-1)%12+1:02d}'
        draw.text((x, bottom+9), label, fill='#555555', font=font, anchor=['la', 'ma', 'ra'][i])
    draw.rectangle(box, outline='#aaaaaa')
    draw.text(((left+right)/2, 390), tr('买入月份（每个点对应随后完整持有结果）', 'Entry month; each point is a separate full holding case'), fill='#555555', font=font, anchor='ma')
    fields = [('actual', '#db7723')] if not native else [('baseline', '#888888'), ('prediction', '#176ca6'), ('actual', '#db7723')]
    colors = {'low': '#929292', 'middle': '#176ca6', 'high': '#db7723'}
    for key, color in fields:
        previous, previous_month = None, None
        for row in plotted['rows']:
            m, value = month(row['entry_date']), row[key]
            point = xy(m, value*100) if finite(value) else None
            if previous is not None and point is not None and m-previous_month == 1:
                draw.line((*previous, *point), fill=color if native else '#bbbbbb', width=2)
            if point is not None:
                radius = 3 if native else 4
                fill = color if native else colors.get(row['group'], '#cccccc')
                draw.ellipse((point[0]-radius, point[1]-radius, point[0]+radius, point[1]+radius), fill=fill)
            previous, previous_month = point, m
    note = tr('不平滑、不跨缺口连接；颜色不是收益预测值，不能据此判断预测误差。',
              'No smoothing or bridging gaps. Group colors are not numerical return predictions.') if not native else tr(
                  '三条线单位一致；未成熟和缺失处断开，不平移或平滑。',
                  'Same units; gaps and pending outcomes remain, without shifting or smoothing.')
    draw.text((28, 425), note, fill='#555555', font=font)
    image.save(path)


def write_charts(result, directory):
    directory = Path(directory)
    paths = []
    for horizon, evaluation in [(12, result), (36, result.get('same_score_three_year', {}))]:
        rows = [r for r in evaluation.get('results', []) if r['scope'] == 'common']
        for cell in rows:
            path = directory / f'opportunity-h{horizon}-{cell["candidate_id"]}-{cell["clock"]}.png'
            _write_chart(result, cell, path, [r for r in rows if r['clock'] == cell['clock']], horizon)
            paths.append(path)
    winner = selected_primary_row(result)
    if winner:
        path = directory / f'opportunity-main-{winner["candidate_id"]}-{winner["clock"]}.png'
        _write_chart(result, winner, path, cells(result, winner['clock']))
        paths.append(path)
        if result.get('report_context', {}).get('report_options', {}).get('score_return_chart') is True:
            plotted = score_return_series(result, winner)
            stem = f'opportunity-score-return-{winner["candidate_id"]}-{winner["clock"]}'
            path = directory / f'{stem}.png'
            _write_score_return_chart(result, winner, path, plotted)
            data_path = directory / f'{stem}.json'
            data_path.write_text(json.dumps(plotted, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
            paths.extend([path, data_path])
    appendix = directory / 'diagnostics.md'
    appendix.write_text(render_diagnostics(result), encoding='utf-8')
    return paths + [appendix]

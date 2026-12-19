"""G-led reports retain units, support boundaries and frozen score semantics."""
from copy import deepcopy

import numpy as np
import pandas as pd
import pytest

from investment_assistant import forecast_opportunity as opportunity
from investment_assistant import forecast_research as forecast
from investment_assistant import opportunity_reporting as report


def report_case(legacy=True):
    standard = dict(required_checks=dict(delta_at_least=.02), opportunity_review=dict(
        numeric_tolerance=1e-12, risk_tolerances={k: 0. for k in opportunity.RISK_FIELDS},
        deletions=dict(influential_fraction=.05)), holding_presentation=dict(same_principal_example=100000))
    support = dict(zip(forecast.SUPPORT, [1, 6, 1, 2, 3], strict=False))
    target = 'annualized_log_cash_excess_return' if legacy else opportunity.SIMPLE_TARGET
    outcomes = np.tile([.04, .08, .12], 3)
    log_return = np.log1p(outcomes+.02)
    frame = pd.DataFrame(dict(
        signal_date=[f'{year}-{month:02d}-28' for year in (2000, 2001, 2002) for month in (1, 2, 3)],
        entry_date=[f'{year}-{month:02d}-01' for year in (2000, 2001, 2002) for month in (2, 3, 4)],
        exit_date=[f'{year+1}-{month:02d}-28' for year in (2000, 2001, 2002) for month in (1, 2, 3)],
        log_return=log_return, log_excess=log_return-np.log1p(.02),
        prediction=outcomes, baseline_prediction=.08, training_n=60,
        entry_loss=-.08, drawdown=-.10, horizon=12, included_in_evaluation=True))
    results = []
    for name in ('A', 'B'):
        summary, evaluated = opportunity.screen(frame, support, standard, target)
        results.append(dict(candidate_id=name, clock='nominal', scope='common', **summary,
                            robustness_status='stable', pending_n=0, missing_prediction_n=0, excluded_origins=[],
                            holding={g: forecast.holding(evaluated.loc[evaluated.group == g], 12) for g in forecast.GROUPS}
                                    | {'all': forecast.holding(evaluated, 12)}, rows=evaluated.to_dict('records')))
    secondary = deepcopy(results)
    for cell in secondary:
        part = pd.DataFrame(cell['rows']).iloc[:6].copy()
        part['horizon'] = 36
        summary, evaluated = opportunity.screen(part, support, standard, 'annual_score_three_year_diagnostic')
        cell.update(**summary, rows=evaluated.to_dict('records'), pending_n=3,
                    holding={g: forecast.holding(evaluated.loc[evaluated.group == g], 36) for g in forecast.GROUPS}
                            | {'all': forecast.holding(evaluated, 36)})
    pair = dict(candidate_id='A', reference_id='B', clock='nominal', scope='common',
                full=dict(G_gain=0), opportunity_conclusion='tied', risk_conclusion='passed',
                robustness_conclusion='dependent', overall_conclusion='no_upgrade',
                min_stress_G_gain=0., weakest_test='single:2000-01-28', tests=[])
    return dict(purpose='standard_reassessment', standard_version=opportunity.VERSION,
                primary_horizon=12, decision_clock='nominal', results=results,
                eligible_ranking={'nominal': ['B', 'A']}, same_score_three_year=dict(results=secondary),
                report_context=dict(version='score-iteration-report-v7', asset='TEST', experiment_id='fixed-report',
                                    delta_min=.02, selection=dict(G_tolerance=.005, simplicity_order=['B', 'A'])),
                opportunity_review=dict(reference_candidate='B', results=[pair], candidate_reviews=[],
                                        upgrade_ranking={'nominal': []}),
                principal=100000, currency='USD', cash='fixed cash',
                conventions=dict(target=target, validation_status='synthetic'), historical_pit='unverified')


def test_g_report_is_compact_explicit_and_preserves_legacy_units():
    result = report_case()
    before = deepcopy(result)
    text = report.render_report(result)
    assert 'G' in text and '**4.00pp**' in text
    assert '中−低' in text and '高−中' in text
    assert '普通收益口径诊断缺失' in text and '仅用于排序' in text
    assert '不能直接指数转换' in text
    assert '本轮不升级' in text and '相近' in text and '未形成正优势' in text
    assert '100,000 USD' in text and '人民币' not in text
    assert '不是定投账户' in text and '完整一年评分' in text
    assert '| 一年（主） | 2000-02-01 至 2002-04-01 | 9 | 9 | 0 |' in text
    assert '| 三年（辅，同一评分） | 2000-02-01 至 2001-04-01 | 6 | 6 | 3 |' in text
    assert text.count('![') == 1 and 'opportunity-main-B-nominal.png' in text
    assert result == before


def test_no_stable_winner_means_no_main_chart_or_invented_promotion():
    result = report_case()
    result['eligible_ranking']['nominal'] = []
    assert report.selected_primary_row(result) is None
    text = report.render_report(result)
    assert '无稳健合格优胜者' in text and '![' not in text
    result['eligible_ranking']['nominal'] = ['A']
    result['results'][0]['robustness_status'] = 'insufficient'
    assert report.selected_primary_row(result) is None
    result['purpose'] = 'technical_acceptance'
    assert '不作算法选型决定' in report.render_report(result)


def test_common_reference_cannot_hide_different_outcomes():
    result = report_case()
    result['results'][1]['rows'][0]['log_return'] += .01
    with pytest.raises(ValueError, match='same cohort'):
        report.render_report(result)


def test_plot_data_never_turns_legacy_predictions_into_simple_means():
    result = report_case()
    cell = result['results'][0]
    series = report.plot_series(cell, result['conventions']['target'])
    assert series['mode'] == 'ranking_only'
    assert all(r['prediction'] is None and r['baseline'] is None for r in series['rows'])
    assert series['rows'][0]['actual'] == pytest.approx(.04)
    cell['rows'][1]['included_in_evaluation'] = False
    cell['rows'][2]['simple_excess'] = None
    cell['rows'][2]['log_return'] = None
    series = report.plot_series(cell, result['conventions']['target'])
    assert len(series['rows']) == 9
    assert series['rows'][1]['actual'] is None and series['rows'][2]['actual'] is None


def test_native_j_and_rmse_are_diagnostic_and_same_year_only():
    result = report_case(legacy=False)
    text = report.render_report(result)
    assert '预测数值诊断（不决定排名）' in text and '100.00%' in text
    assert '对数收益预测仅用于排序' not in text
    series = report.plot_series(result['results'][0], result['conventions']['target'])
    assert series['mode'] == 'ordinary_forecast'
    assert series['rows'][0]['prediction'] == pytest.approx(.04)
    three = report.plot_series(result['same_score_three_year']['results'][0], result['conventions']['target'], 36)
    assert three['mode'] == 'ranking_only' and all(r['prediction'] is None for r in three['rows'])


def test_chart_files_and_complete_appendix_are_separate(tmp_path):
    result = report_case()
    result['opportunity_review']['candidate_reviews'] = [dict(
        candidate_id='B', clock='nominal', scope='common', robustness_status='stable',
        min_stress_G=.04, weakest_test='single:2000-01-28', tests=[dict(
            test='single:2000-01-28', removed=['2000-01-28'], status='stable',
            candidate=dict(n=8, G=.04, adjacent_gaps=dict(middle_minus_low=.04, high_minus_middle=.04)))])]
    files = report.write_charts(result, tmp_path)
    assert len(files) == 6
    assert len(list(tmp_path.glob('opportunity-main-*.png'))) == 1
    assert all(p.read_bytes().startswith(b'\x89PNG') for p in files if p.suffix == '.png')
    appendix = (tmp_path/'diagnostics.md').read_text()
    assert '低分组' in appendix and '中分组' in appendix and '平均亏损负担' in appendix
    assert 'single:2000-01-28' in appendix and '| 1 | 8 | 4.00pp |' in appendix
    assert 'opportunity-h36-A-nominal.png' in appendix
    assert '不是独立样本' in appendix


def test_optional_score_return_chart_preserves_pending_signal_and_legacy_values(tmp_path):
    result = report_case()
    result['report_context']['report_options'] = {'score_return_chart': True}
    cell = result['results'][1]
    pending = deepcopy(cell['rows'][-1])
    pending.update(signal_date='2002-04-28', entry_date='2002-05-01', exit_date=None,
                   prediction=.321, simple_excess=None, log_return=None, log_excess=None)
    cell['rows'].append(pending)
    result['results'][0]['rows'].append(deepcopy(pending))
    plotted = report.score_return_series(result, cell)
    assert plotted['mode'] == 'frozen_prediction_signal'
    assert plotted['signal_unit'] == 'annualized_log_cash_excess_return'
    assert plotted['rows'][-1]['signal'] == .321
    assert plotted['rows'][-1]['actual'] is None and plotted['rows'][-1]['pending'] is True
    assert plotted['rows'][0]['actual'] == pytest.approx(.04)
    assert plotted['signal_scale'] == 100
    text = report.render_report(result)
    assert text.count('![') == 2
    assert '没有冻结0—10展示分' in text and '不能证明每日平滑' in text
    files = report.write_charts(result, tmp_path)
    assert len(files) == 8
    assert (tmp_path/'opportunity-score-return-B-nominal.png').exists()
    assert (tmp_path/'opportunity-score-return-B-nominal.json').exists()


def test_optional_score_return_chart_uses_only_declared_frozen_display_mapping():
    result = report_case()
    cell = result['results'][1]
    cell['rows'][0]['display_score'] = 8.125
    cell['rows'][1]['display_score'] = None
    # An undeclared score cannot substitute for a frozen mapping contract.
    assert report.score_return_series(result, cell)['mode'] == 'frozen_prediction_signal'
    result['report_context']['display_score_contract'] = dict(
        mapping='fixed_strictly_increasing', version='frozen-existing-map', evidence='frozen-map.json')
    plotted = report.score_return_series(result, cell)
    assert plotted['mode'] == 'display_score' and plotted['signal_scale'] == 1
    assert plotted['rows'][0]['signal'] == 8.125
    assert plotted['rows'][1]['signal'] is None
    assert all(row['signal'] is None for row in plotted['rows'][2:])
    assert plotted['rows'][1]['actual'] == pytest.approx(.08)


def test_optional_signal_chart_cannot_create_winner_when_qualification_is_missing(tmp_path):
    result = report_case()
    result['report_context']['report_options'] = {'score_return_chart': True}
    result['eligible_ranking']['nominal'] = []
    assert 'opportunity-score-return' not in report.render_report(result)
    report.write_charts(result, tmp_path)
    assert not list(tmp_path.glob('opportunity-score-return*'))


def test_phase_diagnostic_never_claims_algorithm_or_trading_day_upgrade():
    result = report_case()
    result['report_context']['monthly_sampling'] = dict(ordinal=5)
    result['opportunity_review']['results'] = []
    text = report.render_report(result)
    assert '每月第5个交易日收盘' in text and '固定模型诊断，不选择最优交易日' in text
    assert '不同取样日的实际买入／退出日期不同' in text
    assert '相对参照 G 差' not in text


def test_single_candidate_reports_actual_auxiliary_and_holding_comparisons():
    result = report_case()
    result['results'] = result['results'][:1]
    result['same_score_three_year']['results'] = result['same_score_three_year']['results'][:1]
    result['eligible_ranking']['nominal'] = ['A']
    result['opportunity_review']['results'] = []
    before = deepcopy(result)
    text = report.render_report(result)
    assert '高分组平均超现金收益高于全部月份' in text
    assert '**辅助结论：**A G ' in text and '顺序通过、风险通过' in text
    assert text.count('A 高分组相对全部月份：平均期末金额更高；亏本金比例相近') == 2
    assert '平均金额不足，不能横向判优' not in text
    assert 'G 不足，不能横向判优' not in text
    assert '未重新训练、调参或生成评分' not in report.render_diagnostics(result)
    assert result == before


@pytest.mark.parametrize(('gain', 'direction'), [(-.03, '低于'), (0., '接近'), (None, None)])
def test_single_candidate_auxiliary_keeps_negative_equal_and_missing_results(gain, direction):
    result = report_case()
    row = result['same_score_three_year']['results'][0]
    row.update(G=gain, order_status='not_passed', risk_status='insufficient')
    text = report._auxiliary_conclusion([row])
    assert '顺序未通过、风险不足' in text
    assert (f'收益{direction}全部月份' in text) if direction else ('G 不足' in text)


def test_single_candidate_holding_discloses_missing_cases_and_insufficient_support():
    result = report_case()
    row = result['results'][0]
    row['holding']['high']['valid_n'] = 0
    row['support']['minimum_origins'] = False
    text = '\n'.join(report._holding_table(result, [row]))
    assert '平均期末金额不足；亏本金比例不足' in text
    assert '支持量不足，仅作描述' in text
    assert '支持量不足，仅作描述' in report._auxiliary_conclusion([row])

import math

from investment_assistant.score_check_display import project
from investment_assistant.score_history_evidence import daily_distribution, monthly_evidence, short_notes


def test_daily_bands_use_actual_native_days_and_closed_middle_and_peak():
    points = [dict(date=f'2026-03-{i:02}', score=s, record_kind=k)
              for i, (s, k) in enumerate([(0, 'original'), (4, 'original'), (4.1, 'reconstructed'),
                                          (6, 'historical_rebuild'), (10, 'controlled'), (None, 'missing')], 1)]
    d = daily_distribution([*points, points[2]])
    assert [d[k] for k in ('low', 'mid', 'high', 'n', 'missing_n', 'invalid_n')] == [1, 3, 1, 5, 1, 0]
    assert d['peak'] == dict(lo=4, hi=6, n=3)
    assert d['source_counts'] == dict(original=2, reconstructed=1, historical_rebuild=1, controlled=1)
    assert d['concentration_review']['review_triggered']


def test_empty_invalid_or_disputed_points_do_not_create_distribution_evidence():
    points = [dict(date=f'2026-03-{i:02}', score=v) for i, v in enumerate(
        [False, math.inf, math.nan, -0.1, 10.1, None], 1)]
    points.extend([dict(date='invalid', score=5), dict(date='2026-03-07', score=3),
                   dict(date='2026-03-07', score=4)])
    d = daily_distribution(points)
    assert d['invalid_n'] == 7 and d['missing_n'] == 1
    assert (d['low'], d['mid'], d['high'], d['n'], d['peak']) == (0, 0, 0, 0, None)
    assert d['concentration_review'] is None
    assert daily_distribution([])['peak'] is None


def test_unknown_evidence_does_not_assert_zero_samples_or_zero_original_gaps(tmp_path):
    a = dict(symbol='TEST', score_history={'points': [{'date': '2026-03-02', 'score': 6}]})
    view = project(a, root=tmp_path)
    assert set(view['ratings']) == {'序准', '值准'}
    assert view['original_coverage_known'] is False and view['evidence_period_end'] is None
    assert all(v['status'] == '待检查' for v in view['ratings'].values())
    assert view['monthly_evidence'] is None and view['daily_distribution']['mid'] == 1
    a['score_effect_monitor'] = {'checks': [{'field':'daily_originals','actual':{'missing_dates':[]}}]}
    assert project(a, root=tmp_path)['original_coverage_known'] is True
    checks = {k:{'status':'样本不足','reason':'待核对样本数'} for k in ('序准','值准')}
    assert short_notes(checks, monthly_evidence({}))['序准'] == '待核对样本数'
    empty = monthly_evidence({'definition': {'evaluation_signal_dates': []}})
    assert '样本数为 0' in short_notes(checks, empty)['序准']


def test_notes_distinguish_native_count_ranked_groups_and_fixed_score_bands():
    monthly = monthly_evidence({
        'definition': dict(evaluation_signal_dates=['2020-01-31'], support={'minimum_n': 12},
                           rules={'neutral_tolerance': .03, 'neutral_stress_tolerance': .04}),
        'source_rank_review': {'full': {'n':50, 'G':.051}, 'applied_support': {'minimum_common_evaluation_origins':36},
                               'stress': {'tests': [{'test':'entry_year:2019','supported':False,'candidate':{'G':-.75}},
                                                    {'test':'entry_year:2020','supported':True,'candidate':{'G':-.01}}]}},
        'semantic_review': {'bands': {k:{'n':n, 'advantage':v} for k,n,v in
                                      [('low',12,-.09), ('middle',20,.041), ('high',18,.15)]},
                            'checks':{'neutrality':'not_passed'},
                            'neutral_year_tests':[{'sufficient':True,'difference':-.051}]},
    })
    checks = {k:{'status':status,'reason':'冻结检查'} for k,status in [('序准','通过'),('值准','不通过')]}
    notes = short_notes(checks, monthly)
    assert all(x in notes['序准'] for x in ('50', '5.10', '2020', '-1.00'))
    assert '2019' not in notes['序准']
    assert all(x in notes['值准'] for x in ('20 个样本','4.10','超过 3'))
    assert '1 次' in notes['研究说明'] and '-5.10' in notes['研究说明']

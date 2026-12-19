"""Descriptive plots preserve missing months and use only supplied scores."""
import pytest

from investment_assistant import forecast_visuals as visual


def rows():
    return [dict(entry_date=f'2020-{i:02d}-02', prediction=i*.01, log_excess=i*.02,
                 included_in_evaluation=True) for i in range(1, 5)]


def test_pairs_pending_distribution_and_no_gap_bridging():
    data = rows()
    data[-1]['log_excess'] = None
    d = visual.diagnostics(data)
    assert d['field'] == 'prediction' and d['n'] == 4 and d['paired_n'] == 3
    assert d['correlation'] == pytest.approx(1)
    assert d['adjacent_pairs'] == 3 and d['median_abs_change'] == pytest.approx(.01)
    data[1]['prediction'] = None
    d = visual.diagnostics(data)
    assert d['adjacent_pairs'] == 1 and d['missing_n'] == 1 and d['correlation'] is None
    data = rows()
    data[1]['entry_date'] = '2020-07-02'
    assert visual.diagnostics(data)['adjacent_pairs'] == 1
    data = rows()
    data[1]['included_in_evaluation'] = False
    assert visual.diagnostics(data)['n'] == 3
    assert visual.diagnostics(data)['adjacent_pairs'] == 1


def test_scores_constant_negative_relation_and_empty():
    data = rows()
    for r in data:
        r['display_score'] = r['prediction'] * 100
        r['log_excess'] *= -1
    d = visual.diagnostics(data)
    assert d['field'] == 'display_score' and d['minimum'] == 1 and d['maximum'] == 4
    assert d['correlation'] == pytest.approx(-1)
    for r in data:
        r['display_score'] = 0
    d = visual.diagnostics(data)
    assert d['correlation'] is None and d['constant'] and d['endpoint_fraction'] == 1
    assert visual.diagnostics([])['correlation'] is None


@pytest.mark.parametrize('scores', [False, True])
def test_chart_accepts_empty_targets_and_missing_predictions(tmp_path, scores):
    data = rows()
    for r in data:
        r['log_excess'] = None
        if scores:
            r['display_score'] = r['prediction'] * 100
        r['prediction'] = None
    result = dict(currency='USD', results=[dict(candidate_id='A', clock='lag2', scope='common', rows=data)])
    paths = visual.write_charts(result, tmp_path)
    assert len(paths) == 1 and paths[0].read_bytes().startswith(b'\x89PNG')

import numpy as np
import pandas as pd
import pytest

from investment_assistant import score_order as order


def inputs(before, after):
    dates = pd.date_range('2018-01-01', periods=len(before)).strftime('%Y-%m-%d')
    reference = pd.DataFrame(dict(date=dates, value=before))
    candidate = pd.DataFrame(dict(date=dates, score=after))
    outcomes = pd.DataFrame(dict(signal_date=dates, entry_date='2018-02-01', exit_date='2019-02-01',
                                 score=after, simple_excess=np.arange(len(before))*.01, log_return=.1, drawdown=-.1))
    return reference, candidate, outcomes


def test_full_strict_increase_retains_ties_groups_and_G():
    before = np.repeat(np.arange(10), 2)
    actual = order.review(*inputs(before, np.log1p(before)*4))
    assert actual['status'] == 'passed'
    assert actual['daily_order_and_ties_equal'] and actual['outcome_memberships_equal']
    assert actual['G_difference'] == 0
    assert actual['same_group_risks_and_registered_deletions_preserved']


@pytest.mark.parametrize(('before', 'after'), [([1, 1, 2, 3], [1, 1.0000000001, 2, 3]),
                                            ([1, 2, 3, 4], [1, 1, 3, 4])])
def test_no_split_or_merge_of_original_ties(before, after):
    actual = order.review(*inputs(before, after))
    assert actual['status'] == 'not_passed'
    assert actual['counterexamples']


def test_tiny_inversion_fails_even_when_G_and_high_group_are_unchanged():
    before = np.arange(1000, dtype=float)
    after = before.copy()/100
    after[10], after[11] = after[11], after[10]
    actual = order.review(*inputs(before, after))
    assert actual['G_difference'] == 0 and actual['outcome_memberships_equal']
    assert not actual['daily_order_and_ties_equal']
    assert actual['status'] == 'not_passed'


def test_reference_dates_or_outcome_score_cannot_be_crosswired():
    reference, candidate, outcomes = inputs([1, 2, 3, 4], [2, 3, 4, 5])
    with pytest.raises(ValueError, match='identical'):
        order.review(reference.iloc[:-1], candidate, outcomes)
    outcomes.loc[0, 'score'] = 3
    with pytest.raises(ValueError, match='outcome scores differ'):
        order.review(reference, candidate, outcomes)

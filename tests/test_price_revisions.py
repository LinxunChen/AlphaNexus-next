"""Economic examples distinguish valid rebasings from unexplained revisions."""
import copy

from investment_assistant.price_revisions import assess_prices


def prices():
    return {'rows': [{'date': '2026-10-09', 'close': 100., 'adj_close': 100., 'adj_factor': 1.},
                     {'date': '2026-10-12', 'close': 101., 'adj_close': 101., 'adj_factor': 1.}],
            'adjustment_base_factor': 1.}


def test_china_target_base_factor_relabels_history_without_mixing_bases():
    old = prices()
    new = copy.deepcopy(old)
    new['rows'].append({'date': '2026-10-13', 'close': 51., 'adj_close': 51., 'adj_factor': 2.})
    new['adjustment_base_factor'] = 2.
    for row in new['rows'][:-1]:
        row['adj_close'] /= 2
    assert assess_prices(old, new)['classification'] == 'corporate_action'
    new['rows'][0]['adj_close'] += .1
    assert assess_prices(old, new)['blocked']


def test_history_only_revision_remains_open_on_repeated_capture():
    old = {'symbol': 'BRK-B', 'market': 'US', 'history_start': '2026-10-08', 'rows': [
        {'date': '2026-10-08', 'close': 100., 'adj_close': 100.},
        {'date': '2026-10-09', 'close': 110., 'adj_close': 110.},
        {'date': '2026-10-12', 'close': 120., 'adj_close': 120.}]}
    new = copy.deepcopy(old)
    new['rows'][0]['adj_close'] = 99.
    new['revision_assessment'] = assess_prices(old, new)
    assert not new['revision_assessment']['blocked']
    again = assess_prices(new, copy.deepcopy(new))
    assert again['classification'] == 'unexplained_revision'
    assert again['current_calculation_affected'] is False


def test_unknown_revision_latches_until_original_values_are_positively_restored():
    old = prices()
    bad = copy.deepcopy(old)
    bad['rows'][0]['adj_close'] = 99.
    bad['revision_assessment'] = assess_prices(old, bad)
    repeated = copy.deepcopy(bad)
    repeated['rows'].append({'date': '2026-10-13', 'close': 102., 'adj_close': 102.})
    repeated['revision_assessment'] = assess_prices(bad, repeated)
    assert repeated['revision_assessment']['blocked']
    restored = copy.deepcopy(repeated)
    restored['rows'][0]['adj_close'] = 100.
    assert assess_prices(repeated, restored)['classification'] == 'restored'
    assert not assess_prices(repeated, restored)['blocked']


def test_verified_cash_distribution_and_precision_do_not_become_faults():
    old = prices()
    new = copy.deepcopy(old)
    new['rows'].append({'date': '2026-10-13', 'close': 100., 'adj_close': 100., 'dividend': 1.})
    for row in new['rows'][:-1]:
        row['adj_close'] *= 1 - 1/101
    assert assess_prices(old, new)['classification'] == 'corporate_action'
    drift = copy.deepcopy(old)
    drift['rows'][0]['adj_close'] += .000001
    assert assess_prices(old, drift)['classification'] == 'precision'
    drift['rows'][0]['adj_close'] = 100.1
    assert assess_prices(old, drift)['blocked']


def test_split_needs_both_event_and_matching_historical_multipliers():
    old = prices()
    new = copy.deepcopy(old)
    new['rows'].append({'date': '2026-10-13', 'close': 51., 'adj_close': 51., 'split': 2.})
    for row in new['rows'][:-1]:
        row['close'] /= 2
        row['adj_close'] /= 2
    assert assess_prices(old, new)['classification'] == 'corporate_action'
    new['rows'][0]['close'] += .1
    assert assess_prices(old, new)['blocked']

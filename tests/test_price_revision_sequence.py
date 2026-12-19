"""Successive observations retain the reference and recheck current economic effects."""
from copy import deepcopy

import pytest

from investment_assistant import price_revisions


def collect(old, adjusted, *, extend=None, assess=price_revisions.assess_prices, source=None):
    new = deepcopy(old)
    if extend:
        new['rows'].extend(extend)
    for row in new['rows']:
        if row['date'] in adjusted:
            row['adj_close'] = adjusted[row['date']]
    if source:
        new['source'] = source
    new['revision_assessment'] = assess(old,new)
    return new

def dataset(market,symbol):
    return dict(symbol=symbol,market=market,history_start='2026-10-08',
                source='tiingo' if market=='US' else 'tushare',source_version='v1',rows=[
        dict(date='2026-10-08',close=100.,adj_close=100.),
        dict(date='2026-10-09',close=110.,adj_close=110.),
        dict(date='2026-10-12',close=120.,adj_close=120.)])

@pytest.mark.parametrize('market,symbol',[('US','BRK-B'),('CN','159209')])
def test_large_new_damage_is_open_even_when_first_fault_was_history_only(market,symbol):
    old=dataset(market,symbol)
    first=collect(old,{'2026-10-08':99.})
    assert not first['revision_assessment']['blocked']
    new=collect(first,{'2026-10-09':200.})
    assert new['revision_assessment']['blocked']
    assert new['revision_assessment']['changed_dates']==['2026-10-08','2026-10-09']
    assert collect(new,{})['revision_assessment']['blocked']
    remaining=collect(new,{'2026-10-09':110.})
    assert remaining['revision_assessment']['classification']=='unexplained_revision'
    assert not remaining['revision_assessment']['blocked']
    assert collect(remaining,{'2026-10-08':100.})['revision_assessment']['classification']=='restored'

@pytest.mark.parametrize('legacy',[False,True])
@pytest.mark.parametrize('market,symbol',[('US','QQQM'),('CN','518850')])
def test_restoring_old_window_never_hides_new_sessions_that_changed(legacy,market,symbol):
    first=collect(dataset(market,symbol),{'2026-10-09':200.},extend=[
        dict(date='2026-10-13',close=130.,adj_close=130.)])
    if legacy:
        for key in ('reference_changes','reference_base_factor','reference_identity'):
            first['revision_assessment'].pop(key)
    later=collect(first,{'2026-10-13':250.})
    still=collect(later,{'2026-10-09':110.})
    assert still['revision_assessment']['classification']=='unexplained_revision'
    assert still['revision_assessment']['changed_dates']==['2026-10-13']
    restored=collect(still,{'2026-10-13':130.})
    assert restored['revision_assessment']['classification']=='restored'

def test_changed_source_cannot_certify_prior_outstanding_values():
    first=collect(dataset('US','BRK-B'),{'2026-10-09':200.})
    uncertain=collect(first,{'2026-10-09':110.},source='unregistered')
    assert uncertain['revision_assessment']['blocked']
    assert collect(uncertain,{})['revision_assessment']['blocked']
    assert collect(uncertain,{},source='tiingo')['revision_assessment']['classification']=='restored'

def test_missing_history_recovers_only_after_all_new_and_previous_dates_reappear():
    original=dataset('US','QQQM')
    missing=deepcopy(original)
    missing['rows'].pop(0)
    missing['revision_assessment']=price_revisions.assess_prices(original,missing)
    assert missing['revision_assessment']['missing_dates']==['2026-10-08']
    missed_again=deepcopy(missing)
    missed_again['rows'].pop(0)
    missed_again['revision_assessment']=price_revisions.assess_prices(missing,missed_again)
    assert missed_again['revision_assessment']['missing_dates']==['2026-10-08','2026-10-09']
    assert price_revisions.assess_prices(missed_again,original)['classification']=='restored'

def test_qqqm_historical_raw_close_only_with_identical_adjusted_and_current_quotes(monkeypatch):
    old=dataset('US','QQQM')
    raw=deepcopy(old)
    raw['rows'][0]['close']-=.025
    assert price_revisions.assess_prices(old,raw)['blocked']
    monkeypatch.setattr(price_revisions,'_verified_adjusted_history',lambda *_:dict(differences=[['2026-10-08',100.,99.975]],through='2026-10-12'))
    result=price_revisions.assess_prices(old,raw)
    assert not result['blocked'] and result['classification']=='unexplained_revision'
    raw['rows'][-1]['close']+=1
    assert price_revisions.assess_prices(old,raw)['blocked']
    raw['rows'][-1]=old['rows'][-1]
    raw['rows'][0]['adj_close']+=1
    assert price_revisions.assess_prices(old, raw)['blocked']

def test_current_raw_quote_itself_matters_even_if_indicators_are_identical():
    old=dataset('US','BRK-B')
    new=deepcopy(old)
    new['rows'][-1]['close']+=1
    assert price_revisions.assess_prices(old,new)['blocked']

def test_amended_historical_dividend_cannot_reapply_an_entire_payout():
    old=dataset('US','QQQM')
    old['rows'][1]['dividend']=1.
    new=deepcopy(old)
    new['rows'][1]['dividend']=2.
    new['rows'][0]['adj_close']*=.98
    assert price_revisions.assess_prices(old,new)['blocked']
    restored=deepcopy(old)
    new['revision_assessment']=price_revisions.assess_prices(old,new)
    assert price_revisions.assess_prices(new,restored)['classification']=='restored'
    removed=deepcopy(old)
    removed['rows'][1]['dividend']=0.
    assert price_revisions.assess_prices(old,removed)['blocked']

import numpy as np
import pandas as pd
import pytest

from investment_assistant.dividend_fund_information import fund_information


def fixture():
    days = pd.bdate_range('2024-01-01', periods=40)
    shares = pd.Series(100 * np.exp(.01 * np.arange(40)), index=days)
    nav = pd.DataFrame({'unit_nav': 2., 'ann_date': (days + pd.Timedelta(days=1)).strftime('%Y%m%d')}, index=days)
    return days, shares, nav, pd.Series(2.002, index=days)


def test_scale_exact_and_causal():
    d,s,n,c = fixture()
    r = fund_information(s,n,c,d)
    assert r.fund_share_growth_5d.iloc[:7].isna().all()
    np.testing.assert_allclose(r.fund_share_growth_5d.iloc[7:],5+5*np.tanh(.5))
    np.testing.assert_allclose(r.fund_premium_5obs.dropna(),5+5*np.tanh(.5))
    pd.testing.assert_frame_equal(r.iloc[:25],fund_information(s.iloc[:25],n.iloc[:25],c.iloc[:25],d[:25]))
    nn=n.copy()
    nn.unit_nav*=7
    np.testing.assert_allclose(r,fund_information(s*10000,nn,c*7,d),equal_nan=True,atol=1e-11)


def test_announcement_lag_old_revisions_and_missing():
    d,s,n,c=fixture()
    base=fund_information(s,n,c,d)
    n.loc[d[20],'ann_date']=d[35].strftime('%Y%m%d')
    n.loc[d[20],'unit_nav']=1.
    result=fund_information(s,n,c,d)
    np.testing.assert_allclose(result.fund_premium_5obs.dropna(),base.fund_premium_5obs.dropna())
    n.loc[d[25]:,'ann_date']='20250301'
    stale=fund_information(s,n,c,d)
    assert stale.fund_premium_5obs.iloc[30:].isna().all()
    s.iloc[20]=np.nan
    assert fund_information(s,n,c,d).fund_share_growth_5d.iloc[22:28].isna().all()


def test_identity_reset_no_cross_fund_warmup():
    d,s,n,c=fixture()
    new=fund_information(s.iloc[20:]*300,n.iloc[20:],c.iloc[20:],d[20:])
    assert new.iloc[:7,0].isna().all()
    assert new.iloc[:6,1].isna().all()
    assert new.iloc[7:].notna().all().all()
    n.loc[d[5],'ann_date']='20230101'
    with pytest.raises(ValueError,match='announcement'):
        fund_information(s,n,c,d)

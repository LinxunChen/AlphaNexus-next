import json

import pytest

from investment_assistant import tracking_metric_audit as audit


def ledger_fixture(monkeypatch, *, origin=None, page_handoff=False, ledger_kind=None):
    days = audit.sessions('2026-09-01', '2026-10-15', 'US')
    points = [dict(date=day, nav=100 + i + (-1) ** i, cash=50, trades=[]) for i, day in enumerate(days)]
    meta = {"initial_capital": 100, "market": "US", "start": days[0]}
    if origin:
        meta["parent_tracking_id"] = "parent"
        if origin == "tiingo":
            meta["history_source"] = "tiingo"
        points[0]["record_kind"] = ledger_kind or ("account_handoff" if origin == "handoff" else "historical_rebuild")
    series = {(fee, name): points for fee in audit.FRICTIONS for name in audit.STRATEGIES}
    marks = {(fee, name, days[10]): points[10]['nav'] for fee, name in series}
    monkeypatch.setattr(audit, 'load_ledger', lambda *a: (series, marks, meta))
    def page(asset, window, fee, blank=False):
        capital = 100 if window == 'all' and not page_handoff else None
        values, reasons = audit.recompute(points, points, capital, 'US')
        html = ''
        for name in audit.STRATEGIES:
            attrs, text = '', ''
            for key, value in values.items():
                empty = blank and key == 'max-drawdown'
                attrs += f' data-{key}="{"" if empty else value}"'
                if key in reasons:
                    attrs += f' data-{key}-status="available"'
                label = audit.display(key, value, reasons.get(key)) if not empty else '待核验'
                if key == 'return':
                    text += f'<strong class="result-return">{label}</strong>'
                else:
                    field = next(k for k,v in audit.Cards.labels.items() if v == key)
                    text += f'<dt>{field}</dt><dd>{label}</dd>'
            html += f'<article data-result-strategy="{name}"{attrs}>{text}</article>'
        chart = [{'date': p['date'], 'values': dict.fromkeys(audit.STRATEGIES,
                  p['nav'] if capital is not None else p['nav']/points[0]['nav']*100)} for p in points]
        return html + '<script id="tracking-data">' + json.dumps(dict(symbol='QQQM', friction=fee, rows=chart)) + '</script>'
    def inspect(before, blank, release=False):
        return audit.inspect_asset({'symbol': 'QQQM', 'market':'US', 'tracking':{'tracking_id':'version'}},
                                   None, None, [], before, lambda *args: page(*args, blank=blank), release=release)
    return inspect, marks


def test_approved_mark_visible_but_derived_metric_empty_without_prior_baseline(monkeypatch):
    inspect, marks = ledger_fixture(monkeypatch)
    good = inspect({}, False, True)
    assert good['checked'] == len(good['numeric']) == 90 and not good['issues']
    bad = inspect({}, True)
    issue, = bad['issues'].values()
    assert len(issue['cells']) == 18 and issue['reasons'] == ['approved_valuation_not_displayed']
    both = inspect(good, True)
    issue, = both['issues'].values()
    assert both['numeric'] == good['numeric'] and 'previously_numeric_now_empty' in issue['reasons']
    marks.clear()
    regression = inspect(good, True)
    issue, = regression['issues'].values()
    assert issue['reasons'] == ['previously_numeric_now_empty']
    assert not inspect({'tracking_id':'prior', 'numeric':good['numeric']}, True)['issues']


def test_zero_denominators_and_short_history_have_explainable_empty_values():
    pts = [dict(date=d, nav=100, cash=100, trades=[]) for d in audit.sessions('2026-09-01','2026-10-15','US')]
    for points, expected in [(pts, ('zero_volatility', 'zero_drawdown')), (pts[:2], ('insufficient', 'insufficient'))]:
        values, reasons = audit.recompute(points, points, 100, 'US')
        assert (reasons['sharpe'], reasons['calmar']) == expected
        assert values['sharpe'] is values['calmar'] is None and values['max-drawdown'] == 0
    with pytest.raises(ValueError, match='six-asset'):
        audit.require_pass({})

@pytest.mark.parametrize("origin, normalized", [("handoff", True), ("tiingo", False)])
def test_carry_and_from_cash_versions_use_their_own_starting_balance(monkeypatch, origin, normalized):
    correct, _ = ledger_fixture(monkeypatch, origin=origin, page_handoff=normalized)
    assert not correct({}, False, release=True)["issues"]
    wrong, marks = ledger_fixture(monkeypatch, origin=origin, page_handoff=not normalized)
    marks.clear()
    issues = wrong({}, False, release=True)["issues"]
    assert len(issues["metric/return"]["cells"]) == len(issues["metric/nav"]["cells"]) == 9


def test_handoff_metadata_and_first_booking_must_agree(monkeypatch):
    inspect, _ = ledger_fixture(monkeypatch, origin="handoff", page_handoff=True, ledger_kind="historical_rebuild")
    with pytest.raises(ValueError, match="starting balance"):
        inspect({}, False, release=True)

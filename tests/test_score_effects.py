"""Frozen-history arithmetic, authentic forward records and read-only product seam."""
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from investment_assistant import forecast_research as f
from investment_assistant import score_effects as effect
from investment_assistant.market_clock import calendar, sessions
from investment_assistant.score_effects_presentation import render_result

ROOT = Path(__file__).resolve().parents[1]
STANDARD = json.loads((ROOT/'research/contracts/score-review-standard-v6.json').read_text())
SUPPORT = dict(zip(f.SUPPORT, [2, 12, 2, 2, 6], strict=True))
META = dict(symbol='QQQM', market='US', model_version='frozen-v1', model_definition_id='definition',
            boundary='2023-12-29', initialized_at='2023-12-30T00:00:00+00:00')


def rows():
    starts = pd.date_range('2018-01-01', periods=36, freq='MS')
    total = np.resize([-.1, .1, .3], 36)
    return pd.DataFrame(dict(signal_date=(starts-pd.Timedelta(days=1)).strftime('%Y-%m-%d'),
        entry_date=starts.strftime('%Y-%m-%d'), exit_date=(starts+pd.DateOffset(years=1)-pd.Timedelta(days=1)).strftime('%Y-%m-%d'),
        horizon=12, training_n=60, prediction=np.resize([1, 2, 3], 36), score=np.resize([2, 5, 8], 36),
        log_return=np.log1p(total), log_excess=np.log1p(total)-np.log1p(.02), drawdown=np.resize([-.2, -.1, -.05], 36))).to_dict('records')


def score(day='2024-01-31', observed='2024-02-01T01:00:00+00:00', kind='original'):
    return dict(id=day+observed, observed_at=observed, payload=dict(date=day, score=8., record_kind=kind,
                model_version=META['model_version'], model_definition_id=META['model_definition_id']))


def test_G_return_loss_and_drawdown_independent_numbers():
    result = effect.evaluate(rows(), SUPPORT, STANDARD)
    assert result['G'] == pytest.approx(.2)
    high, all_rows = result['groups'][0], result['groups'][-1]
    assert high['mean_return'] == pytest.approx(.3)
    assert all_rows['mean_return'] == pytest.approx(.1)
    assert high['principal_loss_frequency'] == 0
    assert all_rows['principal_loss_frequency'] == pytest.approx(1/3)
    assert all_rows['mean_principal_shortfall'] == pytest.approx(.1/3)
    assert high['mean_holding_drawdown'] == pytest.approx(.05)
    assert result['order_status'] == result['risk_status'] == 'passed'
    html = render_result(result)
    for label in ['不筛选月份', '平均一年回报', '一年后亏损比例', '平均持有最大回撤', '单调性', 'G 怎么算']:
        assert label in html
    assert '<details open' not in html and '全部案例' not in html


def test_forward_accepts_only_exact_timely_originals_and_counts_midmonth():
    wrong = score()
    wrong['payload']['model_definition_id'] = 'another'
    records = [score('2024-01-16', '2024-01-17T00:00:00+00:00'), score(kind='controlled'), wrong,
               score(observed='2024-02-01T14:30:00+00:00'), score()]
    origins, daily_n, excluded = effect.forward_origins(records, META, datetime(2024, 2, 2, tzinfo=UTC))
    assert len(origins) == 1 and daily_n == 2 and len(excluded) == 1
    assert origins[0]['entry_date'] == '2024-02-01'
    assert origins[0]['record_id'] == score()['id']
    before = effect.forward_origins([score()], META, datetime(2024, 1, 31, 20, tzinfo=UTC))
    assert before[:2] == ([], 0)


def test_pending_is_not_mature_and_missing_due_case_is_not_dropped():
    origins, _, _ = effect.forward_origins([score()], META, datetime(2024, 2, 2, tzinfo=UTC))
    pending = effect.forward_outcomes(origins, [], META, datetime(2024, 9, 1, tzinfo=UTC))
    assert pending['rows'] == [] and len(pending['pending']) == 1
    due = effect.forward_outcomes(origins, [], META, datetime(2025, 2, 3, tzinfo=UTC))
    assert len(due['rows']) == 1 and due['missing'] == ['2024-01-31']
    assert due['rows'][0]['exit_date'] == '2025-01-31'
    result = effect.evaluate(due['rows'], SUPPORT, STANDARD)
    assert result['status'] == result['risk_status'] == 'insufficient'


def test_forward_one_year_cash_and_path_use_saved_data_only():
    origins, _, _ = effect.forward_origins([score()], META, datetime(2024, 2, 2, tzinfo=UTC))
    days = sessions('2024-02-01', '2025-01-31')
    closes = np.linspace(80, 110, len(days))
    snapshot = dict(id='raw-input', payload=dict(symbol='QQQM',
        rows=[dict(date=d, adj_open=100., adj_close=float(v)) for d, v in zip(days, closes, strict=True)],
        dff=dict(object='DFF', unit='percent', observations=[dict(date=d, value=0.) for d in sessions('2024-01-01', '2025-01-31')])) )
    out = effect.forward_outcomes(origins, [snapshot], META, datetime(2025, 2, 3, tzinfo=UTC))
    row = out['rows'][0]
    assert row['log_return'] == pytest.approx(np.log(1.1))
    assert row['log_excess'] == pytest.approx(np.log(1.1))
    assert row['drawdown'] == pytest.approx(-.2)
    assert out['source_ids'] == ['raw-input']


def database():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE tracking_versions(id TEXT PRIMARY KEY,payload TEXT)')
    conn.execute('CREATE TABLE tracking_inputs(id TEXT,observed_at TEXT,payload TEXT)')
    conn.execute('INSERT INTO tracking_versions VALUES (?,?)', ('version', json.dumps(META)))
    return conn


def test_archive_idempotent_integrity_version_boundary_and_read_only():
    conn = database()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    first = effect.install_archive(conn, 'version', rows(), STANDARD, SUPPORT, now, {'kind':'test'})
    assert effect.install_archive(conn, 'version', rows(), STANDARD, SUPPORT, now, {'kind':'test'}) == first
    tracking = dict(META, status='active', tracking_id='version')
    before = conn.total_changes
    result = effect.read_effects(conn, tracking, [], now)
    assert result['historical']['G'] == pytest.approx(.2)
    assert conn.total_changes == before
    assert effect.read_effects(conn, dict(tracking, model_definition_id='wrong'), [], now)['status'] == 'unavailable'
    changed = rows()
    changed[0]['score']=4
    with pytest.raises(ValueError, match='differs'):
        effect.install_archive(conn, 'version', changed, STANDARD, SUPPORT, now, {})
    changed = rows()
    changed[0]['exit_date']='2024-01-31'
    with pytest.raises(ValueError, match='boundary'):
        effect.install_archive(conn, 'version', changed, STANDARD, SUPPORT, now, {})


def test_frozen_native_2023_dependency_exact_when_existing_evidence_available():
    path = ROOT/'data/local-artifacts/qqqm-rd-simple-launch-v1/native-meaning-rows.csv'
    registration = ROOT/'data/local-artifacts/score-research/QQQ/rd-simple-neutral-v1/sources/phase_registration_month_end.json'
    if not path.exists() or not registration.exists():
        pytest.skip('local frozen native evidence absent')
    frame = pd.read_csv(path, float_precision='round_trip')
    frame['training_n']=60
    result = effect.evaluate(effect.clean(frame.to_dict('records')), json.loads(registration.read_text())['plan']['support'], STANDARD)
    assert result['G'] == pytest.approx(.08974448552406786)
    assert result['robustness_status'] == 'dependent'
    failed = next(r for r in result['stress']['tests'] if r['test']=='holding_year:2023')
    assert failed['candidate']['G'] == pytest.approx(.06070806651290575)
    assert failed['candidate']['adjacent_gaps']['high_minus_middle'] == pytest.approx(-.00020241911268709112)
    assert failed['candidate']['group_counts']['high'] == 4
    html = render_result(result)
    assert '2023年' in html and '−0.02' not in html and '-0.02个百分点' in html


def test_forward_month_can_mature_on_last_session_before_calendar_month_end():
    origins, _, _ = effect.forward_origins([score('2024-08-30', '2024-08-31T01:00:00+00:00')], META,
                                          datetime(2024, 9, 4, tzinfo=UTC))
    out = effect.forward_outcomes(origins, [], META, datetime(2025, 8, 29, 23, tzinfo=UTC))
    assert len(out['rows']) == 1 and out['rows'][0]['exit_date'] == '2025-08-29'
    assert out['pending'] == []


def test_read_projection_enforces_existing_admission_at_entry_without_writing(monkeypatch):
    conn = database()
    first = datetime(2023, 12, 30, 12, tzinfo=UTC)
    effect.install_archive(conn, 'version', rows(), STANDARD, SUPPORT, first, {})
    from investment_assistant import score_admission
    calls=[]
    monkeypatch.setattr(score_admission, 'score_eligible', lambda c,p,now: calls.append(now) or False)
    changes=conn.total_changes
    tracking=dict(META, status='active', tracking_id='version')
    value=effect.read_effects(conn, tracking, [score()], datetime(2024, 3, 1, tzinfo=UTC))
    assert value['forward']['monthly_cases'] == 0
    assert value['forward']['excluded'][0]['reason'] == 'not_admitted'
    assert calls[0] < calendar('US').session_open('2024-02-01').to_pydatetime()
    assert conn.total_changes == changes


def test_small_positive_sample_does_not_display_passed_quality():
    value=effect.evaluate(rows()[:3], SUPPORT, STANDARD)
    assert not value['sufficient']
    html=render_result(value)
    assert '<strong class="good">通过</strong>' not in html
    assert '样本或数据不足' in html


def test_reference_holding_identity_and_auxiliary_stay_inside_details():
    value=effect.evaluate(rows(), SUPPORT, STANDARD)
    value['auxiliary']=dict(value)
    html=render_result(value,context=dict(symbol='红利质量全收益指数',currency='CNY',holding_entry_label='下一交易日收盘',
        evidence_scope='ETF原生只有4个成熟起点；指数含回溯。',diagnostic_note='固定排序码，J/RMSE不适用。'))
    assert '下一交易日收盘独立买入' in html and '下一交易日开盘独立买入' not in html
    assert '同期人民币现金回报' in html and 'ETF原生只有4个成熟起点' in html
    assert '三年持有（辅助）' in html and '平均年化回报' in html
    assert 'J/RMSE不适用' in html
    assert '尚未上线观察' in render_result(dict(n=0,not_started=True),forward=True)


def test_numeric_effect_errors_require_return_units_and_an_asof_native_baseline():
    observations = rows()
    for row in observations:
        row.update(return_prediction=.05, baseline_prediction=900, training_applicable=True)
    rank = effect.evaluate(observations, SUPPORT, STANDARD)
    assert rank['J'] is rank['RMSE'] is None
    result = effect.evaluate(observations, SUPPORT, STANDARD,
                             prediction_target=effect.opportunity.SIMPLE_TARGET)
    paired = result['paired_prediction']
    errors, base_errors = [], []
    for row in observations:
        def outcome(r):
            return np.expm1(r['log_return']) - np.expm1(r['log_return']-r['log_excess'])
        mature = [outcome(r) for r in observations if r['exit_date'] <= row['signal_date']]
        if mature:
            errors.append((outcome(row)-row['return_prediction'])**2)
            base_errors.append((outcome(row)-np.mean(mature))**2)
    assert paired['n'] == len(errors) < len(observations)
    assert result['J'] is None
    assert paired['J'] == pytest.approx(1 - sum(errors)/sum(base_errors))
    assert paired['RMSE'] == pytest.approx(np.sqrt(np.mean(errors)))
    assert paired['baseline_RMSE'] == pytest.approx(np.sqrt(np.mean(base_errors)))
    assert result['G'] == rank['G']

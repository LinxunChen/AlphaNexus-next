"""Explicit month-internal sampling without changing the original training grid."""
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = Path('research/contracts/monthly-phase-sampling-v1.json')
VERSION = 'monthly-phase-sampling-v1-20261025'
CLOSE_CONTRACT = Path('research/contracts/close-entry-monthly-phase-v1.json')
CLOSE_VERSION = 'close-entry-monthly-phase-v1-20261026'
CALENDAR_CONTRACT = Path('research/contracts/monthly-phase-calendar-v2.json')
CALENDAR_VERSION = 'monthly-phase-calendar-v2-20261028'


def validate_spec(plan):
    spec = plan.get('monthly_sampling')
    if spec is None:
        return None
    if not isinstance(spec, dict) or set(spec) != {'kind', 'ordinal', 'signal_months', 'contract'}:
        raise ValueError('monthly_sampling needs kind, ordinal, signal_months and contract')
    if spec['kind'] != 'trading_day_ordinal':
        raise ValueError('unsupported monthly sampling kind')
    ordinal = spec['ordinal']
    if ordinal != 'last' and (type(ordinal) is not int or ordinal < 1):
        raise ValueError('monthly sampling ordinal must be a positive integer or last')
    months = spec['signal_months']
    if (not isinstance(months, list) or len(months) != 2
            or any(not isinstance(m, str) or not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', m) for m in months)
            or months[0] > months[1]):
        raise ValueError('monthly sampling needs ordered inclusive signal-month bounds')
    close_entry = plan.get('holding_execution', 'next_session_open') == 'next_session_close'
    contract, version = (CLOSE_CONTRACT, CLOSE_VERSION) if close_entry else (CONTRACT, VERSION)
    if spec['contract'] == str(CALENDAR_CONTRACT):
        contract, version = CALENDAR_CONTRACT, CALENDAR_VERSION
        if plan.get('market') not in {'US', 'CN'}:
            raise ValueError('calendar-aware sampling needs explicit native market')
        if plan.get('holding_execution', 'next_session_open') not in {'next_session_open', 'next_session_close'}:
            raise ValueError('calendar-aware sampling needs explicit true entry mode')
    if spec['contract'] != str(contract):
        raise ValueError('monthly sampling must bind the shared sampling contract')
    if json.loads((ROOT / contract).read_text())['version'] != version:
        raise ValueError('monthly sampling contract version differs')
    return spec


def contracts(plan):
    spec = validate_spec(plan)
    return [] if spec is None else [ROOT / spec['contract'], (ROOT / spec['contract']).with_suffix('.md')]


def holding_labels(arrays, horizon, plan):
    """Signal close, declared true entry, same ordinal after h calendar months.

    Prices remain on their complete native-session calendar. A missing future
    exit produces a pending outcome, never an endpoint shortened to available
    prices. Old month-end labels remain the source of training maturity checks.
    """
    from .long_horizon_research import RISK_FIELDS, holding_risk

    spec = validate_spec(plan)
    if spec is None or type(horizon) is not int or horizon < 1:
        raise ValueError('explicit sampling and positive integer horizon required')
    dates = arrays['dates'].astype(str)
    calendar_aware = spec['contract'] == str(CALENDAR_CONTRACT)
    if calendar_aware:
        from .market_clock import sessions
        if dates.tolist() != sessions(str(dates[0]), str(dates[-1]), plan['market']):
            raise ValueError('complete native sampling calendar required; missing quotes are not calendar absences')
    periods = pd.DatetimeIndex(dates).to_period('M')
    indices = {period: np.flatnonzero(periods == period) for period in periods.unique()}
    ordinal = spec['ordinal']
    entry_prices = arrays['closes' if plan.get('holding_execution') == 'next_session_close' else 'opens']
    absent = object()
    absences = []
    positions = {day: i for i, day in enumerate(dates)}

    def position(period):
        available = indices.get(period)
        if available is None:
            return None
        if calendar_aware:
            from calendar import monthrange
            native = sessions(str(period)+'-01', str(period)+'-'+str(monthrange(period.year, period.month)[1]), plan['market'])
            if ordinal != 'last' and ordinal > len(native):
                return absent
            selected = native[-1 if ordinal == 'last' else ordinal-1]
            if selected > dates[-1]:
                return None
            if selected not in positions:
                raise ValueError('incomplete sampling month cannot be a calendar absence')
            return positions[selected]
        if ordinal != 'last' and ordinal > len(available):
            raise ValueError('registered sampling ordinal does not exist in month ' + str(period))
        return int(available[-1 if ordinal == 'last' else ordinal - 1])

    rows = []
    for origin, period in enumerate(pd.period_range(*spec['signal_months'], freq='M')):
        signal = position(period)
        if signal is absent:
            absences.append(dict(month=str(period), reason='signal_ordinal_absent'))
            continue
        if signal is None or signal + 1 >= len(dates):
            raise ValueError('sampling signal or next-session entry is outside frozen calendar: ' + str(period))
        entry = signal + 1
        row: dict = dict(origin_index=origin, signal_date=str(dates[signal]), horizon=horizon,
                   entry_date=str(dates[entry]), exit_date=None,
                   log_return=None, log_excess=None, annual_return=None,
                   **{key: None for key in RISK_FIELDS})
        end = position(period + horizon)
        if calendar_aware:
            row['calendar_absence_reason'] = None
        if end is absent:
            row['calendar_absence_reason'] = 'exit_ordinal_absent'
            absences.append(dict(month=str(period), reason='exit_ordinal_absent', exit_month=str(period+horizon)))
            end = None
        if end is not None:
            path = np.r_[1., arrays['closes'][entry:end + 1] / entry_prices[entry]]
            cash_log = float(np.log(arrays['cash_daily_factor'][entry + 1:end + 1]).sum())
            row.update(exit_date=str(dates[end]),
                       log_return=float(np.log(path[-1]) * 12 / horizon),
                       log_excess=float((np.log(path[-1]) - cash_log) * 12 / horizon),
                       annual_return=float(np.expm1(np.log(path[-1]) * 12 / horizon)),
                       **holding_risk(path))
        rows.append(row)
    result = pd.DataFrame(rows)
    if calendar_aware:
        if result.empty:
            result = pd.DataFrame(columns=['origin_index', 'signal_date', 'horizon', 'entry_date', 'exit_date',
                'log_return', 'log_excess', 'annual_return', *RISK_FIELDS, 'calendar_absence_reason'])
        result.attrs['calendar_absences'] = absences
    return result

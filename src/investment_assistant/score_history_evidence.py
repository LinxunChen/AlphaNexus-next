"""Descriptive figures for the current daily curve and its bound monthly review."""

import csv
from collections import Counter
from datetime import date
from math import isfinite

from .score_distribution import _shape, active_policy
from .score_history_standard import concentration_review

BANDS = ('low', 'middle', 'high')


def daily_distribution(points):
    """Count native dates once. Unknown or contradictory scores cannot enter a band."""
    by_day: dict[str, tuple] = {}
    invalid_rows = 0
    for p in points:
        try:
            day = date.fromisoformat(p['date']).isoformat()
        except (AttributeError, KeyError, TypeError, ValueError):
            invalid_rows += 1
            continue
        score = p.get('score')
        kind = p.get('record_kind') or 'unknown'
        if score is not None and (type(score) not in (float, int) or not isfinite(score) or not 0 <= score <= 10):
            score, kind = None, 'invalid'
        entry = score, kind
        if day in by_day and entry != by_day[day]:
            entry = None, 'invalid'
        by_day[day] = entry

    valid = [s for s, _ in by_day.values() if s is not None]
    sources = Counter(kind for s, kind in by_day.values() if s is not None)
    invalid_days = sum(kind == 'invalid' for _, kind in by_day.values())
    missing = sum(s is None and kind != 'invalid' for s, kind in by_day.values())
    n = len(valid)
    low, high = sum(s < 4 for s in valid), sum(s > 6 for s in valid)
    peak = concentration = None
    if n:
        shape = _shape(valid, active_policy())
        lo, hi = shape['most_crowded_interval']
        peak = dict(lo=lo, hi=hi, n=round(shape['maximum_sliding_interval_mass'] * n))
        concentration = concentration_review(peak['n']/n)
    months: dict[str, set[str]] = {key: set() for key in ("low", "mid", "high")}
    for day, (score, _) in by_day.items():
        if score is not None:
            months["low" if score < 4 else "high" if score > 6 else "mid"].add(day[:7])
    return dict(n=n, low=low, mid=n-low-high, high=high, peak=peak, start=min(by_day, default=None),
                months={key: len(dates) for key, dates in months.items()},
                end=max(by_day, default=None), missing_n=missing, invalid_n=invalid_rows+invalid_days,
                source_counts=dict(sources), concentration_review=concentration)


def first_sample(path, signal_day):
    """Return a verified one-year observation with the mapped score used in the case."""
    if not path or not signal_day:
        return None
    with path.open(newline='') as stream:
        for row in csv.DictReader(stream):
            if row.get('signal_date') != signal_day or row.get('horizon', '12') != '12':
                continue
            if row.get('entry_date') and row.get('exit_date') and row.get('score'):
                return dict(signal_date=signal_day, entry_date=row['entry_date'], exit_date=row['exit_date'],
                            score=float(row['score']))
    return None


def monthly_evidence(case):
    definition = case.get('definition') or {}
    rank = case.get('source_rank_review') or {}
    full = rank.get('full') or {}
    value = case.get('semantic_review') or {}
    dates = definition.get('evaluation_signal_dates')
    total = full.get('n', len(dates) if isinstance(dates, list) else None)
    support = rank.get('applied_support') or {}
    rules = definition.get('rules') or {}
    stress = (rank.get('stress') or {}).get('tests', [])
    reversals = [dict(year=t['test'].split(':')[1], advantage=t['candidate']['G']) for t in stress
                 if t['test'].startswith('entry_year:') and t.get('supported')
                 and t['candidate'].get('G') is not None and t['candidate']['G'] < 0]
    middle_stress = [t['difference'] for t in value.get('neutral_year_tests', [])
                     if t.get('sufficient') and t.get('difference') is not None
                     and abs(t['difference']) > rules.get('neutral_stress_tolerance', float('inf'))]
    return dict(n=total, high_advantage=full.get('G'), bands=value.get('bands') or {},
                minimum_n=support.get('minimum_common_evaluation_origins'), entry_year_min=support.get('minimum_entry_year_coverage'),
                band_n_min=(definition.get('support') or {}).get('minimum_n'),
                band_year_min=(definition.get('support') or {}).get('minimum_years'),
                entry_years=[str(x['deleted_entry_year']) for x in full.get('leave_entry_year', [])],
                tolerance=rules.get('neutral_tolerance'), stress_tolerance=rules.get('neutral_stress_tolerance'),
                middle_stress=middle_stress, reversals=reversals, cutoff=definition.get('evaluation_cutoff'),
                first_signal=dates[0] if dates else None, gates=value.get('checks') or {},
                start=definition.get('daily_start'), end=definition.get('daily_end'), market=definition.get('market'))


def comparison(difference):
    if difference == 0:
        return '与全部样本持平'
    direction = '高' if difference > 0 else '低'
    return f'比全部样本{direction} {abs(difference)*100:.2f} 个百分点'


def short_notes(checks, evidence, *, scope_note=None):
    notes = {key: checks[key]['reason'] for key in ('序准', '值准')}
    notes['研究说明'] = scope_note or ''
    if not evidence or evidence['n'] is None:
        return notes
    n, minimum = evidence['n'], evidence['minimum_n']
    prefix = f'已满一年的月末样本数为 {n}'
    rank_status = checks['序准']['status']
    if n == 0:
        notes['序准'] = prefix + '。'
        notes['值准'] = '暂无持满一年的月末样本可检验分档收益。'
    elif minimum and n < minimum:
        notes['序准'] = prefix + f'，至少需要 {minimum} 个。'
    elif evidence['high_advantage'] is not None:
        notes['序准'] = f'{n} 个月末样本已满一年，高分组平均超现金收益' + comparison(evidence['high_advantage']) + '。'
        if rank_status != '通过':
            notes['序准'] += checks['序准']['reason']
        elif evidence['reversals']:
            worst = min(evidence['reversals'], key=lambda item: item['advantage'])
            notes['序准'] += f'剔除 {worst["year"]} 年买入的样本后，优势转为 {worst["advantage"]*100:.2f} 个百分点。'
    bands = evidence['bands']
    if all(key in bands for key in BANDS):
        minimum = evidence['band_n_min']
        short = [k for k in BANDS if minimum and bands[k]['n'] < minimum]
        if short:
            if len(short) == 1:
                key = short[0]
                label = {'low':'低','middle':'中','high':'高'}[key]
                detail = f'{label}分档有 {bands[key]["n"]} 个样本'
            else:
                counts = '、'.join(str(bands[k]['n']) for k in BANDS)
                detail = f'低、中、高档分别有 {counts} 个样本'
            notes['值准'] = detail + f'，每档至少需要 {minimum} 个。'
        elif checks['值准']['status'] == '通过' or evidence['gates'].get('neutrality') == 'not_passed':
            mid = bands['middle']
            if mid.get('advantage') is not None:
                notes['值准'] = f'4–6 分档有 {mid["n"]} 个样本，平均超现金收益' + comparison(mid['advantage'])
                if evidence['tolerance'] is not None and abs(mid['advantage']) > evidence['tolerance']:
                    notes['值准'] += f'，超过 {100*evidence["tolerance"]:g} 个百分点的上限'
                notes['值准'] += '。'
    if not notes['研究说明']:
        years, required = evidence['entry_years'], evidence['entry_year_min']
        if len(years) == 1 and required and required > 1:
            notes['研究说明'] = f'{n} 个样本均在 {years[0]} 年买入，序准要求覆盖至少 {required} 个买入年份。'
        elif evidence['middle_stress']:
            worst = max(evidence['middle_stress'], key=abs)
            limit = evidence['stress_tolerance']*100
            notes['研究说明'] = f'逐年剔除样本时，有 {len(evidence["middle_stress"])} 次中档偏差超过 {limit:g} 个百分点，最大偏差为 {worst*100:+.2f} 个百分点。'
    return notes


def pending_months(path, evidence):
    """Use scored month-end dates in the case's frozen daily file, including the cutoff date."""
    from calendar import monthrange

    from .market_clock import sessions

    if not path or not all(evidence.get(key) for key in ('start', 'end', 'market')):
        return {}
    with path.open(newline='') as stream:
        scored = {row['date'] for row in csv.DictReader(stream) if row.get('score') and row.get('date')
                  and evidence['start'] <= row['date'] <= evidence['end']}
    market = evidence['market']
    months = sorted({day[:7] for day in scored})
    signals = []
    for month in months:
        year, number = map(int, month.split('-'))
        last = monthrange(year, number)[1]
        native = sessions(f'{month}-01', f'{month}-{last}', market)
        if native and native[-1] in scored:
            signals.append(native[-1])
    if not signals:
        return {}
    first = date.fromisoformat(signals[0])
    last = monthrange(first.year+1, first.month)[1]
    try:
        future = sessions(f'{first.year+1}-{first.month:02}-01', f'{first.year+1}-{first.month:02}-{last}', market)
    except ValueError:
        future = []
    return dict(scored_month_ends=len(signals), first_signal=signals[0], first_maturity=future[-1] if future else None)

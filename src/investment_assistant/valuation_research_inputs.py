"""Research-only valuation clocks, regenerated from observation dates; no fitting."""

import hashlib
import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

from .causal_percentiles import cheap_percentile
from .market_clock import sessions

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / 'research/contracts/valuation-availability-v1.json'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def policy():
    return read(POLICY)


def observations(path):
    raw = pd.read_csv(path, float_precision='round_trip')
    if {'trade_date', 'field_name', 'field_value'} <= set(raw):
        if raw.duplicated(['trade_date', 'field_name']).any():
            raise ValueError('duplicate valuation observation')
        raw = raw.pivot(index='trade_date', columns='field_name', values='field_value')
    else:
        raw = raw.set_index('date')
    raw.index = pd.DatetimeIndex(raw.index)
    if not raw.index.is_unique or raw.index.hasnans or any(raw.index != raw.index.normalize()):
        raise ValueError('unique session dates required for raw valuations')
    raw = raw.sort_index().astype(float)
    if np.isinf(raw.to_numpy()).any():
        raise ValueError('finite or missing valuations required')
    for field in raw:
        values = raw[field].dropna()
        if ('percentile' in field and not values.between(0, 1).all()) or (
            field in ('pe_ratio', 'ps_ratio', 'pb_ratio') and not (values > 0).all()
        ):
            raise ValueError('invalid valuation field: ' + field)
    return raw


def features(raw):
    """Transform at the observation date, before the single availability shift."""
    result = pd.DataFrame(index=raw.index)
    for prefix, field in [('PE', 'pe_ratio'), ('PS', 'ps_ratio'), ('PB', 'pb_ratio')]:
        if field not in raw:
            continue
        value = raw[field]
        result[prefix + '_RAW'] = -value
        result[prefix + '_LOG'] = -np.log(value)
        result[{'PE': 'EY', 'PS': 'PS_INV', 'PB': 'PB_INV'}[prefix]] = 1 / value
        for years in (5, 10):
            result[f'{prefix}_Q{years}'] = cheap_percentile(value, window=252 * years)
            vendor = f'{prefix.lower()}_percentile_{years}y'
            if vendor in raw:
                result[f'{prefix}{years}'] = 1 - raw[vendor]
    return result


def align(raw, calendar, *, lag, carry):
    """At close T, lag=1 admits T-1 and earlier, never T. Carry ages from release."""
    if type(lag) is not int or lag < 1 or type(carry) is not int or carry < 0:
        raise ValueError('positive lag and nonnegative carry required')
    calendar = pd.DatetimeIndex(calendar)
    if not calendar.is_unique or not calendar.is_monotonic_increasing or calendar.hasnans:
        raise ValueError('ordered unique native calendar required')
    if not raw.index.isin(calendar).all():
        raise ValueError('raw observation outside the native calendar')
    raw = raw.reindex(calendar)
    dates = pd.DataFrame({k: pd.Series(calendar, index=calendar).where(raw[k].notna()) for k in raw})
    values, dates = raw.shift(lag), dates.shift(lag)
    if carry:
        values, dates = values.ffill(limit=carry), dates.ffill(limit=carry)
    return values, dates


def prepare(snapshot, calendar_path, directory):
    """Create immutable 1/2-day inputs plus a separately labelled 5-day stress path."""
    directory = Path(directory)
    raw = observations(snapshot)
    calendar_table = pd.read_csv(calendar_path)
    date_column = next((c for c in ('date', 'trade_date', 'signal_date') if c in calendar_table), None)
    if date_column is None:
        raise ValueError('calendar CSV needs date, trade_date or signal_date')
    calendar = pd.DatetimeIndex(calendar_table[date_column])
    native_calendar(calendar)
    # Validate calendar and coverage before creating output.
    align(raw, calendar, lag=1, carry=0)
    directory.mkdir(parents=True, exist_ok=False)
    snapshot_name = 'raw.csv.gz' if str(snapshot).endswith('.gz') else 'raw.csv'
    shutil.copyfile(snapshot, directory / snapshot_name)
    pd.DataFrame({'date': calendar.strftime('%Y-%m-%d')}).to_csv(directory / 'calendar.csv', index=False)
    spec = policy()
    base = raw.reindex(calendar)
    expressions = features(base)
    clocks = {}
    for clock, setting in spec['clocks'].items():
        values, dates = align(expressions, calendar, lag=setting['lag_sessions'],
                              carry=spec['maximum_carry_sessions_after_effective_date'])
        filenames = {'features': f'features-{clock}.csv.gz', 'source_dates': f'source-dates-{clock}.csv.gz'}
        values.to_csv(directory / filenames['features'], index_label='signal_date', float_format='%.17g')
        dates.to_csv(directory / filenames['source_dates'], index_label='signal_date', date_format='%Y-%m-%d')
        clocks[clock] = dict(setting, **filenames)
    manifest = dict(version=spec['version'], policy_sha256=sha(POLICY), raw=snapshot_name,
                    calendar='calendar.csv', primary_clock=spec['primary_clock'], clocks=clocks,
                    historical_pit='unverified', new_fits=0, financial_trials=0,
                    source=str(Path(snapshot).resolve()), source_sha256=sha(snapshot),
                    files={p.name: sha(p) for p in directory.iterdir() if p.is_file()})
    (directory / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return dict(status='prepared', manifest=str(directory / 'manifest.json'),
                primary_clock=spec['primary_clock'], clocks=clocks, new_fits=0, changes_live_state=False)


def verify(manifest_path):
    """Recompute every value and source date; a relabelled old lag5 cache fails."""
    manifest_path = Path(manifest_path)
    manifest, spec = read(manifest_path), policy()
    if (manifest.get('policy_sha256') != sha(POLICY) or manifest.get('version') != spec['version']
            or manifest.get('primary_clock') != spec['primary_clock']):
        raise ValueError('valuation inputs bind a stale policy')
    parent = manifest_path.parent
    required = {manifest['raw'], manifest['calendar']}
    required |= {item[k] for item in manifest['clocks'].values() for k in ('features', 'source_dates')}
    if not required <= set(manifest['files']):
        raise ValueError('valuation manifest must hash raw, calendar, features and source dates')
    for name, digest in manifest['files'].items():
        if Path(name).name != name or sha(parent / name) != digest:
            raise ValueError('valuation input hash differs: ' + name)
    calendar = pd.DatetimeIndex(pd.read_csv(parent / manifest['calendar']).date)
    native_calendar(calendar)
    raw = observations(parent / manifest['raw'])
    align(raw, calendar, lag=1, carry=0)
    if sha(parent / manifest['raw']) != manifest['source_sha256']:
        raise ValueError('raw valuation source differs')
    base = features(raw.reindex(calendar))
    if set(manifest['clocks']) != set(spec['clocks']):
        raise ValueError('valuation clock registry differs')
    frames = {}
    for clock, setting in spec['clocks'].items():
        item = manifest['clocks'][clock]
        if any(item[k] != v for k, v in setting.items()):
            raise ValueError('valuation clock role/lag differs')
        expected, dates = align(base, calendar, lag=setting['lag_sessions'],
                                 carry=spec['maximum_carry_sessions_after_effective_date'])
        actual = pd.read_csv(parent / item['features'], index_col=0, parse_dates=True, float_precision='round_trip')
        actual_dates = pd.read_csv(parent / item['source_dates'], index_col=0, parse_dates=True)
        try:
            pd.testing.assert_frame_equal(actual, expected, check_names=False, check_freq=False, check_exact=False,
                                          rtol=0, atol=1e-14)
            pd.testing.assert_frame_equal(actual_dates.astype('string').fillna(''),
                                          dates.apply(lambda c: c.dt.strftime('%Y-%m-%d')).astype('string').fillna(''),
                                          check_names=False, check_freq=False)
        except AssertionError as exc:
            raise ValueError('valuation alignment differs: ' + clock) from exc
        actual.index = actual.index.strftime('%Y-%m-%d')
        frames[clock] = actual
    return manifest, frames


def native_calendar(calendar):
    if calendar.empty or list(calendar.strftime('%Y-%m-%d')) != sessions(
        str(calendar[0].date()), str(calendar[-1].date()), 'US'
    ):
        raise ValueError('complete native US trading sessions required; do not count calendar days')


def validate_frames(frames, manifest_path):
    manifest, expected = verify(manifest_path)
    if not {'valuation_lag1', 'valuation_lag2'} <= set(frames) or not set(frames) <= set(expected):
        raise ValueError('use explicit valuation_lag1/valuation_lag2 clocks; legacy aliases are disabled')
    for clock, actual in frames.items():
        if not actual.index.equals(expected[clock].index):
            raise ValueError('prediction features must retain the full native calendar')
        aligned = expected[clock].reindex(actual.index)
        columns = [k for k in actual if k in aligned]
        try:
            pd.testing.assert_frame_equal(actual[columns], aligned[columns], check_names=False,
                                          check_exact=False, rtol=0, atol=1e-14)
            if 'ERP_REAL' in actual:
                pd.testing.assert_series_equal(actual.ERP_REAL, actual.EY + actual.REAL10,
                                               check_names=False, check_exact=False, rtol=0, atol=1e-14)
        except AssertionError as exc:
            raise ValueError('valuation feature frame differs from raw alignment: ' + clock) from exc
    canonical = set(expected['valuation_lag1']) | {'ERP_REAL'}
    others = [k for k in frames['valuation_lag1'] if k not in canonical]
    try:
        pd.testing.assert_frame_equal(frames['valuation_lag1'][others], frames['valuation_lag2'][others])
    except (AssertionError, KeyError) as exc:
        raise ValueError('keep technical/macro inputs identical in the valuation delay control') from exc
    return manifest


def validate_registration(plan, bundle, sources):
    """Enforce current input contracts at registration, never rewrite frozen runs."""
    extra = []
    if plan.get('source_mode') == 'learned_ordinal_research':
        from .learned_ordinal_research import validate
        extra = validate(plan, bundle, sources)
    elif plan.get('source_mode') in ('fixed_formula_research', 'mixed_formula_research'):
        from .fixed_ordinal_research import validate
        extra = validate(plan, bundle, sources)
    elif plan.get('source_mode') is not None:
        from .frozen_signal_review import validate
        return validate(plan,bundle,sources)
    if plan.get('asset') != 'QQQ':
        return extra
    specs = bundle.get('forecast_contracts', {})
    if (plan.get('purpose') == 'technical_acceptance' and specs
            and all(item.get('validation_status') == 'synthetic' for item in specs.values())):
        return []
    if Path(plan.get('evaluation_standard', '')).name not in ('score-review-standard-v4.json', 'score-review-standard-v5.json', 'score-review-standard-v6.json'):
        raise ValueError('new QQQ research requires shared v4/v5/v6 and valuation policy')
    if plan.get('selection', {}).get('primary_clock') != policy()['primary_clock']:
        raise ValueError('QQQ primary clock must be valuation_lag1; legacy lag5 is stress only')
    if plan.get('valuation_policy') != str(POLICY.relative_to(ROOT)):
        raise ValueError('new QQQ research must bind valuation_policy')
    clocks = plan['clocks']
    if not {'valuation_lag1', 'valuation_lag2'} <= set(clocks) or not set(clocks) <= set(policy()['clocks']):
        raise ValueError('QQQ needs valuation_lag1 primary and valuation_lag2 delay control')
    path = Path(bundle.get('valuation_inputs', ''))
    if not path.is_absolute():
        path = sources['bundle'].parent / path
    if path.resolve() not in sources.values():
        raise ValueError('freeze the valuation input manifest in provenance_files')
    manifest, _ = verify(path)
    needed = {path.parent / name for name in manifest['files']}
    if not needed <= set(sources.values()):
        raise ValueError('freeze every raw/aligned valuation input in provenance_files')
    paths = bundle.get('valuation_feature_frames', {})
    if set(paths) != set(clocks):
        raise ValueError('bind the actual prediction feature frames for every valuation clock')
    frames = {}
    for clock, filename in paths.items():
        frame_path = Path(filename)
        if not frame_path.is_absolute():
            frame_path = sources['bundle'].parent / frame_path
        if frame_path.resolve() not in sources.values():
            raise ValueError('prediction feature frames must be frozen in provenance_files')
        frames[clock] = pd.read_csv(frame_path, index_col=0, float_precision='round_trip')
    validate_frames(frames, path)
    return [POLICY, *extra]

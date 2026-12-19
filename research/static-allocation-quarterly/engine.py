"""Bindings for the dedicated quarterly Python process. Never edit the archived engine."""

import copy
import itertools
import math
import sys
from datetime import date, timedelta
from functools import lru_cache

import numpy as np
import policy as cfg

sys.path.insert(0, str(cfg.ROOT / "research/static-allocation-v18"))
import source as src  # isort: split

import audit
import availability
import contrasts
import design
import paths
import review
import screen
import search
import select_portfolio
import timing
from alphanexus.backtest import static_allocation_v9 as v9
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells

from investment_assistant.market_clock import calendar

if (cfg.ROOT / "data/personal/installed.json").is_file():
    from independent import settings

    SET = settings()
else:
    SET = cfg.read(cfg.settings_path())
ADOPTED = tuple(SET["adopted"])
BASELINE = tuple(SET["baseline"])
_original_specs = v9.window_specs
_original_plan = search.plan_for
_original_seeds = search.seeds


@lru_cache(maxsize=256)
def market_end(day):
    return {m: calendar(m).date_to_session(str(day), direction="previous").date() for m in ("CN", "US")}


def last_day(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


@lru_cache(maxsize=256)
def complete(d):
    return d >= max(market_end(last_day(d)).values())


def windows(dates, length):
    # The last holiday or weekend of a month need not be a valuation session.
    if not complete(dates[-1]):
        return availability.windows(dates, length)
    return availability.windows([*dates[:-1], last_day(dates[-1])], length)


def specs(x):
    end = x.dates[-1]
    rows = [r for r in _original_specs(x) if r["kind"] != "stage"]
    for first in range(2020, end.year + 1, 2):
        rows.append(
            dict(
                id=f"stage_{first}_{min(first + 1, end.year)}",
                start=date(first, 1, 1),
                end=min(date(first + 1, 12, 31), end),
                kind="stage",
            )
        )
    if end.month == 12 and end.day != 31 and complete(end):
        rows.append(dict(id=str(end.year), start=date(end.year, 1, 1), end=end, kind="year"))
    return rows


def independent(x, navs):
    ends = [i for i, d in enumerate(x.dates[:-1]) if x.dates[i + 1].month != d.month]
    if complete(x.dates[-1]):
        ends.append(len(x.dates) - 1)
    counts, tail, worst = {}, [], []
    for length in (24, 36):
        samples = []
        for i, j in zip(ends, ends[length:], strict=False):
            r = navs[:, i : j + 1]
            excess = np.diff(r, axis=1) / r[:, :-1] - x.rates[i + 1 : j + 1, 0] * x.elapsed[i + 1 : j + 1] / 36500
            z = np.column_stack(
                (
                    (r[:, -1] / r[:, 0]) ** (365 / (x.dates[j] - x.dates[i]).days) - 1,
                    (r / np.maximum.accumulate(r, axis=1)).min(axis=1) - 1,
                    excess.mean(axis=1) / excess.std(axis=1, ddof=1) * math.sqrt(252),
                )
            )
            samples.append(z - z[0])
        counts[length] = len(samples)
        ordered = np.sort(samples, axis=0)
        tail.append(ordered[: math.ceil(len(samples) / 4)].mean(axis=0))
        worst.append(ordered[0, :, 1])
    return counts, np.minimum(*tail), np.minimum(*worst)


def panel():
    cash, gold, us, usd, voo, qqq, low, quality = ADOPTED
    if not low + quality:
        raise ValueError("red dividend sleeve is empty")
    ref = (100 - cash - gold, usd, us, round(low * 100 / (low + quality)), 100 - low - quality)
    axes = [
        sorted(set(values + [v]))
        for values, v in zip((SET["panel"][n] for n in ("stock", "usd", "us", "low", "broad")), ref, strict=True)
    ]
    return ref, axes


ACTIVE, AXES = panel()


def proposals():
    _, gold, _, _, voo, qqq, _, _ = ADOPTED
    for setting in itertools.product(*AXES):
        stock, usd, us, low, broad = setting
        for a, b in design.splits(low, broad):
            yield setting, (100 - stock - gold, gold, us, usd, voo, qqq, a, b)


def extend_sessions(prepared, cutoffs):
    old = prepared["valuation_dates"]
    ends = {m: date.fromisoformat(v) for m, v in cutoffs.items()}
    calendars = prepared["calendars_by_market"]
    if any(max(calendars[m]) != end for m, end in ends.items()):
        raise ValueError("calendar does not cover each market close")
    extra = sorted({d for dates in calendars.values() for d in dates if old[-1] < d <= max(ends.values())})
    for d in extra:
        for symbol in prepared["symbols"]:
            if d in calendars[prepared["market_by_symbol"][symbol]]:
                if any(d not in prepared[k][symbol] for k in ("open_prices", "close_prices")):
                    raise ValueError(f"missing local session {symbol} {d}")
    return dict(prepared, valuation_dates=[*old, *extra])


def market(home):
    import context as ctx

    snapshot = ctx.current_snapshot(home)
    _, config, raw, legacy = ctx.runner["context"](snapshot)
    state = cfg.read(home / "state.json")
    manifest = cfg.read(snapshot / "manifest.json")
    if state["market_cutoffs"] != {m: str(d) for m, d in market_end(date.fromisoformat(manifest["as_of"])).items()}:
        raise ValueError("market cutoff mismatch")
    bars = ctx.load_snapshot_input(snapshot, config)
    h10 = cfg.read(home.parent / "h10.json")
    # The old replay stops at the earlier close. Extend only to independently
    # validated sessions that one exchange holds while the other is closed.
    prepared = extend_sessions(legacy.prepared, state["market_cutoffs"])
    prepared, cal = availability.available_curves(prepared, bars["macro"], h10)
    x = ctx.BatchInputs(prepared)
    base = ctx.cells_from_formal_core_strategy(config["strategies"]["core_cny_multi_asset"])
    if design.encode(base) != BASELINE or not screen.valid(base) or str(x.dates[0]) != "2019-12-20":
        raise ValueError("baseline or start date changed")
    return (
        x,
        base,
        cal,
        dict(
            path=str(snapshot.relative_to(cfg.ROOT)),
            sha256=cfg.sha(snapshot / "input-snapshot.json.gz"),
            revision=state["revision"],
            run=state["run_id"],
            cutoffs=state["market_cutoffs"],
            start=str(x.dates[0]),
            end=str(x.dates[-1]),
            n=len(x.dates),
            economic=src.semantic_input_hash(raw, end_date=str(x.dates[-1])),
        ),
    )


def compare(home, second):
    x, b, cal, info = market(home)
    y, c, cal2, other = market(second)
    if (
        info["run"] == other["run"]
        or any(info[k] != other[k] for k in ("economic", "revision", "cutoffs", "start", "end"))
        or cal != cal2
        or x.dates != y.dates
        or c != b
    ):
        raise ValueError("two independent acquisitions disagree")
    return x, b, cal, info, other


def plan_for(home, info, b):
    row = _original_plan(home, info, b)
    for p in [
        *cfg.HERE.glob("*.py"),
        *src.HERE.glob("*.py"),
        cfg.settings_path(),
        home.parent / "h10.json",
        home.parent / "settings.json",
    ]:
        row["files"][str(p.relative_to(cfg.ROOT))] = cfg.sha(p)
    return row


def seeds(out, manifest, baseline):
    try:
        yield from _original_seeds(out, manifest, baseline)
    except ValueError as e:
        if str(e) != "no viable starting points":
            raise
        # Still spend the two declared refinement budgets in the absence of a balanced seed.
        keys, m = search.ledger(out, manifest)
        for i in np.argsort(-m[:, search.SHARPE], kind="stable")[:4096]:
            yield tuple(map(int, keys[i]))


def bind():
    # Installed again at module import in every spawned batch worker.
    for mod in (screen, review, timing, contrasts, v9):
        mod.window_specs = specs
    screen.windows = review.windows = windows
    audit.independent_rolling = independent
    from validate import segment

    audit.segment = lambda x, v, _legacy_cut: segment(
        x, v, str(cfg.bounds(cfg.period(x.dates[-1]))[0] - timedelta(days=1))
    )
    src.market = search.market = audit.market = market
    search.plan_for = plan_for
    search.seeds = seeds
    for mod in (design, search, select_portfolio, contrasts):
        mod.ADOPTED = ADOPTED
        mod.panel = proposals
    contrasts.ACTIVE = ACTIVE
    contrasts.AXES = {n: (i, AXES[i], ACTIVE[i]) for n, i in [("us", 2), ("low", 3), ("broad", 4)]}
    spec = copy.deepcopy(design.SPEC)
    if spec["seed"] != SET["search_seed"] or SET["core"] != 0.8:
        raise ValueError("unapproved research rules")
    spec.update(
        controls=dict(axes=AXES, anchor=ACTIVE, adopted=ADOPTED),
        walk="three preceding half-year cutoffs through quarter end, pilot only",
        decision="quarterly frozen decision policy; evaluate old weights separately",
    )
    search.SPEC = spec


bind()


def holdouts(folder):
    """Pilot-only expanding cuts, fixed independently of search outcomes."""
    from alphanexus.backtest.portfolio_research_audit import _pbo_from_block_scores
    from alphanexus.backtest.static_allocation_research import _run_static_replay
    from walk import prefix

    x, b, _ = src.verify(folder)
    pilot, blocks = [], []
    for name, meta in sorted(cfg.read(folder / "progress.json").items()):
        if not name.startswith("pilot-"):
            continue
        p = folder / "shards" / name
        if cfg.sha(p) != meta["sha"]:
            raise ValueError("pilot mismatch")
        with np.load(p, allow_pickle=False) as data:
            pilot.extend(map(design.decode, data["keys"]))
            blocks.append(data["blocks"])
    if len(pilot) != design.PILOT:
        raise ValueError("pilot incomplete")
    result = dict(plan=cfg.sha(folder / "plan.json"), pbo=_pbo_from_block_scores(np.concatenate(blocks)), folds=[])
    # Last three half-year boundaries strictly before the current terminal session.
    days = [d for d in x.dates if d < x.dates[-1] and d.month in (6, 12) and complete(d)][-3:] + [x.dates[-1]]
    if len(days) != 4:
        raise ValueError("need three closed training periods")
    for a, z in itertools.pairwise(days):
        train = prefix(x, a)
        benchmark, raw = v9.replay_record(train, b, src.POLICY)
        pool = {}
        for batch in itertools.batched(pilot, 2048):
            survivors, _, _ = screen.early(train, batch, benchmark, raw["navs"][0])
            pool.update({screen.identity(c): c for c in survivors})
        rows = review.evaluate(train, b, pool, 2)[0] if pool else {}
        q = review.rank(rows, pool)
        row = dict(cut=str(a), until=str(z), passed=q["eligible"], screened=len(pool))
        if q["central"]:
            winner = q["central"][0]
            row.update(chosen=winner, parameters=pool[winner])
            for label, cells in (("base", b), ("chosen_path", pool[winner])):
                replay = _run_static_replay(
                    prepared=x.prepared,
                    allocation=allocation_from_cells(cells),
                    policy=src.POLICY,
                    start=a,
                    end=z,
                    initial_capital=1e6,
                    initial_build_at_start=True,
                    decision_nav_budget=True,
                )
                row[label] = paths.summary(replay)
        result["folds"].append(row)
    cfg.save(folder / "holdout.json", result)


def historical_changes(old, new):
    from investment_assistant.static_snapshot import decode_snapshot

    a, b = [decode_snapshot(cfg.ROOT / r["path"] / "input-snapshot.json.gz") for r in (old, new)]
    # Remove the constant adjusted-price rescaling caused by a later dividend.
    changes = []
    for group, field, stamp, values in [
        ("bars", "symbol", "trade_date", ["open", "close", "adj_close"]),
        ("macro", "series_key", "observation_date", ["observation_value"]),
    ]:
        for name, old_part in a[group].groupby(field):
            new_part = b[group].loc[b[group][field] == name]
            v = old_part.set_index(stamp).sort_index()
            n = new_part.set_index(stamp).sort_index()
            if not v.index.is_unique or not n.index.is_unique or len(v.index.difference(n.index)):
                raise ValueError(f"{name} has missing or duplicate historical observations")
            extra = n.index[n.index <= v.index[-1]].difference(v.index)
            if len(extra):
                changes.append(dict(series=name, additional=len(extra), first=str(min(extra))))
            for col in values:
                before = v[col].to_numpy(dtype=float)
                after = n.loc[v.index, col].to_numpy(dtype=float)
                if np.isnan(before).all() and np.isnan(after).all():
                    continue
                factor = after[-1] / before[-1] if group == "bars" and before[-1] > 0 else 1
                changed = np.flatnonzero(~np.isclose(after, before * factor, rtol=1e-8, atol=1e-10, equal_nan=True))
                if len(changed) or abs(factor - 1) > 1e-8:
                    changes.append(
                        dict(
                            series=name,
                            field=col,
                            scale=float(factor),
                            revised=len(changed),
                            first=str(v.index[changed[0]]) if len(changed) else None,
                            last=str(v.index[changed[-1]]) if len(changed) else None,
                        )
                    )
    return changes

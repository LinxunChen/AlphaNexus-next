"""Integer percentage grids, independent stratification and predeclared controlled contrasts."""

import itertools
import random
import sys

from source import P, ROOT  # isort: split

from screen import nearby, valid

sys.path.insert(0, str(ROOT / "research/static-allocation-quarterly"))
import policy as quarterly  # noqa: E402
from personal import settings  # noqa: E402

_managed = (quarterly.HOME / "initial").exists()
_targets = quarterly.read(quarterly.settings_path()) if _managed else settings()
DIAGNOSTICS = (
    [tuple(row) for row in quarterly.archive_text()["checks"]]
    if _managed else [tuple(_targets["baseline"])]
)

SEED = 20261213
PILOT = 16384
FINE = 550000
ROUNDS = (6144, 6144)
# Short representation: cash, gold, US in equity, USD in cash, VOO, QQQ, low vol, quality.
ADOPTED = tuple(_targets["adopted"])
_cash, _gold, _us, _usd, _voo, _qqq, _low, _quality = ADOPTED
if not _low + _quality:
    raise ValueError("季度研究要求红利部分有非零权重")
ACTIVE = (100 - _cash - _gold, _usd, _us, round(100 * _low / (_low + _quality)), 100 - _low - _quality)


def axis(key, index):
    return tuple(sorted(set(_targets["panel"][key]) | {ACTIVE[index]}))


STOCK = axis("stock", 0)
USD = axis("usd", 1)
US = axis("us", 2)
LOW = axis("low", 3)
BROAD = axis("broad", 4)
SPEC = dict(
    seed=SEED,
    pilot=PILOT,
    fine_accepted=FINE,
    rounds=ROUNDS,
    coarse_step=25,
    fine_step=5,
    search_bounds=dict(cash=[30, 55], gold=[0, 12], region=[0, 100], dollar_cash=[0, 30]),
    controls=dict(
        stock=list(STOCK),
        gold=_gold,
        dollar_cash=list(USD),
        american=[_voo, _qqq, 100 - _voo - _qqq],
        us=US,
        low_within_dividends=LOW,
        broad=BROAD,
        rounding="equal weight for tied nearest integers",
    ),
    priority="one union, actual allocation unique. No prior results or winners as seeds.",
    refinement="Two rounds around current search leaders for each of four objectives. 1/2/5 pp transfers then 1/2 pp. Fixed budget, no convergence claim.",
    preference="V17 whole-month six metrics, strong gates before ideal, central minimax, mean, turnover, USD cash, allocation ID. 27 scale variants.",
    styles="separate diagnostic objectives: proximity to formal, defense, growth. All require strong gates.",
    decision="Keep adopted targets unless evidence of durable improvement. No automatic adoption. Compare one factor holding the others fixed, including native ETF period. Current /60/50 US, low 50/65/75, A500 0/5/10/15/20.",
    walk="pilot only, expanding ends 2025-06-30, 2025-12-31, 2026-06-30. Out-of-period fresh fills vs baseline, retrospective.",
    stress="V17 hard cost 1x/2x, CNY/USD rate cuts, CNY appreciation 2/4 percent; 6%, reverse FX and joint stress diagnostic",
    protocol=P,
)


def decode(key):
    cash, gold, us, usd, voo, qqq, low, quality = map(int, key)
    return dict(
        B50=(100 - cash - gold) / 100,
        B52=cash / 100,
        B54=gold / 100,
        C50=us / 100,
        D50=(100 - us) / 100,
        C52=(100 - usd) / 100,
        D52=usd / 100,
        O2=voo / 100,
        O4=qqq / 100,
        O6=(100 - voo - qqq) / 100,
        O8=low / 100,
        O9=quality / 100,
        O10=(100 - low - quality) / 100,
    )


def encode(c):
    return tuple(round(c[k] * 100) for k in ("B52", "B54", "C50", "D52", "O2", "O4", "O8", "O9"))


def canonical(key):
    cash, gold, us, usd, a, b, c, d = key
    # No free suballocation within an empty regional sleeve.
    return cash, gold, us, usd, a if us else 40, b if us else 35, c if us < 100 else 42, d if us < 100 else 18


def parents(step):
    for cash, gold, us, usd in itertools.product(range(30, 56), range(13), range(0, 101, step), range(0, 31, step)):
        if (100 - cash - gold) * us + cash * usd <= 6000:
            yield cash, gold, us, usd


def simplex(step):
    return [(a, b) for a in range(0, 101, step) for b in range(0, 101 - a, step)]


def coarse():
    sub = simplex(25)
    for par in parents(25):
        for a, b in itertools.product(sub if par[2] else [(40, 35)], sub if par[2] < 100 else [(42, 18)]):
            yield (*par, *a, *b)


def sample(n, seed, seen):
    rng = random.Random(seed)
    par = list(parents(5))
    groups = {k: [v for v in simplex(5) if sum(i > 0 for i in (*v, 100 - sum(v))) == k] for k in (1, 2, 3)}
    patterns = list(itertools.product(groups, repeat=2))
    count = 0
    for _ in range(n * 50):
        a, b = patterns[count % 9]
        p = rng.choice(par)
        if p[2] in (0, 100):
            continue
        key = (*p, *rng.choice(groups[a]), *rng.choice(groups[b]))
        if key not in seen:
            yield key
            count += 1
            if count == n:
                return
    raise ValueError("stratified budget unmet")


def splits(low, broad):
    q = (100 - broad) * low
    return [(share, 100 - broad - share) for share in range(101 - broad) if 2 * abs(100 * share - q) <= 100]


def panel():
    for stock, usd, us, low, broad in itertools.product(STOCK, USD, US, LOW, BROAD):
        for a, b in splits(low, broad):
            yield (stock, usd, us, low, broad), (100 - _gold - stock, _gold, us, usd, _voo, _qqq, a, b)


def expand(seeds, base, seen, index):
    rng = random.Random(SEED + 100 + index)
    steps = (1, 2, 5) if not index else (1, 2)
    count = 0
    for key in seeds:
        choices = nearby(decode(key), base, steps)
        rng.shuffle(choices)
        for c in choices:
            code = canonical(encode(c))
            if code[0] <= 55 and code not in seen and valid(c):
                yield code
                count += 1
                if count >= ROUNDS[index]:
                    return

"""Personal targets for the offline check and independent quarterly workflow."""

import json
import math
import os

import policy as p

# The quarterly ledger uses the historical workbook's cell names.
GROUPS = {
    "core": {"stock": "B50", "cash": "B52", "gold": "B54"},
    "stock": {"US": "C50", "CN": "D50"},
    "cash": {"CNY": "C52", "USD": "D52"},
    "US": {"VOO": "O2", "QQQ": "O4", "BRK-B": "O6"},
    "CN": {"563020": "O8", "159209": "O9", "159361": "O10"},
}


def percentages(cells):
    return {
        group: {name: round(100 * cells[cell], 10) for name, cell in fields.items()}
        for group, fields in GROUPS.items()
    }


def defaults():
    # Keep the offline checker independent of the historical research engine and its archives.
    settings = p.read(p.settings_path())
    fields = dict(zip(settings["fields"], settings["adopted"], strict=True))
    cash, gold = fields["cash"], fields["gold"]
    us, usd = fields["us_in_stock"], fields["usd_in_cash"]
    voo, qqq = fields["voo"], fields["qqq"]
    low, quality = fields["low"], fields["quality"]
    return {
        "core": {"stock": 100 - cash - gold, "cash": cash, "gold": gold},
        "stock": {"US": us, "CN": 100 - us},
        "cash": {"CNY": 100 - usd, "USD": usd},
        "US": {"VOO": voo, "QQQ": qqq, "BRK-B": 100 - voo - qqq},
        "CN": {"563020": low, "159209": quality, "159361": 100 - low - quality},
    }


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("个人配置中有重复字段")
        result[key] = value
    return result


def core_weights(target):
    if not isinstance(target, dict) or target.keys() != GROUPS.keys():
        raise ValueError("个人配置需要以下五组比例 " + ", ".join(GROUPS))
    for name, fields in GROUPS.items():
        section = target[name]
        if not isinstance(section, dict) or section.keys() != fields.keys():
            raise ValueError(f"{name} 组应包含 " + ", ".join(fields))
        for field, v in section.items():
            if type(v) not in (int, float) or not 0 <= v <= 100:
                raise ValueError(f"{name}.{field} 应为 0 到 100 之间的数字")
        if not math.isclose(sum(section.values()), 100, rel_tol=0, abs_tol=1e-10):
            raise ValueError(f"{name} 组的比例合计应为 100%")

    # Personal targets may differ from the research protocol's search constraints.
    core = target["core"]
    weights = {}
    for market in ("US", "CN"):
        for asset, percent in target[market].items():
            weights[asset] = round(core["stock"] * target["stock"][market] * percent / 10000, 10)
    weights["518880"] = core["gold"]
    for currency, percent in target["cash"].items():
        weights["cash_" + currency.lower()] = round(core["cash"] * percent / 100, 10)
    return weights


def initial_ledger(target):
    folder = p.HOME / "initial"
    if (p.ROOT / "data/personal/installed.json").is_file():
        folder = next(iter(sorted(p.HOME.glob("20??Q[1-4]"))), folder)
    book, seal = folder / "book.json", folder / "seal.json"
    if not book.exists() and not seal.exists():
        return "missing"
    if not book.is_file() or not seal.is_file() or p.read(seal).get("book.json") != p.sha(book):
        raise ValueError("初始账本 book.json 缺失或与封存记录不一致")
    return "matched" if target == percentages(p.read(book)["adopted"]) else "different"


def allocation(*, initialize=False):
    path = p.ROOT / "data/private/allocation.json"
    if path.is_symlink():
        raise ValueError("个人配置请使用本机普通文件 data/private/allocation.json")
    if not initialize and path.exists():
        target = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        source = "local"
    else:
        target = defaults()
        source = "local" if initialize else "default"

    weights = core_weights(target)
    ledger = initial_ledger(target)
    if initialize:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
            json.dump(target, stream, indent=2)
            stream.write("\n")
    return dict(source=source, target_percent=target, core_percent=weights, ledger=ledger)


def settings():
    cfg = p.read(p.settings_path())
    groups = allocation()["target_percent"]
    keys = [
        ("core", "cash"),
        ("core", "gold"),
        ("stock", "US"),
        ("cash", "USD"),
        ("US", "VOO"),
        ("US", "QQQ"),
        ("CN", "563020"),
        ("CN", "159209"),
    ]
    values = [groups[g][k] for g, k in keys]
    if not all(int(v) == v for v in values):
        raise ValueError("季度研究要求组内参数是整数百分比，未更改你的目标")
    cfg["adopted"] = list(map(int, values))
    cfg.pop("confirmed", None)
    return cfg

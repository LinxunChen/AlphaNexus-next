"""Excel-shaped, core-only research inputs; never save the source workbook."""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from itertools import permutations
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET
from zipfile import ZipFile

if TYPE_CHECKING:
    from pathlib import Path

GROUPS = (
    ("核心股票／短债现金／商品", ("B50", "B52", "B54")),
    ("股票中的美股／A股", ("C50", "D50")),
    ("短债中的人民币／美元", ("C52", "D52")),
    ("美股中的标普／纳指／伯克希尔", ("O2", "O4", "O6")),
    ("A股中的红利低波／红利质量／A500", ("O8", "O9", "O10")),
)
DEFAULT_CELLS = dict(
    zip(
        [cell for _, cells in GROUPS for cell in cells],
        [0.43, 0.47, 0.10, 0.60, 0.40, 0.80, 0.20, 0.40, 0.35, 0.25, 0.42, 0.18, 0.40],
        strict=True,
    )
)
MAPPINGS = {
    "O2": "VOO",
    "O4": "QQQ（代理 QQQM）",
    "O6": "BRK-B",
    "O8": "563020",
    "O9": "159209（不包含 159545）",
    "O10": "159361",
    "B54": "518880（商品全部为黄金，不含资源行业）",
    "C52": "人民币短债现金，Shibor 3M 计息代理",
    "D52": "美元短债现金，SOFR 计息代理，不含 TLT",
}
EXPECTED_FORMULAS = {
    "N2": "A50*B50*C50",
    "N8": "A50*B50*D50",
    "N12": "A50*B52*C52",
    "N16": "A50*B52*D52",
    "N20": "A50*B54",
    "O20": "C54",
    "O22": "D54",
    "P2": "N2*O2",
    "P4": "N2*O4",
    "P6": "N2*O6",
    "P8": "N8*O8",
    "P9": "N8*O9",
    "P10": "N8*O10",
}
SEED = 20260831
NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def validate_cells(cells: dict[str, float]) -> None:
    if set(cells) != set(DEFAULT_CELLS):
        raise ValueError("核心配置参数单元格不完整")
    if any(not math.isfinite(v) or v < 0 or v > 1 for v in cells.values()):
        raise ValueError("参数必须是 0 至 1 的有限数值")
    for label, addresses in GROUPS:
        if not math.isclose(sum(cells[c] for c in addresses), 1, abs_tol=1e-9):
            raise ValueError(f"{label}合计不是 100%")
    if cells["B52"] < 0.30 - 1e-9:
        raise ValueError("核心短债目标低于 30%")


def has_whole_percentage_parameters(cells: dict[str, float]) -> bool:
    """Return whether every Excel-facing parameter is a whole percentage point.

    Research may replay earlier decimal settings as historical references, but
    a newly recommended configuration must be directly writable into the
    workbook without inventing a decimal precision requirement.
    """
    try:
        validate_cells(cells)
    except (TypeError, ValueError):
        return False
    return all(math.isclose(value * 100, round(value * 100), abs_tol=1e-9) for value in cells.values())


def usd_asset_weight(cells: dict[str, float]) -> float:
    """Return the core weight exposed to USD assets: US equities plus USD short bonds.

    Gold is deliberately excluded: the workbook holds it through the domestic
    gold ETF, while the stated household constraint is about US equities and
    USD fixed income.  This is a core-only measure; satellite holdings are
    outside the scope of this research input.
    """
    validate_cells(cells)
    return cells["B50"] * cells["C50"] + cells["B52"] * cells["D52"]


def allocation_from_cells(cells: dict[str, float]) -> dict[str, float]:
    validate_cells(cells)
    equity, cash = cells["B50"], cells["B52"]
    return {
        "VOO": equity * cells["C50"] * cells["O2"],
        "QQQ": equity * cells["C50"] * cells["O4"],
        "BRK-B": equity * cells["C50"] * cells["O6"],
        "563020": equity * cells["D50"] * cells["O8"],
        "159209": equity * cells["D50"] * cells["O9"],
        "159361": equity * cells["D50"] * cells["O10"],
        "518880": cells["B54"],
        "cash_cny": cash * cells["C52"],
        "cash_usd": cash * cells["D52"],
    }


def cells_from_formal_core_strategy(strategy: dict) -> dict[str, float]:
    """Translate the formal core strategy into the Excel-shaped research parameters.

    The formal strategy is the only baseline source for V9 and later studies.
    A workbook may still be frozen as an execution-facing reference, but it
    must never silently replace the research baseline merely because it was
    saved more recently.
    """
    components = strategy.get("components")
    cash_weights = strategy.get("cash_weights")
    if not isinstance(components, list) or not isinstance(cash_weights, dict):
        raise ValueError("正式核心策略缺少组件或现金权重")
    by_symbol: dict[str, float] = {}
    for component in components:
        if not isinstance(component, dict):
            raise ValueError("正式核心策略组件格式无效")
        symbol = component.get("symbol")
        weight = component.get("strategic_weight")
        if not isinstance(symbol, str) or not isinstance(weight, (int, float)):
            raise ValueError("正式核心策略组件缺少代码或目标权重")
        if symbol in by_symbol:
            raise ValueError(f"正式核心策略存在重复组件：{symbol}")
        by_symbol[symbol] = float(weight)
    required_symbols = {"VOO", "QQQ", "BRK-B", "563020", "159209", "159361", "518880"}
    if set(by_symbol) != required_symbols:
        raise ValueError("正式核心策略的组件集合已变化，需重新确认 Excel 参数映射")
    if set(cash_weights) != {"CNY", "USD"} or any(
        not isinstance(weight, (int, float)) for weight in cash_weights.values()
    ):
        raise ValueError("正式核心策略的现金币种集合已变化，需重新确认 Excel 参数映射")

    equity = sum(by_symbol[symbol] for symbol in ("VOO", "QQQ", "BRK-B", "563020", "159209", "159361"))
    cash = float(cash_weights["CNY"]) + float(cash_weights["USD"])
    gold = by_symbol["518880"]
    us_equity = sum(by_symbol[symbol] for symbol in ("VOO", "QQQ", "BRK-B"))
    cn_equity = sum(by_symbol[symbol] for symbol in ("563020", "159209", "159361"))
    if min(equity, cash, us_equity, cn_equity) <= 0:
        raise ValueError("正式核心策略存在无法转换为比例参数的零权重父组")
    cells = {
        "B50": equity,
        "B52": cash,
        "B54": gold,
        "C50": us_equity / equity,
        "D50": cn_equity / equity,
        "C52": float(cash_weights["CNY"]) / cash,
        "D52": float(cash_weights["USD"]) / cash,
        "O2": by_symbol["VOO"] / us_equity,
        "O4": by_symbol["QQQ"] / us_equity,
        "O6": by_symbol["BRK-B"] / us_equity,
        "O8": by_symbol["563020"] / cn_equity,
        "O9": by_symbol["159209"] / cn_equity,
        "O10": by_symbol["159361"] / cn_equity,
    }
    if not math.isclose(equity + cash + gold, 1.0, abs_tol=1e-9):
        raise ValueError("正式核心策略的组件和现金权重合计不是 100%")
    validate_cells(cells)
    return cells


def normalize_inactive(cells: dict[str, float], baseline: dict[str, float]) -> dict[str, float]:
    # Store exactly the precision shown in the Excel instruction table: 0.01 percentage point.
    result = {k: round(v, 4) for k, v in cells.items()}
    for _, addresses in GROUPS:
        result[addresses[-1]] = round(1 - sum(result[c] for c in addresses[:-1]), 4)
    if result["B50"] == 0:
        for cell in ("C50", "D50"):
            result[cell] = baseline[cell]
    for region, addresses in (("C50", GROUPS[3][1]), ("D50", GROUPS[4][1])):
        if result["B50"] * result[region] == 0:
            for cell in addresses:
                result[cell] = baseline[cell]
    validate_cells(result)
    return result


def read_workbook_parameters(path: Path, sheet: str) -> dict:
    """Read only the approved cells using OOXML, including formula checks."""
    raw = path.read_bytes()
    with ZipFile(path) as archive:
        book = ET.fromstring(archive.read("xl/workbook.xml"))
        relationship = {
            r.attrib["Id"]: r.attrib["Target"] for r in ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        }
        sheets = {s.attrib["name"]: s for s in book.findall("s:sheets/s:sheet", NS)}
        if sheet not in sheets:
            raise ValueError(f"找不到指定 sheet：{sheet}")
        node = sheets[sheet]
        rel = node.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]
        target = relationship[rel]
        target = target.lstrip("/") if target.startswith("/") else "xl/" + target
        nodes = {n.attrib["r"]: n for n in ET.fromstring(archive.read(target)).findall(".//s:sheetData/s:row/s:c", NS)}
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = ["".join(n.itertext()) for n in ET.fromstring(archive.read("xl/sharedStrings.xml"))]

        def value(address: str):
            node = nodes.get(address)
            if node is None:
                raise ValueError(f"缺少单元格 {address}")
            text = node.findtext("s:v", namespaces=NS)
            if node.get("t") == "s":
                return strings[int(text)]
            if node.get("t") == "inlineStr":
                return "".join(node.find("s:is", NS).itertext())
            if node.get("t") == "e" or text is None:
                raise ValueError(f"{address} 缺少已计算的有效数值")
            return float(text)

        cells = {}
        formulas = {}
        for address in DEFAULT_CELLS:
            formula = nodes[address].findtext("s:f", namespaces=NS)
            if formula is not None:
                if not re.fullmatch(r"[+\-]?(?:\d+(?:\.\d*)?|\.\d+)", formula.strip()):
                    raise ValueError(f"{address} 不再是独立参数或常数公式，需重新确认映射")
                if not math.isclose(float(formula), value(address), abs_tol=1e-10):
                    raise ValueError(f"{address} 的公式与缓存不一致")
            cells[address] = value(address)
        for address, expected in EXPECTED_FORMULAS.items():
            actual = nodes[address].findtext("s:f", namespaces=NS)
            if actual is None or actual.replace("$", "").replace(" ", "").upper() != expected:
                raise ValueError(f"{address} 公式已变化，停止沿用旧映射")
            formulas[address] = actual
        workbook_rebalance_label = str(value("H52"))
        fixed = {a: value(a) for a in ("A50", "C54", "D54", "O12", "O16", "O18")}
    if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(raw).digest():
        raise ValueError("工作簿读取期间发生变化")
    validate_cells(cells)
    return {
        "source": {"file_name": path.name, "sheet": sheet, "sha256": hashlib.sha256(raw).hexdigest()},
        "cells": cells,
        "formulas": formulas,
        "fixed_source_cells": fixed,
        "model_fixed_cells": {"C54": 1.0, "D54": 0.0, "O12": 1.0, "O16": 1.0, "O18": 0.0},
        "mappings": MAPPINGS,
        "parameter_hash": fingerprint(cells),
        # This is retained as workbook provenance only.  The formal strategy
        # controls the actual research baseline and its rebalancing policy.
        "workbook_rebalance_label": workbook_rebalance_label,
    }


def neighbours(cells: dict[str, float], baseline: dict[str, float], step: float = 0.01) -> list[dict]:
    found = {}
    for _, addresses in GROUPS:
        for donor, recipient in permutations(addresses, 2):
            if cells[donor] < step - 1e-9:
                continue
            proposed = dict(cells)
            proposed[donor] -= step
            proposed[recipient] += step
            try:
                proposed = normalize_inactive(proposed, baseline)
            except ValueError:
                continue
            if proposed != cells:
                found[fingerprint(proposed)] = proposed
    return list(found.values())


def integer_core_class_parameters(
    baseline: dict[str, float], *, cash_min: int = 30, cash_max: int = 55, gold_min: int = 0, gold_max: int = 30
) -> list[dict[str, float]]:
    """Enumerate Excel-friendly whole-percentage core asset-class targets.

    The four nested allocation groups deliberately remain at their imported
    values.  This lets a study answer the practical question of how to split
    core stock, short-bond cash, and gold without claiming that a decimal
    residue from a search has investment meaning.
    """
    validate_cells(baseline)
    if not (0 <= gold_min <= gold_max <= 100 and 30 <= cash_min <= cash_max <= 100):
        raise ValueError("整数大类网格边界无效")
    candidates: dict[str, dict[str, float]] = {}
    for cash in range(cash_min, cash_max + 1):
        for gold in range(gold_min, gold_max + 1):
            stock = 100 - cash - gold
            if stock < 0:
                continue
            proposed = normalize_inactive(
                {**baseline, "B50": stock / 100, "B52": cash / 100, "B54": gold / 100}, baseline
            )
            candidates[fingerprint(proposed)] = proposed
    return list(candidates.values())


def coarse_parameters(baseline: dict[str, float], count: int = 12_000, seed: int = SEED) -> list[dict]:
    """Uniform integer-simplex draws, with explicit cash strata and endpoints."""
    validate_cells(baseline)
    rng = random.Random(seed)
    found = {fingerprint(baseline): dict(baseline)}
    for cash in (0.30, 0.35, 0.40, 0.45, 0.47, 0.50, 0.55, 1.0):
        p = dict(baseline)
        risk = 1 - baseline["B52"]
        equity_share = baseline["B50"] / risk if risk > 1e-10 else 0.8
        p.update(B52=cash, B50=(1 - cash) * equity_share, B54=(1 - cash) * (1 - equity_share))
        p = normalize_inactive(p, baseline)
        found[fingerprint(p)] = p
    for _, addresses in GROUPS:
        for keep in addresses:
            p = {**baseline, **{c: float(c == keep) for c in addresses}}
            try:
                p = normalize_inactive(p, baseline)
            except ValueError:
                continue
            found[fingerprint(p)] = p
    for index in range(count):
        p = {}
        for group_index, (_, addresses) in enumerate(GROUPS):
            total = 14 if group_index == 0 else 20
            cuts = sorted(rng.sample(range(total + len(addresses) - 1), len(addresses) - 1))
            parts = [b - a - 1 for a, b in zip([-1, *cuts], [*cuts, total + len(addresses) - 1], strict=True)]
            p.update({c: n * 0.05 for c, n in zip(addresses, parts, strict=True)})
            if group_index == 0:
                p["B52"] += 0.30
        # Ensure repeated coverage of the exact 30% boundary.
        if index % 10 == 0:
            p["B50"] += p["B52"] - 0.30
            p["B52"] = 0.30
        p = normalize_inactive(p, baseline)
        found[fingerprint(p)] = p
    return list(found.values())

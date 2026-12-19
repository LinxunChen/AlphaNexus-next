"""Explicit pure-research dependency migration, without the old application."""
import ast
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def migrate(source: Path):
    target = ROOT / "research/static-allocation-v16"
    engine = target / "engine"
    modules, sources = set(), {}
    boundaries = {"alphanexus.config", "alphanexus.backtest.portfolio_research"}

    def visit(module):
        if module in modules or module in boundaries:
            return
        path = source / "src" / Path(*module.split(".")).with_suffix(".py")
        if not path.exists():
            return
        modules.add(module)
        raw = path.read_bytes()
        destination = engine / path.relative_to(source / "src")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        sources[str(path.relative_to(source))] = hashlib.sha256(raw).hexdigest()
        for node in ast.walk(ast.parse(raw)):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("alphanexus"):
                visit(node.module)

    for module in ["alphanexus.backtest.static_allocation_v16", "alphanexus.backtest.portfolio_research_audit", "alphanexus.backtest.portfolio_research_reassessment", "alphanexus.backtest.portfolio_research_temporal", "alphanexus.reporting.static_allocation_v16", "alphanexus.reporting.static_allocation_reader", "alphanexus.backtest.core.prices"]:
        visit(module)
    for relative in ["alphanexus/__init__.py", "alphanexus/backtest/__init__.py", "alphanexus/reporting/__init__.py"]:
        (engine / relative).write_text('"""Isolated static research package; no application initialization."""\n')
    (engine / "alphanexus/backtest/core/__init__.py").write_bytes((source / "src/alphanexus/backtest/core/__init__.py").read_bytes())
    # Preserve pure contract/snapshot functions verbatim; omit DB/providers and
    # unrelated dynamic strategies rather than importing the legacy runtime.
    original = source / "src/alphanexus/backtest/portfolio_research.py"
    raw = original.read_text()
    tree = ast.parse(raw)
    definitions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    selected = set()

    def require(name):
        if name in selected or name not in definitions:
            return
        selected.add(name)
        for node in ast.walk(definitions[name]):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                require(node.id)

    for name in ["load_research_spec", "validate_research_spec", "_load_input_snapshot", "_write_input_snapshot", "_filter_static_input_window", "_strategy_for_validated_spec", "_require_clean_adjustments"]:
        require(name)
    header = '''"""Pure legacy contract functions; canonical input is injected explicitly."""
from __future__ import annotations
import gzip, hashlib, io, itertools, json, os, sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
import pandas as pd
from alphanexus.backtest.portfolio_strategy import portfolio_config_hash
CONTRACT_VERSION = "portfolio-research-v1"
_MODES = frozenset({"static", "rule_dynamic"})
_CASH_KEYS = frozenset({"cash_cny", "cash_usd"})
'''
    text = header + "\n\n".join("\n".join(raw.splitlines()[min([n.lineno, *[d.lineno for d in n.decorator_list]])-1:n.end_lineno]) for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in selected)
    text += '''

def load_canonical_portfolio_inputs(*, db_path, config, strategy, require_scores):
    if require_scores:
        raise ValueError("Static research does not accept scores")
    from investment_assistant.static_snapshot import load_snapshot_input
    return load_snapshot_input(Path(db_path), config)
'''
    (engine / "alphanexus/backtest/portfolio_research.py").write_text(text)
    sources[str(original.relative_to(source))] = hashlib.sha256(raw.encode()).hexdigest()
    (engine / "alphanexus/config.py").write_text('''"""Read-only approved baseline; no secrets or environment mutation."""
import json
from pathlib import Path
PORTFOLIO_STRATEGIES_CONFIG_PATH = Path(__file__).resolve().parents[2] / "portfolio_strategies.json"
def load_json_config(path):
    if Path(path).resolve() != PORTFOLIO_STRATEGIES_CONFIG_PATH.resolve():
        raise ValueError("Only the approved research baseline can be loaded")
    return json.loads(PORTFOLIO_STRATEGIES_CONFIG_PATH.read_text())
''')
    reader = engine / "alphanexus/reporting/static_allocation_reader.py"
    adapted = reader.read_text().replace("def share_image(path, quant_cells, human_cells, *, core, date_label):", "def share_image(path, quant_cells, human_cells, *, core, date_label, sample_label='见本轮主报告', diagnostic=False):")
    adapted = adapted.replace('text(56, 34, "核心仓投资配置｜量化首选与人工校正", 42)', 'text(56, 34, "V16程序诊断｜非配置建议" if diagnostic else "核心仓投资配置｜量化首选与人工校正", 42)')
    adapted = adapted.replace('"样本：2019-12-20—2026-09-04。精确比例是研究参考；历史回撤不等于未来损失上限。"', 'f"样本：{sample_label}。精确比例是研究参考；历史回撤不等于未来损失上限。"')
    adapted = adapted.replace('date_label=date_label)', 'date_label=date_label, sample_label=result["sample"]["start"] + "—" + result["sample"]["end"])')
    adapted = adapted.replace('；{sample[\'valuation_days\']:,}个估值日，约6.7年。', '；{sample[\'valuation_days\']:,}个估值日。')
    adapted = adapted.replace('六年多的样本够不够？', '当前共同样本够不够？')
    reader.write_text(adapted)
    portfolio = engine / "alphanexus/backtest/portfolio_strategy.py"
    portfolio.write_text(portfolio.read_text().replace(
        'end = min(max(close_prices[symbol]) for symbol in physical_symbols)',
        '# Expired proxies must not cap the native-instrument sample.\n'
        '    end = min(max(close_prices[str(entries[-1]["symbol"])]) for entries in instrument_timeline.values())',
    ))
    (target / "portfolio_strategies.json").write_bytes((ROOT / "research/static-allocation/portfolio_strategies.json").read_bytes())
    preflight = source / "data/local-artifacts/research-artifacts/portfolio-research-v1/static-asset-allocation-research-v15-2026-09-11-r6"
    retained = ROOT / "data/local-artifacts/static-allocation-full/source/V15-preflight"
    entries = {}
    for path in [preflight / "result.json", *sorted((preflight / "candidate-review-cache").glob("*.json.gz"))]:
        destination = retained / path.relative_to(preflight)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and destination.read_bytes() != path.read_bytes():
            raise ValueError("preflight archive changed; use a new version")
        shutil.copyfile(path, destination)
        entries[str(destination.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    (target / "preflight-materials.json").write_text(json.dumps(entries, indent=2)+"\n")
    provenance = {"source_head": subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(), "source_files": sources, "contract_functions_extracted": sorted(selected), "adaptations": ["pure contract extraction and explicit snapshot loader", "approved config only, no application/secret loading", "reader sample labels use current result and diagnostic share images carry an explicit label", "sample end follows terminal native instruments rather than expired proxies; timeline price coverage remains mandatory"], "files": {str(p.relative_to(target)): hashlib.sha256(p.read_bytes()).hexdigest() for p in [*engine.rglob("*.py"), target / "portfolio_strategies.json"]}}
    (target / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n")
    print(json.dumps({"modules": len(modules), "pure_contract_definitions": len(selected)}))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    migrate(parser.parse_args().source.resolve())

"""Read-only approved baseline; no secrets or environment mutation."""
import json
from pathlib import Path
PORTFOLIO_STRATEGIES_CONFIG_PATH = Path(__file__).resolve().parents[2] / "portfolio_strategies.json"
def load_json_config(path):
    if Path(path).resolve() != PORTFOLIO_STRATEGIES_CONFIG_PATH.resolve():
        raise ValueError("Only the approved research baseline can be loaded")
    return json.loads(PORTFOLIO_STRATEGIES_CONFIG_PATH.read_text())

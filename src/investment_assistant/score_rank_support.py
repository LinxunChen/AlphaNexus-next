"""Active composed rule: preserve original meaning contract and version support separately."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'research/contracts'


def rules():
    active = json.loads((ROOT / 'score-checks-active.json').read_text())
    support = json.loads((ROOT / active['rank_support_contract']).read_text())
    if active.get('rank_support_revision', active['acceptance_revision']) != support['acceptance_revision']:
        raise ValueError('rank support revision differs from active rule')
    return support

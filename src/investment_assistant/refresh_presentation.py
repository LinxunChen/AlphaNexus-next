"""Small explicit source-refresh controls; no collection during rendering."""

import json
from html import escape

from .asset_catalog import DATASETS

REFRESHABLE = {'更新延迟', '最近检查失败', '最近检查中断'}


def refresh_keys(metrics: list[dict], asset: dict | None = None) -> list[str]:
    keys = []
    for metric in metrics:
        key = metric.get('key')
        if key in DATASETS:
            keys.append(key)
        elif asset and key in {'ma60', 'ma250', 'drawdown_history', 'drawdown_previous', 'rsi14'}:
            keys.append('price:' + asset['symbol'])
    return list(dict.fromkeys(keys))


def refresh_control(keys: list[str], label: str) -> str:
    if not keys:
        return ''
    encoded = escape(json.dumps(keys), quote=True)
    name = escape('立即更新 · 从数据源刷新' + label, quote=True)
    return f'''<button class="source-refresh" type="button" data-refresh-keys="{encoded}" aria-label="{name}" title="{name}">
<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M16 8a6 6 0 1 0 .1 4M16 3v5h-5"/></svg></button>'''

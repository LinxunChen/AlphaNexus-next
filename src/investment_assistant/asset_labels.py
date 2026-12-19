"""Readable asset identities at the presentation boundary."""

import re

from .asset_catalog import ASSETS


def asset_label(symbol):
    asset = next((item for item in ASSETS if item['symbol'] == symbol), None)
    return asset['name'] + '（' + symbol + '）' if asset else symbol


def name_assets(text):
    """Expand bare known codes, preserving already named identities and other IDs."""
    symbols = '|'.join(re.escape(item['symbol']) for item in ASSETS)
    return re.sub(r'(?<![A-Za-z0-9_（(])(' + symbols + r')(?![A-Za-z0-9_）)])',
                  lambda match: asset_label(match[0]), str(text or ''))

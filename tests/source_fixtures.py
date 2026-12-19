"""Synthetic values labelled with the method they simulate; never a gate bypass."""
import hashlib
import json

from investment_assistant import source_admission


def source_fields(binding):
    rules = json.loads(source_admission.CONTRACT_PATH.read_text())
    expected = rules['bindings'][binding]['expected']
    return {key: value for key, value in expected.items() if key in {'source', 'source_version', 'source_metric'}}


def save_checked_qqqm(path, target, observed_at):
    from investment_assistant.scoring import save_score

    price = source_fields('price/QQQM')
    snapshot = {'symbol': 'QQQM', 'kind': 'current_capture', 'series': {}, 'prices': [],
                'price_identity': {'symbol': 'QQQM', 'market': 'US', 'currency': 'USD', 'unit': 'USD/share'},
                'price_source': price['source'], 'price_source_version': price['source_version']}
    return save_score(path, {'symbol': 'QQQM', 'date': target, 'model_version': 'v1',
                             'model_definition_id': 'v1', 'record_kind': 'original'},
                      [{'id': 'one', 'subscore': 5, 'coefficient': 1}], snapshot,
                      observed_at, quality_checked=True)


def fred_evidence(key, rows):
    """Synthetic receipt over the exact test rows; no external-verification claim."""
    raw_sha = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return {'raw_sha256': raw_sha, 'source_receipt': {'series_id': key, 'raw_sha256': raw_sha},
            'source_missing_dates': [r['date'] for r in rows if r['value'] is None]}


def fred_gold_dashboard(monkeypatch):
    """Exercise the original H.10 contract even if an onshore source is enabled."""
    from investment_assistant.asset_catalog import CFETS_KEY, DATASETS
    monkeypatch.setitem(DATASETS['DEXCHUS'], 'assets', ['518850'])
    monkeypatch.setitem(DATASETS[CFETS_KEY], 'assets', [])
    monkeypatch.setitem(DATASETS['TIINGO_USDCNY_DAILY'], 'assets', [])

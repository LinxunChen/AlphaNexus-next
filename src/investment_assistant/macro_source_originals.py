"""Preserve FRED vintages and rejected Treasury comparisons as immutable source objects."""
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .artifact_store import ObjectStore
from .source_inputs import canonical_json, parse_fred_capture, validate_source_capture


def _store(root):
    return ObjectStore(Path(root) / 'macro-originals')


def put(root, raw):
    root = Path(root)
    root.mkdir(exist_ok=True, parents=True)
    with NamedTemporaryFile(dir=root) as stage:
        stage.write(raw)
        stage.flush()
        return _store(root).put(stage.name)


def save_fred(root, raw, receipt):
    validate_source_capture(raw, receipt, expected_sha=receipt['receipt_sha256'])
    transport = receipt.get('transport')
    original = transport['raw_response'].encode() if transport else raw
    ref = {k:receipt[k] for k in ('series_id','request_started_at','fetched_at','receipt_sha256')}
    ref['object'] = put(root, original)
    ref['interface'] = 'observations_api' if transport else 'fredgraph_csv'
    if transport:
        ref['primary_failure'] = transport['primary_failure']
        ref['network_route'] = transport.get('network_route')
    return ref


def read_fred(root, ref):
    original = _store(root).read(ref['object'])
    if ref['interface'] == 'fredgraph_csv':
        raw = original
        receipt = parse_fred_capture(raw, ref['series_id'], completed_at=ref['fetched_at'],
                                     request_started_at=ref['request_started_at'])
    elif ref['interface'] == 'observations_api':
        from .fred_api import api_receipt
        raw, receipt = api_receipt(original, ref['series_id'], started=datetime.fromisoformat(ref['request_started_at']),
                                   finished=datetime.fromisoformat(ref['fetched_at']), primary_error=ref['primary_failure'],
                                   network_route=ref.get('network_route'))
    else:
        raise ValueError('unsupported FRED original interface')
    return raw, validate_source_capture(raw, receipt, expected_sha=ref['receipt_sha256'])


def conflict(root, primary, fred, dates):
    ref = fred.get('fred_original')
    if not ref or ref['receipt_sha256'] != fred['source_receipt']['receipt_sha256']:
        raise ValueError('incomplete FRED original for Treasury conflict')
    read_fred(root, ref)
    # Keep the Treasury's approved JSON, annual CSVs and official file checksums.
    # No later change to the download cache can replace these source bytes.
    treasury = put(root, canonical_json(primary['treasury_receipt']))
    manifest = dict(version=1, series='DFII10', target=primary['treasury_target'], differences=dates,
                    treasury=treasury, fred=ref, treasury_collected_at=primary['collected_at'])
    return put(root, canonical_json(manifest))

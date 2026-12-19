"""Use the validated full DGS2 capture, retaining the original prefix and dated replay rules."""
import json
import uuid
from datetime import UTC, datetime

from .source_inputs import capture_fred_evidenced, collect_fred_capture
from .source_release import collect_fred_release


def capture(bundle,captures,target,*,collector=None):
    directory=captures/str(uuid.uuid4())
    directory.mkdir(parents=True,exist_ok=False)
    prefix=json.loads((bundle/'prefixes/DGS2.receipt.json').read_text())
    old={r['observation_date']:r['value'] for r in prefix['observations'] if r['observation_date']<=target and r['value'] is not None}
    raw,receipt=capture_fred_evidenced('DGS2',directory/'failures',collector=collector or collect_fred_capture)
    (directory/'DGS2.csv').write_bytes(raw)
    (directory/'DGS2.receipt.json').write_text(json.dumps(receipt,allow_nan=False)+'\n')
    fresh={r['observation_date']:r['value'] for r in receipt['observations'] if r['observation_date']<=target and r['value'] is not None}
    if not old or not fresh or old.keys()-fresh.keys() or (
            target < '2026-12-14' and any(old[d]!=fresh[d] for d in old.keys()&fresh.keys())):
        raise ValueError('DGS2 frozen prefix changed or unavailable; preserve capture and require separate review')
    cutoff=max(old)
    values=fresh if target >= '2026-12-14' else {**old,**{d:v for d,v in fresh.items() if d>cutoff}}
    item=dict(object='DGS2',unit='percent',source='fred',source_version=receipt['receipt_version'],
        collected_at=receipt['fetched_at'],source_available_at=None,
        vintage='actual current capture plus immutable RD prefix; historical PIT unverified',
        historical_prefix_manifest=str(bundle/'manifest.json'),prefix_cutoff=cutoff,release_evidence=collect_fred_release('DGS2'),
        observations=[dict(date=d,value=values[d],source_available_at=None) for d in sorted(values)])
    if target >= '2026-12-14':
        item.update(vintage='latest validated DGS2 capture; immutable original retained',
                    revised_dates=sorted(d for d, v in old.items() if fresh[d] != v))
    if 'transport' in receipt:
        item['source_capture']=receipt
    return dict(kind='current_capture',requested_target=target,series={'DGS2':item},captured_at=datetime.now(UTC).isoformat())

"""Current official macro captures with an immutable, explicitly checked prefix."""
import json
import uuid
from datetime import UTC, datetime

from .source_inputs import capture_fred_evidenced, collect_fred_capture
from .source_release import collect_fred_release

SERIES = ("DGS1MO", "DGS2", "DGS5", "T10YIE")


def capture(bundle, captures, target, *, collector=None):
    collector = collector or collect_fred_capture
    directory = captures / str(uuid.uuid4())
    directory.mkdir(parents=True, exist_ok=False)
    result = {}
    for key in SERIES:
        prefix = json.loads((bundle/"prefixes"/(key+".receipt.json")).read_text())
        old = {r["observation_date"]: r["value"] for r in prefix["observations"]
               if r["observation_date"] <= target and r["value"] is not None}
        raw, receipt = capture_fred_evidenced(key, directory / "failures", collector=collector)
        (directory/(key+".csv")).write_bytes(raw)
        (directory/(key+".receipt.json")).write_text(json.dumps(receipt, allow_nan=False)+"\n")
        fresh = {r["observation_date"]: r["value"] for r in receipt["observations"]
                 if r["observation_date"] <= target and r["value"] is not None}
        changed = [d for d in old.keys() & fresh.keys() if abs(old[d]-fresh[d]) > 1e-10]
        if changed or old.keys()-fresh.keys():
            raise ValueError(key+": fixed macro prefix revision requires separate review")
        if not fresh or not old:
            raise ValueError(key+": actual current capture and frozen prefix required")
        cutoff = max(old)
        values = {**old, **{d: v for d, v in fresh.items() if d > cutoff}}
        result[key] = {
            "object": key, "unit": "percent", "source": "fred",
            "source_version": receipt["receipt_version"],
            "collected_at": receipt["fetched_at"], "source_available_at": None,
            "vintage": "actual capture plus immutable synthesis prefix; historical PIT unverified",
            "historical_prefix_manifest": str(bundle/"manifest.json"),
            "prefix_cutoff": cutoff, "release_evidence": collect_fred_release(key),
            "observations": [{"date": d, "value": values[d], "source_available_at": None}
                             for d in sorted(values)],
        }
        if "transport" in receipt:
            result[key]["source_capture"] = receipt
    return {"kind": "current_capture", "requested_target": target, "series": result,
            "captured_at": datetime.now(UTC).isoformat()}

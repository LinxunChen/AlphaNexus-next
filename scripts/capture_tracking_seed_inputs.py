"""Prepare receipt-backed offline inputs for a QQQM R006 historical reconstruction."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from investment_assistant.research_captures import DEFAULT_CAPTURES, FRED_SERIES, RESEARCH_START, price_capture, retain_valuation, valuation_paths
from investment_assistant.source_inputs import validate_source_capture
from investment_assistant.storage import connection, latest
from investment_assistant.tiingo_prices import persist


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/runtime.sqlite"))
    parser.add_argument("--boundary", help="historical session; defaults to the latest published session")
    parser.add_argument("--prefix", type=Path, default=DEFAULT_CAPTURES)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    boundary = args.boundary
    if boundary is None:
        with connection(args.db, readonly=True) as conn:
            boundary = latest(conn)["rows"][-1]["date"]
    for name in FRED_SERIES:
        receipt = (args.prefix / (name + ".receipt.json")).read_bytes()
        parsed = json.loads(receipt)
        raw = (args.prefix / (name + ".csv")).read_bytes()
        validate_source_capture(raw, parsed, expected_sha=parsed["receipt_sha256"])
        if parsed["series_id"] != name:
            raise ValueError(f"wrong FRED receipt for {name}")
        persist(args.output / (name + ".csv"), raw)
        persist(args.output / (name + ".receipt.json"), receipt)
    for valuation in valuation_paths(args.prefix):
        retain_valuation(args.output, valuation.read_bytes())
    for symbol, start in RESEARCH_START.items():
        capture = price_capture(symbol, start, boundary, offline=True)
        persist(args.output / (symbol + ".json"), json.dumps(capture, allow_nan=False).encode())
        print(symbol, len(capture["rows"]), boundary, capture["source_receipt"]["prices"]["raw_sha256"])


if __name__ == "__main__":
    main()

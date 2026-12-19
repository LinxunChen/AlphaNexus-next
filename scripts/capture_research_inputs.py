"""Prepare Tiingo research bars and verified nonprice inputs for offline backtests."""
import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from investment_assistant.market_clock import timing
from investment_assistant.research_captures import DEFAULT_CAPTURES, FRED_SERIES, RESEARCH_START, price_capture, retain_valuation, valuation_paths
from investment_assistant.source_inputs import collect_fred_capture, validate_source_capture
from investment_assistant.tiingo_prices import persist


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_CAPTURES)
    parser.add_argument("--end", default=timing(datetime.now(UTC))["expected_session"])
    parser.add_argument("--offline", action="store_true", help="read only verified locally retained sources")
    parser.add_argument("--fred-inputs", type=Path, default=DEFAULT_CAPTURES,
                        help="offline FRED CSVs and source receipts")
    parser.add_argument("--secrets-file", type=Path, help="existing runtime credentials for the .NDX valuation interface")
    args = parser.parse_args()
    for path in valuation_paths(args.fred_inputs):
        retain_valuation(args.output, path.read_bytes())
    if not args.offline:
        from investment_assistant.model_sources import collect_valuation
        token = json.loads(args.secrets_file.read_bytes())["api_keys"]["lixinger_api_token"] if args.secrets_file else None
        valuation = collect_valuation(args.end, token)
        retain_valuation(args.output, json.dumps(valuation, allow_nan=False).encode())
    for symbol, start in RESEARCH_START.items():
        payload = price_capture(symbol, start, args.end, offline=args.offline)
        persist(args.output / (symbol + ".json"), json.dumps(payload, allow_nan=False).encode())
        print(symbol, len(payload["rows"]), payload["rows"][0]["date"], payload["rows"][-1]["date"])
    for name in FRED_SERIES:
        if args.offline:
            raw = (args.fred_inputs / (name + ".csv")).read_bytes()
            receipt = json.loads((args.fred_inputs / (name + ".receipt.json")).read_bytes())
        else:
            raw, receipt = collect_fred_capture(name)
        validate_source_capture(raw, receipt, expected_sha=receipt["receipt_sha256"])
        if receipt["series_id"] != name:
            raise ValueError("unexpected FRED series")
        persist(args.output / (name + ".csv"), raw)
        persist(args.output / (name + ".receipt.json"), json.dumps(receipt, allow_nan=False).encode())
        print(name, len(receipt["observations"]), receipt["observations"][-1]["observation_date"])


if __name__ == "__main__":
    main()

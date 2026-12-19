"""Recalculate all six active ledgers and verify the tracking cards, exiting nonzero on failure."""
import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from investment_assistant.tracking_metric_audit import release_acceptance, rendered, served_pages

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--url', help='Read actual served pages at this product URL')
    args = parser.parse_args()
    result = release_acceptance(args.db, datetime.now(UTC), page=served_pages(args.url) if args.url else rendered)
    print(json.dumps(result, ensure_ascii=False, indent=2))

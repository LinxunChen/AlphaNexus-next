"""Prepare/apply a separately labelled reconstruction of a missing historical score."""
import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from investment_assistant.daily_scoring import load_admission
from investment_assistant.score_reconstruction import build, install
from investment_assistant.storage import connection
from investment_assistant.tracking import public_tracking, read_tracking


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=ROOT/'data/runtime.sqlite')
    parser.add_argument('--bundle', type=Path, help='QQQM admission bundle (BRK-B uses its database activation)')
    parser.add_argument('--date', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    now = datetime.now(UTC)
    with connection(args.db, readonly=True) as conn:
        tracking = public_tracking(read_tracking(conn), now)
        if tracking.get('symbol') == 'BRK-B':
            if args.bundle:
                parser.error('BRK-B reconstruction uses its active database and does not take --bundle')
            from investment_assistant.x0599_runtime import activation_valid
            admission = activation_valid(conn)
        elif args.bundle:
            admission = load_admission(args.bundle/'admission.json')
        else:
            parser.error('QQQM reconstruction requires --bundle')
        if any(admission[k] != tracking[k] for k in ('symbol', 'model_version', 'model_definition_id')):
            raise ValueError('active model and admitted bundle differ')
        plan = build(conn, tracking, args.date, now)
    result = {'status':'prepared','plan':plan}
    if args.apply:
        with connection(args.db) as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = public_tracking(read_tracking(conn), now)
            if current['tracking_id'] != tracking['tracking_id']:
                raise ValueError('active tracking changed before reconstruction install')
            result.update(status='installed', id=install(conn, current, plan, now))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    print(json.dumps({k:v for k,v in result.items() if k!='plan'},ensure_ascii=False))


if __name__ == '__main__':
    main()

"""Capture Futu historical evidence in isolation and compare it with the current saved US prices."""
import argparse
import json
import sqlite3
import sys
import time
from itertools import pairwise
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from investment_assistant.futu_us_prices import CODES, capture_actions, capture_daily, capture_identity
from investment_assistant.market_clock import sessions
from investment_assistant.source_errors import SourceReadError


def saved_rows(db, symbol):
    sql = ('SELECT payload FROM publications ORDER BY id DESC LIMIT 1' if symbol == 'QQQM' else
           "SELECT payload FROM dashboard_publications WHERE key='price:BRK-B' ORDER BY id DESC LIMIT 1")
    with sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True) as conn:
        record = conn.execute(sql).fetchone()
    if record is None:
        return {}
    publication = json.loads(record[0])
    if publication.get('symbol') != symbol or publication.get('source') != 'yfinance':
        raise ValueError('Saved price reference has a different symbol or source')
    return {row['date']: row for row in publication['rows']}


def compare(rows, baseline, field):
    observed = {bar['date']: bar['close'] for bar in rows}
    dates = sorted(day for day in observed.keys() & baseline.keys() if field in baseline[day])
    if not dates:
        return {'matched_sessions': 0}
    differences = [(abs(observed[d]-baseline[d][field]), d) for d in dates]
    # Compare consecutive trading sessions only. Do not jump over a missing baseline row.
    adjacent = set(pairwise(observed))
    returns = [(abs(observed[d]/observed[p] - baseline[d][field]/baseline[p][field])*10000, d)
               for p, d in pairwise(dates) if (p, d) in adjacent]
    worst, on = max(differences)
    return {'matched_sessions': len(dates), 'first': dates[0], 'last': dates[-1],
            'max_absolute_close_difference_usd': worst, 'worst_close_date': on,
            'same_published_cent': sum(round(observed[d], 2)==round(baseline[d][field], 2) for d in dates),
            'max_daily_return_difference_bp': max(returns)[0] if returns else None,
            'worst_return_date': max(returns)[1] if returns else None}


def run(args):
    if args.out.exists():
        raise ValueError('Output directory must be new for each collection')
    dates = sessions(args.start, args.end)
    if not dates:
        raise ValueError('No exchange sessions requested')
    modes = ['none', 'forward'] if args.adjusted else ['none']
    pages = [dates[i:i+370] for i in range(0, len(dates), 370)]
    if 1+len(modes)*len(pages)+int(args.adjusted)>80:
        raise ValueError('Requested evidence exceeds the 80-call review budget')
    baseline = saved_rows(args.db, args.symbol)
    args.out.mkdir(parents=True)
    summary = {'symbol': args.symbol, 'start': args.start, 'end': args.end, 'call_count': 0,
               'status': 'review_incomplete', 'display_admitted': False, 'model_admitted': False,
               'account_admitted': False, 'series': {}, 'reference': 'stored Yahoo current vintage'}
    def capture(filename, function, *a, **kw):
        if summary['call_count']:
            time.sleep(1)
        summary['call_count'] += 1
        record = function(*a, **kw, evidence_dir=args.out / "raw")
        with (args.out/filename).open('x') as output:
            json.dump(record, output, ensure_ascii=False, allow_nan=False)
        return record

    try:
        identity = capture('identity.json', capture_identity, args.symbol)
        summary['security_identity'] = identity['identity']
        for mode in modes:
            rows = []
            for page in pages:
                receipt = capture(f'{mode}-{page[0]}-{page[-1]}.json', capture_daily,
                                  args.symbol, page[0], page[-1], adjustment=mode)
                rows.extend(receipt['rows'])
            summary['series'][mode] = compare(rows, baseline, 'close' if mode=='none' else 'adj_close')
            summary['series'][mode]['last_bar'] = rows[-1]
        if args.adjusted:
            receipt = capture('actions.json', capture_actions, args.symbol)
            expected = {d for d in dates if any(baseline.get(d, {}).get(k) for k in ('dividend', 'split'))}
            observed = {r['ex_div_date'] for r in receipt['events'] if args.start<=r['ex_div_date']<=args.end}
            summary['events'] = {'futu_count': len(observed), 'yahoo_count': len(expected),
                                 'absent_from_futu': sorted(expected-observed),
                                 'absent_from_yahoo': sorted(observed-expected)}
        summary['status'] = 'captured_for_review'
    except SourceReadError as exc:
        summary['failure'] = exc.evidence
    except (OSError, ValueError, TypeError, KeyError) as exc:
        summary['failure'] = {'type': type(exc).__name__,
                              'reason': str(exc) if type(exc) is ValueError and str(exc).startswith('Futu ') else None}
    finally:
        (args.out/'review.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False)+'\n')
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary['status']=='captured_for_review' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--symbol', choices=tuple(CODES), required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--adjusted', action='store_true',
                        help='Also collect forward-adjusted bars and dividend-inclusive corporate actions.')
    sys.exit(run(parser.parse_args()))

"""Read the first ten CN sessions of dividend-quality source and brief evidence."""

import argparse
import json
import sys
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from investment_assistant.cn_index_shadow import PILOT_END as SHADOW_END  # noqa: E402
from investment_assistant.cn_index_shadow import PILOT_START as SHADOW_COMMISSIONED
from investment_assistant.cn_index_shadow import read_day as shadow_on  # noqa: E402
from investment_assistant.cn_index_shadow import summarize as shadow_summary  # noqa: E402
from investment_assistant.dividend_brief_schedule import index_close_brief_cutoff  # noqa: E402
from investment_assistant.dividend_index import DividendIndex  # noqa: E402
from investment_assistant.dividend_quality_model import SYMBOL, VERSION  # noqa: E402
from investment_assistant.market_clock import calendar, sessions  # noqa: E402
from investment_assistant.notification_store import model_routes, state, state_path  # noqa: E402
from investment_assistant.pipeline import digest  # noqa: E402
from investment_assistant.score_admission import score_eligible  # noqa: E402
from investment_assistant.storage import connection  # noqa: E402
from investment_assistant.web_read_cache import projected_reads  # noqa: E402

TZ = ZoneInfo('Asia/Shanghai')
SCORE_CUTOFFS = {'18:00': time(18), '18:30': time(18, 30), '19:30': time(19, 30)}
FIRST_FULL_DUAL_SOURCE_SESSION = '2026-11-24'


def local(stamp):
    if stamp is None:
        return None
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError('取证时间缺少时区')
    return value.astimezone(TZ).isoformat()


def read_captures(primary, days, as_of):
    # Only normal model/inspector captures. Never use research or a file mtime.
    series = {day: {name: [] for name in ('lixinger', 'csindex')} for day in days}
    errors = {day: {name: [] for name in ('lixinger', 'csindex')} for day in days}
    ignored_after = as_of.astimezone(TZ).isoformat()
    for folder in (VERSION + '-inputs', VERSION + '-quality-inputs'):
        for path in (primary.parent / folder).glob('macro-*.json'):
            capture = json.loads(path.read_bytes())
            if capture['target'] < days[0]:
                continue
            if path.stem != 'macro-' + digest(capture):
                raise ValueError(f'原始来源留样校验失败：{path.name}')
            stamp = local(capture.get('index_collected_at') or capture['collected_at'])
            if stamp <= ignored_after and 'index' in capture:
                rows = {r['date'][:10]: r.get('r_cp') for r in capture['index'] if r.get('stockCode') == '932315'}
                for day in days:
                    if day <= capture['target'] and day >= capture['parameters']['startDate']:
                        if capture.get('index_failure'):
                            errors[day]['lixinger'].append(stamp)
                        else:
                            series[day]['lixinger'].append((stamp, rows.get(day), path.name))
            official = capture.get('official_index') or {}
            queries = [official]
            queries.extend(official[k] for k in ('single_day', 'previous_session') if k in official)
            for query in queries:
                stamp = local(query.get('collected_at'))
                if not stamp or stamp > ignored_after or query.get('index_code') != DividendIndex.code:
                    continue
                included = [day for day in days if query['start'] <= day <= query['target']]
                try:
                    if query.get('failure'):
                        raise ValueError('中证请求未取得响应')
                    # Read each wire reply at its own actual delivery time.
                    rows = DividendIndex._rows(query, sessions(query['start'], query['target'], 'CN'))
                except (ValueError, KeyError, TypeError):
                    for day in included:
                        errors[day]['csindex'].append(stamp)
                    continue
                for day in included:
                    series[day]['csindex'].append((stamp, rows.get(day), path.name))
    result = {}
    for day, sources in series.items():
        result[day] = {}
        for name, observations in sources.items():
            first = min((r for r in observations if DividendIndex.number(r[1])), key=lambda r: r[0], default=None)
            missing = max(
                (r for r in observations if not DividendIndex.number(r[1]) and (not first or r[0] < first[0])),
                key=lambda r: r[0],
                default=None,
            )
            result[day][name] = {
                'first_valid_at': first[0] if first else None,
                'value': first[1] if first else None,
                'evidence': first[2] if first else None,
                'last_failed_request_at': max(errors[day][name], default=None),
                'last_missing_before_first': missing[0] if missing else None,
            }
    return result


def read_sends(primary, days, as_of):
    sends = {day: [] for day in days}
    cn_briefs = {day: {} for day in days}
    if not state_path(primary).exists():
        return sends, cn_briefs
    with state(primary, readonly=True) as conn:
        for row in conn.execute(
            """SELECT id,status,attempts,receipt,payload FROM messages WHERE day>=?
              AND day<=? AND attempts>0 ORDER BY rowid""",
            (days[0], as_of.astimezone(TZ).date().isoformat()),
        ):
            receipt = json.loads(row['receipt'] or '{}')
            payload = json.loads(row['payload'])
            stamp = receipt.get('checked_at') or payload.get('score_brief_as_of')
            if not stamp or datetime.fromisoformat(stamp) > as_of:
                continue
            proof = {
                'message': row['id'],
                'transport': row['status'],
                'send_attempts': row['attempts'],
                'claim_at': local(payload.get('score_brief_as_of')),
                'service_checked_at': local(receipt.get('checked_at')),
                'channel_status': receipt.get('channel_status', 'unknown'),
                'human_receipt': receipt.get('human_receipt', 'unverified'),
            }
            for batch in payload.get('batches', []):
                # A regular message counts even when the frozen asset roster omitted 159209.
                if batch['market'] == 'CN' and batch['session'] in cn_briefs:
                    cn_briefs[batch['session']][row['id']] = proof
                regular = batch.get('evidence', {}).get('scores', []) if batch['market'] == 'CN' else []
                for kind, scores in [('brief', regular), ('supplement', batch.get('late_scores', []))]:
                    for score in scores:
                        day = score.get('target') or batch['session']
                        if (
                            day not in sends
                            or score.get('symbol') != SYMBOL
                            or score.get('score_kind', 'research') != 'research'
                            or (kind == 'brief' and day != batch['session'])
                        ):
                            continue
                        sends[day].append(
                            {
                                'kind': kind,
                                **proof,
                                'score_status': score.get('status'),
                                'score': score.get('score'),
                                'record_id': score.get('record_id'),
                            }
                        )
    return sends, cn_briefs


def review(primary, start, as_of):
    if as_of.tzinfo is None:
        raise ValueError('--as-of 必须带时区')
    cal = calendar('CN')
    if not cal.is_session(start):
        raise ValueError('--start 必须是 A 股交易日')
    session = cal.date_to_session(start)
    days = [session.date().isoformat()]
    for _ in range(9):
        session = cal.next_session(session)
        days.append(session.date().isoformat())
    model = model_routes(primary).get(SYMBOL)
    if model is None:
        raise ValueError('未登记红利质量评分库')
    captures = read_captures(primary, days, as_of)
    sends, cn_briefs = read_sends(primary, days, as_of)
    # The K-line source trial has its own fixed ten full sessions. Starting a
    # different brief report must neither remove a day nor add a missed sample.
    shadow_days = sessions(SHADOW_COMMISSIONED, SHADOW_END, 'CN')[1:]
    shadows = {d: shadow_on(primary.parent, d, as_of) for d in sorted(set(days) | set(shadow_days))}
    results = []
    as_of = as_of.astimezone(UTC)
    with projected_reads(primary, model), connection(model, readonly=True) as conn:
        for day in days:
            rows = conn.execute(
                """SELECT id,observed_at,payload FROM score_records WHERE date=? AND symbol=?
                AND model_version=? AND record_kind='original' AND observed_at<=? ORDER BY observed_at""",
                (day, SYMBOL, VERSION, as_of.isoformat()),
            ).fetchall()
            record = json.loads(rows[0]['payload']) if rows else None
            rid = rows[0]['id'] if rows else None
            admission = conn.execute(
                """SELECT min(checked_at) FROM score_admissions WHERE record_id=?
                  AND target=? AND json_extract(payload,'$.status')='passed' AND checked_at<=?""",
                (rid, day, as_of.isoformat()),
            ).fetchone()[0]
            complete = conn.execute(
                """SELECT min(attempted_at) FROM score_attempts WHERE target=? AND status='complete'
                AND json_extract(payload,'$.record_id')=? AND attempted_at<=?""",
                (day, rid, as_of.isoformat()),
            ).fetchone()[0]
            runs, first_started = conn.execute(
                """SELECT count(*),min(started_at) FROM runs WHERE target=? AND mode IN (?,?) AND started_at<=?""",
                (day, VERSION + '-scheduled', VERSION + '-manual', as_of.isoformat()),
            ).fetchone()
            briefs = list(cn_briefs[day].values())
            policy_cutoff = index_close_brief_cutoff(day)
            deadline = policy_cutoff.strftime('%H:%M')
            accepted = [b for b in briefs if b['transport'] == 'accepted' and b['service_checked_at']]
            current = [
                s['service_checked_at']
                for s in sends[day]
                if s['kind'] == 'brief'
                and s['transport'] == 'accepted'
                and s['service_checked_at']
                and s['score_status'] == 'current'
                and s['score'] is not None
            ]
            row = {
                'session': day,
                'policy_cutoff': deadline if day >= FIRST_FULL_DUAL_SOURCE_SESSION else None,
                'model_runs': runs,
                'first_run_at': local(first_started),
                'sources': captures[day],
                'total_return_kline_shadow': shadows[day],
                'original_observed_at': local(rows[0]['observed_at']) if rows else None,
                'passed_at': local(admission),
                'completion_at': local(complete),
                'delivery': sends[day],
                'regular_cn_briefs': briefs,
                'accepted_cn_briefs': sum(m['transport'] == 'accepted' for m in briefs),
                'ambiguous_cn_briefs': sum(m['transport'] == 'ambiguous' for m in briefs),
                'first_accepted_regular_with_current_at': min(current, default=None),
                'accepted_regular_without_current': bool(accepted) and not current,
                'run_complete_by_cutoff': {},
            }
            for label, tm in SCORE_CUTOFFS.items():
                cutoff = datetime.combine(date.fromisoformat(day), tm, tzinfo=TZ).astimezone(UTC)
                # Read the original and its dated admission as the brief does. Keep the
                # later run-completion timestamp distinct from the frozen message fact.
                row[label] = (
                    None
                    if as_of < cutoff
                    else bool(
                        record
                        and admission
                        and max(datetime.fromisoformat(admission), datetime.fromisoformat(rows[0]['observed_at']))
                        <= cutoff
                        and score_eligible(conn, record, now=cutoff)
                    )
                )
                row['run_complete_by_cutoff'][label] = (
                    None if as_of < cutoff else bool(complete and datetime.fromisoformat(complete) <= cutoff)
                )
            if row['18:00'] is None:
                row['state'] = 'before_window'
            elif row[deadline] is None:
                row['state'] = 'window_open'
            else:
                row['state'] = (
                    'window_elapsed'
                    if first_started and datetime.fromisoformat(first_started) <= policy_cutoff
                    else 'no_run'
                )
            results.append(row)
    coverage = {}
    for label in SCORE_CUTOFFS:
        elapsed = [r[label] for r in results if r[label] is not None]
        coverage[label] = {
            'current': sum(elapsed),
            'elapsed_sessions': len(elapsed),
            'fraction': sum(elapsed) / len(elapsed) if elapsed else None,
        }
    policy_coverage = {}
    for label in ('18:30', '19:30'):
        cohort = [r for r in results if r['policy_cutoff'] == label and r[label] is not None]
        with_score = sum(bool(r['first_accepted_regular_with_current_at']) for r in cohort)
        without_score = sum(r['accepted_regular_without_current'] for r in cohort)
        policy_coverage[label] = {
            'elapsed_sessions': len(cohort),
            'original_eligible_by_cutoff': sum(r[label] for r in cohort),
            'accepted_regular_with_current_as_of': with_score,
            'accepted_regular_without_current_as_of': without_score,
            'no_confirmed_regular_acceptance_as_of': len(cohort) - with_score - without_score,
        }
    return {
        'symbol': SYMBOL,
        'as_of': local(as_of.isoformat()),
        'as_of_is_trading_day': cal.is_session(as_of.astimezone(TZ).date().isoformat()),
        'pilot_sessions': len(days),
        'coverage': coverage,
        'policy_coverage': policy_coverage,
        'total_return_kline_shadow_sessions': shadow_days,
        'total_return_kline_shadow_coverage': shadow_summary(
            [{'total_return_kline_shadow': shadows[d]} for d in shadow_days]
        ),
        'days': results,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=Path(__file__).resolve().parents[1] / 'data/runtime.sqlite')
    parser.add_argument('--start', required=True, help='First pilot CN trading date (YYYY-MM-DD)')
    parser.add_argument('--as-of', type=datetime.fromisoformat, help='ISO timestamp with time zone')
    args = parser.parse_args()
    print(json.dumps(review(args.db, args.start, args.as_of or datetime.now(UTC)), ensure_ascii=False, indent=2))

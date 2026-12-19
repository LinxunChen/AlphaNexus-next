"""Independent obligations for market briefs, including sessions with no writer."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .dividend_brief_schedule import index_close_brief_cutoff
from .market_clock import sessions
from .market_notifications import US_CATCHUP_FIRST_SESSION, session_brief_time
from .pipeline import digest

BEIJING = ZoneInfo('Asia/Shanghai')


def _visible_scores(text, packet):
    from .notification_presentation import visible_text
    from .score_brief import _score_amount

    scores = packet.get('scores', [])
    if not scores or packet.get('roster_known') is False:
        return False
    symbols = {s['symbol'] for s in [*scores, *packet.get('ai_scores', [])]}
    if any(symbol not in text for symbol in symbols):
        return False
    for name, label in [('scores', '量化评分'), ('ai_scores', 'AI评分')]:
        for score in packet.get(name, []):
            start = text.index(score['symbol'])
            stop = min((text.index(s) for s in symbols if text.index(s) > start), default=len(text))
            section = text[start:stop]
            if score.get('status') == 'current':
                value = visible_text(_score_amount(score, ai=name=='ai_scores')).split(' 分')[0]
                legacy_zero = (value == '不足 0.01' and '｜' in section and label+' 0.00 分' in section
                               and isinstance(score.get('target'), str) and '2000-01-01' <= score['target'] < '2026-12-10')
                if label + ' ' + value + ' 分' not in section and not legacy_zero:
                    return False
            elif 'status' in score and label not in section:
                return False
    return True


def obligations(conn, start, cutoff, messages, waits):
    policy = conn.execute('SELECT activated_at FROM policy WHERE id=1').fetchone()
    if not policy:
        return []
    first = max(start, datetime.fromisoformat(policy[0])).astimezone(BEIJING)
    last = cutoff.astimezone(BEIJING)
    if first > last:
        return []
    rows = []
    for market in ('US', 'CN'):
        for day in sessions((first.date() - timedelta(days=1)).isoformat(), last.date().isoformat(), market):
            due = session_brief_time(market, day)
            if not first <= due <= last:
                continue
            limit = (index_close_brief_cutoff(day) if market == 'CN' else
                     due + timedelta(minutes=30 if day >= US_CATCHUP_FIRST_SESSION else 0))
            held = next((until for m, at, until in waits if (m, at) == (market, due)), None)
            key = digest(['market-batch-v1', market, day])
            batch = conn.execute('SELECT phase FROM batches WHERE id=? AND market=? AND session=?',
                                 (key, market, day)).fetchone()
            matches = [(m, b) for m in messages if m['payload'].get('kind', 'daily') == 'daily'
                       for b in m['payload'].get('batches', ())
                       if (b.get('market'), b.get('session')) == (market, day)]
            sent = [(m, b) for m, b in matches if m['status'] in ('accepted', 'ambiguous', 'sending')]
            deadline = min(held, limit) if held else limit
            verdict = 'checked'
            if len(sent) > 1:
                verdict = 'duplicate'
            elif not batch:
                verdict = 'missing_batch'
            elif not sent:
                verdict = ('failed' if any(m['status'] == 'failed' for m, _ in matches)
                           else 'waiting' if last < deadline else 'missing_message')
            else:
                m, b = sent[0]
                if b.get('id') != key or batch[0] != 'sent':
                    verdict = 'batch_mismatch'
                elif day not in m['text'] or not _visible_scores(m['text'], b.get('evidence', {})):
                    verdict = 'body_missing'
                elif m['delivery']['acceptance'] != 'accepted' or m['delivery']['channel_status'] == 'failed':
                    verdict = 'delivery_unverified'
                elif not due <= m['at'] <= deadline + timedelta(minutes=1):
                    verdict = 'outside_window'
            rows.append(dict(market=market, session=day, batch_id=key, state=verdict,
                             scheduled_at=due.isoformat(), deadline=deadline.isoformat(),
                             message_ids=[m['id'] for m, _ in matches],
                             sent_at=[m['at'].isoformat() for m, _ in sent]))
    return rows


def archived_gap(primary, db, symbol, target, score, at):
    from .history_dispositions import attach_dated_score_gaps
    from .score_admission import read_admission
    from .storage import connection

    if score['status'] != 'missing':
        return None
    calendar = [{'date': target}]
    attach_dated_score_gaps(primary, calendar, at)
    for proof in calendar[0].get('dated_score_gaps', []):
        if (proof['symbol'], proof['day'], proof['model_version']) != (symbol, target, score.get('expected_model_version')):
            continue
        with connection(db, readonly=True) as conn:
            current = read_admission(conn, target, proof['model_version'], now=at)
        if current and current['id'] == proof['admission_id'] and not current.get('record_id'):
            return proof
    return None

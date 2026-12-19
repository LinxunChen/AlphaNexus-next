"""Read the AI side of a scheduled brief from the original daily judgments."""

import json
import math
import re
import sqlite3
from datetime import date, datetime

from .ai_observation_store import _db, _stamp, blocked_input_fact, input_detail
from .asset_catalog import ASSETS, DATASETS
from .core_macro_observation import limitation_text
from .market_clock import calendar
from .pipeline import digest
from .score_brief import score_change


def _empty(symbol, session, status='missing'):
    return dict(symbol=symbol, score_kind='ai', date=session, target=session, status=status,
                score=None, observed_at=None, model_version=None, expected_model_version=None,
                record_id=None, change=None, previous_date=None, previous_score=None,
                sessions=None, crossing=None)


def _required_input_label(field):
    base, _, slot = field.rpartition('.')
    if field == 'quote.close':
        return '收盘价'
    if field == 'drawdown_history.value':
        return '历史回撤幅度'
    label = DATASETS.get(base, {}).get('label')
    suffix = {'value': '', 'display_p5': '五年分位', 'display_p10': '十年分位'}.get(slot)
    if not label or suffix is None:
        return '必需数据'
    return ('美国' if base == 'DFII10' else '') + label + suffix


def _unverified_check(item, frozen_at):
    # Keep an exhausted job terminal for the supplement ledger.
    if frozen_at is None:
        item['status'] = 'unverified'
    item['input_limitation'] = '本期AI评分的输入核验记录不完整。'


def required_input_detail(proof):
    if proof.get("status") == "waiting" and proof.get("selection") == "fallback":
        return "备用数据已齐，仍在等本期主要数据。"
    fields = proof.get('missing_required')
    if (proof.get('status') not in ('blocked', 'waiting') or not isinstance(fields, list) or not fields
            or not isinstance(proof.get('omitted'), dict) or not all(isinstance(f, str) and f for f in fields)):
        raise ValueError('No verified reason for the missing inputs')
    if proof.get('selection') == 'insufficient' and proof.get('missing_fallback'):
        shared = set(fields) & set(proof['missing_fallback'])
        if not shared:
            if 'DFII10.value' in fields:
                return '实际利率和美元走势都缺少可核实的当期数据。'
            if 'h30269_dy.display_p5' in fields:
                return '股息率的五年和十年分位都未通过本期核验。'
            return '市盈率和市净率都缺少可配对的当期读数与历史分位。'
        fields = sorted(shared)
    from .gold_ai_treasury import OLD_OBSERVATION, SPECIAL_SESSION
    reasons: dict[str, list[str]] = {}
    for field in fields:
        detail = ('尚未获准用于本项AI评分' if proof['omitted'].get(field) == '该用途与来源版本尚无 L2 资格'
                  else '尚未通过本期输入核验')
        if field == 'DFII10.value' and proof['omitted'].get(field) == SPECIAL_SESSION:
            detail = '在这次特殊交易日尚未完成核验，本期黄金 AI评分暂停'
        if field == 'DFII10.value' and proof['omitted'].get(field) == OLD_OBSERVATION:
            detail = '的当期数值尚未收到'
        reason = proof['omitted'].get(field)
        if field == 'DFII10.value' and isinstance(reason,str) and (
                reason.startswith('截止前应收到美国财政部 ') or reason in {
                    '该班次缺少已登记的交易日历','财政部原件缺少截止前的发布或收件记录',
                    '黄金实际利率须取美国财政部十年期百分数原值'}):
            detail = '，' + reason
        reasons.setdefault(detail, []).append(_required_input_label(field))
    return ''.join('、'.join(dict.fromkeys(labels)) + detail + '。' for detail, labels in reasons.items())


def _input_check_notes(conn, items, session, cutoff):
    """Read the latest check actually recorded by the brief, including checks before the job exists."""
    if not items:
        return
    places = ','.join('?' for _ in items)
    try:
        if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='input_qualification_checks'").fetchone():
            return
        rows = conn.execute(f"""SELECT id,symbol,session,checked_at,payload FROM (
                SELECT *, row_number() OVER (PARTITION BY symbol ORDER BY checked_at DESC, rowid DESC) latest
                FROM input_qualification_checks WHERE session=? AND symbol IN ({places}) AND checked_at<=?
            ) WHERE latest=1""", (session, *items, cutoff)).fetchall()
    except sqlite3.Error:
        for item, frozen_at in items.values():
            _unverified_check(item, frozen_at)
        return
    for row in rows:
        item, frozen_at = items[row['symbol']]
        # Once a job exists, only its own pre-call check can explain the terminal failure.
        if frozen_at is not None and row['checked_at'] != frozen_at:
            continue
        try:
            payload = json.loads(row['payload'])
            if digest(payload) != row['id'] or any(payload[k] != row[k] for k in ('symbol', 'session', 'checked_at')):
                raise ValueError('Qualification receipt identity mismatch')
            proof = payload['proof']
            if proof['status'] == 'passed':
                continue
            item['input_limitation'] = required_input_detail(proof)
        except (ValueError, TypeError, KeyError, AttributeError):
            _unverified_check(item, frozen_at)


def _cited_context(packet, result):
    """Clarify a comparison using only the cited fields in the actual blind input."""
    from . import gold_ai_dollar, gold_dollar_basket_ecb

    reason = result['reason']
    cited = [m for m in packet['metrics'] if m['key'] in result.get('evidence_ids', ())]
    for m in cited:
        if (m['key'] == gold_ai_dollar.FIELD and m.get('unit') == gold_ai_dollar.UNIT
                and m.get('source') == gold_dollar_basket_ecb.SOURCE
                and m.get('source_version') == gold_dollar_basket_ecb.VERSION and m.get('window_start')
                and '美元' in reason and not re.search(r'60\s*(?:个)?(?:中国)?(?:交易)?日', reason)):
            change = math.expm1(m['value']) * 100
            if math.isfinite(change) and abs(change) >= .05:
                direction = '上涨' if change > 0 else '下跌'
                return f'美元对六种货币的加权汇率近60个中国交易日{direction}约{abs(change):.1f}%'
    if not re.search('历史|偏高|偏低|分位|中位', reason) or re.search(r'\d{4}年|以来|近.{1,2}年', reason):
        return None
    windows = []
    for m in cited:
        if m.get('group') != 'valuation':
            continue
        window = m.get('percentile') or m.get('other_window')
        if not window or window.get('status') != 'insufficient_history' or not window.get('actual_start'):
            return None
        windows.append((m['key'], window))
    starts = {w['actual_start'] for _, w in windows}
    if len(starts) != 1:
        return None
    start = date.fromisoformat(starts.pop())
    since = f'{start.year}年{start.month}月'
    for key, w in windows:
        if (key.endswith('_dy') and '股息率' in reason and '分位' not in reason
                and w.get('unit') == '分位百分数' and 0 <= w['value'] <= 100):
            return f"自{since}以来，股息率约在第{w['value']:.0f}分位"
    return f'{since}起'


def _routine_macro(metric, rules, proof, packet, result):
    """Only suppress notes explained by the policy and the verified, frozen packet."""
    if (result.get('score') not in (3, 5, 7) or proof.get('status') != 'passed'
            or proof.get('missing_required') != []):
        return False
    key = metric['key']
    field = key + '.value'
    matches = [rule for rule in rules if rule['field'] == field]
    if len(matches) != 1:
        return False
    rule = matches[0]
    if rule.get('role') not in ('optional', 'required'):
        return False
    sent = next((m for m in packet['metrics'] if m['key'] == key), None)
    if sent is None:
        return (rule['role'] == 'optional' and key not in result.get('evidence_ids', ())
                and bool(proof.get('omitted', {}).get(field)) and field not in proof['used'])
    # A published observation may normally precede the session. Never hide a
    # failed refresh, an overdue release or a quote outside the allowed lag.
    freshness = sent.get('freshness', {})
    lag = freshness.get('lag')
    return (sent.get('status') == 'current' and sent.get('value') is not None
            and field in proof['used'] and sent['date'] < metric['expected_quote_date']
            and freshness.get('publication_state') in ('scheduled_wait', 'conditional_session')
            and type(lag) is int and 0 <= lag <= sent.get('publication_lag_sessions', -1))


def _presentation_facts(item, row, result):
    from .ai_model_packet import verify
    from .factor_ai_shadow import _policy_at
    from .factor_catalog import fingerprint
    from .tiingo_fx import KEY

    snapshot = json.loads(row['snapshot'])
    metrics = [m for m in snapshot.get('metrics', ()) if isinstance(m, dict) and m.get('expected_quote_date')]
    try:
        meta = json.loads(row['metadata'])
        proof = meta['input_qualification']
        packet = verify(snapshot, proof, meta['model_input'])
        policy = _policy_at(datetime.fromisoformat(row['enqueued_at']))
        if (policy and proof['input_contract'] == policy['version'] and proof['rules_sha256'] == fingerprint(policy)):
            rules = policy['assets'][row['symbol']]
            fields = {rule['field'].partition('.')[0] for rule in rules}
            if row['symbol'] == '518850' and KEY not in fields and all(m['key'] != KEY for m in packet['metrics']):
                metrics = [m for m in metrics if m.get('key') != KEY]
            metrics = [m for m in metrics if not _routine_macro(m, rules, proof, packet, result)]
            if result['score'] is not None:
                spec = policy.get('minimum_evidence', {}).get(row['symbol'], {})
                notes = []
                if (proof.get('selection') == 'fallback' and spec.get('fallback')
                        and set(spec['fallback']) <= set(proof['used'])
                        and not set(spec['primary']) <= set(proof['used'])):
                    notes.append(spec['context'])
                if detail := _cited_context(packet, result):
                    notes.append(detail)
                if notes:
                    item['brief_context'] = '，'.join(notes)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
        # Legacy or unverifiable packets retain the original limitations and no inferred facts.
        pass
    if limitation := limitation_text(metrics):
        item['macro_limitation'] = limitation


def _observation(primary, row, market, now):
    symbol, session = row['symbol'], row['session']
    item = _empty(symbol, session)
    try:
        model, effort, skill = json.loads(row['judgment_version'])
        subject, exchange, day, currency, index = json.loads(row['snapshot_identity'])
        if not all(isinstance(part, str) and part.strip() for part in (model, effort, skill)):
            raise ValueError('Invalid AI judgment version')
        if subject not in (None, symbol) or exchange not in (None, market) or day not in (None, session):
            raise ValueError('AI snapshot does not match the archived session')
        from .ai_evidence import judgment_version

        version = judgment_version(json.loads(row['metadata']), currency, index)
        item['expected_model_version'] = version
        if row['state'] == 'failed' and row['ready_at'] <= now.timestamp():
            item['status'] = 'failed'
            if fact := blocked_input_fact(primary, row):
                item.update(status='unverified' if fact['status'] == 'unverified' else 'blocked',
                            factor_input=fact, input_limitation=input_detail(fact))
            return item
        if row['state'] != 'saved':
            return item
        generated = datetime.fromisoformat(row['generated_at'])
        if generated > now:
            return item
        if generated < datetime.fromisoformat(row['enqueued_at']):
            raise ValueError('AI judgment predates its frozen inputs')
        result = json.loads(row['result'])
        score = result['score']
        if score is not None and (type(score) is not int or score not in (3, 5, 7)):
            raise ValueError('Invalid AI judgment score')
        if not isinstance(result['reason'], str) or not isinstance(result['watch'], str):
            raise ValueError('Invalid AI judgment explanation')
        _presentation_facts(item, row, result)
        item.update(status='current' if score is not None else 'insufficient', score=score,
                    observed_at=row['generated_at'], model_version=version, brief_reason=result['reason'],
                    record_id=digest(['ai-observation', symbol, session, version, row['generated_at'], result]))
        if symbol == 'BRK-B':
            from .brk_pb_input_monitor import inspect_judgment

            snapshot = json.loads(row['snapshot'])
            fact = inspect_judgment(primary, symbol, session, snapshot,
                                    json.loads(row['metadata']), row['enqueued_at'])
            if fact:
                item['factor_input'] = fact
                if fact['status'] != 'used':
                    item['input_limitation'] = input_detail(fact)
                if fact['status'] in {'invalid', 'unverified'}:
                    item.update(status='blocked' if fact['status'] == 'invalid' else 'unverified', score=None)
    except (ValueError, KeyError, TypeError):
        return _empty(symbol, session, 'unverified')
    return item


def read_ai_scores(primary, market, session, symbols, now, *, include_previous=True):
    """Use the exact trading session and its adjacent predecessor in one read snapshot."""
    requested = set(symbols)
    scores = {a['symbol']: _empty(a['symbol'], session) for a in ASSETS
              if a['market'] == market and a['symbol'] in requested}
    if not scores:
        return scores
    cutoff = _stamp(now)
    cal = calendar(market)
    if not cal.is_session(session):
        return {}
    previous = None
    if include_previous and session > cal.first_session.date().isoformat():
        previous = cal.previous_session(session).date().isoformat()
    places = ','.join('?' for _ in scores)
    try:
        with _db(primary) as conn:
            if conn is None:
                return scores
            rows = conn.execute(f"""SELECT symbol,session,state,attempts,enqueued_at,generated_at,ready_at,result,
                    snapshot,metadata,
                    CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.model','$.effort','$.skill_version') END judgment_version,
                    CASE WHEN json_valid(snapshot) THEN json_extract(snapshot,'$.symbol','$.market','$.session','$.currency','$.index') END snapshot_identity
                FROM judgments WHERE symbol IN ({places}) AND session IN (?,?) AND enqueued_at<=?""",
                (*scores, session, previous, cutoff))
            values = {}
            pending = ({s: (scores[s], None) for s in scores}
                       if now.astimezone(cal.tz).date().isoformat() == session else {})
            for row in rows:
                item = _observation(primary, row, market, now)
                from .score_outcomes import read
                outcome = read(conn,row['symbol'],'ai',row['session'],item.get('expected_model_version'),now)
                if outcome:
                    item['business_outcome'] = outcome
                values[(row['symbol'], row['session'])] = item
                if row['session'] == session:
                    pending.pop(row['symbol'], None)
                    if item['status'] == 'failed' and row['attempts'] == 0:
                        pending[row['symbol']] = (item, row['enqueued_at'])
            _input_check_notes(conn, pending, session, cutoff)
    except (OSError, sqlite3.Error, ValueError):
        return {symbol: _empty(symbol, session, 'unverified') for symbol in scores}
    for symbol in scores:
        if current := values.get((symbol, session)):
            older = values.get((symbol, previous))
            # Every move on the 3/5/7 scale clears the same-day confirmation
            # threshold, so the previous trading session suffices for score_change.
            if current['status'] == 'current' and older and older['status'] == 'current':
                current.update(score_change(current, (older,), market, lambda record: True))
            scores[symbol] = current
        elif now.astimezone(cal.tz).date().isoformat() > session:
            # Only queued snapshots can still be judged after the local capture day.
            scores[symbol].update(status='not_captured', brief_reason='当日未留下仪表盘快照。')
    return scores

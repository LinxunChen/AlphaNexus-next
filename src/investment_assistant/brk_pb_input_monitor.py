"""Audit the original BRK-B AI packet against the dated Futu ten-year PB permission."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime

from . import brk_ai_inputs
from .brk_ai_ten_year import FIELD, FIVE, PB, validate_snapshot_field
from .factor_catalog_values import _open


def inspect_judgment(primary, symbol, session, snapshot, metadata, enqueued_at):
    """Use the archived freeze clock consistently in the brief, Web and later checks."""
    if symbol != 'BRK-B':
        return None
    from .market_notifications import score_deadline

    identity = {'symbol': symbol, 'session': session, 'metrics': []}
    queued = enqueued_at
    try:
        if isinstance(queued, str):
            queued = datetime.fromisoformat(queued)
        frozen = datetime.fromisoformat(snapshot['as_of'])
        if (queued.utcoffset() is None or frozen.utcoffset() is None or frozen > queued
                or frozen.date().isoformat() < session or snapshot.get('symbol') != symbol
                or snapshot.get('session') != session):
            raise ValueError('Invalid original snapshot')
    except (KeyError, AttributeError, TypeError, ValueError):
        if brk_ai_inputs.active(symbol, session):
            return {'field': PB, 'status': 'unverified', 'reason': '市净率输入的标的、交易日或冻结时间待核验'}
        if validate_snapshot_field(primary, identity, score_deadline('US', session)) is None:
            return None
        return {'field': FIELD, 'status': 'unverified', 'reason': 'AI评分原始快照的标的、交易日或冻结时间待核验'}
    if brk_ai_inputs.active(symbol, session):
        return _inspect_close(primary, snapshot, metadata, queued, blocked=False)
    return inspect_input(primary, snapshot, metadata, frozen)


def inspect_blocked(primary, snapshot, metadata, enqueued_at):
    """Verify a cutoff decision that never entered the model queue."""
    if not brk_ai_inputs.active(snapshot.get('symbol'), snapshot.get('session') or ''):
        return None
    return _inspect_close(primary, snapshot, metadata, enqueued_at, blocked=True)


def _inspect_close(primary, snapshot, metadata, enqueued_at, *, blocked):
    from . import scoring_input_guard
    from .market_notifications import score_deadline

    def verdict(field, status, reason):
        return dict(field=field, status=status, reason=reason)

    try:
        frozen = datetime.fromisoformat(snapshot['as_of'])
        queued = datetime.fromisoformat(enqueued_at) if isinstance(enqueued_at, str) else enqueued_at
        guarded = scoring_input_guard.active(queued)
        deadline = score_deadline('US', snapshot['session'])
        expected_freeze = min(queued, deadline) if guarded else queued
        if frozen != expected_freeze or frozen.utcoffset() is None or frozen.date().isoformat() < snapshot['session']:
            raise ValueError('Freeze identity mismatch')
        decisions = brk_ai_inputs.resolve(primary, snapshot['session'], queued)
        recorded = metadata['factor_inputs']
        cards = [m for m in snapshot['metrics'] if m['key'] == 'brkb_pb']
    except (KeyError, ValueError, TypeError, AttributeError):
        return verdict(PB, 'unverified', '无法还原市净率输入的冻结时间、字段或收件记录')
    if not isinstance(recorded, dict) or any(not isinstance(recorded.get(f), dict) for f in brk_ai_inputs.FIELDS):
        return verdict(PB, 'unverified', '缺少本次市净率输入的逐项核验记录')
    if len(cards) != 1:
        return verdict(PB, 'invalid', '冻结输入的市净率卡片缺失或重复')
    for field, approved in decisions.items():
        if json.dumps(recorded[field], sort_keys=True) != json.dumps(approved, sort_keys=True):
            status = 'unverified' if approved.get('unverified') or (
                recorded[field].get('publication_id') and not approved.get('publication_id')) else 'invalid'
            return verdict(field, status, brk_ai_inputs.LABELS[field] + '的使用记录与冻结时的富途原件不符')
    pb = decisions[PB]
    expected = brk_ai_inputs.metric(decisions)
    if guarded:
        # The shared guard normalizes missing values and percentile units before enqueue.
        # Rebuild its projection on the independently verified PB card and the frozen packet.
        basis = {**snapshot, 'metrics': [expected if m['key'] == 'brkb_pb' else m for m in snapshot['metrics']]}
        try:
            projected, proof = scoring_input_guard.qualify_ai(primary, basis)
            recorded_guard = metadata['input_qualification']
            keys = ('version', 'status', 'catalog_version', 'input_contract', 'used', 'rules_sha256',
                    'packet_sha256', 'evidence', 'missing_required', 'snapshot_sha256')
            if not all(proof.get(k) == recorded_guard[k] for k in keys):
                return verdict(PB, 'unverified', '当时的评分输入资格回执与冻结输入复核不符')
            expected = next(m for m in projected['metrics'] if m['key'] == 'brkb_pb')
            expected_block = proof['status'] == 'blocked'
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
            return verdict(PB, 'unverified', '无法核对当时的评分输入资格回执')
    else:
        expected_block = pb['outcome'] == 'blocked'
    if blocked != expected_block:
        return verdict(PB, 'invalid', '当时的市净率核心输入核验与出分或暂停记录不符')
    if json.dumps(cards[0], sort_keys=True) != json.dumps(expected, sort_keys=True):
        field = FIVE if cards[0].get('percentile') != expected.get('percentile') else (
            FIELD if cards[0].get('other_window') != expected.get('other_window') else PB)
        return verdict(field, 'invalid', '实际送入的' + brk_ai_inputs.LABELS[field] + '与富途收盘核验记录不符')
    if blocked:
        if frozen < datetime.fromisoformat(pb['cutoff']):
            return verdict(PB, 'invalid', '市净率核心输入仍在等待期就已暂停该日AI评分')
        for field in brk_ai_inputs.PAIR:
            if decisions[field].get('unverified'):
                return verdict(field, 'unverified', decisions[field]['reason'])
        if pb['outcome'] != 'blocked':
            return verdict(PB, 'blocked', '市净率核验通过，其他必需评分输入未齐')
        return verdict(PB, 'blocked', pb['reason'])
    rank = decisions[FIELD]
    return {**verdict(FIELD, rank['outcome'], rank['reason']),
            **{k: rank[k] for k in ('qualification_id', 'publication_id', 'revision') if rank.get(k) is not None}}


def inspect_input(primary, snapshot, metadata, frozen_at):
    """None precedes the single-field rollout. Only an actual approved packet counts as used."""
    if snapshot.get('symbol') != 'BRK-B':
        return None
    if isinstance(frozen_at, str):
        frozen_at = datetime.fromisoformat(frozen_at)
    if brk_ai_inputs.active('BRK-B', snapshot['session']):
        return _inspect_close(primary, snapshot, metadata, frozen_at, blocked=False)
    approved = validate_snapshot_field(primary, snapshot, frozen_at)
    if approved is None:
        return None
    inputs = metadata.get('factor_inputs') if isinstance(metadata, dict) else None
    recorded = inputs.get(FIELD) if isinstance(inputs, dict) else None

    def verdict(status, reason):
        fact = {'field': FIELD, 'status': status, 'reason': reason, 'qualification_id': approved.get('qualification_id')}
        if isinstance(recorded, dict):
            fact.update(publication_id=recorded.get('publication_id'), revision=recorded.get('revision'))
            if approved.get('publication_id') != recorded.get('publication_id'):
                fact['rechecked_publication_id'] = approved.get('publication_id')
        return {key: value for key, value in fact.items() if value is not None}

    if not isinstance(snapshot.get('metrics'), list) or any(not isinstance(m, dict) for m in snapshot['metrics']):
        return verdict('unverified', '缺少当日AI评分的原始字段清单')
    cards = [item for item in snapshot['metrics'] if item.get('key') == 'brkb_pb']
    ranks = [card[slot] for card in cards for slot in ('percentile', 'other_window')
             if isinstance(card.get(slot), dict) and str(card[slot].get('years')) == '10']
    if len(ranks) > 1:
        return verdict('invalid', '实际送入了重复的十年市净率分位')
    if not isinstance(recorded, dict) or recorded.get('outcome') not in {'used', 'omitted'}:
        return verdict('unverified', '缺少本次AI评分的十年市净率分位使用记录')
    if (recorded['outcome'] == 'used') != bool(ranks):
        return verdict('invalid', '十年市净率分位的使用记录与实际送入的字段不一致')
    if not recorded.get('reason'):
        return verdict('unverified', '缺少十年市净率分位的使用或剔除原因')
    if not ranks:
        if recorded.get('frozen_at') != approved.get('frozen_at') or recorded.get('cutoff') != approved.get('cutoff'):
            return verdict('unverified', '缺少剔除十年市净率分位时的冻结时间或截止时间证据')
        for key in ('input_policy', 'qualification_id', 'source', 'source_version'):
            if approved.get(key) is not None and recorded.get(key) != approved[key]:
                return verdict('unverified', '剔除十年市净率分位的记录与当时的资格版本不符')
        if approved['outcome'] == 'used':
            return verdict('omitted', '已剔除，当时富途原件可用，剔除原因待核')
        return verdict('omitted', recorded['reason'])

    if len(cards) != 1:
        return verdict('invalid', 'AI输入中存在重复的市净率卡片')
    if recorded.get('publication_id') is None:
        return verdict('unverified', '缺少十年市净率分位的原始发布编号')
    if (recorded['publication_id'] != approved.get('publication_id')
            or any(approved.get(k) != recorded.get(k) for k in ('payload_sha256', 'revision'))):
        try:
            with closing(_open(primary)) as conn:
                original = conn.execute("""SELECT revision,json_extract(payload,'$.source_admission.payload_sha256')
                        FROM dashboard_publications WHERE key='brkb_pb' AND id=?""", (recorded['publication_id'],)).fetchone()
        except sqlite3.Error:
            original = None
        if not original or tuple(original) != (recorded.get('revision'), recorded.get('payload_sha256')):
            return verdict('unverified', '无法回读该笔AI评分记录的富途原件')
    if approved['outcome'] != 'used':
        if approved.get('unverified'):
            return verdict('unverified', approved['reason'])
        return verdict('invalid', approved['reason'])
    for key in ('qualification_id', 'input_policy', 'source', 'source_version', 'publication_id', 'payload_sha256',
                'observation_date', 'revision', 'collected_at', 'cutoff', 'frozen_at', 'window', 'value'):
        if recorded.get(key) is None or approved.get(key) is None:
            return verdict('unverified', f'十年市净率分位缺少核验证据（{key}）')
        if recorded[key] != approved[key]:
            return verdict('invalid', f'十年市净率分位的使用记录与冻结时的原件不符（{key}）')
    rank = ranks[0]
    expected = {**approved['window'], 'actual_start': approved['window']['start'],
                'source': approved['source'], 'value': approved['value']}
    if (any(rank.get(k) != v for k, v in expected.items()) or type(rank.get('value')) not in (int, float)
            or type(rank.get('samples')) is not int):
        return verdict('invalid', '实际送入的十年市净率分位值、窗口或来源与富途原件不符')
    return verdict('used', approved['reason'])


def audit_sessions(primary, target, now, audit, *, deep=False):
    """Recheck the current original each day and the last trading week in the deep run."""
    from .ai_score_brief import read_ai_scores
    from .market_clock import calendar
    from .market_notifications import score_deadline

    sessions = [target]
    if deep:
        cal = calendar('US')
        for _ in range(4):
            sessions.append(cal.previous_session(sessions[-1]).date().isoformat())
    receipts = []
    for session in sessions:
        deadline = score_deadline('US', session)
        if now < deadline:
            continue
        # An empty card answers applicability without ever reading provider data.
        if validate_snapshot_field(primary, {'symbol': 'BRK-B', 'session': session, 'metrics': []}, deadline) is None:
            continue
        original = read_ai_scores(primary, 'US', session, ['BRK-B'], now, include_previous=False).get('BRK-B', {})
        field = PB if brk_ai_inputs.active('BRK-B', session) else FIELD
        fact = original.get('factor_input') or {
            'field': field,
            'status': 'unverified', 'reason': '尚无该交易日可核验的BRK-B正式AI评分原件',
        }
        receipt = {**fact, 'session': session, 'record_id': original.get('record_id')}
        receipts.append(receipt)
        if session == target or receipt['status'] in {'invalid', 'unverified', 'blocked'}:
            field = fact.get('field', field)
            if session != target:
                field += ':' + session
            state = {'used': 'pass', 'omitted': 'limit', 'invalid': 'action', 'unverified': 'unknown',
                     'blocked': 'action'}[receipt['status']]
            audit.add('BRK-B:ai', field, 'ai_factor_input', state, receipt, '实际使用或暂停与当时富途市净率回执相符',
                      period=session, source='BRK-B AI评分输入核验', assets=['BRK-B'], impact='BRK-B AI评分')
    return receipts


def review_past_blocks(primary, checks, target, now):
    """Preserve zero-call omissions, but stop treating two keys for the same recovered day as live faults."""
    from .incident_history import ai_history_reader, recovered_ai_block
    from .pipeline import digest

    reader = ai_history_reader(primary, now)
    by_day = {}
    for check in checks:
        if (check.get('dataset') != 'BRK-B:ai' or check.get('rule') != 'ai_factor_input'
                or check.get('assets') != ['BRK-B'] or check.get('status') != 'action'):
            continue
        day = check.get('target')
        if isinstance(day, str) and day < target:
            by_day.setdefault(day, []).append(check)
    for day, group in by_day.items():
        fact = group[0].get('actual')
        if (not isinstance(fact, dict) or fact.get('status') != 'blocked' or fact.get('session') != day
                or fact.get('record_id') is not None or not fact.get('reason') or fact.get('field') != PB
                or set(fact) != {'field', 'status', 'session', 'record_id', 'reason'}):
            continue
        if any(c.get('actual') != fact or c.get('current_impact') or c.get('new_evidence') or c.get('evidence')
               or c.get('field') not in (PB, PB + ':' + day)
               or c.get('key') != digest(['BRK-B:ai', c['field'], 'ai_factor_input'])
               or c.get('source') != 'BRK-B AI评分输入核验' or c.get('impact') != 'BRK-B AI评分'
               for c in group):
            continue
        try:
            # Only the independently reviewed PB precision block has an established recovery condition.
            proof = recovered_ai_block(primary, day, target, now, ai_reader=reader)
        except (KeyError, ValueError, TypeError, OSError, sqlite3.Error):
            continue
        if proof and proof['reason'] == fact['reason']:
            for check in group:
                check.update(status='limit', evidence={'original_status': 'action', 'ai_recovery': proof,
                             'reason': '当日未调用 AI，后续同版本已核验恢复，原缺项保留'})

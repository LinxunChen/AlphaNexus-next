"""Freeze the signed BRK-B PB pair and its optional ten-year rank from the same closing receipt."""

import json
import sqlite3
from datetime import UTC

from .brk_ai_ten_year import FIELD, FIVE, PB
from .factor_ai_shadow import POLICIES, _policy_at
from .factor_catalog import eligible_fields
from .factor_catalog_values import read_ai_fields
from .market_notifications import score_deadline

PAIR = (PB, FIVE)
FIELDS = (*PAIR, FIELD)
FIRST_SESSION = '2026-12-09'
FIRST_POLICY = 'factor-ai-inputs-v5-brk-close'
LABELS = {PB: '市净率原值', FIVE: '五年市净率分位', FIELD: '十年市净率分位'}


def active(symbol, session):
    # The new dashboard input contract starts with this US close. Earlier jobs retain their frozen protocol.
    return symbol == 'BRK-B' and session >= FIRST_SESSION


def resolve(primary, session, frozen_at):
    deadline = score_deadline('US', session).astimezone(UTC)
    at = min(frozen_at, deadline)
    decisions = {
        field: dict(field=field, outcome='omitted' if field == FIELD else 'blocked', source='futu',
                    cutoff=deadline.isoformat(), frozen_at=frozen_at.astimezone(UTC).isoformat())
        for field in FIELDS
    }
    try:
        policy = _policy_at(at)
        versions = [entry['version'] for entry in json.loads(POLICIES.read_bytes())]
        if not policy or versions.index(policy['version']) < versions.index(FIRST_POLICY):
            raise ValueError('Missing closing-input policy')
        rules = {r['field']: r for r in policy['assets']['BRK-B']}
        qualifications = eligible_fields(at, 'BRK-B', 'AI评分')
        selected = []
        for field, decision in decisions.items():
            rule = rules.get(field, {})
            decision.update(input_policy=policy['version'], qualification_id=rule.get('qualification_id'),
                            source_version=rule.get('source_version'))
            qualification = next((q for q in qualifications if q['field'] == field and q['source'] == 'futu'
                                  and q['key'] == decision['qualification_id']
                                  and q['source_version'] == decision['source_version']), None)
            if qualification and rule.get('role') == ('optional' if field == FIELD else 'required') and rule.get('source') == 'futu':
                selected.append(qualification)
            else:
                decision.update(reason=LABELS[field] + '缺少当时有效的富途评分资格', unverified=True)
        readings = read_ai_fields(primary, 'BRK-B', session, at, selected)
        for field, reading in readings.items():
            decision = decisions[field]
            evidence = reading.get('evidence') or {}
            decision.update({k: evidence[k] for k in ('publication_id', 'payload_sha256', 'close_evidence')
                             if k in evidence})
            decision.update({k: reading[k] for k in ('revision', 'collected_at', 'observation_date') if k in reading})
            if reading['status'] != 'passed':
                decision.update(reason=reading['reason'])
                if ((reading['status'] == 'insufficient' and not reading.get('awaiting_observation'))
                        or reading['dimensions'].get('reproducibility') == 'failed'):
                    decision['unverified'] = True
            elif (reading['observation_date'] != session
                  or (evidence.get('close_evidence') or {}).get('method') not in {'brk-close-v2', 'brk-close-v3'}
                  or not all(decision.get(k) for k in ('publication_id', 'payload_sha256', 'revision', 'collected_at'))):
                decision.update(reason='缺少目标交易日的富途收盘核验回执', unverified=True)
            else:
                decision.update(outcome='used', reason='已按目标日富途收盘原件核验', value=reading['value'],
                                window=reading['window'])
        for decision in decisions.values():
            if 'reason' not in decision:
                decision.update(reason='缺少该字段的核验结果', unverified=True)
        pb = decisions[PB]
        for field in (FIVE, FIELD):
            decision = decisions[field]
            if decision['outcome'] == 'used' and (
                pb['outcome'] != 'used' or any(not pb.get(k) or pb[k] != decision.get(k)
                                              for k in ('publication_id', 'payload_sha256', 'revision', 'collected_at'))
            ):
                decision.update(outcome='omitted' if field == FIELD else 'blocked', reason='未能匹配同一份收盘市净率原件')
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
        for field, decision in decisions.items():
            decision.update(outcome='omitted' if field == FIELD else 'blocked',
                            reason=f'富途市净率收盘原件核验未完成（{type(exc).__name__}）', unverified=True)
    missing = next((field for field in PAIR if decisions[field]['outcome'] != 'used'), None)
    if missing:
        reason = LABELS[missing] + '未通过核验，' + decisions[missing]['reason']
        for field, decision in decisions.items():
            if decision['outcome'] == 'used':
                decision.update(outcome='omitted' if field == FIELD else 'blocked', reason=reason)
    for decision in decisions.values():
        if decision['outcome'] != 'used':
            decision.pop('value', None)
            decision.pop('window', None)
    return decisions


def metric(decisions):
    """Only admitted values enter the model. The raw display card is never copied."""
    pb = decisions[PB]
    card = dict(key='brkb_pb', label='PB', group='valuation', subject='BRK-B', unit='倍')  # type: dict
    if pb['outcome'] != 'used':
        return {**card, 'status': 'unavailable', 'date': None, 'value': None}
    card.update(value=pb['value'], date=pb['observation_date'], status='current',
                **{k: pb[k] for k in ('source', 'source_version', 'revision', 'collected_at')})
    for slot, field in (('percentile', FIVE), ('other_window', FIELD)):
        decision = decisions[field]
        if decision['outcome'] == 'used':
            window = decision['window']
            card[slot] = {**window, 'actual_start': window.get('actual_start') or window['start'],
                          'source': 'local' if field == FIVE else 'futu', 'value': decision['value']}
    return card

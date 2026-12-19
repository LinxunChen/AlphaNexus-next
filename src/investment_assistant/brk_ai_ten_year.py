"""The BRK-B dashboard judgment takes its optional ten-year PB rank from signed L2 evidence."""

import json
import sqlite3
from datetime import UTC, datetime

from .factor_ai_shadow import POLICIES, _policy_at
from .factor_catalog import eligible_fields
from .factor_catalog_values import read_ai_fields

FIELD = 'brkb_pb.display_p10'
PB = 'brkb_pb.value'
FIVE = 'brkb_pb.display_p5'
FIRST_POLICY = 'factor-ai-inputs-v3-brk-ten-year'


def validate_snapshot_field(primary, snapshot, frozen_at):
    """Reconstruct the ten-year field allowed at freeze, independently of its projected dashboard value."""
    from .market_notifications import score_deadline

    if snapshot['symbol'] != 'BRK-B':
        return None
    session = snapshot['session']
    deadline = score_deadline('US', session).astimezone(UTC)
    at = min(frozen_at, deadline)
    decision = dict(field=FIELD, outcome='omitted', qualification_id=None, source='futu', source_version=None,
                    cutoff=deadline.isoformat(), frozen_at=frozen_at.astimezone(UTC).isoformat())
    try:
        policy = _policy_at(at)
        rules = policy['assets']['BRK-B'] if policy else []
        expected: dict = next((r for r in rules if r['field'] == FIELD), {})
        if not expected:
            # Preserve old snapshots. A retired field or lost version index cannot reopen the dashboard bypass.
            start = next((row['effective_from'] for row in json.loads(POLICIES.read_bytes())
                          if row['version'] == FIRST_POLICY), None)
            if start and at < datetime.fromisoformat(start):
                return None
            return {**decision, 'reason': '当前清单未准用富途十年分位'}
        qid = expected.get('qualification_id')
        decision.update(input_policy=policy['version'], qualification_id=qid, source_version=expected.get('source_version'))
        if not qid or expected.get('role') != 'optional' or expected.get('source') != 'futu':
            return {**decision, 'reason': '当前清单未准用富途十年分位'}
        qualifications = [r for r in eligible_fields(at, 'BRK-B', 'AI评分') if r['field'] in (PB, FIVE, FIELD)]
        if not any(r['key'] == qid and r['field'] == FIELD and r['source_version'] == decision['source_version']
                   and r['source'] == expected['source'] for r in qualifications):
            return {**decision, 'reason': '当前富途十年分位的 L2 资格无效', 'unverified': True}
        card: dict = next((r for r in snapshot['metrics'] if r['key'] == 'brkb_pb'), {})
        if card.get('date') != session:
            return {**decision, 'reason': '尚未收到目标交易日的市净率', 'awaiting_observation': True}
        readings = read_ai_fields(primary, 'BRK-B', session, at, qualifications)
        rank, pb = readings[FIELD], readings.get(PB, {})
        evidence = rank.get('evidence') or {}
        decision.update({k: evidence[k] for k in ('publication_id', 'payload_sha256') if k in evidence})
        decision.update({k: rank[k] for k in ('revision', 'collected_at', 'observation_date') if k in rank})
        if rank['status'] != 'passed':
            return {**decision, 'reason': rank['reason'],
                    'awaiting_observation': bool(rank.get('awaiting_observation')),
                    'unverified': (rank['status'] == 'insufficient' and not rank.get('awaiting_observation'))
                                  or (rank.get('dimensions') or {}).get('reproducibility') == 'failed'}
        if (pb.get('status') != 'passed' or card.get('subject') != 'BRK-B' or card.get('status') != 'current'
                or pb.get('value') != card.get('value') or pb.get('evidence') != evidence
                or any(card.get(k) != rank.get(k) for k in ('revision', 'collected_at', 'source', 'source_version'))
                or rank['observation_date'] != session):
            return {**decision, 'reason': '冻结的市净率与十年分位未能核对到同一份当日原件'}
        return {**decision, 'outcome': 'used', 'reason': '采用截止前同一份富途原件的十年分位',
                'value': rank['value'], 'window': rank['window']}
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
        return {**decision, 'reason': f'十年分位的资格或原件无法核实（{type(exc).__name__}）', 'unverified': True}


def apply_decision(snapshot, decision):
    """Discard every dashboard ten-year value before adding the independently validated field."""
    card = next((row for row in snapshot['metrics'] if row['key'] == 'brkb_pb'), None)
    if card is None:
        return
    for slot in ('percentile', 'other_window'):
        if str((card.get(slot) or {}).get('years')) == '10':
            card.pop(slot)
    if decision['outcome'] == 'used':
        slot = 'percentile' if 'percentile' not in card else 'other_window'
        window = decision['window']
        card[slot] = {**window, 'actual_start': window['start'], 'source': 'futu', 'value': decision['value']}
    elif 'percentile' not in card and 'other_window' in card:
        card['percentile'] = card.pop('other_window')

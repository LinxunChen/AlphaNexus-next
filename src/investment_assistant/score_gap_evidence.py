"""Read-only evidence that a missed original was caused solely by a now-resolved input gate."""
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .incident_facts import NAMES, coverage_only, date_label
from .market_notifications import score_deadline
from .pipeline import digest
from .score_admission import read_admission

ERRORS = (KeyError, TypeError, ValueError, OSError, IndexError, ArithmeticError, RuntimeError, sqlite3.Error)


def gap_member(check, symbol, admission):
    if (check.get('evaluated_in_run') is not True or check.get('status') != 'action'
            or check.get('target') != admission['target'] or check.get('new_evidence') or check.get('current_impact')):
        return False
    actual = check.get('actual') or {}
    evidence = check.get('evidence') or {}
    version = admission['model_version']
    if check.get('rule') == 'current_score' and check.get('field') == 'score':
        if symbol == 'QQQM' and check.get('dataset') == symbol:
            return evidence.get('model_version') == version and evidence.get('score_status') in ('missing','blocked','stale')
        return (check.get('dataset') == symbol + ':model' and isinstance(actual, dict)
                and actual.get('reason') in {r['reason'] for r in admission['reasons']})
    if not isinstance(actual, dict):
        return False
    if coverage_only(check):
        return (check.get('dataset') == symbol and actual.get('model_version') == version
                and not actual.get('historical_missing_dates'))
    if check.get('rule') == 'publication_admission':
        return (symbol == 'QQQM' and check.get('dataset') == 'model' and actual.get('model_version') == version
                and actual.get('target') == admission['target'] and actual.get('status') == 'blocked'
                and not actual.get('record_id'))
    return (check.get('rule') == 'score_quality_v2' and check.get('dataset') == symbol
            and actual.get('version_binding') is True and actual.get('current_coverage') is False
            and actual.get('history_status') == 'available' and (actual.get('quality') or {}).get('status') == 'passed')


def _qualification_miss(decision, symbol):
    from .scoring_input_guard import InputQualificationError
    if not decision or decision.get('status') != 'blocked' or decision.get('record_id'):
        return None
    proof = decision.get('input_qualification') or {}
    record = proof.get('candidate') or {}
    fields = {f['field'] for f in proof.get('fields', ()) if f.get('qualified') is False}
    if (not fields or set(proof.get('invalid', ())) != fields or proof.get('unverified') or proof.get('receipt_error')
            or proof.get('consumer') != '量化评分' or proof.get('status') != 'blocked'
            or (record.get('symbol'),record.get('date'),record.get('model_version')) !=
               (symbol,decision['target'],decision['model_version'])
            or not decision.get('snapshot_id') or proof['snapshot_sha256'] != decision['snapshot_id']
            or decision['id'] != digest({k:v for k,v in decision.items() if k != 'id'})
            or decision['reasons'] != [dict(rule='required_inputs', reason='当期暂停出分：'+str(InputQualificationError(proof)))]):
        return None
    return fields


def _frozen(conn, decision):
    row = conn.execute('SELECT payload FROM score_qualification_snapshots WHERE id=?', (decision['snapshot_id'],)).fetchone()
    snapshot = json.loads(row[0]) if row else None
    if not snapshot or digest(snapshot) != decision['snapshot_id']:
        raise ValueError('原始输入快照缺失或指纹不同')
    return snapshot


def _legacy_pb(primary, conn, decision, snapshot, now):
    """The old delivery predates the new receipt format. Recheck the original and the accepted range."""
    from decimal import Decimal

    from . import a500_pb_cycle_sources as adapter
    from .a500_forward_review import ROOT, cutoff_capture, verify_source_revision
    from .explanation import additive_explanation
    from .factor_production_inputs import recompute_quant
    from .source_vintages import revised_values

    proof = cutoff_capture(primary, decision, now)
    if not proof or proof['other_attempts'] or not proof['arrivals'] or proof['covered_points'] != 1260:
        return None
    arrival = proof['arrivals'][-1]
    if (arrival['policy'] != adapter.APPEND_SCHEMA or arrival['snapshot'] != decision['snapshot_id']
            or arrival['admission'] != decision['id']):
        return None
    capture = Path(snapshot['capture_path'])
    if not capture.is_absolute():
        capture = ROOT / capture
    raw = json.loads(capture.read_bytes())
    if (digest(raw) != capture.stem or capture.stem != arrival['capture_id']
            or raw['snapshot'] != {k:v for k,v in snapshot.items() if k!='capture_path'}):
        return None
    source = raw['market800_pb']
    values = {r['date']:r['value'] for r in snapshot['series']['market800_pb']['observations']}
    directory = capture.parent / 'market800-pb'
    verify_source_revision(source, values, directory)
    review = adapter.frozen_review(directory, source['frozen_append'])['review']
    policy = adapter.latest_policy()
    window = sorted(values)[-adapter.model.WINDOW-adapter.model.LAG:-adapter.model.LAG]
    revised_values(values, {}, review['retained_ranges'], since=window[0], through=window[-1],
                   point_limit=Decimal(policy['point_span']), window_limit=Decimal(policy['window_span']))
    record = decision['input_qualification']['candidate']
    result = recompute_quant(additive_explanation(record,record['factors']),snapshot)
    if not all(result[k] for k in ('inputs_match','factors_match','score_matches')):
        return None
    first = datetime.fromisoformat(proof['arrivals'][0]['received_at']).astimezone(ZoneInfo('Asia/Shanghai'))
    return f'{first:%H:%M} 已收到市净率，截止前的 {len(proof["arrivals"])} 次收件均能用完整五年数据复算。'


def automatic_review(primary, conn, symbol, decision, now):
    """Replay the actual cutoff inputs with current rules. Never create a backdated score."""
    from .factor_production import _active_route
    from .scoring_input_guard import quant_check
    try:
        fields = _qualification_miss(decision, symbol)
        if not fields:
            return None
        day, model = decision['target'], decision['model_version']
        market = 'US' if symbol in ('QQQM','BRK-B') else 'CN'
        cutoff = score_deadline(market,day)
        if (now.astimezone(ZoneInfo('America/New_York' if market=='US' else 'Asia/Shanghai')).date().isoformat() <= day
                or read_admission(conn,day,model,now=now) != decision
                or conn.execute("SELECT 1 FROM score_records WHERE symbol=? AND date=? AND record_kind='original' "
                                "AND julianday(observed_at)<=julianday(?)",(symbol,day,now.isoformat())).fetchone()):
            return None
        stopped = read_admission(conn,day,model,now=cutoff)
        if _qualification_miss(stopped,symbol) != fields:
            return None
        record = stopped['input_qualification']['candidate']
        route = _active_route(primary,symbol,now)
        if (not route or route['model_version'] != model or route['model_definition_id'] != record['model_definition_id']
                or _active_route(primary,symbol,cutoff) != route):
            return None
        if stopped != decision:
            _frozen(conn,decision)
        snap = _frozen(conn,stopped)
        if snap.get('kind') in ('controlled','historical_rebuild') or set(snap.get('source_errors') or ()) - {'cash'}:
            return None
        current = quant_check(record,snap,now)
        detail = '已用当时收到的完整输入按现行规则复算。'
        if current['status'] != 'passed':
            # Old-format deliveries have an independent, dated source verifier.
            if (symbol != '159361' or fields != {'market800_pb','pb_cycle'} or not current.get('receipt_error') or current['unverified']
                    or not all(f.get('qualified') is True for f in current['fields'])):
                return None
            detail = _legacy_pb(primary,conn,stopped,snap,now)
            if not detail:
                return None
        return dict(id=digest(['qualified-gap',symbol,day,model,decision['id'],stopped['id']]),symbol=symbol,
                    day=day,model_version=model,admission_id=decision['id'],cutoff_admission_id=stopped['id'],
                    basis='frozen_input_recheck',summary=f'{NAMES.get(symbol,symbol)}在 {date_label(day)}缺少一次量化评分。'
                    + detail + '当天的输入使用规则阻止了出分，所需输入现已可用于评分。')
    except ERRORS:
        return None


def pending_score_update(primary, conn, asset, now, *, original_eligible):
    """Only describe a reviewed omission while the same missed session is still due."""
    from .history_dispositions import reviewed_score_gap
    from .market_clock import sessions

    score = asset["score"]
    decision = score.get("admission") or {}
    clock = asset.get("market_timing") or {}
    target = clock.get("expected_session")
    version = score.get("model_version")
    if (score.get("status") != "stale" or score.get("record_kind") != "original"
            or not target or not score.get("date") or score["date"] >= target
            or clock.get("closed_session") != target or not version
            or decision.get("target") != target or decision.get("model_version") != version
            or decision.get("status") != "blocked" or decision.get("record_id")
            or decision.get("reasons") != [{"rule": "required_inputs", "reason": score.get("reason")}]):
        return None
    symbol = asset["symbol"]
    try:
        if not original_eligible:
            # A later check of the old score may have hit the same gate. Keep it
            # historical, without treating a different failure as resolved.
            from .score_admission import score_eligible

            prior = read_admission(conn, score["date"], version, now=now)
            fields = _qualification_miss(decision, symbol)
            if not fields or _qualification_miss(prior, symbol) != fields:
                return None
            if not score_eligible(conn, score["explanation"], now=datetime.fromisoformat(score["observed_at"])):
                return None
        reviewed = (reviewed_score_gap(conn, symbol, decision, now)
                    or automatic_review(primary, conn, symbol, decision, now))
        if not reviewed or reviewed.get("admission_id") != decision.get("id"):
            return None
        dates = sessions(score["date"], target, asset["market"])[1:]
        if not dates or dates[-1] != target:
            return None
        first, last = datetime.fromisoformat(dates[0]), datetime.fromisoformat(target)
        label = f"{first.month} 月 {first.day}"
        if first.year != last.year:
            label = f"{first.date()} 至 {last.date()} 未出分"
        elif first.month != last.month:
            label += f" 日至 {last.month} 月 {last.day} 日未出分"
        elif len(dates) > 1:
            label += f"–{last.day} 日未出分"
        else:
            label += " 日未出分"
        return dict(dates=dates, label=label, admission_id=decision["id"],
                    summary=label + "，输入问题已解除，等待下个交易日更新")
    except ERRORS:
        return None


def _later_original(conn, symbol, decision, at):
    """Find a subsequently issued and accepted original for the same score."""
    if (not decision or decision.get('status') != 'blocked' or decision.get('record_id')
            or decision['id'] != digest({k:v for k,v in decision.items() if k!='id'})):
        return None
    day, version = decision['target'], decision['model_version']
    market = 'US' if symbol in ('QQQM','BRK-B') else 'CN'
    stopped = read_admission(conn,day,version,now=score_deadline(market,day))
    if (not stopped or stopped.get('status')!='blocked' or stopped.get('record_id')
            or not stopped.get('reasons') or any(r.get('rule')!='required_inputs' for r in stopped['reasons'])
            or stopped['id']!=digest({k:v for k,v in stopped.items() if k!='id'})
            or conn.execute("SELECT 1 FROM score_records WHERE symbol=? AND date=? AND record_kind='original' "
                            "AND julianday(observed_at)<=julianday(?)",(symbol,day,at.isoformat())).fetchone()):
        return None
    row = conn.execute("""SELECT id,date,snapshot_id FROM score_records WHERE symbol=? AND model_version=?
        AND date>? AND record_kind='original' AND julianday(observed_at)<=julianday(?) ORDER BY date,rowid LIMIT 1""",
        (symbol,version,day,at.isoformat())).fetchone()
    if not row:
        return None
    passed = read_admission(conn,row[1],version,now=at)
    if (not passed or passed.get('status')!='passed' or passed.get('reasons') or not passed.get('snapshot_id')
            or (passed['record_id'],passed['snapshot_id']) != (row[0],row[2])
            or passed['id']!=digest({k:v for k,v in passed.items() if k!='id'})):
        return None
    return dict(id=digest(['later-original',symbol,stopped['id'],passed['id']]),symbol=symbol,day=day,
                model_version=version,admission_id=decision['id'],cutoff_admission_id=stopped['id'],
                recovery_record_id=row[0],basis='later_original',
                summary=f'{NAMES.get(symbol,symbol)}在 {date_label(day)}缺少一次量化评分。'
                        + '当天记录的原因是' + '；'.join(r['reason'].removeprefix('当期暂停出分：') for r in stopped['reasons'])
                        + f'。{date_label(row[1])}已用合格输入重新出分。')


def dated_review(primary, conn, symbol, decision, at):
    """A dated fact survives a later contract change. Active alerts always use the rules in force now."""
    if fact := automatic_review(primary, conn, symbol, decision, at):
        return fact
    if fact := _later_original(conn, symbol, decision, at):
        return fact
    if not _qualification_miss(decision, symbol):
        return None
    from datetime import timedelta

    from .factor_catalog import releases
    zone = ZoneInfo('America/New_York' if symbol in ('QQQM','BRK-B') else 'Asia/Shanghai')
    following = datetime.fromisoformat(decision['target']).replace(tzinfo=zone) + timedelta(days=1)
    checked = datetime.fromisoformat(decision['checked_at'])
    cutoffs = {max(following, checked), *(datetime.fromisoformat(r['effective_from']) for r in releases())}
    for cutoff in sorted((t for t in cutoffs if max(following, checked) <= t < at), reverse=True):
        if fact := automatic_review(primary, conn, symbol, decision, cutoff):
            return fact
    return None


def ai_ready_after_cutoff(primary, symbol, day, cutoff, now):
    """Read the published panel and frozen inputs; never enqueue a judgment or invoke the model."""
    from . import brk_ai_inputs, gold_ai_dollar
    from .ai_observation_model import build_snapshot
    from .product import read_blind_dashboard_asset
    from .scoring_input_guard import qualify_ai
    try:
        zone = ZoneInfo('America/New_York' if symbol in ('BRK-B','QQQM') else 'Asia/Shanghai')
        if now.astimezone(zone).date().isoformat() <= day:
            return False
        panel = read_blind_dashboard_asset(primary, cutoff, symbol)
        if panel['data_status'] != 'current' or panel['quote']['date'] != day:
            return False
        brk = brk_ai_inputs.resolve(primary,day,cutoff) if brk_ai_inputs.active(symbol,day) else {}
        if brk and any(brk[key]['outcome'] != 'used' for key in brk_ai_inputs.PAIR):
            return False
        dollar = gold_ai_dollar.load_decision(primary,day,cutoff) if gold_ai_dollar.active(symbol,cutoff) else None
        snapshot = build_snapshot(panel,day,cutoff,dollar_decision=dollar,brk_decisions=brk)
        _, proof = qualify_ai(primary,snapshot,qualification_asof=now)
        return proof['status']=='passed' and not proof['missing_required']
    except ERRORS:
        return False

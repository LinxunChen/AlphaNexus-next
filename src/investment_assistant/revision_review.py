"""Explicit exact-value review of unused historical opens; never rewrite observations."""
import hashlib
import json
import math
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from .pipeline import digest
from .storage import connection, latest

AUTO_VERSION = 'unused-open-auto-v1'
REVISION_BLOCK = '原生历史原始行情发生修订；须复核后重建新版本'


class UnreviewedPriceChange(ValueError):
    pass


def automatic_review_enabled(db):
    flag = Path(db).with_suffix(Path(db).suffix + '.auto-unused-open.enabled')
    try:
        return not flag.is_symlink() and flag.read_bytes() == (AUTO_VERSION + '\n').encode()
    except OSError:
        return False


SCHEMA = 'CREATE TABLE IF NOT EXISTS price_revision_reviews(id TEXT PRIMARY KEY,reviewed_at TEXT,payload TEXT)'


def differences(previous, snapshot):
    old = {r['date']: r for r in previous['rows']}
    new = {r['date']: r for r in snapshot['prices']}
    if set(old) - set(new):
        raise ValueError('历史行情被删除，不能接受修订')
    return [{'date': d, 'field': k, 'before': r.get(k), 'after': new[d].get(k)}
            for d, r in old.items() for k in ('open', 'close', 'adj_open', 'adj_close', 'dividend', 'split')
            if r.get(k) != new[d].get(k)]


def prepare(db, snapshot, *, now):
    """Narrow proof: actual saved score paths unchanged; no executed trade touched.

    Other revisions remain blocked and require a separate reviewed version.
    Caller must explicitly publish the resulting evidence with approve().
    """
    from .observation_models import model_for_version
    from .pipeline import latest
    with connection(Path(db), readonly=True) as conn:
        activation = json.loads(conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()[0])
        model = model_for_version(activation['model_version'])
        model.validate_snapshot(snapshot, snapshot['requested_target'], datetime.fromisoformat(snapshot['collected_at']))
        previous = latest(conn)
        changes = differences(previous, snapshot)
        if not changes or any(c['field'] not in {'open', 'adj_open'} or
                not all(isinstance(c[k], (float, int)) and math.isfinite(c[k]) and c[k] > 0 for k in ('before', 'after')) for c in changes):
            raise ValueError('仅允许经核验且未影响实际成交的历史开盘价修订')
        changed_dates = {c['date'] for c in changes}
        for row in conn.execute('SELECT execution_date,payload FROM tracking_executions'):
            if row[0] in changed_dates and json.loads(row[1]).get('status') != 'skipped':
                raise ValueError('修订涉及实际成交，须单独评估新版本')
        parity = _score_parity(conn, model, changes, verify_bindings=False)
        return {'version': 'unused-open-review-v1', 'status': 'passed', 'activation_id': digest(activation),
                'model_definition_id': digest(model.definition()), 'symbol': model.SYMBOL,
                'baseline_sha256': digest(previous), 'capture_sha256': digest(snapshot),
                'capture_path': snapshot.get('capture_path'), 'changes': changes, 'daily_path_parity': parity,
                'original_records_preserved': True, 'executed_trades_affected': False, 'reviewed_at': now.isoformat()}


def approve(db, evidence_path, snapshot, *, now):
    """Explicit operator entry; no collector calls this or grants its own exception."""
    evidence_path = Path(evidence_path).resolve(strict=True)
    proof = json.loads(evidence_path.read_text())
    actual = prepare(db, snapshot, now=datetime.fromisoformat(proof['reviewed_at']))
    if proof != actual:
        raise ValueError('修订审核证据与当前基准不符')
    receipt = {**proof, 'evidence_path': str(evidence_path), 'evidence_sha256': digest(proof)}
    with connection(Path(db)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        # A concurrent publication invalidates this exact baseline.
        from .pipeline import latest
        if digest(latest(conn)) != proof['baseline_sha256']:
            raise ValueError('修订审核期间基准变化')
        conn.execute(SCHEMA)
        conn.execute('INSERT OR IGNORE INTO price_revision_reviews VALUES (?,?,?)',
                     (digest(receipt), now.isoformat(), json.dumps(receipt, ensure_ascii=False)))
    return receipt


def approved_changes(conn):
    if conn is None or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='price_revision_reviews'").fetchone():
        return []
    activation = json.loads(conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()[0])
    result = []
    for row in conn.execute('SELECT payload FROM price_revision_reviews'):
        proof = json.loads(row[0])
        if proof.get('version') == AUTO_VERSION or proof.get('activation_id') != digest(activation):
            continue
        try:
            saved = json.loads(Path(proof['evidence_path']).read_text())
            if digest(saved) != proof['evidence_sha256'] or saved.get('changes') != proof['changes']:
                continue
        except (OSError, ValueError, KeyError):
            continue
        result.extend(proof['changes'])
    return result


def _score_parity(conn, model, changes, *, verify_bindings):
    from .observation_models import explain_model

    definition_id = digest(model.definition()) if verify_bindings else None
    parity = []
    records = conn.execute("""SELECT r.id,r.date,r.payload record,r.snapshot_id,s.payload snapshot
        FROM score_records r LEFT JOIN score_snapshots s ON s.id=r.snapshot_id
        WHERE r.model_version=? ORDER BY r.rowid""", (model.VERSION,))
    for row in records:
        if not row['snapshot']:
            raise ValueError('评分缺少绑定快照，不能核准开盘修订')
        original = json.loads(row['snapshot'])
        before = explain_model(model, original, row['date'])
        if verify_bindings:
            record = json.loads(row['record'])
            if (digest(original) != row['snapshot_id'] or record.get('input_snapshot_id') != row['snapshot_id']
                    or record.get('record_id') != row['id']
                    or digest({k: v for k, v in record.items() if k != 'record_id'}) != row['id']
                    or record.get('model_definition_id') != definition_id
                    or record.get('symbol') != model.SYMBOL or record.get('model_version') != model.VERSION
                    or record.get('date') != row['date'] or original.get('requested_target') != row['date']
                    or any(record.get(k) != v for k, v in before.items() if k != 'record_id')):
                raise ValueError('原始分数、拆解或快照绑定无法复现')
        affected = [change for change in changes if change['date'] <= row['date']]
        if affected:
            corrected = deepcopy(original)
            rows = {bar['date']: bar for bar in corrected['prices']}
            for change in affected:
                bar = rows.get(change['date'])
                if bar is None or bar.get(change['field']) not in (change['before'], change['after']):
                    raise ValueError('评分快照缺少相关行情或存在第三种值，不能合并修订')
                bar[change['field']] = change['after']
            if explain_model(model, corrected, row['date']) != before:
                raise ValueError('历史评分或拆解受修订影响，须评估新版本')
        parity.append({'record_id': row['id'], 'date': row['date'], 'explanation_sha256': digest(before)})
    if not parity:
        raise ValueError('缺少实际评分路径比对')
    return parity


def _unused_opens(conn, previous, snapshot):
    if not previous or any(previous.get(k) != snapshot.get(k) for k in ('symbol', 'source', 'source_version')):
        raise ValueError('缺少同一来源的原始行情基准')
    old = {row['date']: row for row in previous['rows']}
    changes = differences(previous, snapshot)
    if not changes or any(c['field'] not in ('open', 'adj_open') for c in changes):
        raise ValueError('意外的收盘价、分红、拆股或复权变化，不能自动核准')
    dates = sorted({c['date'] for c in changes})
    changed_days = set(dates)
    for current in snapshot['prices']:
        day = current['date']
        baseline = old.get(day)
        if not baseline:
            if current.get('split') != 0 or current.get('dividend') != 0:
                raise ValueError('新增行情涉及公司行动，须独立审核')
            continue
        if current.keys() != baseline.keys() or any(
                baseline[k] != current[k] for k in baseline if k not in ('open', 'adj_open')):
            raise ValueError('历史行情含其他字段变更，不能自动核准')
        if day in changed_days and (day >= snapshot['requested_target']
                or current.get('split') != 0 or current.get('dividend') != 0
                or any(row['adj_open'] != row['open'] * row['adj_close'] / row['close']
                       for row in (baseline, current))):
            raise ValueError('修订涉及当日、公司行动或复权开盘口径不符')
    check_account_opens(conn, dates)
    return changes


def check_account_opens(conn, dates):
    # Seed trades live on historical account points; simulated executions and pending orders
    # are recorded separately. Check every version and friction/strategy for each changed day.
    for day in dates:
        trades = conn.execute('SELECT payload FROM tracking_accounts WHERE date=?', (day,))
        if any(json.loads(row[0]).get('trades') for row in trades):
            raise ValueError('修订涉及回测或模拟成交，须独立审核')
        executions = conn.execute('SELECT payload FROM tracking_executions WHERE execution_date=?', (day,))
        if any(json.loads(row[0]).get('status') != 'skipped' for row in executions):
            raise ValueError('修订涉及已执行的模拟成交，须独立审核')
        unresolved = conn.execute("""SELECT d.payload FROM tracking_decisions d
            LEFT JOIN tracking_executions e USING(version,friction,strategy,execution_date)
            WHERE d.execution_date=? AND e.execution_date IS NULL""", (day,))
        if any(json.loads(row[0]).get('status') != 'skipped' for row in unresolved):
            raise ValueError('修订涉及未结算的开盘计划，须独立审核')


def _verify_file(path, fingerprint):
    if len(fingerprint) != 64 or any(c not in '0123456789abcdef' for c in fingerprint):
        raise ValueError('原始修订证据文件与回执不匹配')
    if path.name == fingerprint + '.gz':
        import gzip

        from .tiingo_prices import CACHE
        if path.resolve(strict=True) != CACHE.resolve() / 'objects' / path.name:
            raise ValueError('Tiingo 修订证据须来自已核验的行情缓存')
        raw = gzip.decompress(path.read_bytes())
    elif path.name == fingerprint + '.json':
        raw = path.read_bytes()
    else:
        raise ValueError('原始修订证据文件与回执不匹配')
    if hashlib.sha256(raw).hexdigest() != fingerprint:
        raise ValueError('原始修订证据指纹不匹配')
    return raw


def _capture_proof(snapshot, changes, now):
    capture = Path(snapshot['capture_path']).resolve(strict=True)
    raw_snapshot = _verify_file(capture, capture.stem)
    if json.loads(raw_snapshot).get('snapshot') != {k: v for k, v in snapshot.items() if k != 'capture_path'}:
        raise ValueError('修订审核未绑定完整采集快照')
    target = snapshot['requested_target']
    wanted = {c['date'] for c in changes} | {target}
    expected = {r['date']: r for r in snapshot['prices'] if r['date'] in wanted}
    if snapshot.get('source') == 'tiingo':
        from .tiingo_prices import CACHE, verify
        receipt = snapshot['price_receipt']
        if (receipt['target'] != target or receipt.get('history_through', target) != target
                or expected.keys() != wanted):
            raise ValueError('Tiingo 修订回执缺少当期或修订日')
        verify(snapshot)
        evidence = {capture: capture.stem}
        for entry in (receipt['identity'], receipt['prices']):
            stamp = datetime.fromisoformat(entry['received_at'])
            if (entry['http'] != 200 or stamp.tzinfo is None or stamp > now
                    or stamp > datetime.fromisoformat(snapshot['collected_at'])):
                raise ValueError('Tiingo 日线回执时间或状态与修订快照不符')
            fingerprint = entry['raw_sha256']
            path = CACHE / 'objects' / (fingerprint + '.gz')
            _verify_file(path, fingerprint)
            evidence[path] = fingerprint
        return evidence

    from .yahoo_history import replay_daily_chart
    observed = set()
    evidence = {}
    for receipt in snapshot.get('price_receipts', []):
        if (receipt.get('interval') != '1d' or receipt.get('http_status') != 200
                or receipt.get('symbol') != snapshot['symbol']):
            continue
        stamp = datetime.fromisoformat(receipt['captured_at'])
        if stamp.tzinfo is None or stamp > now or stamp > datetime.fromisoformat(snapshot['collected_at']):
            raise ValueError('原始日线回执时间与修订快照不符')
        sha = receipt['raw_sha256']
        chart = Path(receipt.get('raw_path') or capture.parent/'prices'/'yahoo-evidence'/(sha + '.json'))
        raw = _verify_file(chart, sha)
        if len(raw) != receipt.get('raw_bytes'):
            raise ValueError('原始日线回执长度不符')
        frame, meta = replay_daily_chart(raw, snapshot['symbol'], snapshot['prices'][0]['date'], target)
        if meta.get('symbol') != snapshot['symbol'] or meta.get('currency') != snapshot['currency']:
            raise ValueError('原始日线标的或币种不符')
        available = set(frame.index.strftime('%Y-%m-%d'))
        for day in wanted & available:
            actual = frame.loc[day]
            if any(actual.get(column) != expected[day][field] for field, column in (
                    ('open', 'Open'), ('close', 'Close'), ('adj_close', 'Adj Close'),
                    ('dividend', 'Dividends'), ('split', 'Stock Splits'))):
                raise ValueError('原始日线与修订数值或公司行动不一致')
            observed.add(day)
        evidence[chart.resolve()] = sha
    if observed != wanted:
        raise ValueError('缺少涵盖修订日及当前收盘的完整原始日线')
    return {capture: capture.stem, **evidence}


def approve_unused_opens(db, model, snapshot, *, now, writer_id, source_proofs):
    """Grant one automatic BRK-B review against a consistent view and an actual price capture."""
    from .source_admission import admit_model, recheck_all

    target = snapshot['requested_target']
    if not automatic_review_enabled(db):
        raise UnreviewedPriceChange(REVISION_BLOCK)
    if (model.SYMBOL != 'BRK-B' or snapshot.get('kind') != 'current_capture' or not source_proofs
            or not snapshot.get('capture_path')):
        raise ValueError('开盘修订须绑定真实完整 BRK-B 采集快照')
    model.validate_snapshot(snapshot, target, now)
    if [p for p, _ in source_proofs] != [p for p, _ in admit_model(snapshot)]:
        raise ValueError('完整快照与来源准入凭证不一致')
    with connection(Path(db)) as conn:
        conn.execute('BEGIN')
        generation = conn.execute('PRAGMA data_version').fetchone()[0]
        activation = json.loads(conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()[0])
        writer = conn.execute("SELECT status,target FROM runs WHERE id=?", (writer_id,)).fetchone()
        if (not writer or tuple(writer) != ('running', target) or activation['model_version'] != model.VERSION
                or activation['model_definition_id'] != digest(model.definition())):
            raise ValueError('修订审核的运行或激活版本已变化')
        previous = latest(conn)
        changes = _unused_opens(conn, previous, snapshot)
        files = _capture_proof(snapshot, changes, now)
        parity = _score_parity(conn, model, changes, verify_bindings=True)
        key = digest([AUTO_VERSION, digest(activation), digest(previous), target, changes])
        receipt = dict(version=AUTO_VERSION, symbol=model.SYMBOL, target=target, status='passed',
                       activation_id=digest(activation), model_definition_id=activation['model_definition_id'],
                       baseline_sha256=digest(previous), changes=changes, daily_path_parity=parity,
                       capture_sha256=digest(snapshot), evidence_files={str(p): sha for p, sha in files.items()},
                       price_sha256=digest(snapshot['prices']), reviewed_at=now.isoformat())
        # Let other writers run during the expensive historical replays. A changed database
        # invalidates this snapshot, including concurrent trades, scores and version changes.
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        if not automatic_review_enabled(db):
            raise UnreviewedPriceChange(REVISION_BLOCK)
        if conn.execute('PRAGMA data_version').fetchone()[0] != generation:
            raise ValueError('修订审核期间运行数据变化，须重新核验')
        for path, fingerprint in files.items():
            _verify_file(path, fingerprint)
        recheck_all(source_proofs)
        conn.execute(SCHEMA)
        saved = conn.execute('SELECT payload FROM price_revision_reviews WHERE id=?', (key,)).fetchone()
        if saved:
            prior = json.loads(saved[0])
            if not _valid_automatic_receipt(key, prior) or not _files_intact(prior):
                raise ValueError('原有修订审核记录校验失败')
            return key
        receipt['evidence_sha256'] = digest(receipt)
        conn.execute('INSERT INTO price_revision_reviews VALUES (?,?,?)',
                     (key, now.isoformat(), json.dumps(receipt, ensure_ascii=False, allow_nan=False)))
    return key


def _valid_automatic_receipt(key, proof):
    return (proof.get('version') == AUTO_VERSION and proof.get('status') == 'passed'
            and key == digest([AUTO_VERSION, proof['activation_id'], proof['baseline_sha256'], proof['target'], proof['changes']])
            and proof.get('evidence_sha256') == digest({k: v for k, v in proof.items() if k != 'evidence_sha256'}))


def _files_intact(proof):
    try:
        files = proof['evidence_files']
        for p, sha in files.items():
            _verify_file(Path(p), sha)
        return bool(files)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def publication_review(conn, target, key):
    # Bind the exact failures only as the newly admitted prices are actually committed.
    blocked = [row[0] for row in conn.execute("""SELECT id FROM runs WHERE target=? AND mode='tracking-close'
        AND status='failed' AND reason=? ORDER BY rowid""", (target, REVISION_BLOCK))]
    return {'id': key, 'cleared_tracking_runs': blocked}


def unresolved_tracking_failures(conn, target, failures):
    if (not any(f['reason'] == REVISION_BLOCK for f in failures)
            or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='price_revision_reviews'").fetchone()):
        return failures
    cleared = set()
    manual_at = None
    activation = conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()
    if not activation:
        return failures
    activation_id = digest(json.loads(activation[0]))
    for key, reviewed_at, payload in conn.execute('SELECT id,reviewed_at,payload FROM price_revision_reviews'):
        proof = json.loads(payload)
        if proof.get('activation_id') != activation_id:
            continue
        if proof.get('version') == AUTO_VERSION and proof.get('target') == target and _valid_automatic_receipt(key, proof):
            publication = conn.execute("""SELECT json_extract(payload,'$.price_revision_review') FROM publications
                WHERE revision=? AND json_extract(payload,'$.price_revision_review.id')=? ORDER BY id DESC LIMIT 1""",
                                       (proof['price_sha256'], key)).fetchone()
            if publication and _files_intact(proof):
                cleared.update(json.loads(publication[0])['cleared_tracking_runs'])
        elif proof.get('version') == 'unused-open-review-v1':
            try:
                saved = json.loads(Path(proof['evidence_path']).read_text())
                if digest(saved) == proof['evidence_sha256'] and saved.get('changes') == proof.get('changes'):
                    manual_at = max(manual_at or reviewed_at, reviewed_at)
            except (OSError, ValueError, KeyError):
                continue
    return [f for f in failures if f['reason'] != REVISION_BLOCK or (
        f['id'] not in cleared and (manual_at is None or (f['finished_at'] or f['started_at']) >= manual_at))]


def account_differences(previous, current):
    """Track execution-sensitive changes separately from the scoring decision."""
    held = dict(previous.get('revision_assessment', {}).get('account_baseline', {}))
    held.update(previous.get('scoring_open_baseline', {}))
    for row in previous['rows']:
        day = row['date']
        if day not in current:
            raise ValueError('账户所需历史行情缺失')
        initial = held.get(day, row)
        if not isinstance(initial, dict):  # precision-only legacy receipts
            initial = {**row, 'open': initial}
        reference = {k: initial.get(k) for k in ('open', 'dividend', 'split')}
        if any(current[day].get(k) != v for k, v in reference.items()):
            held[day] = reference
        else:
            held.pop(day, None)
    return held


def account_revision_issue(conn, prices):
    held = prices.get('revision_assessment', {}).get('account_baseline') or prices.get('scoring_open_baseline')
    if not held:
        return False
    rows = {r['date']:r for r in prices['rows']}
    for day, ref in held.items():
        if day not in rows or (isinstance(ref, dict) and any(
                rows[day].get(k) != ref.get(k) for k in ('dividend', 'split'))):
            return True
    try:
        check_account_opens(conn, held)
    except ValueError:
        return True
    return False

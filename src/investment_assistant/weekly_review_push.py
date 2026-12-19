"""Send one PushPlus summary per verified weekly report via the existing notification worker."""
import hashlib
import json
import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .notification_evidence import clean
from .notification_presentation import _card, _heading, _message, _p
from .notification_store import state
from .pipeline import digest
from .storage import connection
from .weekly_review_archive import read_body, review_path

BEIJING = ZoneInfo('Asia/Shanghai')
LABELS = {'complete': '完整审阅', 'partial': '部分审阅', 'diagnostic': '故障诊断'}
KIND = 'weekly_review'


def _conclusion(markdown):
    # The report format puts the substantive conclusion immediately below this heading.
    blocks = re.split(r'\n\s*\n', markdown.strip())
    located = False
    for i, block in enumerate(blocks):
        if re.search(r'^#{1,6}\s*(深度巡检结论|巡检结论|本周结论|故障诊断|审阅结论|结论)\s*$', block, re.M):
            blocks = blocks[i:]
            located = True
            break
    paragraphs = []
    for block in blocks:
        lines = [v.strip() for v in block.splitlines() if v.strip() and not v.startswith(('#', '|', '```'))]
        if lines:
            paragraphs.append(' '.join(lines))
    if not paragraphs:
        return '本次报告未提供文字结论，请查看完整周报。'
    paragraph = paragraphs[0] if located else next((p for p in paragraphs if p.startswith('**')), paragraphs[0])
    paragraph = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', paragraph)
    paragraph = re.sub(r'(?<![\da-f])[\da-f]{64}(?![\da-f])', '（见报告指纹）', paragraph, flags=re.I)
    paragraph = clean(paragraph.replace('**', '').replace('`', ''), limit=2000)
    return paragraph if len(paragraph) <= 360 else paragraph[:359] + '…'


def render(week, kind, markdown, factor, project=None, research=None):
    title = f'数据巡检周报 · {week} · {LABELS[kind]}'
    layers = []
    if project:
        c = project['coverage']
        layers.append(f"项目核对 {c['checked']}/{c['planned']}，异常 {c['failed']}，缺证 {c['insufficient']}，未检 {c['unchecked']}")
    for layer in ('L3', 'L2'):
        counters = (factor.get('coverage') or {}).get(layer) if factor.get('manifest_sha256') else None
        if counters is None:
            layers.append(f'{layer} 未取得本周可核验的覆盖清单')
            continue
        parts = [f"实查 {counters['checked']}/{counters['planned']}", f"通过 {counters['passed']}",
                 f"异常 {counters['failed']}", f"缺证 {counters['insufficient']}", f"未检 {counters['unchecked']}"]
        for key, label in [('not_applicable', '有据不适用'), ('unexpected', '额外项')]:
            if counters.get(key):
                parts.append(f'{label} {counters[key]}')
        layers.append(layer + '　' + '，'.join(parts))
    if research:
        layers.append(clean(research, limit=350))
    content = _card('AlphaNexus · 数据质量', _heading(LABELS[kind]) + _p(_conclusion(markdown))
                    + ''.join(_p(line) for line in layers))
    return title, _message([content], f'巡检周次 {week}')


def enqueue_verified(db, root, result, review_file, trigger, run_id, now):
    """Only deliver can create an intent marker. Old or controlled receipts never opt in."""
    if result['state'] == 'verified':
        receipt = result['receipt']
        path = review_path(root.resolve(), receipt['review_path'])
        kind, week = 'complete', receipt['week']
        factor = None
        observed_run = receipt['run_id']
    elif result['state'] == 'delivery_verified':
        receipt = json.loads(Path(result['receipt_path']).read_bytes())
        evidence = receipt['evidence']
        path = Path(result['review_path'])
        kind, week = evidence['kind'], evidence['week']
        factor = evidence.get('factor_library', {})
        observed_run = evidence['run_id']
    else:
        raise ValueError('周报尚未通过交付核验')
    if (Path(review_file).is_symlink() or Path(review_file).absolute() != path
            or run_id != observed_run):
        raise ValueError('推送正文或运行与已核验的周报不一致')
    if (receipt.get('summary_push_requested') != str(Path(db).resolve()) or receipt.get('trigger') not in ('scheduled', 'manual')
            or trigger not in ('scheduled', 'manual')):
        return {'status': 'not_requested'}
    raw = read_body(root, path)
    body_hash = hashlib.sha256(raw).hexdigest()
    if body_hash != receipt['review_sha256']:
        raise ValueError('推送摘要所用周报正文的指纹已变化')
    if factor is None:
        from .weekly_review import _read_report
        with connection(db, readonly=True) as conn:
            report = _read_report(conn, observed_run)
        factor = report.get('factor_library', {})
        if proof := receipt.get('factor_supplement'):
            from .factor_weekly_supplement import read
            factor = read(db, report, datetime.fromisoformat(receipt['reviewed_at']), expected=proof)['factor_library']
    project = receipt.get('evidence', receipt).get('project')
    try:
        from .research_delivery import supplement
        research = supplement(db, week)
    except (ImportError, KeyError, OSError, ValueError, sqlite3.Error):
        logging.getLogger(__name__).warning('研究月报未能核验，继续交付独立周报')
        research = None
    title, content = render(week, kind, raw.decode('utf-8'), factor, project, research)
    evidence_id = (result['receipt']['snapshot_sha256'] if kind == 'complete'
                   else Path(result['receipt_path']).stem)
    identity = 'weekly-review:' + digest([week, kind, evidence_id, body_hash])
    payload = dict(kind=KIND, primary=str(Path(db).resolve()), week=week, review_kind=kind, run_id=observed_run, review_sha256=body_hash,
                   receipt_id=evidence_id, created_at=now.astimezone(UTC).isoformat(),
                   render_sha256=digest([title, content]), title=title, content=content)
    with state(db) as conn:
        conn.execute("INSERT OR IGNORE INTO messages VALUES (?,?,'pending',0,?,?,NULL)", (
            identity, now.astimezone(BEIJING).date().isoformat(), now.astimezone(UTC).isoformat(),
            json.dumps(payload, ensure_ascii=False)))
        row = conn.execute('SELECT status,attempts,receipt FROM messages WHERE id=?', (identity,)).fetchone()
    return dict(id=identity, status=row['status'], attempts=row['attempts'],
                receipt=json.loads(row['receipt']) if row['receipt'] else None)


def recover(db, root, now):
    """A crash after linking a report receipt but before enqueue must not lose its summary."""
    from .weekly_review import verify_publication
    from .weekly_review_delivery import verify_delivery

    with state(db, readonly=True) as conn:
        queued = {r[0] for r in conn.execute(
            """SELECT json_extract(payload,'$.receipt_id') FROM messages
               WHERE id LIKE 'weekly-review:%' AND json_valid(payload)""")}
    for folder in ('receipts', 'deliveries'):
        for path in (root / folder).glob('*.json'):
            if path.is_symlink() or path.stem in queued:
                continue
            try:
                saved = json.loads(path.read_bytes())
                if saved.get('summary_push_requested') != str(Path(db).resolve()) or saved.get('trigger') not in ('manual', 'scheduled'):
                    continue
                if folder == 'receipts':
                    if saved['snapshot_sha256'] in queued or datetime.fromisoformat(saved['reviewed_at']) > now:
                        continue
                    result = verify_publication(db, root, datetime.fromisoformat(saved['reviewed_at']))
                    if result['state'] != 'verified' or result['receipt'] != saved:
                        continue
                    body, run = saved['review_path'], saved['run_id']
                else:
                    result = verify_delivery(db, root, now, path)
                    body, run = result['review_path'], result['run_id']
                enqueue_verified(db, root, result, body, saved['trigger'], run, now)
            except (ValueError, KeyError, TypeError, AttributeError, OSError, EOFError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning('周报推送回执待核验 %s (%s)', path.name, type(exc).__name__)


def dispatch(db, sender, now):
    """Claim before external submission; only explicit rejections may be retried."""
    now = now.astimezone(UTC)
    day = now.astimezone(BEIJING).date().isoformat()
    with state(db) as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("""UPDATE messages SET status='ambiguous',
            receipt=json_object('acceptance','unknown','reason','send_interrupted',
                                'attempt',attempts,'claimed_at',next_at,'checked_at',?)
            WHERE id LIKE 'weekly-review:%' AND status='sending' AND julianday(next_at)<=julianday(?)""",
            (now.isoformat(), (now-timedelta(minutes=5)).isoformat()))
        conn.execute("""UPDATE messages SET status='expired'
            WHERE id LIKE 'weekly-review:%' AND status='failed' AND day<? AND attempts<3""", (day,))
        row = conn.execute("""SELECT * FROM messages WHERE id LIKE 'weekly-review:%'
            AND status IN ('pending','failed') AND attempts<3 AND julianday(next_at)<=julianday(?)
            ORDER BY rowid LIMIT 1""", (now.isoformat(),)).fetchone()
        if row is None:
            return []
        attempt = row['attempts'] + 1
        try:
            payload = json.loads(row['payload'])
            identity = digest([payload['week'], payload['review_kind'], payload['receipt_id'], payload['review_sha256']])
            if (row['id'] != 'weekly-review:' + identity or payload['kind'] != KIND or payload['primary'] != str(Path(db).resolve())
                    or payload['render_sha256'] != digest([payload['title'], payload['content']])):
                raise ValueError('周报绑定已变化')
        except (ValueError, KeyError, TypeError):
            invalid = dict(acceptance='not_sent', reason='weekly_review_payload_invalid', checked_at=now.isoformat())
            conn.execute("UPDATE messages SET status='invalid',receipt=? WHERE id=?", (json.dumps(invalid), row['id']))
            return [dict(id=row['id'], status='invalid', receipt=invalid)]
        conn.execute("UPDATE messages SET status='sending',attempts=?,day=?,next_at=? WHERE id=?",
                     (attempt, day, now.isoformat(), row['id']))
    try:
        receipt = sender.send(payload['title'], payload['content'])
        if not isinstance(receipt, dict):
            raise ValueError('invalid transport receipt')
    except Exception as exc:
        receipt = dict(acceptance='unknown', reason='sender_failed_after_claim', error_type=type(exc).__name__)
    status = {'accepted': 'accepted', 'rejected': 'failed'}.get(receipt.get('acceptance') or '', 'ambiguous')
    receipt.update(checked_at=now.isoformat(), attempt=attempt, human_receipt='unverified')
    with state(db) as conn:
        conn.execute('BEGIN IMMEDIATE')
        updated = conn.execute("""UPDATE messages SET status=?,receipt=?,next_at=?
            WHERE id=? AND status='sending' AND attempts=?""",
            (status, json.dumps(receipt), (now+timedelta(seconds=(60, 300, 1800)[attempt-1])).isoformat(), row['id'], attempt))
        if not updated.rowcount:
            existing = conn.execute('SELECT status,attempts,receipt FROM messages WHERE id=?', (row['id'],)).fetchone()
            status, stored = existing['status'], json.loads(existing['receipt'] or '{}')
            if status == 'ambiguous' and existing['attempts'] == attempt:
                stored['late_response'] = receipt
                conn.execute('UPDATE messages SET receipt=? WHERE id=?', (json.dumps(stored), row['id']))
            receipt = stored
    return [{'id': row['id'], 'status': status, 'receipt': receipt}]

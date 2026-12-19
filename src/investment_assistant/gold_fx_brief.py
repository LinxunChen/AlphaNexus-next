"""The committed Tiingo reference visible at a gold observation or evening brief cutoff."""

import json
import sqlite3
from datetime import datetime
from math import isfinite

from .asset_catalog import DATASETS
from .dashboard_metrics import project_metric
from .storage import connection
from .tiingo_fx import KEY, verify


def includes_gold(batch):
    evidence = batch['evidence']
    return batch['market'] == 'CN' and any(score['symbol'] == '518850'
            for field in ('scores', 'ai_scores') for score in evidence.get(field, ()))


def visible_publication(conn, as_of, *, run_id=None):
    """Later same-day revisions must not hide the last version already published."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dashboard_publications'").fetchone():
        return None
    sql = """SELECT published_at,payload FROM dashboard_publications
        WHERE key=? AND julianday(published_at)<=julianday(?)"""
    params = [KEY, as_of.isoformat()]
    if run_id is not None:
        sql += ' AND run_id=?'
        params.append(run_id)
    rows = conn.execute(sql + ' ORDER BY id DESC', params)
    for row in rows:
        try:
            published = datetime.fromisoformat(row['published_at'])
            if published.tzinfo is None:
                return None
        except (ValueError, TypeError):
            return None
        # SQLite's julianday rounds to milliseconds. Preserve the exact Python boundary.
        if published > as_of:
            continue
        try:
            saved = json.loads(row['payload'])
            collected = datetime.fromisoformat(saved['collected_at'])
        except (TypeError, ValueError, KeyError):
            return None
        proof = saved.get('source_admission')
        if (not isinstance(proof, dict) or saved.get('source') != 'tiingo-fx' or saved.get('subject') != 'USDCNY'
                or saved.get('key') != KEY or saved.get('published_at') != row['published_at']
                or proof.get('binding') != 'dashboard/' + KEY
                or (run_id is not None and saved.get('run_id') != run_id)):
            return None
        if collected.tzinfo is None or collected > published:
            return None
        try:
            return saved if verify(saved) == proof.get('publication_proof') else None
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
    return None


def freeze_brief_quote(primary, session, as_of):
    summary = {'key': KEY, 'source': 'tiingo-fx', 'as_of': as_of.isoformat(), 'date': None, 'value': None}
    try:
        with connection(primary, readonly=True) as conn:
            saved = visible_publication(conn, as_of)
        if saved is None:
            return summary
        metric = project_metric(KEY, DATASETS[KEY], saved, None,
                                {'read_at': as_of.isoformat(), 'expected_session': session, 'closed_session': session})
        amount = metric.get('value')
        if metric.get('date') and metric['date'] <= session and amount is not None and type(amount) in (int, float) and isfinite(amount) and amount > 0:
            summary.update(date=metric['date'], value=amount, collected_at=saved['collected_at'],
                           published_at=saved['published_at'], revision=saved['revision'], run_id=saved['run_id'])
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        # A missing display quote must never stop a scheduled score brief.
        pass
    return summary


def brief_quote_text(quote, *, compact=False):
    if quote.get('value') is None:
        return 'USD/CNY · 截至简报生成时尚无已核实的 Tiingo 日度参考价。'
    from .dashboard_presentation import number
    date = quote['date'][5:]
    caption = date if compact else f'报价 {date}，Tiingo'
    return f"USD/CNY {number(quote['value'], key=KEY)}（{caption}）"

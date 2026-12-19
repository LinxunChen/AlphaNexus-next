"""Small, best-effort progress journal for an active program inspection."""
import sqlite3
from datetime import datetime

from .storage import connection

STAGES = {
    'snapshot_copy': '生成数据快照',
    'snapshot_read': '读取数据和原始记录',
    'source_release': '核对来源发布时间',
    'product_projection': '读取历史检查和量化评分',
    'dataset_checks': '核对行情和指标',
    'model_checks': '核对量化评分',
    'observation_checks': '核对观察模型和账户',
    'report_save': '保存检查报告',
}


def mark(path, run_id, stage, at):
    try:
        with connection(path) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS inspection_progress(run_id TEXT PRIMARY KEY,stage TEXT NOT NULL,changed_at TEXT NOT NULL)')
            conn.execute('INSERT OR REPLACE INTO inspection_progress VALUES (?,?,?)', (run_id, stage, at.isoformat()))
    except (OSError, sqlite3.Error):
        # Missing progress must not change the inspection conclusion.
        pass


def describe(conn, run, now):
    if run['status'] != 'running' or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='inspection_progress'").fetchone():
        return None
    row = conn.execute('SELECT stage,changed_at FROM inspection_progress WHERE run_id=?', (run['id'],)).fetchone()
    if not row or row['stage'] not in STAGES or datetime.fromisoformat(row['changed_at']) > now:
        return None
    seconds = max(0, int((now - datetime.fromisoformat(run['started_at'])).total_seconds()))
    elapsed = f'{seconds // 60}分{seconds % 60}秒' if seconds >= 60 else f'{seconds}秒'
    return f'检查正在进行：{STAGES[row["stage"]]}，本轮已用{elapsed}'

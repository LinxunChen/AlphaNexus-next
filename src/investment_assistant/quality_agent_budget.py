"""Shared durable admission for autonomous investigations, separate from source budgets."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

DAILY_RUNS = 4
MAX_TURNS = 8


def reserve(conn, now):
    """Caller holds BEGIN IMMEDIATE and inserts the run before releasing the lock."""
    day = now.astimezone(ZoneInfo('Asia/Shanghai')).date()
    used = 0
    for row in conn.execute('SELECT payload FROM quality_agent_runs'):
        started = json.loads(row[0]).get('started_at')
        if started and datetime.fromisoformat(started).astimezone(ZoneInfo('Asia/Shanghai')).date() == day:
            used += 1
    row = conn.execute("SELECT value FROM settings WHERE key='llm_cooldown_until'").fetchone()
    cooldown = row[0] if row else None
    blocked = bool(cooldown and now < datetime.fromisoformat(cooldown))
    return {'allowed': used < DAILY_RUNS and not blocked, 'day': str(day), 'used': used,
            'limit': DAILY_RUNS, 'max_turns': MAX_TURNS, 'cooldown_until': cooldown,
            'reason': '远程调用暂时熔断；常规采集和通知继续' if blocked else '今日自主调查额度已用完；常规采集和通知继续' if used >= DAILY_RUNS else None}

"""Current publisher release evidence; never a historical first-available time."""

import hashlib
import json
import math
import re
from datetime import UTC, datetime, timedelta
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup


def _seal(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def parse_fred_release(raw: bytes, key: str, now: datetime) -> dict:
    page = BeautifulSoup(raw, 'html.parser')
    if not page.title or f'({key})' not in page.title.get_text():
        raise ValueError('FRED release identity mismatch')
    meta = page.find(id='mobile-meta-col')
    if meta is None:
        raise ValueError('FRED release metadata missing')
    value = meta.select_one('.series-meta-observation-value')
    next_tag = meta.select_one('.updated-text[title]')
    updated = next((str(e['title']) for e in meta.find_all(title=True) if re.search(r'\d:\d\d [AP]M C[DS]T$', str(e['title']))), None)
    if value is None or value.parent is None or next_tag is None or updated is None:
        raise ValueError('FRED release metadata incomplete')
    day = re.search(r'(\d{4}-\d{2}-\d{2}):', value.parent.get_text())
    if day is None:
        raise ValueError('FRED observation date missing')
    stamp, tz = updated.rsplit(' ', 1)
    instant = datetime.strptime(stamp, '%b %d, %Y %I:%M %p').replace(tzinfo=ZoneInfo('America/Chicago'))
    number = float(value.get_text(strip=True).replace(',', ''))
    next_date = datetime.strptime(str(next_tag['title']), '%b %d, %Y').date().isoformat()
    if instant.tzname() != tz or instant > now or not math.isfinite(number) or day[1] > instant.date().isoformat() or next_date < instant.date().isoformat():
        raise ValueError('FRED release dates/number invalid')
    evidence = {'status': 'verified', 'series_id': key, 'last_observation_date': day[1], 'last_value': number,
                'provider_updated_at': instant.astimezone(UTC).isoformat(), 'next_release_date': next_date,
                'checked_at': now.isoformat(), 'url': 'https://fred.stlouisfed.org/series/' + key,
                'raw_sha256': hashlib.sha256(raw).hexdigest(),
                'meaning': '当前版本更新时间与下次发布日；不证明历史首次可用时刻'}
    return {**evidence, 'evidence_id': _seal(evidence)}


def collect_fred_release(key: str) -> dict:
    try:
        with urlopen('https://fred.stlouisfed.org/series/' + key, timeout=20) as response:
            if response.geturl() != 'https://fred.stlouisfed.org/series/' + key:
                raise ValueError('FRED release redirect')
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError('FRED release response too large')
        return parse_fred_release(raw, key, datetime.now(UTC))
    except (OSError, ValueError, TypeError, KeyError):
        return {'status': 'unavailable', 'series_id': key, 'reason': '发布元数据未核验，不能据此放宽时效'}


def publication_wait(item: dict, key: str, now: datetime, day: str | None) -> dict | None:
    state = release_status(item, key, now, day)
    return state['evidence'] if state and state['status'] == 'wait' else None


def release_deadline(evidence: dict) -> datetime:
    """One expiry rule for validated publisher evidence and report projections."""
    checked = datetime.fromisoformat(evidence['checked_at'])
    next_date = datetime.fromisoformat(evidence['next_release_date']).date()
    zone = ZoneInfo('America/Chicago')
    deadline = min(checked + timedelta(hours=26),
                   datetime.combine(next_date, datetime.min.time(), zone))
    if checked.astimezone(zone).date() == next_date:
        deadline = min(checked + timedelta(hours=6),
                       datetime.combine(next_date + timedelta(days=1), datetime.min.time(), zone))
    return deadline


def release_status(item: dict, key: str, now: datetime, day: str | None) -> dict | None:
    """An expired publisher receipt is a verification gap, not confirmed lateness."""
    evidence = item.get('release_evidence') or {}
    body = {k: v for k, v in evidence.items() if k != 'evidence_id'}
    if evidence.get('status') != 'verified' or evidence.get('series_id') != key or evidence.get('evidence_id') != _seal(body):
        return None
    try:
        checked = datetime.fromisoformat(evidence['checked_at'])
        next_date = datetime.fromisoformat(evidence['next_release_date']).date()
        if checked.tzinfo is None or checked > now or evidence['last_observation_date'] != day:
            return None
        rows = item.get('observations', [])
        match = next((r.get('value') for r in reversed(rows) if r.get('date') == day), None)
        if match is None or float(match) != evidence['last_value']:
            return None
        deadline = release_deadline(evidence)
        current = now < deadline
        # A calendar date makes no intraday release-time promise. Lateness is
        # confirmed only by a fresh publisher check after that date has ended.
        late = now.astimezone(ZoneInfo('America/Chicago')).date() > next_date and checked >= (
            datetime.combine(next_date+timedelta(days=1), datetime.min.time(), ZoneInfo('America/Chicago')))
        recheck = deadline if checked >= deadline-timedelta(hours=1) else deadline-timedelta(hours=1)
        return {'status': 'wait' if current else 'late' if late else 'verification_due',
                'evidence': evidence, 'valid_until': deadline.isoformat(),
                'recheck_at': recheck.isoformat()}
    except (ValueError, KeyError, TypeError):
        return None


def read_release_checks(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        return {}
    row = conn.execute("SELECT json_extract(payload,'$.release_checks') FROM quality_reports ORDER BY rowid DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def with_release_check(item, key, checks):
    """Overlay independent release receipts, never rewrite the source publication."""
    receipt = (checks.get(key) or {}).get('evidence') or {}
    original = item.get('publication_release_evidence', item.get('release_evidence')) or {}
    current = item.get('release_evidence') or {}
    if (receipt.get('status') == 'verified' and receipt.get('series_id') == key
            and receipt.get('checked_at', '') >= current.get('checked_at', '')):
        return {**item, 'publication_release_evidence': original, 'release_evidence': receipt}
    return item


def release_candidates(saved, scores, *, required_series=None):
    candidates = {key: item for key, item in saved.items() if item and item.get('source') == 'fred'}
    for attempt in scores.get('attempts', []):
        for key, item in attempt['payload'].get('input_refresh', {}).get('series', {}).items():
            if required_series is not None and key not in required_series:
                continue
            evidence = item.get('release_evidence')
            if evidence and evidence.get('checked_at', '') >= (candidates.get(key, {}).get('release_evidence') or {}).get('checked_at', ''):
                candidates[key] = {'release_evidence': evidence, 'observations': [
                    {'date': item['date'], 'value': item.get('value')}]}
    return candidates


def refresh_release_checks(candidates, previous, now, source, *, clock=None):
    """Metadata only, at most three attempts per evidence deadline, persisted in reports."""
    checks = dict(previous)
    fetch = getattr(source, 'fetch_release', None)
    for key, raw in candidates.items():
        item = with_release_check(raw, key, checks)
        day = next((r['date'] for r in reversed(item.get('observations', [])) if r.get('value') is not None), None)
        state = release_status(item, key, now, day)
        if not state or state['status'] == 'late':
            continue
        before = checks.get(key) or {}
        window = state['valid_until']
        same = before.get('window') == window and not before.get('resolved')
        attempts = before.get('attempts', 0) if same else 0
        due = before.get('next_check_at') if same else state['recheck_at']
        if attempts >= 3 or due is None or now < datetime.fromisoformat(due):
            continue
        try:
            evidence = fetch(key) if fetch else {'status': 'unavailable', 'series_id': key}
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            evidence = {'status': 'unavailable', 'series_id': key}
        if not isinstance(evidence, dict):
            evidence = {'status': 'unavailable', 'series_id': key}
        finished = (clock or (lambda: datetime.now(UTC)))() if fetch else now
        # Verify the receipt seal/time even when the publisher has advanced to
        # another observation. That advance must not grant the old value a wait.
        validated = release_status({'release_evidence': evidence, 'observations': [
            {'date': evidence.get('last_observation_date'), 'value': evidence.get('last_value')}]},
            key, finished, evidence.get('last_observation_date'))
        attempts += 1
        valid = validated is not None
        next_at = finished+timedelta(hours=1)
        successful_wait = validated is not None and validated['status'] == 'wait'
        if validated is not None and validated['status'] == 'wait':
            next_at = datetime.fromisoformat(validated['recheck_at'])
        checks[key] = {'window': window, 'attempts': attempts, 'checked_at': finished.isoformat(),
                       'status': 'verified' if valid else 'unavailable',
                       'evidence': evidence if valid else item.get('release_evidence'),
                       'resolved': successful_wait,
                       'exhausted': attempts >= 3 and not successful_wait,
                       'next_check_at': next_at.isoformat() if attempts < 3 or successful_wait else None}
    return checks


def release_recheck_at(candidates, checks, now):
    due = []
    for key, raw in candidates.items():
        item = with_release_check(raw, key, checks)
        day = next((r['date'] for r in reversed(item.get('observations', [])) if r.get('value') is not None), None)
        state = release_status(item, key, now, day)
        if not state or state['status'] == 'late':
            continue
        receipt = checks.get(key) or {}
        when = receipt.get('next_check_at') if receipt.get('window') == state['valid_until'] and not receipt.get('resolved') else state['recheck_at']
        if when:
            due.append(when)
    return min(due, key=datetime.fromisoformat) if due else None

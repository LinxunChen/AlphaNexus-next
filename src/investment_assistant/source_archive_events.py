"""Read source incidents from the independent gold FX worker's existing immutable receipts."""

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta

from . import gold_dollar_basket_ecb as gold
from .pipeline import digest

SCOPES = {
    "ECB history": "ECB/eurofxref-hist.zip",
    "ECB daily PDF": "ECB/eurofxref-daily-pdf",
    "Banca d'Italia": "Banca-d-Italia/dailyTimeSeries",
}
DATASET = "黄金量化评分的欧元参考汇率"


def receipt_events(raw, identity, day):
    if hashlib.sha256(raw).hexdigest() != identity:
        raise ValueError("黄金汇率收件指纹不符")
    receipt = json.loads(raw)
    if receipt["day"] != day or receipt["version"] != gold.VERSION:
        return []
    stamp = datetime.fromisoformat(receipt["received_at"])
    if stamp.utcoffset() is None:
        raise ValueError("黄金汇率收件缺少时区")
    if receipt.get("status") == "blocked":
        # A missing daily PDF during its publication window and a value mismatch are not outages.
        match = re.fullmatch(
            r"ValueError: (ECB history|ECB daily PDF|Banca d'Italia) HTTP (401|403|5[0-9]{2})",
            receipt.get("reason", ""),
        )
        if not match:
            return []
        name, status = match.groups()
        facts = [(SCOPES[name], "refused" if status in {"401", "403"} else status, stamp.isoformat())]
    else:
        # The standalone worker commits these receipts only after decode() has checked the complete target.
        inputs = receipt["inputs"]
        if {r["source"] for r in inputs} != set(SCOPES):
            return []
        facts = [
            (scope, "ok", max(r["received_at"] for r in inputs if r["source"] == name))
            for name, scope in SCOPES.items()
        ]
    return [
        dict(
            id=digest([identity, scope]),
            at=at,
            scope=scope,
            dataset=DATASET,
            target=day,
            kind=kind,
            rowid=0,
            last_good=None,
        )
        for scope, kind, at in facts
    ]


def collect(primary, conn, now):
    directory = gold.default_store(primary) / "receipts"
    if not directory.is_dir():
        return []
    today = now.astimezone(gold.shared.CN).date()
    conn.execute("CREATE TABLE IF NOT EXISTS endpoint_archive_days(day TEXT PRIMARY KEY, modified INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS endpoint_archive_receipts(id TEXT PRIMARY KEY)")
    latest = conn.execute("SELECT max(day) FROM endpoint_archive_days").fetchone()[0]
    first = datetime.fromisoformat(latest).date() if latest else today - timedelta(days=1)
    events = []
    for offset in range((today - first).days + 1):
        day = (first + timedelta(days=offset)).isoformat()
        folder = directory / day
        modified = folder.stat().st_mtime_ns if folder.is_dir() else 0
        saved = conn.execute("SELECT modified FROM endpoint_archive_days WHERE day=?", (day,)).fetchone()
        if saved and saved[0] == modified:
            continue
        complete = True
        for path in sorted(folder.glob("*.json")):
            receipt_id = path.stem.rsplit("-", 1)[-1]
            if not re.fullmatch("[0-9a-f]{64}", receipt_id):
                continue
            if conn.execute("SELECT 1 FROM endpoint_archive_receipts WHERE id=?", (receipt_id,)).fetchone():
                continue
            try:
                findings = receipt_events(path.read_bytes(), receipt_id, day)
            except (ValueError, KeyError, TypeError) as exc:
                logging.getLogger(__name__).warning("黄金汇率收件 %s 无法读取 (%s)", receipt_id, type(exc).__name__)
                continue
            if any(datetime.fromisoformat(e["at"]) > now for e in findings):
                complete = False
                continue
            events.extend(findings)
            conn.execute("INSERT INTO endpoint_archive_receipts VALUES(?)", (receipt_id,))
        if complete:
            conn.execute("INSERT OR REPLACE INTO endpoint_archive_days VALUES(?,?)", (day, modified))
    return events

"""Retain provider editions and support bounded historical policies during replay."""

from decimal import Decimal


class RevisionLimitError(ValueError):
    def __init__(self, message, bounds):
        super().__init__(message)
        self.bounds = bounds


def revised_values(previous, received, earlier_ranges, *, since, point_limit, window_limit, through=None):
    """Return changed values plus historical bounds. Incremental changes cannot reset a bound."""
    bounds = {d: list(pair) for d, pair in earlier_ranges.items() if d >= since}
    changes = {}
    for day, value in received.items():
        if value is None:
            raise ValueError(f"{day} 来源缺值")
        old = previous.get(day)
        if old == value:
            continue
        changes[day] = value
        if old is not None and day >= since:
            lo, hi = bounds.get(day, (old, old))
            bounds[day] = [min(old, value, lo), max(old, value, hi)]
    spans = {
        day: Decimal(str(hi)) - Decimal(str(lo))
        for day, (lo, hi) in bounds.items()
        if through is None or day <= through
    }
    total = sum(spans.values(), Decimal(0))
    if ((point_limit is not None and any(delta > point_limit for delta in spans.values()))
            or (window_limit is not None and total > window_limit)):
        diffs = "、".join(f"{day} {delta}" for day, delta in sorted(spans.items()))
        raise RevisionLimitError(f"历版差额超限（{diffs}），窗口累计 {total}", bounds)
    return changes, bounds, total


def register(conn, identity, rows, *, received_at, visible_at, original):
    """Content lives in its original archive. An identical delivery only adds a receipt."""
    from datetime import UTC, datetime

    from .pipeline import digest

    if (
        any(not isinstance(x, str) or not x for x in identity)
        or len(identity) != 5
        or not rows
        or not isinstance(received_at, str)
        or not isinstance(visible_at, str)
    ):
        return
    received, visible = datetime.fromisoformat(received_at), datetime.fromisoformat(visible_at)
    if received.utcoffset() is None or visible.utcoffset() is None or received > visible:
        return
    series = digest(identity)
    items = digest(rows)
    conn.execute("""CREATE TABLE IF NOT EXISTS source_vintage_versions(
        series TEXT, content TEXT, source TEXT, endpoint TEXT, subject TEXT, field TEXT, unit TEXT,
        first_day TEXT,last_day TEXT,original TEXT NOT NULL, PRIMARY KEY(series,content))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS source_vintage_receipts(
        series TEXT, content TEXT, received_at TEXT, visible_at TEXT, original TEXT,
        PRIMARY KEY(series,original))""")
    conn.execute("CREATE INDEX IF NOT EXISTS vintage_receipt_original ON source_vintage_receipts(original)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS vintage_receipt_asof ON source_vintage_receipts(series,received_at,visible_at)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO source_vintage_versions VALUES(?,?,?,?,?,?,?,?,?,?)",
        (series, items, *identity, rows[0].get("date"), rows[-1].get("date"), original),
    )
    conn.execute(
        "INSERT OR IGNORE INTO source_vintage_receipts VALUES(?,?,?,?,?)",
        (
            series,
            items,
            received.astimezone(UTC).isoformat(timespec="microseconds"),
            visible.astimezone(UTC).isoformat(timespec="microseconds"),
            original,
        ),
    )


def dashboard_receipt(conn, key, pub):
    from urllib.parse import urlsplit

    metadata = pub.get("source_url", "")
    address = urlsplit(metadata)
    identity = [
        pub.get("source"),
        address.hostname + address.path if address.hostname else "",
        pub.get("subject") or pub.get("symbol"),
        pub.get("source_metric") or key,
        pub.get("unit") or (pub["currency"] + "/share" if pub.get("currency") else None),
    ]
    rows = pub.get("observations") or pub.get("rows")
    register(
        conn, identity, rows, received_at=pub["collected_at"], visible_at=pub["published_at"], original=pub["run_id"]
    )


def snapshot_receipts(conn, snapshot, decision):
    if not snapshot or not decision.get("snapshot_id"):
        return
    for field, item in (snapshot.get("series") or {}).items():
        if not isinstance(item, dict):
            continue
        identity = (
            item.get("source"),
            item.get("endpoint") or item.get("source_version"),
            item.get("object"),
            field,
            item.get("unit"),
        )
        register(
            conn,
            identity,
            item.get("observations"),
            received_at=item.get("collected_at"),
            visible_at=decision["checked_at"],
            original=decision["snapshot_id"],
        )


def latest_dashboard_row(conn, key, row, cutoff):
    """Honor the selected feed and its actual receipt clock, including a delayed out-of-order commit."""
    if not row or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='source_vintage_receipts'").fetchone():
        return row
    version = conn.execute(
        """SELECT r.series FROM source_vintage_receipts r
        JOIN dashboard_publications p ON p.run_id=r.original WHERE p.id=? AND p.key=?""",
        (row["id"], key),
    ).fetchone()
    if not version:
        return row
    selected = conn.execute(
        """SELECT p.id FROM source_vintage_receipts r JOIN dashboard_publications p
        ON p.run_id=r.original WHERE r.series=? AND p.key=? AND r.visible_at<=? AND r.received_at<=?
        ORDER BY r.received_at DESC,r.visible_at DESC,p.id DESC LIMIT 1""",
        (version[0], key, cutoff, cutoff),
    ).fetchone()
    if not selected or selected[0] == row["id"]:
        return row
    return conn.execute(
        "SELECT id,published_at,revision,payload FROM dashboard_publications WHERE id=?", (selected[0],)
    ).fetchone()


def checked_dashboard_row(conn, key, row, cutoff):
    """Enforce unambiguous receipts for scores. Frozen screening plans keep their registered reader."""
    selected = latest_dashboard_row(conn, key, row, cutoff)
    if not selected or cutoff < "2026-12-14T16:00:00.000000+00:00":
        return selected
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='source_vintage_receipts'").fetchone():
        return selected
    clash = conn.execute(
        """SELECT 1 FROM dashboard_publications p
           JOIN source_vintage_receipts r ON p.run_id=r.original
           JOIN source_vintage_receipts other ON r.series=other.series AND r.received_at=other.received_at
           JOIN dashboard_publications alternate ON alternate.run_id=other.original AND alternate.key=p.key
           WHERE p.id=? AND p.key=? AND r.received_at<=? AND r.visible_at<=? AND other.visible_at<=?
             AND r.content<>other.content LIMIT 1""",
        (selected["id"], key, cutoff, cutoff, cutoff),
    ).fetchone()
    if clash:
        raise ValueError("同一来源、同一收件时点存在冲突的观察值")
    return selected

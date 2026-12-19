"""Read-only product, original score, snapshot, account and active input parity at one common cutoff."""

import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

from investment_assistant.factor_catalog import eligible_fields, fingerprint
from investment_assistant.factor_production import _active_route
from investment_assistant.product import read_product
from investment_assistant.storage import connection
from investment_assistant.web_read_cache import WebReadCache
from investment_assistant.weekly_project import product_evidence


def digest_rows(conn, table):
    result = hashlib.sha256()
    count = 0
    for row in conn.execute("SELECT id FROM " + table + " ORDER BY id"):
        result.update(row[0].encode())
        count += 1
    return dict(count=count, hash=result.hexdigest())


def check(db, now):
    cache = WebReadCache()
    try:
        with cache.scope():
            p = read_product(db, now, include_overview=False, include_evidence=False)
            products = product_evidence(p)
            for a in p["assets"]:
                sym = a["symbol"]
                route = _active_route(db, sym, now)
                row = products[sym]
                if row["version"] != route["model_version"] or not row["record_id"]:
                    raise ValueError("产品与原分版本不一致 " + sym)
                tracking = (a.get("tracking") or {}).get("scenarios", [])
                if len(tracking) != 9 or any(not x.get("points") for x in tracking):
                    raise ValueError("缺少模拟账户 " + sym)
                with connection(Path(route["path"]), readonly=True) as conn:
                    original = conn.execute(
                        "SELECT snapshot_id,payload FROM score_records WHERE id=? AND record_kind='original'",
                        (row["record_id"],),
                    ).fetchone()
                    if not original or json.loads(original["payload"])["score"] != row["value"]:
                        raise ValueError("产品与原分不一致 " + sym)
                    row.update(
                        snapshot=original["snapshot_id"],
                        originals=digest_rows(conn, "score_records"),
                        snapshots=digest_rows(conn, "score_snapshots"),
                    )
                row.update(
                    accounts_hash=fingerprint(tracking),
                    history=fingerprint(a["score_history"]["points"]),
                    inputs={use: fingerprint(eligible_fields(now, sym, use)) for use in ("量化评分", "AI评分")},
                )
            if len(products) != 6:
                raise ValueError("缺少在用模型")
            return products
    finally:
        cache.close()


if __name__ == "__main__":
    print(json.dumps(check(Path(sys.argv[1]), datetime.fromisoformat(sys.argv[2]))))

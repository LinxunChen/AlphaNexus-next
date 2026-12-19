"""Confirmed production endpoint incidents, shared by acquisition workers and the PushPlus outbox."""

import json
import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from . import notification_store
from .notification_store import state
from .pipeline import digest
from .storage import connection

LOCAL = ZoneInfo("Asia/Shanghai")
PERMISSIONS = {"expired": "权限已过期", "revoked": "授权已撤销", "entitlement": "缺少接口权限"}
DEFAULT_ENDPOINTS = {
    "fred": "series/observations",
    "tiingo-fx": "tiingo/fx/prices",
    "us-treasury": "daily_treasury_real_yield_curve",
}
OPEND_CALLS = {
    "identity": "opend/Qot_GetStaticInfo",
    "snapshot": "opend/Qot_GetSecuritySnapshot",
    "valuation": "opend/Qot_GetValuationDetail",
}
SOURCES = {"lixinger", "tushare", "tiingo", "futu", "fred", "tiingo-fx", "us-treasury", "yahoo", "yahoo-chart"}


def endpoint(source, api, key):
    if source not in SOURCES:
        return None
    if not api and source == "lixinger":
        from .asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS

        if key in LIXINGER_INDEX_FIELDS:
            api = DATASETS[key]["market"].lower() + "/index/fundamental"
    api = api or DEFAULT_ENDPOINTS.get(source)
    if api and re.fullmatch(r"[a-zA-Z0-9_./{}-]{1,100}", api):
        return source + "/" + api.strip("/")
    return None


def failure_kind(detail):
    if detail.get("network_attempted") is False or detail.get("http_status") == 429:
        return None
    code = detail.get("provider_code")
    reason = detail.get("provider_reason")
    if detail.get("classification") == "permission":
        if reason in PERMISSIONS:
            return reason
        if code in ("invalid_scope", "unauthorized_client"):
            return "entitlement"
    status = detail.get("http_status")
    if detail.get("transport") == "opend" and detail.get("classification") == "permission":
        return "refused"
    if status in (401, 403):
        return "refused"
    if type(status) is int and 500 <= status <= 599:
        return str(status)
    if detail.get("root_type", detail.get("type")) in (
        "TimeoutError",
        "ConnectionResetError",
        "ConnectionRefusedError",
        "ConnectionError",
    ):
        return "transport"
    if detail.get("classification") in ("timeout", "empty_response") or (
        detail.get("classification") == "transport"
        and (
            detail.get("stage") in ("fetch", "http", "transport", "request", "read", "connect", "api_backup")
            or detail.get("source") == "tiingo-fx"
            and not detail.get("stage")
        )
    ):
        return "empty" if detail.get("classification") == "empty_response" else "transport"
    return None


def capture(conn, *, scope, key, target, stamp, event_id, kind, last_good=None):
    if not scope or not kind:
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS endpoint_evidence(
        id TEXT PRIMARY KEY,at TEXT NOT NULL,scope TEXT NOT NULL,dataset TEXT NOT NULL,
        target TEXT NOT NULL,kind TEXT NOT NULL,last_good TEXT)""")
    conn.execute(
        "INSERT OR IGNORE INTO endpoint_evidence VALUES(?,?,?,?,?,?,?)",
        (event_id, stamp, scope, key, target, kind, last_good),
    )


def _schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS endpoint_cursor(path TEXT PRIMARY KEY,position INTEGER NOT NULL)")
    conn.execute("""CREATE TABLE IF NOT EXISTS endpoint_state(scope TEXT PRIMARY KEY,generation TEXT NOT NULL,
        affected TEXT NOT NULL,announced TEXT NOT NULL,first_event TEXT,last_good TEXT)""")


def _registered_routes(primary):
    try:
        return notification_store.model_routes(primary)
    except (sqlite3.Error, OSError) as exc:
        logging.getLogger(__name__).warning("来源告警仅读主库，模型注册暂不可用 (%s)", type(exc).__name__)
        return {"QQQM": primary}


def _collect(primary, conn, now):
    from .source_archive_events import collect as archived_events

    try:
        conn.execute("SAVEPOINT gold_receipts")
        events = archived_events(primary, conn, now)
        conn.execute("RELEASE gold_receipts")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        conn.execute("ROLLBACK TO gold_receipts")
        conn.execute("RELEASE gold_receipts")
        logging.getLogger(__name__).warning("黄金汇率收件暂不可读 (%s)", type(exc).__name__)
        events = []
    for path in set(_registered_routes(primary).values()):
        if not path.is_file():
            continue
        token = str(path.resolve())
        try:
            with connection(path, readonly=True) as source:
                if not source.execute("SELECT 1 FROM sqlite_master WHERE name='endpoint_evidence'").fetchone():
                    continue
                cursor = conn.execute("SELECT position FROM endpoint_cursor WHERE path=?", (token,)).fetchone()
                rows = source.execute(
                    "SELECT rowid,* FROM endpoint_evidence WHERE rowid>? ORDER BY rowid", (cursor[0] if cursor else 0,)
                ).fetchall()
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).warning("本轮暂未读取 %s 的来源告警 (%s)", path.name, type(exc).__name__)
            continue
        if rows:
            events.extend(dict(row) for row in rows)
            conn.execute("INSERT OR REPLACE INTO endpoint_cursor VALUES(?,?)", (token, rows[-1]["rowid"]))
    return sorted(events, key=lambda event: (datetime.fromisoformat(event["at"]), event["rowid"]))


def _observe(conn, e, now, primary):
    scope, key, kind = e["scope"], e["dataset"], e["kind"]
    row = conn.execute("SELECT * FROM endpoint_state WHERE scope=?", (scope,)).fetchone()
    affected = json.loads(row["affected"]) if row else {}
    old_at = affected.get(key, {}).get("at")
    if old_at and datetime.fromisoformat(old_at) > datetime.fromisoformat(e["at"]):
        return
    announced = set(json.loads(row["announced"])) if row else set()
    generation = row["generation"] if row and affected else e["id"]
    last_good = (row["last_good"] if row else None) or e["last_good"]
    if kind == "ok":
        if e["target"] >= affected.get(key, {}).get("target", ""):
            affected.pop(key, None)
            last_good = e["at"]
    else:
        prior = affected.get(key, {})
        count = prior.get("count", 0) + 1
        confirmed = kind in PERMISSIONS or kind == "refused" or count >= 2 or bool(prior.get("confirmed"))
        affected[key] = dict(
            count=count, target=max(e["target"], prior.get("target", "")), at=e["at"], kind=kind, confirmed=confirmed
        )
        confirmed_keys = {k for k, v in affected.items() if v["confirmed"]}
        if confirmed and (confirmed_keys - announced or kind in PERMISSIONS and prior and prior["kind"] != kind):
            announced |= confirmed_keys
            identity = digest(
                ["endpoint-alert", scope, generation, sorted(announced), kind if kind in PERMISSIONS else "failure"]
            )
            title = scope + " · " + PERMISSIONS.get(kind, "访问被拒" if kind == "refused" else "连续请求失败")
            detail = (
                "接口返回 HTTP " + kind
                if kind.isdigit()
                else {"refused": "服务器拒绝访问", "transport": "连接超时或中断", "empty": "接口返回空数据"}.get(
                    kind, PERMISSIONS.get(kind, "")
                )
            )

            def clock(stamp):
                return datetime.fromisoformat(stamp).astimezone(LOCAL).strftime("%m-%d %H:%M")

            action = (
                "请续订该接口。"
                if kind == "expired"
                else "请检查账号的接口权限。"
                if kind in PERMISSIONS or kind == "refused"
                else "后台将按来源要求重试。"
            )
            labels = []
            symbols = set()
            from .asset_catalog import DATASETS

            for dataset in sorted(confirmed_keys):
                description = DATASETS.get(dataset, {})
                labels.append(
                    " ".join(
                        x
                        for x in (
                            description.get("subject_name") or description.get("symbol"),
                            description.get("label") or ("收盘价" if description.get("kind") == "price" else None),
                        )
                        if x
                    )
                    or dataset
                )
                symbols.update(description.get("assets", []))
                from .source_archive_events import DATASET

                if dataset == DATASET:
                    symbols.add("518850")
            target = e["target"]
            generated = []
            from .ai_score_brief import read_ai_scores
            from .notification_evidence import _score_at

            routes = _registered_routes(primary)
            for symbol in sorted(symbols & routes.keys()):
                market = "US" if symbol in ("BRK-B", "QQQM") else "CN"
                try:
                    quant = _score_at(routes[symbol], symbol, market, target, now, include_change=False)
                    ai = read_ai_scores(primary, market, target, [symbol], now, include_previous=False).get(symbol, {})
                except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
                    logging.getLogger(__name__).warning("来源告警暂缺 %s 当日评分 (%s)", symbol, type(exc).__name__)
                    continue
                for name, score in (("量化评分", quant), ("AI评分", ai)):
                    if score.get("status") == "current" and score.get("record_id"):
                        generated.append(symbol + name)
            body = (
                f"{clock(e['at'])} {detail}。最近一次成功收件"
                + (f"在 {clock(last_good)}。" if last_good else "尚无记录。")
                + "受影响的数据或评分为 "
                + "、".join(labels)
                + "。"
                + action
            )
            if generated:
                body += target + " 已生成" + "、".join(generated) + "。"
            payload = json.dumps(
                dict(
                    kind="endpoint_alert",
                    scope=scope,
                    generation=generation,
                    title=title,
                    content=escape(body),
                    fields=sorted(announced),
                ),
                ensure_ascii=False,
            )
            conn.execute(
                "INSERT OR IGNORE INTO messages VALUES(?,?,'pending',0,?,?,NULL)",
                (identity, now.astimezone(LOCAL).date().isoformat(), now.isoformat(), payload),
            )
    conn.execute(
        "INSERT OR REPLACE INTO endpoint_state VALUES(?,?,?,?,?,?)",
        (
            scope,
            generation,
            json.dumps(affected),
            json.dumps(sorted(announced) if affected else []),
            e["id"],
            last_good,
        ),
    )


def dispatch(primary, sender, now):
    now = now.astimezone(UTC)
    with state(primary) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        for event in _collect(primary, conn, now):
            _observe(conn, event, now, primary)
        conn.execute(
            """UPDATE messages SET status='ambiguous' WHERE status='sending'
            AND json_extract(payload,'$.kind')='endpoint_alert' AND julianday(next_at)<=julianday(?)""",
            ((now - timedelta(minutes=5)).isoformat(),),
        )
        pending = conn.execute(
            """SELECT id,payload FROM messages WHERE json_extract(payload,'$.kind')='endpoint_alert'
            AND status IN ('pending','failed') AND attempts<3 AND julianday(next_at)<=julianday(?) ORDER BY rowid""",
            (now.isoformat(),),
        ).fetchall()
    result = []
    for item in pending:
        with state(primary) as conn:
            claimed = conn.execute(
                """UPDATE messages SET status='sending',attempts=attempts+1,next_at=?
                WHERE id=? AND status IN ('pending','failed') AND attempts<3 AND julianday(next_at)<=julianday(?)
                RETURNING attempts""",
                (now.isoformat(), item["id"], now.isoformat()),
            ).fetchone()
        if not claimed:
            continue
        payload = json.loads(item["payload"])
        try:
            receipt = sender.send(payload["title"], payload["content"])
        except Exception:
            receipt = {"acceptance": "unknown", "reason": "sender_failed_after_claim"}
        status = {"accepted": "accepted", "rejected": "failed"}.get(receipt.get("acceptance"), "ambiguous")
        receipt.update(checked_at=now.isoformat(), attempt=claimed[0], human_receipt="unverified")
        with state(primary) as conn:
            conn.execute(
                "UPDATE messages SET status=?,receipt=?,next_at=? WHERE id=? AND status='sending'",
                (status, json.dumps(receipt), (now + timedelta(seconds=60 * claimed[0])).isoformat(), item["id"]),
            )
        result.append(dict(id=item["id"], status=status, receipt=receipt))
    return result


def failed_read(conn, key, target, event_id, stamp, detail, previous=None):
    kind = failure_kind(detail)
    api = detail.get("api")
    if detail.get("source") == "futu" and detail.get("transport") == "opend":
        api = OPEND_CALLS.get(detail.get("stage"))
    if detail.get("source") == "fred" and not api and detail.get("stage") != "api_backup":
        api = "fredgraph.csv"
    scope = endpoint(detail.get("source"), api, key)
    if detail.get("http_status") == 429 and detail.get("retry_at") and scope:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS endpoint_backoff(scope TEXT,dataset TEXT,until_at TEXT,PRIMARY KEY(scope,dataset))"
        )
        conn.execute("INSERT OR REPLACE INTO endpoint_backoff VALUES(?,?,?)", (scope, key, detail["retry_at"]))
    clocks = publication_clocks(previous, key) if previous and previous.get("source_admission") else {}
    capture(
        conn,
        scope=scope,
        key=key,
        target=target,
        stamp=stamp,
        event_id=event_id,
        kind=kind,
        last_good=clocks.get(scope),
    )


def publication_clocks(pub, key):
    """Match successful calls to their endpoint and actual read time, including cached identity receipts."""
    from urllib.parse import urlsplit

    source = pub["source"]
    receipt = pub.get("source_receipt") or {}
    clock = pub.get("collected_at")
    if not clock or (pub.get("revision_assessment") or {}).get("blocked"):
        return {}
    clocks: dict[str | None, str | None]
    if source == "fred":
        clocks = {
            "series/observations" if receipt.get("transport") else "fredgraph.csv": receipt.get("fetched_at") or clock
        }
    elif source == "lixinger":
        clocks = {urlsplit(pub["source_url"]).path.removeprefix("/api/"): clock}
    elif source == "tushare":
        clocks = {r["api"]: clock for r in pub.get("raw_response", []) if isinstance(r, dict) and r.get("api")}
    elif source == "tiingo":
        clocks = {
            "tiingo/daily/" + api: (receipt.get(part) or {}).get("received_at")
            for api, part in (("metadata", "identity"), ("prices", "prices"))
        }
    elif source == "futu" and pub.get("transport") == "opend":
        calls = receipt.get("calls") or {}
        clocks = {
            api: calls[name].get("finished_at")
            for name, api in OPEND_CALLS.items()
            if name in calls and calls[name].get("sdk_return") == 0
        }
    elif source == "futu":
        clocks = {urlsplit(pub["source_url"]).path: clock}
        responses = pub.get("provider_response") or {}
        for name, api in (("identity", "stock-basicinfo"), ("snapshot", "snapshot")):
            if name in responses:
                clocks["api/v1.0/quote/" + api] = clock
    else:
        clocks = {DEFAULT_ENDPOINTS.get(source): clock}
    return {scope: stamp for api, stamp in clocks.items() if stamp and (scope := endpoint(source, api, key))}


def accepted_read(conn, key, pub):
    """Recover only after receiving qualified target data from the actual endpoint."""
    from .dashboard_schedule import observation_date

    if not pub.get("source_admission") or observation_date(pub) != pub["target"]:
        return
    fallback = pub.get("treasury_fallback") or {}
    if (
        fallback.get("status") == "same_period_fred"
        and fallback.get("target") == pub["target"]
        and fallback.get("primary_error") in {"TimeoutError", "ConnectionError", "ConnectionRefusedError", "URLError"}
    ):
        capture(
            conn,
            scope="us-treasury/daily_treasury_real_yield_curve",
            key=key,
            target=pub["target"],
            stamp=pub["collected_at"],
            event_id=digest([pub["run_id"], "treasury_primary"]),
            kind="transport",
        )
    if pub["source"] == "fred":
        transport = (pub.get("source_receipt") or {}).get("transport") or {}
        kind = failure_kind(transport.get("primary_failure") or {})
        if kind:
            capture(
                conn,
                scope="fred/fredgraph.csv",
                key=key,
                target=pub["target"],
                stamp=pub["collected_at"],
                event_id=digest([pub["run_id"], "primary_failure"]),
                kind=kind,
            )
    for scope, clock in publication_clocks(pub, key).items():
        capture(
            conn,
            scope=scope,
            key=key,
            target=pub["target"],
            stamp=clock,
            event_id=digest([scope, key, clock, pub["target"]]),
            kind="ok",
        )


def announced_source(conn, notice):
    if notice.get("kind") != "source" or notice.get("stage") not in ("persistent", "action", "brief"):
        return False
    keys = set(notice.get("open_fields") or ())
    if not keys:
        return False
    rows = conn.execute(
        """SELECT payload FROM messages WHERE json_extract(payload,'$.kind')='endpoint_alert'
                        AND status IN ('accepted','ambiguous','sending')
                        AND json_extract(payload,'$.scope') LIKE ?""",
        (notice["source"] + "/%",),
    )
    for row in rows:
        p = json.loads(row[0])
        if p.get("scope") == notice["source"] + "/" + notice["scope"] and keys <= set(p["fields"]):
            active = conn.execute("SELECT generation FROM endpoint_state WHERE scope=?", (p["scope"],)).fetchone()
            if active and active[0] == p["generation"]:
                return True
    return False


def probe_previous(provider, key, target, previous, failure, attempt):
    """Use one existing retry slot for a known nonempty historical object on the failed interface."""
    from .asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS
    from .dashboard_schedule import observation_date

    if attempt != 2 or not previous or key not in LIXINGER_INDEX_FIELDS:
        return False
    if failure_kind(failure) not in {"transport", "empty", "500", "502", "503", "504"}:
        return False
    api = DATASETS[key]["market"].lower() + "/index/fundamental"
    if (
        failure.get("source") != "lixinger"
        or failure.get("api", api) != api
        or not callable(getattr(provider, "_lixinger", None))
    ):
        return False
    day = observation_date(previous)
    if not day or day >= target:
        return False
    params = dict(date=day, stockCodes=[DATASETS[key]["subject"]], metricsList=[LIXINGER_INDEX_FIELDS[key]])
    # Force a fresh read of this particular historical request in this collector's cache.
    cache = getattr(provider, "_responses", None)
    if isinstance(cache, dict):
        cache.pop((api, json.dumps(params, sort_keys=True)), None)
    rows = provider._lixinger(api, params)
    if not any(
        r.get("stockCode") == params["stockCodes"][0]
        and str(r.get("date", ""))[:10] == day
        and isinstance(r.get(params["metricsList"][0]), (float, int))
        for r in rows
    ):
        from .source_errors import SourceReadError

        raise SourceReadError(dict(source="lixinger", api=api, classification="empty_response", retryable=True))
    return True

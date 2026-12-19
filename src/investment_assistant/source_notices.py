"""Replay evidenced display-source incidents at their acquisition time, without writing state."""

import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .asset_catalog import ASSETS, DATASETS, LIXINGER_INDEX_FIELDS
from .dashboard_schedule import valid_statistic
from .market_clock import sessions, timing
from .source_notice_releases import NATIVE_SOURCES, native_notices, release_receipts
from .storage import connection

# These admitted exchange-session feeds preserve the raw multi-field history and
# the separate as-of percentile response. Other sources need their own delivery
# contract before their holidays, release cadence or recovery can be inferred.
TAIL = """json_extract(p.payload,'$.rows[#-1].date','$.rows[#-1].adj_close',
    '$.observations[#-1].date','$.observations[#-1].value','$.source','$.release_evidence')"""
LABELS = {"pe_ttm.mcw": "市盈率", "pb.mcw": "市净率", "dyr.mcw": "股息率"}


# Exchange-session close feeds publish actual dated bars. A generic civil-day
# rule would misclassify FRED releases and unaudited DXY holiday gaps.
SOURCES = {
    **NATIVE_SOURCES,
    **dict.fromkeys(LIXINGER_INDEX_FIELDS, "lixinger"),
    **{k: "tushare" if v["market"] == "CN" else "tiingo" for k, v in DATASETS.items() if v["kind"] == "price"},
}
SOURCE_NAMES = {
    "lixinger": "理杏仁",
    "tushare": "Tushare",
    "tiingo": "Tiingo",
    "fred": "FRED",
    "yahoo-chart": "Yahoo Finance",
}


def _price_days(item, key):
    """Verify adopted close and adjustment against the retained source receipt."""
    if (
        item.get("symbol") != DATASETS[key]["symbol"]
        or item.get("source") != SOURCES[key]
        or (item.get("revision_assessment") or {}).get("blocked")
    ):
        return {}
    rows = item.get("rows", [])
    try:
        if item["source"] == "tiingo":
            from .tiingo_prices import verify

            if verify(item) != item["source_admission"]["prices_sha256"]:
                return {}
        else:
            from .cn_prices import fetch_cn_prices

            asset = next(a for a in ASSETS if a["symbol"] == item["symbol"])
            captured = {(r["api"], tuple(sorted(r["params"].items()))): r["response"] for r in item["raw_response"]}

            def replay(api, params, fields):
                return captured[(api, tuple(sorted(params.items())))]

            expected = fetch_cn_prices(asset, item["target"], replay)
            if expected["rows"] != rows or item["source_admission"]["binding"] != "dashboard/" + key:
                return {}
    except (ValueError, KeyError, TypeError, OSError, RuntimeError):
        return {}
    return {r["date"]: r["close"] for r in rows}


def _json(value, fallback):
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def _days(start, end, market):
    if not start or not end or start >= end:
        return []
    return [day for day in sessions(start, end, market) if day > start]


def _events(conn, start, until, keys):
    # Restrict dated executions before reading any large attempts. Accepted
    # endpoints and dates come from the existing covering index when installed.
    indexed = conn.execute("SELECT 1 FROM sqlite_master WHERE name='read_cache_dashboard_tail'").fetchone()
    ix = " INDEXED BY read_cache_dashboard_tail" if indexed else ""
    placeholders = ",".join("?" for _ in keys)
    sql = f"""SELECT r.id,r.finished_at,d.key,d.target,r.status,p.id,{TAIL},
        CASE WHEN r.status='failed' THEN json_extract(d.attempt_log,'$[#-1].source_failure') END,
        CASE WHEN r.status='failed' THEN json_extract(d.attempt_log,'$[#-1].reason') END
        FROM runs r CROSS JOIN dashboard_runs d ON d.run_id=r.id
        LEFT JOIN dashboard_publications AS p{ix} ON p.run_id=d.run_id AND p.key=d.key AND p.published_at<=?
        WHERE r.finished_at>=? AND r.finished_at<=? AND r.mode IN ('dashboard_manual','dashboard_scheduled')
        AND d.key IN ({placeholders}) AND r.status IN ('complete','failed')
        ORDER BY r.finished_at,r.rowid"""
    return list(conn.execute(sql, (until, start, until, *keys)))


def _baseline(conn, before, keys, *, recovery_anchors=None):
    # One backward seek per field. Read a single small projection of the last
    # publication at the boundary rather than decoding years of source payloads.
    result = {}
    for key in keys:
        row = conn.execute(
            f"""SELECT {TAIL},json_extract(payload,'$.pending_recovery_dates[0]') FROM dashboard_publications p WHERE id=(SELECT id FROM dashboard_publications
            WHERE key=? AND published_at<? ORDER BY id DESC LIMIT 1)""",
            (key, before),
        ).fetchone()
        tail = _json(row[0], []) if row else []
        field = 0 if DATASETS[key]["kind"] == "price" else 2
        if row and row[1] and key in LIXINGER_INDEX_FIELDS and recovery_anchors is not None:
            recovery_anchors.append(row[1])
        if len(tail) == 6 and tail[field + 1] is not None and tail[4] == SOURCES[key]:
            result[key] = tail[field]
    return result


def _payload(conn, pub_id):
    return _json(conn.execute("SELECT payload FROM dashboard_publications WHERE id=?", (pub_id,)).fetchone()[0], {})


def _verified_fields(conn, pub_id, key, required, target):
    item = _payload(conn, pub_id)
    if key not in LIXINGER_INDEX_FIELDS:
        valid = _price_days(item, key)
        missed = sorted(set(required) - valid.keys())
        day = max(valid, default="")
        return {
            "publication_id": pub_id,
            "date": day,
            "value": valid.get(day),
            "missing_dates": missed,
            "required_dates": list(required),
            "complete": bool(day and day >= target and not missed),
        }
    metric, subject = LIXINGER_INDEX_FIELDS[key], DATASETS[key]["subject"]
    if (
        item.get("source") != "lixinger"
        or item.get("subject") != subject
        or item.get("source_metric") != metric
        or item.get("source_url") != "https://open.lixinger.com/api/" + _scope(key)
    ):
        return {}
    raw = {
        r["date"][:10]: r.get(metric)
        for r in (item.get("raw_response") or {}).get("data", [])
        if isinstance(r, dict) and r.get("stockCode") == subject and isinstance(r.get("date"), str)
    }
    valid = {
        r["date"]: r["value"]
        for r in item.get("observations", [])
        if isinstance(r, dict)
        and type(r.get("value")) in (int, float)
        and math.isfinite(r["value"])
        and r["value"] == raw.get(r["date"])
    }
    missed = sorted(set(required) - valid.keys())
    level_date = max(valid, default="")
    stats = item.get("provider_percentiles", {})
    responses = (item.get("provider_percentile_response") or {}).get("data", [])
    point = responses[0] if len(responses) == 1 and isinstance(responses[0], dict) else {}
    statistic = {}
    for year in ("5", "10"):
        field = stats.get(year)
        statistic[year] = bool(
            level_date
            and level_date >= target
            and isinstance(field, dict)
            and valid_statistic(field, item, key, year)
            and point.get("stockCode") == subject
            and str(point.get("date", ""))[:10] == level_date
            and point.get(metric) == valid[level_date]
            and point.get(field.get("metric")) == field.get("raw_value")
        )
    return {
        "publication_id": pub_id,
        "date": level_date,
        "value": valid.get(level_date),
        "missing_dates": missed,
        "percentiles": statistic,
        "required_dates": list(required),
        "complete": bool(level_date and level_date >= target and not missed and all(statistic.values())),
    }


def _scope(key):
    return (
        DATASETS[key]["market"].lower() + "/index/fundamental"
        if key in LIXINGER_INDEX_FIELDS
        else DATASETS[key]["market"].lower() + "/daily/" + DATASETS[key]["symbol"]
    )


def verify_repeated_index_reads(conn, groups, now):
    """A retry that received no data cannot invalidate an already verified publication for the same day."""
    for group in groups:
        keys, targets, runs = (group.get(k, []) for k in ('datasets', 'pending_targets', 'retry_runs'))
        if (group.get('kind') != 'collection' or group.get('source') != 'lixinger' or not group.get('history_pending')
                or group.get('checks') or group.get('blocking') or len(keys) != 1 or keys[0] not in LIXINGER_INDEX_FIELDS
                or len(targets) != 1 or not runs):
            continue
        key, target = keys[0], targets[0]
        failures = conn.execute("""SELECT r.finished_at,json_extract(d.attempt_log,'$[#-1].source_failure')
            FROM runs r JOIN dashboard_runs d ON d.run_id=r.id WHERE d.key=? AND d.target=? AND r.target=d.target
            AND r.status='failed' AND r.finished_at<=? AND r.id IN (SELECT value FROM json_each(?))""",
            (key, target, now.isoformat(), json.dumps(runs))).fetchall()
        if len(failures) != len(runs):
            continue
        receipts = [_json(f[1], {}) or {} for f in failures]
        if not all(f.get('classification') == 'transport' and f.get('retryable') is True
                   and (f.get('http_status') in {502, 503, 504} or
                        (f.get('http_status') is None and f.get('error_type') in {'TimeoutError','ReadTimeout'}))
                   for f in receipts):
            continue
        pub = conn.execute("""SELECT p.id,p.published_at,r.target
            FROM dashboard_publications p JOIN runs r ON r.id=p.run_id JOIN dashboard_runs d ON d.run_id=r.id
            WHERE p.id=(SELECT id FROM dashboard_publications WHERE key=? AND published_at<=? ORDER BY id DESC LIMIT 1)
            AND d.key=p.key AND r.status='complete' AND d.target=r.target
            AND json_extract(p.payload,'$.source_admission.binding')='dashboard/'||p.key
            AND json_type(p.payload,'$.pending_recovery_dates[0]') IS NULL
            """, (key, now.isoformat())).fetchone()
        if not pub or pub[2] != target or pub[1] > min(r[0] for r in failures):
            continue
        verified = _verified_fields(conn, pub[0], key, [target], target)
        if verified.get('complete') and verified['date'] == target:
            group['verified_retry_publication'] = verified
            group['history_pending'] = False


def _transition(issue, stage, row):
    run, stamp, key, target = row[:4]
    refusal = issue["failure_evidence"].get(key) or {}
    evidence = (
        {k: refusal[k] for k in ("http_status", "provider_reason") if refusal.get(k)}
        if stage in {"observed", "action"}
        else {}
    )
    issue["transitions"].append(
        {
            "stage": stage,
            **evidence,
            "at": stamp,
            "run_id": run,
            "dataset": key,
            "target": target,
            "open_fields": sorted(issue["outstanding"]),
        }
    )
    issue["stage"] = stage


def _replay(conn, records, latest, since, days_due):
    active: dict
    pending: defaultdict[str, dict]
    pending, active, episodes = defaultdict(dict), {}, []
    for row in records:
        run, stamp, key, target, status, pub_id, tail, failure, reason = row
        scope, market = _scope(key), DATASETS[key]["market"]
        tail = _json(tail, [])
        source = SOURCES[key]
        field = 0 if DATASETS[key]["kind"] == "price" else 2
        arrived = tail[field] if len(tail) == 6 and tail[field + 1] is not None and tail[4] == source else None
        failure = _json(failure, {})
        genuine_failure = (
            failure.get("source") == source
            and (
                type(failure.get("http_status")) is int
                or failure.get("stage") == "provider"
                and type(failure.get("provider_code")) is int
            )
            or key in LIXINGER_INDEX_FIELDS
            and (reason or "").startswith("source JSON acquisition failed (HTTPError; HTTP ")
        )
        if not (status == "complete" and pub_id and arrived or status == "failed" and genuine_failure):
            continue
        previous = latest.get(key)
        hard = (
            failure.get("source") == "lixinger"
            and failure.get("http_status") in (401, 403)
            and failure.get("retryable") is False
            and failure.get("classification") == "permission"
            and failure.get("provider_reason") in {"expired", "revoked", "entitlement"}
        )
        if source in {"tiingo", "tushare"}:
            hard = (
                failure.get("source") == source
                and failure.get("classification") == "permission"
                and failure.get("retryable") is False
                and (
                    failure.get("provider_reason") in {"expired","revoked","entitlement"}
                    or failure.get("stage") == "provider" 
                    and type(failure.get("provider_code")) is int
                    and failure["provider_code"] != 0
                )
            )
        calendar_ready = True
        try:
            due = min(target, days_due(stamp, market))
        except ValueError:
            # Confirmed interface failures stand on their own. Do not infer overdue or recovered days.
            if not hard:
                continue
            due = target
            calendar_ready = False
        issue = active.get(scope)
        proof = {}
        if arrived and issue and key in issue["outstanding"]:
            due = max(due, issue["required_targets"][key])
            required = _days(issue["last_good"].get(key), due, market)
            if not issue["last_good"].get(key):
                required = sorted(set(issue["missing_dates"].get(key, [])) | {due})
            proof = _verified_fields(conn, pub_id, key, required, due)
            issue["recovery_evidence"][key] = {**proof, "run_id": run, "at": stamp}
            if proof.get("complete"):
                issue["outstanding"].remove(key)
                issue["recovered_fields"].append(key)
                issue["missing_dates"][key] = []
                issue["last_seen"] = stamp
                _transition(issue, "partial" if issue["outstanding"] else "recovered", row)
                latest[key] = arrived
                pending.pop(key, None)
                if not issue["outstanding"]:
                    active.pop(scope)
                continue
            if proof:
                issue["missing_dates"][key] = proof["missing_dates"]
        if arrived:
            latest[key] = max(previous or "", arrived)
        last = latest.get(key)
        refused = failure.get("http_status") in (401,403)
        if not last and not hard and not refused:
            continue
        dates = _days(last, due, market) if calendar_ready else []
        allowance = DATASETS[key].get("publication_lag_sessions", 0)
        observed = (
            not hard
            and (key in LIXINGER_INDEX_FIELDS or refused)
            and (failure.get("http_status") in (401, 403) or bool(re.search(r"HTTP (401|403)\)", reason or "")))
        )
        if hard or observed or len(dates) > allowance:
            # Distinct, genuinely attempted due sessions. Count a session once,
            # regardless of how many workers or retries saw the same source day.
            tries = pending[key].setdefault(due, [])
            if len(dates) > allowance:
                tries.append(run)
            due_days = sorted(pending[key])
            checked = [d for d in due_days if len(pending[key][d]) >= 2]
            level = "action" if hard else None
            if not level and due in checked:
                consecutive = len(checked) > 1 and _days(checked[-2], checked[-1], market) == [checked[-1]]
                level = "persistent" if consecutive else "brief"
            if not level and observed and (not issue or issue.get("stage") == "observed"):
                level = "observed"
            if not level and not (issue and key in issue["outstanding"]):
                continue
            if not issue:
                issue = {
                    "source": source,
                    "scope": scope,
                    "market": market,
                    "generation": run,
                    "first_seen": stamp,
                    "last_seen": stamp,
                    "last_good": {},
                    "missing_dates": {},
                    "outstanding": set(),
                    "datasets": set(),
                    "recovery_evidence": {},
                    "required_targets": {},
                    "failure_evidence": {},
                    "recovered_fields": [],
                    "transitions": [],
                }
                active[scope] = issue
                episodes.append(issue)
            issue["last_seen"] = stamp
            issue["datasets"].add(key)
            issue["required_targets"][key] = max(due, issue["required_targets"].get(key, ""))
            issue["outstanding"].add(key)
            issue["last_good"].setdefault(key, previous or last or "")
            issue["missing_dates"][key] = proof.get(
                "missing_dates", _days(issue["last_good"][key], issue["required_targets"][key], market)
                if calendar_ready else issue["missing_dates"].get(key, [])
            )
            if not issue["last_good"][key]:
                issue["missing_dates"][key] = sorted(set(issue["missing_dates"][key]) | {due})
            if key in issue["recovered_fields"]:
                issue["recovered_fields"].remove(key)
            if hard or observed and key not in issue["failure_evidence"]:
                prior_http = re.search(r"HTTP (401|403)", reason or "")
                issue["failure_evidence"][key] = {
                    "at": stamp,
                    "run_id": run,
                    "http_status": failure.get("http_status") or (int(prior_http[1]) if prior_http else None),
                    "provider_code": failure.get("provider_code"),
                    "provider_reason": failure.get("provider_reason"),
                }
            stages = [event["stage"] for event in issue["transitions"]]
            if (
                level
                and level not in stages
                and not (
                    level == "brief"
                    and ("action" in stages or "persistent" in stages)
                    or level == "persistent"
                    and "action" in stages
                )
            ):
                _transition(issue, level, row)
            elif issue.get("stage") == "partial" and hard:
                _transition(issue, "action", row)
        elif arrived and not (issue and key in issue["outstanding"]):
            pending.pop(key, None)
    return [i for i in episodes if i["outstanding"] or i["last_seen"] >= since]


def _context(primary, issue, now):
    from .ai_observation_store import _db, state_path
    from .notification_evidence import _score_at
    from .notification_store import model_routes

    route = model_routes(primary)
    score, ai = [], []
    markets = {a["symbol"]: a["market"] for a in ASSETS}
    targets = {}
    for symbol in issue["assets"]:
        try:
            targets[symbol] = timing(now, markets[symbol])["expected_session"]
        except ValueError:
            continue
    for symbol in targets:
        if symbol in route:
            record = _score_at(route[symbol], symbol, markets[symbol], targets[symbol], now, include_change=False)
            if record.get("status") == "current" and record.get("record_id"):
                score.append({k: record[k] for k in ("symbol", "date", "score", "record_id")})
    side = state_path(primary)
    if side.is_file():
        with _db(primary) as db:
            if db is not None:
                for symbol in targets:
                    rows = db.execute(
                        """SELECT session,snapshot,generated_at,result FROM judgments WHERE symbol=? AND session>? AND session<=?
                    AND enqueued_at<=? ORDER BY session""",
                        (
                            symbol,
                            min((d for d in issue["last_good"].values() if d), default=issue["first_seen"][:10]),
                            targets[symbol],
                            now.isoformat(),
                        ),
                    )
                    for session, raw, generated_at, judgment in rows:
                        snapshot = _json(raw, {})
                        if snapshot.get("symbol") != symbol or snapshot.get("session") != session:
                            continue
                        fields = {
                            m["key"]: {"date": m["date"], "value": m["value"]}
                            for m in snapshot.get("metrics", [])
                            if m.get("key") in issue["datasets"]
                            and m.get("status") == "stale"
                            and isinstance(m.get("date"), str)
                            and m["date"] < session
                            and m.get("value") is not None
                        }
                        if fields:
                            result = (
                                _json(judgment, {})
                                if generated_at and datetime.fromisoformat(generated_at) <= now
                                else {}
                            )
                            ai.append(
                                {
                                    "symbol": symbol,
                                    "session": session,
                                    "score": result.get("score"),
                                    "cited_fields": sorted(set(result.get("evidence_ids", [])) & fields.keys()),
                                    "fields": fields,
                                    "snapshot_sha256": hashlib.sha256(raw.encode()).hexdigest(),
                                }
                            )
    return score, ai


def _describe(issue):
    def labels(keys):
        names: defaultdict[str, list] = defaultdict(list)
        for key in sorted(keys, key=lambda k: list(SOURCES).index(k)):
            contract = DATASETS[key]
            name = contract.get("subject_name", contract["subject"])
            if key in NATIVE_SOURCES:
                names[contract["label"]] = []
                continue
            label = LABELS[LIXINGER_INDEX_FIELDS[key]] if key in LIXINGER_INDEX_FIELDS else "收盘价"
            names[name].append(label)
        return "、".join(name + ("的" + "和".join(fields) if fields else "") for name, fields in names.items())

    stage = issue["stage"]
    name = SOURCE_NAMES[issue["source"]]
    title = (
        name
        + {
            "observed": "拒绝了本次请求",
            "action": "接口权限需要处理",
            "persistent": "数据连续两期超过更新期限",
            "brief": "数据超过更新期限",
            "partial": "数据已部分补齐",
            "recovered": "数据已补齐",
        }[stage]
    )
    parts = []
    action = ""
    if stage == "action":
        area = "美股" if issue["market"] == "US" else "大陆"
        if issue["source"] != "lixinger":
            title = name + "行情接口权限需核对"
            action = f"请核对 {name} 当前账号的行情接口权限。"
        elif any(f.get("provider_reason") == "expired" for f in issue["failure_evidence"].values()):
            title = f"理杏仁{area}指数需续期"
            action = f"请续订理杏仁{area}指数基本面接口。续期后系统将按交易日复核缺项。"
        else:
            title = f"理杏仁{area}指数权限需核对"
            action = f"请在理杏仁开放平台核对现有权限是否包含{area}指数基本面接口。"

    if issue["recovered_fields"]:
        restored = issue["recovered_fields"]
        dates = sorted({d for k in restored for d in issue["recovery_evidence"][k].get("required_dates", [])})
        span = (dates[0] if len(dates) == 1 else dates[0] + " 至 " + dates[-1]) if dates else ""
        parts.append(
            labels(restored) + "已补齐" + ("，覆盖 " + span + f" 的 {len(dates)} 个交易日" if dates else "") + "。"
        )
    stalled = []
    for k in issue["open_fields"]:
        proof = issue["recovery_evidence"].get(k) or {}
        if proof.get("date") and proof["date"] >= issue["required_targets"][k]:
            missed = proof.get("missing_dates") or []
            pending = [y + " 年分位" for y, ok in (proof.get("percentiles") or {}).items() if not ok]
            parts.append(
                labels([k])
                + "已有 "
                + proof["date"]
                + " 的值"
                + ("，尚缺 " + "、".join(missed) if missed else "")
                + ("，仍待核验" + "和".join(pending) if pending else "")
                + "。"
            )
        else:
            stalled.append(k)
    for date in sorted({issue["last_good"].get(k) for k in stalled}):
        keys = [k for k in stalled if issue["last_good"].get(k) == date]
        parts.append(labels(keys) + (f"停在 {date}。" if date else "缺少已核验的最近发布。"))
    if stage == "observed":
        parts.append("已有请求被拒，回执未说明订单或令牌是否到期。")
    for s in issue["score_evidence"]:
        parts.append(f"{s['symbol']} 在 {s['date']} 的量化评分 {s['score']:.2f} 分仍有效。")
    if rows := issue["ai_evidence"]:
        cited = next((r for r in reversed(rows) if r.get("cited_fields") and r.get("score") is not None), None)
        if cited:
            metrics = "、".join(
                f"{cited['fields'][k]['date']} 的"
                + LABELS.get(LIXINGER_INDEX_FIELDS.get(k) or "", DATASETS[k]["label"] if k in NATIVE_SOURCES else "收盘价")
                for k in cited["cited_fields"]
            )
            parts.append(f"{cited['session']} 的AI评分为 {cited['score']:g} 分，引用了 {metrics}。")
        if stage in {"partial", "recovered"} and len(rows) > 1:
            parts.append(f"{len(rows)} 份历史 AI 快照保留当时的旧值。")
    return title, "".join(parts), action


def read_source_notices(primary, now, *, market=None, since=None):
    """Return as-of active episodes and fully recovered ones within the requested interval."""
    if now.tzinfo is None or since is not None and since.tzinfo is None:
        raise ValueError("source notice cutoff must have a timezone")
    now = now.astimezone(UTC)
    since = (since or now - timedelta(days=7)).astimezone(UTC)
    if since > now:
        return []
    # The dollar index uses an ICE source day, but its sole dashboard consumer is the CN gold ETF.
    # Keep the source calendar and source/scope/generation identity independent of the recipient.
    owners = {a["symbol"]: a["market"] for a in ASSETS}
    dollar_market = owners.get(DATASETS["DX-Y.NYB"]["assets"][0], DATASETS["DX-Y.NYB"]["market"])
    with connection(Path(primary), readonly=True) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"dashboard_runs", "dashboard_publications", "runs"} <= tables:
            return []
        assets_by_key = {key: DATASETS[key]["assets"] for key in SOURCES}
        if not assets_by_key["DEXCHUS"]:
            # The historical gold feed still owned reports dated before its replacement ran.
            cutover = conn.execute("""SELECT r.started_at FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
                WHERE d.key='TIINGO_USDCNY_DAILY' ORDER BY d.rowid LIMIT 1""").fetchone()
            if cutover and now < datetime.fromisoformat(cutover[0]):
                assets_by_key["DEXCHUS"] = ["518850"]
        keys = [
            key for key, assets in assets_by_key.items() if assets
            and (not market or (dollar_market if key == "DX-Y.NYB" else DATASETS[key]["market"]) == market)
        ]
        if not keys:
            return []
        # A retained, older last-good row anchors an outage across weekends,
        # restarts and weekly boundaries. Only replay that longer range if needed.
        start = since - timedelta(days=4)
        anchors: list = []
        old = _baseline(conn, start.isoformat(), keys, recovery_anchors=anchors)
        earliest = min([*old.values(), *anchors], default=start.date().isoformat())
        if earliest < start.date().isoformat():
            start = datetime.fromisoformat(earliest).replace(tzinfo=UTC) - timedelta(days=1)
            old = _baseline(conn, start.isoformat(), keys)
        records = _events(conn, start.isoformat(), now.isoformat(), keys)
        macro_rows = [row for row in records if row[2] in NATIVE_SOURCES]
        releases = release_receipts(conn, start.isoformat(), now.isoformat(), keys)
        macro_episodes = native_notices(
            conn, sorted(macro_rows + releases, key=lambda row: row[1]), old, since.isoformat(), _payload
        )
        records = [row for row in records if row[2] not in NATIVE_SOURCES]
        clocks = {}

        def due(stamp, m):
            if (stamp, m) not in clocks:
                clocks[stamp, m] = timing(datetime.fromisoformat(stamp), m)["expected_session"]
            return clocks[stamp, m]

        episodes = _replay(conn, records, old, since.isoformat(), due)
    for i in episodes:
        i["open_fields"] = sorted(i.pop("outstanding"))
    episodes += macro_episodes
    for i in episodes:
        i["datasets"] = sorted(i["datasets"])
        if i["datasets"] == ["DX-Y.NYB"]:
            i["source_market"], i["market"] = DATASETS["DX-Y.NYB"]["market"], dollar_market
        i["assets"] = sorted({s for k in i["datasets"] for s in assets_by_key[k]})
        i["score_evidence"], i["ai_evidence"] = _context(primary, i, now)
        i["title"], i["summary"], i["action"] = _describe(i)
    return episodes

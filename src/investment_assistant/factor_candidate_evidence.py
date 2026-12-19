"""Read-only forward evidence for registered L1 candidates. No production qualification is issued here."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from bisect import bisect_right
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from . import factor_candidate_values as receipts
from . import factor_catalog as cat
from . import factor_catalog_values as values
from .asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS
from .dashboard_metrics import percentile
from .market_clock import sessions
from .market_notifications import session_brief_time
from .source_admission import implementation_hash

# One weekly pass is bounded even if a malformed registration requests years of raw data.
MAX_SESSIONS = 32
MAX_RECEIPTS = 64
PASS = dict.fromkeys(cat.DIMENSIONS, "passed")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check_plan(plan, item, variant, version):
    rule = plan["rule"]
    require(
        item["id"] == plan["catalog_id"]
        and rule["asset"] in item["assets"]
        and rule["field"] == variant["field"]
        and rule["definition"] == variant["definition"]
        and rule["unit"] == variant["unit"]
        and all(variant[k] == plan["registered_" + k] for k in ("subject", "source", "version"))
        and rule["source_version"] == variant["version"]
        and rule["subject"] == variant["subject"]
        and rule["boundary"] == variant["boundary"]
        and rule["clock"],
        "候选身份、用途口径或来源版本与登记不一致",
    )
    start, end = (date.fromisoformat(plan["validation_" + field]) for field in ("start", "end"))
    require(start <= end and (end - start).days < 180, "核验范围超限")
    # A declared date alone cannot backdate a new or edited plan. Later catalog
    # releases may carry forward the identical, originally frozen registration.
    registered = cat._timestamp(version["effective_from"])
    for previous in cat.releases():
        if cat._timestamp(previous["effective_from"]) >= registered:
            break
        if "candidates" in previous["files"] and (
            cat._part(previous, "candidates").get(variant["registration_id"]) == plan
        ):
            registered = cat._timestamp(previous["effective_from"])
            break
    require(
        cat._timestamp(plan["registered_at"]) <= registered and registered.astimezone(cat.LOCAL).date() < start,
        "核验期必须在预登记之后",
    )
    require(cat._timestamp(plan["expires_at"]) > cat._timestamp(end), "证据到期时间不符")
    if plan["validator"] == "local_ecdf_v1":
        key = rule["card"]
        d = DATASETS[key]
        require(
            plan["cadence"] == "session"
            and rule["use"] == "AI评分"
            and rule["role"] == "备用"
            and rule["asset"] in d["assets"]
            and rule["subject"] == d["subject"]
            and d["market"] == "CN"
            and rule["source"] == "lixinger"
            and rule["unit"] == "%"
            and rule["years"] in (5, 10)
            and rule["field"] == f"dashboard/series/{key}/local_p{rule['years']}",
            "本地分位的来源、标的、单位或窗口不符",
        )
    else:
        require(
            plan["validator"] == "sec_parent_equity_v1"
            and plan["cadence"] == "filing"
            and rule["asset"] == "BRK-B"
            and rule["use"] == "量化评分"
            and rule["role"] == "备用"
            and rule["source"] == "berkshire_issuer+sec_edgar"
            and rule["subject"] == "1067983"
            and rule["field"] == "parent_equity_usd"
            and rule["unit"] == "USD"
            and plan["minimum_sessions"] == 1
            and start > date.fromisoformat(rule["period"]),
            "财报候选身份、核验期或单位不符",
        )


def local_window(saved, rule, day):
    """A complete local ECDF never takes a provider percentile or a short-history fallback."""
    key, years = rule["card"], rule["years"]
    d = DATASETS[key]
    rows = saved["observations"]
    require(
        (saved["source"], saved["source_version"], saved["subject"], saved["unit"], saved["source_metric"])
        == (rule["source"], rule["source_version"], rule["subject"], d["unit"], LIXINGER_INDEX_FIELDS[key]),
        "指数、来源、原值单位或指标不符",
    )
    if not rows or rows[-1]["date"] != day:
        raise values.WitnessError("failed", "timeliness", "截止时缺目标日估值")
    end = date.fromisoformat(day)
    try:
        start = end.replace(year=end.year - years)
    except ValueError:
        start = end.replace(year=end.year - years, day=28)
    expected = sessions(start.isoformat(), day, d["market"])
    trading = set(expected)
    raw = [r for r in rows if r["date"] >= start.isoformat()]
    # Some archived feeds include null placeholders for exchange holidays. Never
    # discard a real observation off-calendar or a missing value on a trading day.
    window = [r for r in raw if r["date"] in trading or r["value"] is not None]
    if len({r["date"] for r in raw}) != len(raw) or [r["date"] for r in window] != expected:
        raise values.WitnessError("failed", "timeliness", "窗口有缺期、重复或日期错位")
    numbers = [r["value"] for r in window]
    if not all(values._numeric(n) for n in numbers):
        raise values.WitnessError("failed", "accuracy", "估值原值缺失或非有限数")
    result = percentile(rows, years, d["market"])
    independent = 100 * bisect_right(sorted(numbers), numbers[-1]) / len(numbers)
    require(
        result["status"] == "available"
        and result["samples"] == len(expected)
        and math.isclose(result["value"], independent, rel_tol=0, abs_tol=1e-10),
        "完整窗口或独立分位复算不符",
    )
    return dict(start=expected[0], samples=len(expected), value=result["value"], window_sha256=cat.fingerprint(window))


def filing_day(filing):
    # Derive the clock from the original disclosure, never from a later successful acquisition.
    start = date.fromisoformat(filing["filed"]) + timedelta(days=1)
    return sessions(start.isoformat(), (start + timedelta(days=14)).isoformat(), "US")[0]


def target_filing(series, rule):
    require(
        series["source"] == rule["source"] and series["source_version"] == rule["source_version"], "财报来源版本不符"
    )
    rows = [r for r in series["reports"] if r["report_date"] == rule["period"]]
    require(len(rows) <= 1, "同一季度出现多份原报或重述")
    check = series["verification"]
    require(check["status"] == "passed", "财报原始准入未通过")
    require(
        not any(r["report_date"] == rule["period"] for r in check.get("amendments", [])), "本期修订需重新核对归母权益"
    )
    if not rows:
        return None
    row = rows[0]
    require(
        row["form"] == rule["form"]
        and row["url"].startswith(
            "https://www.sec.gov/Archives/edgar/data/" + rule["subject"] + "/" + row["accession"].replace("-", "") + "/"
        ),
        "SEC 申报主体或表单不符",
    )
    require(
        row["report_date"] < row["filed"]
        and row["report_date"] < row["release_date"]
        and row["effective_date"]
        == (date.fromisoformat(max(row["filed"], row["release_date"])) + timedelta(days=1)).isoformat(),
        "申报日期或生效日异常",
    )
    return row


def equity_receipt(db, rule, current, day):
    from .brkb_calibrated_model import SOURCE_CACHE_KEY
    from .dashboard_sources import berkshire_filing

    cutoff = session_brief_time("US", day)
    receipt = values._quant_receipt(db, rule["asset"], day, cutoff)
    series = receipt["snapshot"]["series"]["financials"]
    row = target_filing(series, rule)
    require(
        row is not None and row == current and row["effective_date"] <= day and filing_day(row) == day,
        "首个应到日原报缺失、晚到或发生修订",
    )
    proof = series["verification"]
    require(
        proof["latest_accession"] == row["accession"]
        and proof["latest_report_date"] == rule["period"]
        and all(
            cat._timestamp(t) <= cutoff
            for t in (series["collected_at"], proof["checked_at"], receipt["evidence"]["collected_at"])
        ),
        "财报收件或核验超时",
    )
    originals = [o for o in proof["originals"] if o["accession"] == row["accession"]]
    sha = row["raw_sha256"]
    require(
        len(originals) == 1 and originals[0]["sec_sha256"] == sha and re.fullmatch("[0-9a-f]{64}", sha),
        "原件回执未绑定申报编号",
    )
    path = Path(db).resolve().parent / (SOURCE_CACHE_KEY + "-inputs") / (sha + ".html")
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == sha, "财报原件指纹不符")
    decoded = berkshire_filing(raw, {k: row[k] for k in ("accession", "filed", "form", "report_date", "url")})
    fields = ("parent_equity_usd", "class_a_shares", "class_b_shares", "equivalent_b_shares", "book_value_per_b_share")
    require(
        all(values._numeric(row[k]) and row[k] > 0 and row[k] == decoded[k] for k in fields)
        and row["share_date"] == rule["period"]
        and row["equivalent_b_shares"] == row["class_a_shares"] * 1500 + row["class_b_shares"]
        and math.isclose(
            row["parent_equity_usd"], row["book_value_per_b_share"] * row["equivalent_b_shares"], rel_tol=1e-12
        ),
        "权益、同报告期股数或每股净资产不符",
    )
    return dict(
        date=day,
        cutoff=cutoff.isoformat(),
        dimensions=PASS,
        value=row["parent_equity_usd"],
        accession=row["accession"],
        period=rule["period"],
        filed=row["filed"],
        raw_sha256=sha,
        received=series["collected_at"],
        snapshot_id=receipt["evidence"]["snapshot_id"],
        admission_id=receipt["evidence"]["admission_id"],
    )


def discover_filing(db, rule, asof):
    """Only discover the event here. Its proof must come from the first due session."""
    from .ai_observation import online_route

    route = online_route(db, rule["asset"], asof)
    require(route, "未找到财报来源的实际路由")
    with closing(values._open(route["path"])) as conn:
        found = conn.execute(
            """SELECT s.payload FROM score_records r JOIN score_snapshots s ON r.snapshot_id=s.id
            WHERE r.symbol=? AND r.model_version=? AND r.record_kind='original'
            AND factor_instant(r.observed_at)<=? ORDER BY r.date DESC,r.rowid DESC LIMIT 1""",
            (rule["asset"], route["model_version"], asof.isoformat(timespec="microseconds")),
        ).fetchone()
    require(found, "本地未见原始财报快照")
    return target_filing(json.loads(found[0])["series"]["financials"], rule)


class EvidenceBatch:
    def __init__(self, db, version, asof, *, full=False):
        self.db = Path(db).resolve()
        self.version = version
        self.asof = asof
        self.full = full
        self.counts: Counter[str] = Counter()
        self.bindings = None
        self.publications = {}
        self.implementations = {}

    def publication(self, key, day, cutoff):
        pair = (key, day)
        if pair not in self.publications:
            require(len(self.publications) < MAX_RECEIPTS, "本轮原件预算已用完")
            try:
                with closing(values._open(self.db)) as conn:
                    row = receipts._publication_row(conn, key, cutoff)
                payload = row["payload"]
                digest = cat.fingerprint(
                    [
                        row["id"],
                        row["published_at"],
                        row["revision"],
                        hashlib.sha256(payload.encode() if isinstance(payload, str) else payload).hexdigest(),
                    ]
                )
                self.publications[pair] = [digest, row, None]
                self.counts["read"] += 1
            except (ValueError, sqlite3.Error, OSError) as exc:
                self.publications[pair] = exc
        data = self.publications[pair]
        if isinstance(data, Exception):
            raise data
        return data

    def daily(self, rule, day, prior):
        cutoff = session_brief_time("CN", day)
        key = rule["card"]
        try:
            data = self.publication(key, day, cutoff)
            digest, row, replay = data
            if prior and prior.get("receipt_hash"):
                require(prior["receipt_hash"] == digest, "同截止的历史原件发生变化，需复核修订")
                if not self.full and prior.get("dimensions") == PASS and prior.get("cutoff") == cutoff.isoformat():
                    self.counts["reused"] += 1
                    return prior
            if self.bindings is None:
                self.bindings = values._bindings(self.version)
            if replay is None:
                replay = receipts._replay_publication(row, rule["asset"], key, cutoff, self.bindings)
                data[2] = replay
                self.counts["replayed"] += 1
            saved, meta = replay
            result = local_window(saved, rule, day)
            self.counts["computed"] += 1
            return dict(
                date=day,
                cutoff=cutoff.isoformat(),
                dimensions=PASS,
                receipt_hash=digest,
                publication_id=meta["evidence"]["publication_id"],
                received=meta["collected_at"],
                published=meta["published_at"],
                payload_sha256=meta["evidence"]["payload_sha256"],
                **result,
            )
        except (ValueError, KeyError, IndexError, TypeError, ArithmeticError, OSError, sqlite3.Error) as exc:
            dims = dict.fromkeys(cat.DIMENSIONS, "insufficient")
            if isinstance(exc, values.WitnessError):
                dims[exc.dimension] = exc.status
            return dict(
                date=day,
                cutoff=cutoff.isoformat(),
                dimensions=dims,
                reason=str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                receipt_hash=prior.get("receipt_hash") if prior else None,
            )

    def review(self, plan, item, variant, prior):
        check_plan(plan, item, variant, self.version)
        require(self.asof < cat._timestamp(plan["expires_at"]), "补证已到期，需重新登记")
        require(plan["implementations"], "未锁定验证实现")
        for ref, sha in plan["implementations"].items():
            if ref not in self.implementations:
                try:
                    # Preserve the original definition hashes across the extraction.
                    moved = {"factor_catalog_values.py:_publication_row", "factor_catalog_values.py:_replay_publication"}
                    location = ref.replace("factor_catalog_values", "factor_candidate_values") if ref in moved else ref
                    self.implementations[ref] = implementation_hash(location)
                except (StopIteration, SyntaxError) as exc:
                    raise ValueError("候选核验实现缺失") from exc
            if self.implementations[ref] != sha:
                # Keep the original registration intact. Only the latest catalog may
                # name an exact replacement and the full set of reviewed helpers.
                latest = cat.releases()[-1]
                compat = cat._part(latest, "calculation_replay_compatibility")
                pair = compat.get("candidate_implementations", {}).get(ref, {})
                require(
                    pair.get("previous") == sha
                    and pair.get("current") == self.implementations[ref]
                    and pair.get("helpers")
                    and all(implementation_hash(k) == v for k, v in pair["helpers"].items()),
                    "候选核验实现已变化",
                )
        rule = plan["rule"]
        start, end = plan["validation_start"], plan["validation_end"]
        pending = []
        if plan["cadence"] == "session":
            days = sessions(start, end, "CN")
            require(
                1 <= plan["minimum_sessions"] == len(days) <= MAX_SESSIONS and days == plan["sessions"],
                "预登记日历与实际应查范围不符",
            )
            pending = [d for d in days if session_brief_time("CN", d) > self.asof]
            previous = {e["date"]: e for e in prior}
            evidence = [self.daily(rule, d, previous.get(d)) for d in days if d not in pending]
            next_check = session_brief_time("CN", pending[0]) if pending else cat._timestamp(plan["expires_at"])
        else:
            days = [rule["period"]]
            current = discover_filing(self.db, rule, self.asof) if self.asof >= cat._timestamp(start) else None
            event = filing_day(current) if current else None
            if event:
                require(start <= event <= end, "披露首个应到日不在预登记期间")
            if not event or session_brief_time("US", event) > self.asof:
                require(self.asof < session_brief_time("US", end) and not prior, "披露到期缺报或旧回执消失")
                pending = days
                evidence = []
                next_check = (
                    session_brief_time("US", event)
                    if event
                    else min(max(self.asof + timedelta(days=1), cat._timestamp(start)), session_brief_time("US", end))
                )
            else:
                evidence = [equity_receipt(self.db, rule, current, event)]
                next_check = cat._timestamp(plan["expires_at"])
        failed = [e["date"] for e in evidence if e["dimensions"] != PASS]
        reason = "核验期有缺口" if failed else "等待自然收件" if pending else None
        ready = not reason and len(evidence) == len(days)
        return dict(
            state="候选逐期复核未通过" if failed else "候选补证进行中" if pending else "三维合格，待发布资格版本",
            missing_dimensions={} if ready else dict.fromkeys(cat.DIMENSIONS, reason),
            priority="高",
            evidence=evidence,
            next_review_at=cat._timestamp(next_check).isoformat(),
            progress=dict(expected=len(days), passed=len(evidence) - len(failed), pending=pending, failed=failed),
            role=rule["role"],
            use=rule["use"],
            eligible=False,
        )


def screening(items, rules, proposals):
    """Cheap discovery across the entire L1 inventory, separate from formal validation."""
    known = {(r["asset"], r["field"]) for r in rules}
    families = set()
    groups: Counter[str] = Counter()
    candidates = {}
    seen = set()
    for _, _, outcome in items:
        rid = outcome["registration"]
        assets = outcome["asset"]
        match = any((a, outcome["field"]) in known for a in assets)
        if rid in proposals:
            group = "预登记"
            candidates[rid] = {
                "field": outcome["field"],
                "asset": assets,
                "state": outcome["state"],
                "progress": outcome.get("progress"),
                "gaps": outcome["missing_dimensions"],
            }
        elif outcome.get("upstream") or outcome["state"] == "登记证据失效":
            group = "复核原件"
        elif outcome["state"] in ("待补来源", "待核分类", "仅保留原用途或历史版本"):
            group = outcome["state"]
        elif not any(asset in values.MARKETS for asset in assets):
            group = "非当前标的，保留研究身份"
        elif outcome.get("qualifications") or match:
            group = "同标的字段已有用途，先查重"
        else:
            group = "可继续筛选"
            seen.add(outcome["catalog_id"])
            # Only a work grouping. The two directions remain distinct registrations.
            families.add(
                (
                    tuple(assets),
                    outcome.get("subject"),
                    outcome["source"],
                    outcome["source_version"],
                    re.sub(r"::(high|low)$", "", outcome["field"]),
                )
            )
        groups[group] += 1
        outcome["screening"] = group
    return dict(groups=dict(groups), unreviewed_features=len(seen), research_groups=len(families), proposals=candidates)

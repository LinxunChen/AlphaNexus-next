"""Full and incremental L1 admission review, written only to a separate audit ledger."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import factor_catalog as cat


def review_requirements(v, pending=False, classification_pending=False):
    scope = v.get("scope", "")
    gaps = {}
    if pending or not v.get("source") or v["source"] == "原始数据源待核":
        gaps["accuracy"] = "补原始来源、主体和来源版本"
    elif not v.get("unit") or not v.get("version"):
        gaps["accuracy"] = "补原值单位或来源版本，逐值核对"
    else:
        gaps["accuracy"] = "绑定核验公式、单位、主体和该用途的原值对照"
    gaps["timeliness"] = "按声明发布周期提供逐个到期日的收件、截止和实际窗口"
    gaps["reproducibility"] = "提供逐日冻结原件、运行版本和独立复算结果"
    if "在用待补证" in scope or "当前配置" in scope:
        return "在用或计划使用，优先补证", "高", gaps
    if any(s in scope for s in ("已退出", "旧来源", "旧版本", "仅静态配置")):
        return "仅保留原用途或历史版本", "低", gaps
    if pending or v.get("source") == "原始数据源待核":
        return "待补来源", "普通", gaps
    if classification_pending:
        return "待核分类", "普通", gaps
    if "展示" in scope or "核验" in scope:
        return "已有展示或局部来源证据，待补评分用途", "普通", gaps
    return "研究候选，待补逐日证据", "普通", gaps


def _proposal_witness(db, proposal, item, v, asof, release):
    """Same calculation and cutoff checks as production, using a separately proposed scope."""
    from .factor_catalog_values import MARKETS, _read_ai_rules, _weekly_quant
    from .market_clock import sessions
    from .market_notifications import score_deadline

    rule = proposal["rule"]
    if rule["asset"] not in item["assets"] or rule["asset"] not in MARKETS or rule["field"] != v["field"]:
        raise ValueError("候选规则与登记标的或字段不符")
    if (v.get("subject"), v.get("source"), v.get("version")) != (
        proposal["registered_subject"],
        proposal["registered_source"],
        proposal["registered_version"],
    ):
        raise ValueError("候选规则的登记语义或来源版本已变")
    if not all(rule.get(k) for k in ("use", "source", "source_version", "key", "definition", "clock", "boundary")):
        raise ValueError("候选用途或口径不完整")
    start, end = proposal["validation_start"], proposal["validation_end"]
    market = MARKETS[rule["asset"]]
    days = sessions(start, end, market)
    if not days or len(days) < proposal["minimum_sessions"] or proposal["minimum_sessions"] < 1:
        raise ValueError("未达到预登记的核验期")
    # Each session comes from the declared calendar, including any missing delivery.
    # A proposed non-daily eligibility needs its own release-calendar calculator.
    if proposal.get("cadence") != "session":
        raise ValueError("需提供本周期的预期发布日期核验器")
    evidence = []
    for day in days:
        cutoff = score_deadline(market, day)
        if cutoff > asof:
            raise ValueError("核验期尚未到期")
        if rule["use"] == "AI评分":
            row = _read_ai_rules(db, rule["asset"], day, cutoff, [rule], {rule["key"]: rule}, asof)[rule["field"]]
        elif rule["use"] in ("量化评分", "备用"):
            row = _weekly_quant(db, rule, day, cutoff, {}, release=release)
        else:
            raise ValueError("候选评分用途未知")
        evidence.append(
            dict(
                date=day,
                cutoff=cutoff.isoformat(),
                status=row["status"],
                dimensions=row["dimensions"],
                reason=row["reason"],
                receipt=row.get("evidence", {}),
                snapshot_id=row.get("snapshot_id"),
                value_sha256=row.get("value_sha256") or (cat.fingerprint(row["value"]) if "value" in row else None),
            )
        )
    return evidence


SCHEMA = """
CREATE TABLE IF NOT EXISTS factor_reviews(
    id TEXT PRIMARY KEY, asof TEXT NOT NULL, release TEXT NOT NULL, previous_id TEXT, summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS factor_review_items(
    run_id TEXT NOT NULL, registration_id TEXT NOT NULL, signature TEXT NOT NULL, conclusion TEXT NOT NULL,
    PRIMARY KEY(run_id,registration_id));
CREATE INDEX IF NOT EXISTS factor_review_time ON factor_reviews(asof);
"""


def review_candidates(db, ledger, asof, *, full=False):
    from .factor_candidate_evidence import EvidenceBatch, screening

    asof = cat._timestamp(asof)
    if asof > datetime.now(UTC):
        raise ValueError("升层审查的核验时点尚未到达")
    version = cat._release(asof)
    if not version:
        raise ValueError("截止时还没有版本化因子目录")
    ledger = Path(ledger).resolve()
    if ledger == Path(db).resolve():
        raise ValueError("升层审查需要独立台账")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    catalog = cat._part(version, "catalog")
    origins = cat._part(version, "origins")
    proposals = cat._part(version, "candidates") if "candidates" in version["files"] else {}
    if proposals.keys() - origins["registrations"].keys():
        raise ValueError("候选缺少 L1 登记")
    batch = EvidenceBatch(db, version, asof, full=full)
    rules = cat._part(version, "qualifications")
    explicit = defaultdict(list)
    active = []
    for r in rules:
        if not cat.active_qualification(r, asof) or cat.qualification_evidence_issue(version, r):
            continue
        active.append(r)
        for registration in r.get("registrations", []):
            explicit[registration].append(r)
    changed = cat._changed_inputs(origins)
    # Changed producer declarations invalidate earlier candidate evidence as well.
    actual = cat._live_declarations(origins)
    # The individual proposal is already in its registration signature. Adding
    # an unrelated proposal should not invalidate the rest of the inventory.
    producer_hash = cat.fingerprint((actual, version["files"].get("qualifications"), None))
    assigned = catalog["taxonomy"]["assignments"]
    with closing(sqlite3.connect(ledger, timeout=5)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "factor_reviews" not in tables:
            raise ValueError("目标文件含其他业务表，请指定独立审查台账")
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT id FROM factor_reviews WHERE asof<? ORDER BY asof DESC LIMIT 1", (asof.isoformat(),)
        ).fetchone()
        last = (
            {
                k: (sig, json.loads(payload))
                for k, sig, payload in conn.execute(
                    "SELECT registration_id,signature,conclusion FROM factor_review_items WHERE run_id=?",
                    (previous[0],),
                )
            }
            if previous
            else {}
        )
        records = []
        counts: Counter[str] = Counter()
        for item in catalog["levels"]["L1"]:
            for variant in item["variants"]:
                key = variant["registration_id"]
                original = origins["registrations"].get(key)
                damaged = {p: changed[p] for p in original[4] if p in changed} if original else {}
                proposal = proposals.get(key)
                forward = proposal and "validator" in proposal
                if (
                    proposal
                    and forward
                    and original
                    and original[:4] != [item["id"], proposal["rule"]["asset"], variant["field"], variant["version"]]
                ):
                    raise ValueError("候选底册与目录登记不一致")
                grants = explicit.get(key, [])
                signature = cat.fingerprint(
                    [
                        item["assets"],
                        original,
                        variant,
                        assigned.get(item["id"]),
                        (proposal, [origins["input_fingerprints"].get(p) for p in original[4]])
                        if forward and original
                        else proposal,
                        grants,
                        damaged,
                        producer_hash,
                    ]
                )
                prior = last.get(key)
                due = prior and prior[1].get("next_review_at") and cat._timestamp(prior[1]["next_review_at"]) <= asof
                if not forward and not full and prior and signature == prior[0] and not due:
                    outcome = dict(prior[1], activity="沿用有效结论")
                else:
                    pending = variant.get("source") in ("原始数据源待核", "")
                    state, priority, gaps = review_requirements(
                        variant, pending, (assigned.get(item["id"]) or [None])[0] == "unresolved"
                    )
                    outcome = dict(
                        state=state,
                        priority=priority,
                        missing_dimensions=gaps,
                        evidence=[],
                        reviewed_at=asof.isoformat(),
                        registration=key,
                        catalog_id=item["id"],
                        asset=item["assets"],
                        field=variant["field"],
                        source=variant.get("source"),
                        source_version=variant.get("version"),
                        scope=variant.get("scope"),
                        boundary=variant.get("boundary"),
                        evidence_reference=variant.get("ref"),
                        activity="到期重审" if due else "变更复审" if prior else "新增审查" if previous else "首次审查",
                    )
                    if damaged or not original:
                        outcome.update(state="登记证据失效", upstream=damaged, priority="高")
                    elif grants:
                        outcome.update(
                            state="已有正式用途资格", qualifications=[r["key"] for r in grants], missing_dimensions={}
                        )
                    elif forward:
                        # Recheck the receipt identity even before expiry. A newly visible
                        # publication or revision must not be hidden by an unchanged L1 signature.
                        try:
                            prior_rows = []
                            if prior and signature == prior[0] and prior[1].get("database") == str(batch.db):
                                prior_rows = prior[1]["evidence"]
                                if cat.fingerprint([signature, prior_rows]) != prior[1].get("evidence_hash"):
                                    raise ValueError("补证台账指纹不符")
                            result = batch.review(proposal, item, variant, prior_rows)
                            if prior and signature == prior[0] and not due and not full:
                                outcome["activity"] = "复查候选收件"
                            outcome.update(
                                result,
                                database=str(batch.db),
                                evidence_hash=cat.fingerprint([signature, result["evidence"]]),
                            )
                        except (
                            OSError,
                            sqlite3.Error,
                            ValueError,
                            KeyError,
                            TypeError,
                            RuntimeError,
                            IndexError,
                            ArithmeticError,
                        ) as exc:
                            outcome.update(
                                state="候选证据不足",
                                priority="高",
                                missing_dimensions=dict.fromkeys(cat.DIMENSIONS, str(exc)),
                                next_review_at=(asof + timedelta(days=1)).isoformat(),
                            )
                    elif proposal:
                        try:
                            if cat._timestamp(proposal["expires_at"]) <= asof:
                                raise ValueError("候选证据过期，需更新核验范围")
                            evidence = _proposal_witness(db, proposal, item, variant, asof, version)
                            gaps = {
                                d: "核验期留有缺口"
                                for d in cat.DIMENSIONS
                                if any(x["dimensions"][d] != "passed" for x in evidence)
                            }
                            outcome.update(
                                state="三维合格，待发布资格版本" if not gaps else "候选逐日复核未通过",
                                missing_dimensions=gaps,
                                evidence=evidence,
                                next_review_at=proposal["expires_at"],
                            )
                        except (OSError, sqlite3.Error, TypeError, KeyError, ValueError, RuntimeError) as exc:
                            outcome.update(state="候选证据不足", reason=str(exc))
                        # Transient missing evidence can arrive later; retry on the next day.
                        if outcome["missing_dimensions"]:
                            outcome["next_review_at"] = (asof + timedelta(days=1)).isoformat()
                outcome["subject"] = variant.get("subject")
                counts[outcome["state"]] += 1
                records.append((key, signature, outcome))
        if len({k for k, _, _ in records}) != len(records):
            raise ValueError("重复的研究登记身份")
        if proposals.keys() - {k for k, _, _ in records}:
            raise ValueError("候选与目录登记未逐项匹配")
        removed = sorted(set(last) - {k for k, _, _ in records})
        summary = dict(
            asof=asof.isoformat(),
            version=version["id"],
            registered=len(records),
            states=dict(counts),
            activities=dict(Counter(x["activity"] for _, _, x in records)),
            removed=removed,
            previous=previous[0] if previous else None,
            screening=screening(records, active, proposals),
            evidence_work=dict(batch.counts),
        )
        run = cat.fingerprint([summary, [(k, s, cat.fingerprint(o)) for k, s, o in records]])
        conn.execute(
            "INSERT OR IGNORE INTO factor_reviews VALUES(?,?,?,?,?)",
            (run, asof.isoformat(), version["id"], summary["previous"], json.dumps(summary, ensure_ascii=False)),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO factor_review_items VALUES(?,?,?,?)",
            ((run, k, s, json.dumps(o, ensure_ascii=False)) for k, s, o in records),
        )
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM factor_review_items WHERE run_id=?", (run,)).fetchone()[0]
        if n != len(records):
            raise ValueError("审查台账回读数量不符")
        return dict(summary, run_id=run, ledger=str(ledger))


def promotion_receipt(db, release_id, asof, *, ledger=None):
    """Attach only a completed, version-matching review visible by the weekly cutoff."""
    path = (
        Path(ledger).resolve()
        if ledger is not None
        else Path(db).resolve().parent / "local-artifacts" / "factor-library" / "promotion.sqlite"
    )
    if not path.is_file():
        return {}, None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        conn.execute("BEGIN")
        run = conn.execute(
            "SELECT id,asof FROM factor_reviews WHERE release=? AND asof<=? ORDER BY asof DESC LIMIT 1",
            (release_id, cat._timestamp(asof).isoformat()),
        ).fetchone()
        if run is None:
            return {}, None
        rows = {
            k: json.loads(s)
            for k, s in conn.execute(
                "SELECT registration_id,conclusion FROM factor_review_items WHERE run_id=?", (run[0],)
            )
        }
        return rows, {"run_id": run[0], "asof": run[1]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="逐项审查L1进入L2所需的证据，保存独立台账")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    print(json.dumps(review_candidates(args.db, args.ledger, args.as_of, full=args.full), ensure_ascii=False, indent=2))

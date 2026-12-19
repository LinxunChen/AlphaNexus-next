"""Versioned factor identities and eligibility. Loading the catalog never starts a collector."""

from __future__ import annotations

import gzip
import hashlib
import json
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from .runtime_evidence import in_project

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = ROOT / "config/factor-library"
LOCAL = ZoneInfo("Asia/Shanghai")
DIMENSIONS = ("accuracy", "timeliness", "reproducibility")


def fingerprint(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _timestamp(value):
    if isinstance(value, str):
        value = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.max, LOCAL)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("factor catalog requires a timezone-aware cutoff")
    return value.astimezone(UTC)


def releases():
    doc = json.loads((DIRECTORY / "versions.json").read_text())
    rows = doc["versions"]
    if doc["schema"] != 1 or not rows:
        raise ValueError("missing factor catalog versions")
    starts = [_timestamp(r["effective_from"]) for r in rows]
    if starts != sorted(set(starts)) or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("factor catalog versions must be unique and chronological")
    return rows


def _release(asof):
    rows = releases()
    return (
        rows[-1]
        if asof is None
        else next((r for r in reversed(rows) if _timestamp(r["effective_from"]) <= _timestamp(asof)), None)
    )


@lru_cache(maxsize=32)
def _read_checked(path, size, mtime_ns, expected):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"因子库版本指纹不符：{path.name}")
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def _part(version, name):
    ref = version["files"][name]
    path = (DIRECTORY / ref["path"]).resolve()
    if path.parent != DIRECTORY.resolve():
        raise ValueError("invalid catalog resource")
    stat = path.stat()
    return _read_checked(path, stat.st_size, stat.st_mtime_ns, ref["sha256"])


def load_catalog(asof=None):
    """Read the immutable release as published at this cutoff; L3 is its dated baseline."""
    version = _release(asof)
    if version is None:
        return {
            "version": None,
            "effective_from": None,
            "levels": {k: [] for k in ("L1", "L2", "L3")},
            "counts": {k: 0 for k in ("L1", "L2", "L3")},
        }
    return dict(_part(version, "catalog"), version=version["id"], effective_from=version["effective_from"])


def active_qualification(rule, at):
    stamp = _timestamp(at)
    return (not rule.get("valid_from") or _timestamp(rule["valid_from"]) <= stamp) and all(
        not rule.get(k) or stamp < _timestamp(rule[k]) for k in ("valid_until", "evidence_expires_at")
    )


def qualification_evidence_issue(version, rule):
    if not any(rule.get(k) for k in ("evidence_sha256", "paired_qualification", "requires_qualification")):
        return None
    # A missing or corrupted signed attachment only affects its consumers.
    for name, file in version["files"].items():
        if rule.get("evidence") != "config/factor-library/" + file["path"]:
            continue
        if rule.get("evidence_sha256") != file["sha256"]:
            return "准入回执指纹与该资格不符"
        try:
            proof = _part(version, name)
        except (OSError, ValueError, KeyError):
            return "准入回执缺失或指纹校验失败"
        if not isinstance(proof, dict) or any(
            proof.get(k) != rule[k] for k in ("asset", "use", "source", "source_version")
        ):
            return "准入回执的标的、用途或来源版本不符"
        if "field" in proof and proof["field"] != rule["field"]:
            return "准入回执的字段与该资格不符"
        return None
    return "本版缺少该资格对应的准入回执"


def eligible_fields(asof, asset, use):
    """One row per admitted attribute and source version; the daily receipt is a separate gate."""
    return fields_in_version(_release(asof), asof, asset, use)


def fields_in_version(version, asof, asset, use):
    """Use a separately verified archived catalogue without changing the decision clock."""
    if not version or (asof and _timestamp(version["effective_from"]) > _timestamp(asof)):
        return []
    granted = {
        r["key"]: r
        for r in _part(version, "qualifications")
        if r["asset"] == asset
        and r["use"] == use
        and r.get("dependency_type") != "underlying"
        and active_qualification(r, asof or datetime.now(UTC))
        and not qualification_evidence_issue(version, r)
    }
    complete = {
        key: r for key, r in granted.items()
        if not r.get("paired_qualification")
        or granted.get(r["paired_qualification"], {}).get("paired_qualification") == key
    }
    policies = _part(version, "feature_timing") if "feature_timing" in version["files"] else None
    return [
        deepcopy(r if policies is None else {**r, "availability_policy": policies[r["key"]]}) for r in complete.values()
        if not r.get("requires_qualification") or r["requires_qualification"] in complete
    ]


def _read_repo(path):
    resolved = (ROOT / path).resolve()
    if not in_project(resolved, ROOT):
        raise ValueError("登记文件不在项目内")
    return json.loads(resolved.read_text())


def _live_declarations(origins):
    # Freeze the producer's declarations independently of the catalog. New or removed
    # source bindings, profiles and profile fields must survive the two-way diff.
    issues = {}
    try:
        src = _read_repo("config/source-admission.json")
        actual_sources = {k: fingerprint(v) for k, v in {**src["bindings"], **src.get("display_variants", {})}.items()}
    except (OSError, ValueError, KeyError) as exc:
        actual_sources = {}
        issues["sources"] = type(exc).__name__
    try:
        registry = _read_repo("research/assets/index.json")["assets"]
        navigators = {
            a["research_asset"]: {k: a[k] for k in ("research_asset", "product_asset", "profile", "current")}
            for a in registry
        }
    except (OSError, ValueError, KeyError) as exc:
        navigators = {}
        issues["research-index"] = type(exc).__name__
    profiles = {}
    for path in sorted(set(origins["profiles"]) | {a["profile"] for a in navigators.values()}):
        try:
            fields = _read_repo(path)["factor_contracts"]
            profiles[path] = {k: fingerprint(v) for k, v in fields.items()}
        except (OSError, ValueError, KeyError, AttributeError) as exc:
            profiles[path] = {}
            issues[path] = type(exc).__name__
    return {"bindings": actual_sources, "navigators": navigators, "profiles": profiles, "errors": issues}


def _indexed(origin):
    rows = {"source/" + k: v for k, v in origin["bindings"].items()}
    rows.update({"research/" + k: fingerprint(v) for k, v in origin["navigators"].items()})
    rows.update(
        {f"profile/{path}#{key}": v for path, fields in origin["profiles"].items() for key, v in fields.items()}
    )
    return rows


def _weekly_versions(asof):
    end = _timestamp(asof)
    start = end - timedelta(days=7)
    versions = releases()
    return [
        v
        for index, v in enumerate(versions)
        if _timestamp(v["effective_from"]) <= end
        and (index + 1 == len(versions) or _timestamp(versions[index + 1]["effective_from"]) > start)
    ]


def freeze_catalog(db, asof):
    """Capture independent denominators. Do not enumerate successful judgments for coverage."""
    from .factor_catalog_values import due_sessions, expected_publications

    versions = _weekly_versions(asof)
    planned: dict[str, list] = {"L1": [], "L2": []}
    version_sets = []
    for version in versions:
        origin = _part(version, "origins")
        cat = _part(version, "catalog")
        rules = _part(version, "qualifications")
        l1 = {"registration/" + k for k in origin["registrations"]}
        l1.update(("registry/published-sources", "registry/promotion-coverage"))
        l1.update(
            "registration/" + v.get("registration_id", i["id"] + "#" + str(n))
            for i in cat["levels"]["L1"]
            for n, v in enumerate(i["variants"])
        )
        # Only the current catalog is compared with the mutable working tree.
        # Retired releases retain their recorded declaration baseline.
        archived = version != releases()[-1]
        if archived:
            live = {k: deepcopy(origin[k]) for k in ("bindings", "profiles", "navigators")} | {"errors": {}}
        else:
            live = _live_declarations(origin)
        l1.update(_indexed(origin))
        l1.update(_indexed(live))
        l2 = {r["key"] for r in rules}
        l2.update(
            v.get("qualification_id", i["id"] + "#" + str(n))
            for i in cat["levels"]["L2"]
            for n, v in enumerate(i["variants"])
        )
        prefix = version["id"] + "/"
        schedules = due_sessions(version, asof)
        part = {
            "id": version["id"],
            "digest": fingerprint(version),
            "live": live,
            "archived_declarations": archived,
            "sessions": schedules,
            "expected_publications": expected_publications(schedules),
            "planned": {"L1": sorted(l1), "L2": sorted(l2)},
        }
        version_sets.append(part)
        for tier in planned:
            planned[tier].extend(prefix + k for k in part["planned"][tier])
    return {
        "version": versions[-1]["id"] if versions else None,
        "asof": _timestamp(asof).isoformat(),
        "rule_sha256": fingerprint(versions),
        "releases": version_sets,
        "planned": planned,
    }


def _row(key, status, reason, evidence, **details):
    return dict(id=key, status=status, reason=reason, evidence=evidence, **details)


def _changed_inputs(origin):
    changed = {}
    for name in origin["input_files"]:
        path = (ROOT / name).resolve()
        if not in_project(path, ROOT):
            raise ValueError("登记原件不在项目内")
        try:
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            expected = origin.get("input_fingerprints", {}).get(name)
            if actual != expected:
                changed[name] = "指纹已变" if expected else "缺少历史指纹"
        except OSError:
            changed[name] = "缺少登记原件"
    return changed


def _compare_l1(version, frozen, db=None, asof=None):
    origin = _part(version, "origins")
    cat = _part(version, "catalog")
    entries = defaultdict(list)
    for item in cat["levels"]["L1"]:
        for n, v in enumerate(item["variants"]):
            entries[v.get("registration_id", item["id"] + "#" + str(n))].append((item, v))
    identities = defaultdict(set)

    def identity(item, v):
        return (tuple(item["assets"]), *(v.get(k) for k in ("field", "subject", "version", "source", "study", "scope")))

    for variants in entries.values():
        for item, v in variants:
            ident = identity(item, v)
            if all(ident) and v["source"] != "原始数据源待核":
                identities[ident].add(v.get("definition"))
    expected = _indexed(origin)
    live = _indexed(frozen["live"])
    errors = frozen["live"]["errors"]
    # File probes are shared by all referring rows; access no large value matrices.
    missing = {} if frozen.get("archived_declarations") else _changed_inputs(origin)
    targets = {t["id"] for t in cat["taxonomy"]["topics"] if t["id"] == "unresolved"}
    from .factor_catalog_values import source_inventory

    inventory = (
        source_inventory(db, version, asof, expected=frozen.get("expected_publications", {})) if db is not None else {}
    )
    items = []
    for key in frozen["planned"]["L1"]:
        evidence = {
            "release": version["id"],
            "effective_from": version.get("effective_from"),
            "basis": "沿用归档版本声明" if frozen.get("archived_declarations") else "本周核对",
        }
        if key == "registry/promotion-coverage":
            # The review ledger is independently compared below, after registration checks.
            continue
        if key == "registry/published-sources":
            status = inventory.get("status", "unchecked")
            items.append(_row(key, status, inventory.get("reason", "尚未读取来源发布"), evidence | inventory))
            continue
        if not key.startswith("registration/"):
            profile = key.split("#")[0].removeprefix("profile/")
            if (
                key.startswith("source/")
                and "sources" in errors
                or key.startswith("research/")
                and "research-index" in errors
                or profile in errors
            ):
                items.append(_row(key, "unchecked", "外部登记未读全", evidence))
            elif key not in expected or key not in live:
                items.append(
                    _row(
                        key,
                        "failed",
                        "来源或研究登记新增待入库" if key not in expected else "原有来源或研究登记消失",
                        evidence,
                    )
                )
            elif expected[key] != live[key]:
                items.append(
                    _row(
                        key,
                        "failed",
                        "登记定义已变更，须按新版本复核",
                        evidence | {"expected": expected[key], "actual": live[key]},
                    )
                )
            else:
                scope = inventory.get("observed", {}).get(key.removeprefix("source/"))
                if scope:
                    evidence.update(current_receipt=scope, mode="核对本周入库的来源发布")
                items.append(_row(key, "passed", "登记身份及定义一致", evidence))
            continue
        mapping = key.removeprefix("registration/")
        records = entries.get(mapping, [])
        row = origin["registrations"].get(mapping)
        if not row or len(records) != 1:
            items.append(_row(key, "failed", "底册与目录缺项或重复", evidence))
            continue
        item, v = records[0]
        linked_missing = [p for p in row[4] if p in missing]
        conflict = row[0] != item["id"] or v.get("field") != row[2] or (v.get("version") or None) != (row[3] or None)
        assigned = cat["taxonomy"]["assignments"].get(item["id"])
        evidence.update(
            catalog_id=item["id"],
            source=v.get("source"),
            field=v.get("field"),
            original=v.get("ref"),
            sample_start=v.get("fromDate"),
            sample_end=v.get("toDate"),
            declared_scope=v.get("scope"),
            source_version=v.get("version"),
            upstream_file_count=len(row[4]),
            mode="复核冻结原件指纹" if row[4] else "复核历史登记，来源原件待核",
        )
        if len(identities[identity(item, v)]) > 1:
            items.append(_row(key, "failed", "同一标的、字段、来源及版本存在不同定义", evidence))
        elif conflict or linked_missing or assigned is None:
            items.append(
                _row(
                    key,
                    "failed",
                    "登记身份、分类或上游证据缺失",
                    evidence | {"upstream": {p: missing[p] for p in linked_missing}},
                )
            )
        else:
            pending = v.get("source", "") in ("", "原始数据源待核")
            topic_pending = assigned[0] in targets
            from .factor_catalog_review import review_requirements

            state, priority, gaps = review_requirements(v, pending, topic_pending)
            items.append(
                _row(
                    key,
                    "passed",
                    "已核对登记；" + state,
                    evidence,
                    review_state=state,
                    priority=priority,
                    missing_dimensions=gaps,
                    source_pending=pending,
                    classification_pending=topic_pending,
                )
            )
    return items


def audit_catalog(db, manifest, asof, *, promotion_ledger=None):
    """Return itemized rows. Datastore outages cannot turn into passing checks."""
    from .factor_catalog_values import weekly_evidence

    if manifest["asof"] != _timestamp(asof).isoformat():
        raise ValueError("catalog audit cutoff differs from frozen plan")
    versions = _weekly_versions(asof)
    if manifest["rule_sha256"] != fingerprint(versions):
        raise ValueError("catalog changed after the denominator was frozen")
    result: dict = {"L1": [], "L2": []}
    for version, frozen in zip(versions, manifest["releases"], strict=True):
        if fingerprint(version) != frozen["digest"]:
            raise ValueError("frozen version mismatch")
        from .factor_catalog_review import promotion_receipt

        l1 = _compare_l1(version, frozen, db, asof)
        reviews, receipt = promotion_receipt(db, version["id"], asof, ledger=promotion_ledger)
        missing_reviews = []
        overdue = []
        for row in l1:
            if not row["id"].startswith("registration/"):
                continue
            check = reviews.get(row["id"].removeprefix("registration/"))
            if check:
                if check.get("next_review_at") and _timestamp(check["next_review_at"]) <= _timestamp(asof):
                    overdue.append(check["registration"])
                row["evidence"]["promotion_review"] = receipt
                row["evidence"]["promotion_activity"] = check["activity"]
                if row["status"] == "passed":
                    row.update(
                        review_state=check["state"],
                        missing_dimensions=check["missing_dimensions"],
                        priority=check["priority"],
                    )
            else:
                missing_reviews.append(row["id"].removeprefix("registration/"))
                row["evidence"]["promotion_review"] = "截止时尚无该版本逐项升层审查回执"
        if "registry/promotion-coverage" in frozen["planned"]["L1"]:
            l1.append(
                _row(
                    "registry/promotion-coverage",
                    "insufficient" if missing_reviews or overdue else "passed",
                    "升层审查有遗漏或到期" if missing_reviews or overdue else "全部登记均有有效升层审查结论",
                    {"receipt": receipt, "missing": missing_reviews, "overdue": overdue, "reviewed": len(reviews)},
                )
            )
        l2 = weekly_evidence(Path(db), version, _part(version, "qualifications"), frozen, asof)
        for tier, rows in (("L1", l1), ("L2", l2)):
            for row in rows:
                row["id"] = version["id"] + "/" + row["id"]
            result[tier].extend(rows)
    for tier in ("L1", "L2"):
        if Counter(x["id"] for x in result[tier]) != Counter(manifest["planned"][tier]):
            raise ValueError(f"{tier}审查分母与结果不相符")
    result["coverage"] = {tier: dict(Counter(x["status"] for x in result[tier])) for tier in ("L1", "L2")}
    return result

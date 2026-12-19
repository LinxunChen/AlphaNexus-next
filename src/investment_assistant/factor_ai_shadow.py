"""Build and optionally judge a separately retained L2 input packet. No production writer."""

import argparse
import hashlib
import json
import math
import os
import tempfile
import threading
from datetime import UTC, date, datetime
from pathlib import Path

from .ai_observation_model import EFFORT, MODEL, SCHEMA
from .asset_catalog import ASSETS
from .factor_catalog import ROOT, eligible_fields, fingerprint, load_catalog
from .market_clock import session_close_at
from .market_notifications import score_deadline
from .notification_diagnosis import CodexDiagnosis

POLICIES = ROOT / "config/factor-library/ai-input-policies.json"
PROMPT = """你只收到一个标的在截止时刻通过准入的因子。独立评价与该标的平常买点相比，
今天买入并持有十二个月取得超同币种现金收益的吸引力。3分偏低，5分普通，7分偏高，
依据不足时 score 留空。reason不超过60字，watch不超过140字，中文说明具体理由。
只引用输入 fields 中的字段 id。参考实际观察日、单位和实际历史窗口，同一指标的不同变化不重复计票。
只用本包内容，不调用工具，不猜测缺失字段。"""
# Only these scalar metadata can enter the model. Receipts stay in the audit record.
MODEL_KEYS = (
    "value",
    "unit",
    "source",
    "source_version",
    "revision",
    "observation_date",
    "published_at",
    "collected_at",
)
WINDOW_KEYS = ("actual_start", "start", "end", "samples", "method", "coverage_fraction", "status", "years")
BRK_VALUATION = {"brkb_pb.value", "brkb_pb.display_p5"}


def _aware(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(dt, datetime) or dt.utcoffset() is None:
        raise ValueError("需要带时区的时间")
    return dt.astimezone(UTC)


def _policy_at(at):
    history = json.loads(POLICIES.read_bytes())
    stamps = [_aware(entry["effective_from"]) for entry in history]
    if not stamps or stamps != sorted(set(stamps)):
        raise ValueError("AI输入合同版本日期冲突")
    applicable = [r for r, stamp in zip(history, stamps, strict=True) if stamp <= at]
    if not applicable:
        return None
    ref = applicable[-1]
    if Path(ref["file"]).name != ref["file"]:
        raise ValueError("AI输入合同路径无效")
    raw = (ROOT / "config" / ref["file"]).read_bytes()
    policy = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != ref["sha256"] or policy["version"] != ref["version"]:
        raise ValueError("AI输入合同版本与冻结指纹不符")
    from . import ai_evidence
    if policy["version"] == ai_evidence.VERSION:
        ai_evidence.validate(policy)
    return policy


def _judgment(raw, packet):
    required = SCHEMA["required"]
    if not isinstance(required, list) or not isinstance(raw, dict) or set(raw) != set(required):
        raise ValueError("回复字段不完整")
    score = raw["score"]
    if score is not None and (type(score) is not int or score not in (3, 5, 7)):
        raise ValueError("无效评分")
    for field, limit in [("reason", 60), ("watch", 140)]:
        text = raw[field]
        if not isinstance(text, str) or not text.strip() or len(text) > limit or not text.isprintable():
            raise ValueError("无效评分说明")
    known = {f["id"] for f in packet["fields"]}
    ids = raw["evidence_ids"]
    if (
        not isinstance(ids, list)
        or not all(isinstance(i, str) and i in known for i in ids)
        or len(ids) != len(set(ids))
    ):
        raise ValueError("引用了未传入的字段")
    if score is not None and not any(i != "quote.close" for i in ids):
        raise ValueError("评分需要收盘报价以外的经济依据")
    return raw


class FactorJudgment(CodexDiagnosis):
    model = MODEL
    effort = EFFORT
    require_completed_turn = True

    def __init__(self):
        super().__init__()
        self.system = PROMPT
        self.schema = SCHEMA
        self.validator = _judgment
        self.packet = lambda packet: packet

    def __call__(self, packet, cancel):
        result = super().__call__(packet, cancel)
        if self.last_status.get("status") != "completed":
            raise RuntimeError("影子AI评估失败：" + str(self.last_status.get("failure_code", "unknown")))
        return _judgment(result, packet)


def _store(path, data):
    """Atomic no-replace publication, including two runners that finish simultaneously."""
    payload = (json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                if path.read_bytes() != payload:
                    raise ValueError("已有记录与本次内容冲突") from None
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def freeze_inputs(db, symbol, session, cutoff, *, qualification_asof=None):
    from .factor_catalog_values import read_ai_fields

    cutoff = _aware(cutoff)
    qualified_at = _aware(qualification_asof) if qualification_asof else cutoff
    if date.fromisoformat(session).isoformat() != session or qualified_at < cutoff or qualified_at > datetime.now(UTC):
        raise ValueError("无效交易日或核验时间")
    asset = next((a for a in ASSETS if a["symbol"] == symbol), None)
    if not asset:
        raise ValueError("未知标的")
    close = session_close_at(session, asset["market"])
    deadline = score_deadline(asset["market"], session)
    if close is None or not close <= cutoff <= deadline:
        raise ValueError("影子冻结须在该市场目标日收盘至原定简报时点之间")
    contract = _policy_at(qualified_at)
    rules = contract["assets"][symbol] if contract else []
    if len({r["field"] for r in rules}) != len(rules) or not all(r["role"] in ("required", "optional") for r in rules):
        raise ValueError("重复字段或未知使用角色")
    approved = {
        (q["field"], q["source"], q["source_version"]): q for q in eligible_fields(qualified_at, symbol, "AI评分")
    }
    for rule in rules:
        rule_key = (rule["field"], rule["source"], rule["source_version"])
        if rule.get("qualification_id") and approved.get(rule_key, {}).get("key") != rule["qualification_id"]:
            approved.pop(rule_key, None)
    selected = [
        approved[(r["field"], r["source"], r["source_version"])]
        for r in rules
        if (r["field"], r["source"], r["source_version"]) in approved
    ]
    kwargs = {"qualification_asof": qualified_at} if qualification_asof else {}
    actual = read_ai_fields(db, symbol, session, cutoff, selected, **kwargs) if selected else {}
    accepted, omissions, failed_groups = {}, {}, set()
    awaiting = set()
    timing = {}
    for rule in rules:
        name = rule["field"]
        raw = actual.get(name, {})
        reason = ""
        if (name, rule["source"], rule["source_version"]) not in approved:
            reason = "该用途与来源版本尚无 L2 资格"
        elif raw.get("status") != "passed":
            reason = raw.get("reason") or "缺少当日合格证据"
            if raw.get("awaiting_observation"):
                awaiting.add(name)
        elif (raw.get("source"), raw.get("source_version")) != (rule["source"], rule["source_version"]):
            reason = "来源版本不符"
        elif type(raw.get("value")) not in (float, int) or not math.isfinite(raw["value"]):
            reason = "读数无效"
        elif raw.get("unit") != rule["unit"]:
            reason = "单位与输入合同不符"
        elif name == "quote.close" and (raw["value"] <= 0 or raw.get("observation_date") != session):
            reason = "当日有效收盘报价缺失"
        elif symbol == "BRK-B" and name in BRK_VALUATION and raw.get("observation_date") != session:
            reason = "富途市净率及分位须对应目标交易日"
        else:
            try:
                if (
                    not raw.get("observation_date")
                    or date.fromisoformat(raw["observation_date"]) > date.fromisoformat(session)
                    or not raw.get("unit")
                    or _aware(raw["published_at"]) > cutoff
                ):
                    reason = "单位、观察日或可见时间不符"
                if _aware(raw.get("collected_at")) > cutoff:
                    reason = "数据收件晚于截止"
                grant = approved[(name,rule["source"],rule["source_version"])]
                if not reason and grant.get("availability_policy"):
                    from .feature_timing import resolve_features
                    sample = dict(observation_date=raw["observation_date"], value=raw["value"],
                                  received_at=raw["collected_at"], released_at=raw["published_at"],
                                  visible_at=max(_aware(raw["collected_at"]), _aware(raw["published_at"])).isoformat(),
                                  revision=raw.get("revision"))
                    chosen = resolve_features([grant],{grant["key"]:[sample]},signal_session=session,decision_at=cutoff)
                    if chosen["missing"]:
                        reason=chosen["missing"][grant["key"]]
                    else:
                        timing[name]=dict(qualification_id=grant["key"],**chosen["selected"][grant["key"]])
            except (ValueError, TypeError, KeyError):
                reason = "缺少可核验的时点"
        if reason:
            omissions[name] = reason
            if rule.get("group"):
                failed_groups.add(rule["group"])
        else:
            clean = {k: raw[k] for k in MODEL_KEYS if raw.get(k) is not None}
            window = raw.get("window")
            if isinstance(window, dict):
                keys = WINDOW_KEYS
                if contract.get("minimum_evidence"):
                    keys += ("start_date", "end_date", "window_start", "price_basis")
                clean["window"] = {k: window[k] for k in keys if k in window}
            elif isinstance(window, str):
                clean["window"] = window
            accepted[name] = {
                "id": name,
                **({"subject": grant["subject"]} if contract.get("minimum_evidence") else {}),
                "definition": approved[(name, rule["source"], rule["source_version"])]["definition"],
                **clean,
            }
    requirements = (contract or {}).get("minimum_evidence", {}).get(symbol)
    # A valuation and its percentile describe a single observation and source revision.
    dependent = {r["field"]: r["requires_field"] for r in rules if r.get("requires_field")}
    for field, percentile in list(accepted.items()):
        card, _, attr = field.rpartition(".")
        counterpart = card + ".value"
        if requirements or not attr.startswith("display_p") or counterpart not in accepted or field in dependent:
            continue
        if any(
            percentile.get(k) != accepted[counterpart].get(k)
            for k in ("source", "source_version", "revision", "observation_date")
        ):
            for key in (field, counterpart):
                accepted.pop(key, None)
                omissions[key] = "原值和分位的观察日或来源修订不一致"
    if symbol == "BRK-B" and BRK_VALUATION.issubset({r["field"] for r in rules}):
        present = BRK_VALUATION.intersection(accepted)
        if present == BRK_VALUATION:
            ids = [(actual[k].get("evidence") or {}).get("publication_id") for k in sorted(present)]
            if ids[0] is None or ids[0] != ids[1]:
                for key in present:
                    accepted.pop(key)
                    omissions[key] = "富途原值与五年分位须来自同一发布回执"
        elif present:
            for key in present:
                accepted.pop(key)
                omissions[key] = "当日富途原值与五年分位尚未配齐"
                if BRK_VALUATION - present <= awaiting:
                    awaiting.add(key)
    for rule in rules:
        if rule.get("group") in failed_groups and rule["field"] in accepted:
            accepted.pop(rule["field"])
            omissions[rule["field"]] = "配对字段未齐全"
    for field, counterpart in dependent.items():
        if field not in accepted:
            continue
        a, b = actual[field], actual.get(counterpart, {})
        publication = (a.get("evidence") or {}).get("publication_id")
        if (
            counterpart not in accepted or not a.get("revision") or a.get("observation_date") != session
            or publication is None or (b.get("evidence") or {}).get("publication_id") != publication
            or any(a.get(k) != b.get(k) for k in ("source", "source_version", "revision", "observation_date"))
        ):
            accepted.pop(field)
            omissions[field] = "选配分位须和获准的当日市净率来自同一份回执"
    missing = [r["field"] for r in rules if r["role"] == "required" and r["field"] in omissions]
    route = None
    if requirements:
        from .ai_evidence import select

        route, missing = select(requirements, accepted, {k: v.get("evidence") for k, v in actual.items()}, omissions)
        timing = {k: v for k, v in timing.items() if k in accepted}
    waiting = symbol == "BRK-B" and bool(missing) and set(missing) <= awaiting and cutoff < deadline
    packet = {
        "symbol": symbol,
        "name": asset["name"],
        "currency": asset["currency"],
        "session": session,
        "cutoff": cutoff.isoformat(),
        "fields": [] if waiting else list(accepted.values()),
    }
    return {
        **({"requirements": requirements, "selection": route} if requirements else {}),
        **({"feature_timing": timing} if timing else {}),
        "mode": "controlled_replay" if qualified_at != cutoff else "shadow",
        "outcome": "waiting" if waiting else "blocked" if missing or not contract else "ready",
        "blocked_reason": "该时点尚无生效的AI输入合同" if not contract else "缺少必需输入" if missing and not waiting else None,
        **({"wait_until": deadline.isoformat(), "wait_reason": "等待本期必需输入发布后再冻结"} if waiting else {}),
        "catalog_version": load_catalog(qualified_at)["version"],
        "qualification_asof": qualified_at.isoformat(),
        "input_contract": contract["version"] if contract else None,
        "rules_sha256": fingerprint(contract),
        "expected": [r["field"] for r in rules],
        "input_rules": rules,
        "packet": packet,
        "packet_sha256": fingerprint(packet),
        "missing_required": missing,
        "omitted": omissions,
        "evidence": {k: v.get("evidence") for k, v in actual.items()},
        "model": MODEL,
        "effort": EFFORT,
        "prompt_sha256": fingerprint(PROMPT),
    }


def record_shadow(db, out, symbol, session, cutoff, *, qualification_asof=None, judge=None):
    record = freeze_inputs(db, symbol, session, cutoff, qualification_asof=qualification_asof)
    directory = out / "factor-ai-shadow" / symbol / session / fingerprint(record)
    _store(directory / ("waiting.json" if record["outcome"] == "waiting" else "inputs.json"), record)
    if judge and record["outcome"] == "ready":
        path = directory / "judgment.json"
        if path.exists():
            existing = json.loads(path.read_bytes())
            if existing["packet_sha256"] != record["packet_sha256"]:
                raise ValueError("影子输入指纹不符")
            _judgment(existing["result"], record["packet"])
        else:
            result = _judgment(judge(record["packet"], threading.Event()), record["packet"])
            _store(
                path,
                {
                    "packet_sha256": record["packet_sha256"],
                    "result": result,
                    "prompt": PROMPT,
                    "model": MODEL,
                    "effort": EFFORT,
                    "prompt_sha256": record["prompt_sha256"],
                },
            )
    return directory, record


def main():
    parser = argparse.ArgumentParser(description="从已保存的发布记录生成独立 L2 影子输入")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--symbol", choices=[a["symbol"] for a in ASSETS], required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--qualification-asof", help="仅供受控回放，用明确日期的资格评估旧输入")
    parser.add_argument("--judge", action="store_true", help="对合格包执行隔离的无工具模型调用")
    args = parser.parse_args()
    path, r = record_shadow(
        args.db,
        args.out,
        args.symbol,
        args.session,
        args.cutoff,
        qualification_asof=args.qualification_asof,
        judge=FactorJudgment() if args.judge else None,
    )
    print(
        json.dumps(
            {
                "mode": r["mode"],
                "outcome": r["outcome"],
                "missing_required": r["missing_required"],
                "included": len(r["packet"]["fields"]),
                "directory": str(path),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()

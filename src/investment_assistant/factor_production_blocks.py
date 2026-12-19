"""Inspect every blocked admission, including attempts that recovered later that day."""

import hashlib
import json
import re
import sqlite3
from pathlib import Path

from .dividend_index import DividendIndex
from .factor_production_inputs import instant
from .market_clock import sessions
from .notification_evidence import only_index_close_unpublished
from .pipeline import digest


def _index_gap(item, decision, failure, parent):
    # Replay the two named source responses under their existing identity validators.
    ref = failure.get("capture") or {}
    path = Path(ref.get("path", "")).resolve()
    if not path.is_relative_to(parent) or not path.is_file():
        return "insufficient", "当次两源回执文件不可读"
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ref.get("sha256"):
        return "failed", "当次来源回执指纹不符"
    data = json.loads(raw)
    target = item["session"]
    if (
        data.get("target") != target
        or not data.get("collected_at")
        or instant(data["collected_at"]) > instant(decision["checked_at"])
    ):
        return "failed", "当次回执主体日期或可见时间不符"
    official = data["official_index"]
    if data.get("index_failure") or official.get("failure"):
        return "insufficient", "当次回执未记录两处来源均正常回答"
    floor = min(official["start"], *(r["date"][:10] for r in data["index"]), target)
    trading_days = sessions(floor, target, "CN")
    left = DividendIndex.primary(data["index"], trading_days)
    right = DividendIndex.official(official, trading_days)
    if left.get(target) is not None or right.get(target) is not None:
        return "failed", "声称两源缺值时原始回执已含目标值"
    if data.get("earlier_official_receipts"):
        return "insufficient", "需核实当日更早的全收益指数回执能否替代"
    return "passed", "按指纹回读理杏仁与中证原始响应，必需的当日全收益指数均缺失"


def _fund_gap(item, decision, failure, parent):
    from .cn_fund_history import APIS, TUSHARE_ENDPOINT, _bars
    from .static_data_sources import ResearchSources

    key = failure.get("wait_receipt")
    if not key:
        return "insufficient", "当次 ETF 等待未留存可独立核对的行情与复权原件"
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
        return "failed", "ETF 等待回执标识无效"
    path = parent / "provider-cache" / "cn-fund-history" / "wait-receipts" / (key + ".json")
    if path.resolve() != path:
        return "failed", "ETF 等待回执路径不符"
    doc = json.loads(path.read_bytes())
    symbol, target = item["symbol"], item["session"]
    if (digest(doc) != key or doc["version"] != "cn-fund-wait-v1" or doc["endpoint"] != TUSHARE_ENDPOINT
            or doc["symbol"] != symbol or failure["symbol"] != symbol or failure["target"] != target
            or doc["target"] != target or failure["stage"] != "calendar"
            or type(failure["provider_code"]) is not int or failure["provider_code"] != 0
            or failure["retryable"] is not True):
        return "failed", "ETF 等待原件与当次来源、标的、日期或指纹不符"
    observed = instant(doc["observed_at"])
    if not observed or observed > instant(decision["checked_at"]):
        return "failed", "ETF 等待原件晚于阻断"
    code = symbol + (".SH" if symbol.startswith("5") else ".SZ")
    rows = doc["receipts"]
    requests = [(api, dict(ts_code=code, start_date=a.strftime("%Y%m%d"), end_date=b.strftime("%Y%m%d")))
                for a, b in ResearchSources._windows(doc["start"], target, 3) for api in APIS]
    if ([(r["api"], r["params"]) for r in rows] != requests
            or [r["sha256"] for r in rows] != failure["receipt_sha256"]):
        return "failed", "ETF 等待原件的请求窗口或响应指纹不符"
    values = _bars(rows, code, observed)
    expected = set(sessions(doc["start"], target, "CN"))
    missing = sorted(api for api, days in values.items() if target not in days)
    if (target not in expected or not missing or "+".join(missing) != failure["api"]
            or any(set(days) != (expected - {target} if api in missing else expected)
                   for api, days in values.items())
            or failure["received_through"] != {api: max(days, default=None) for api, days in values.items()}):
        return "failed", "ETF 行情与复权原件不能证明当次仅缺所列目标日数据"
    return "passed", "已回读当次行情和复权原件，核实目标日缺少" + "、".join(missing)


def audit_blocks(conn, item, end):
    verdicts: list[dict] = []
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='score_admissions'").fetchone():
        return verdicts
    required = {r["field"] for r in item["expected_fields"] if r["role"] == "required"}
    path = Path(item["route"]["path"]).resolve().parent
    for row in conn.execute(
        """SELECT id,payload FROM score_admissions WHERE target=? AND model_version=?
                 AND julianday(checked_at)<=julianday(?) AND json_extract(payload,'$.status')='blocked' ORDER BY rowid""",
        (item["session"], item["model_version"], end.isoformat()),
    ):
        d = json.loads(row["payload"])
        details = []
        reasons = d.get("reasons") or []
        if (
            d.get("id") != row["id"]
            or d.get("id") != digest({k: v for k, v in d.items() if k != "id"})
            or d.get("target") != item["session"]
            or d.get("model_version") != item["model_version"]
            or not reasons
        ):
            details.append(("failed", "阻断缺少原因或回执身份不一致"))
        qualification = d.get("input_qualification")
        if qualification and not details:
            from .scoring_input_guard import quant_check
            try:
                frozen = conn.execute('SELECT payload FROM score_qualification_snapshots WHERE id=?',
                                      (d.get('snapshot_id'),)).fetchone()
                snapshot = json.loads(frozen[0]) if frozen else None
                if snapshot is None or digest(snapshot) != d['snapshot_id']:
                    raise ValueError('资格阻断冻结输入缺失或指纹不符')
                candidate = qualification['candidate']
                if ((candidate.get('symbol'), candidate.get('date'), candidate.get('model_version'))
                        != (item['symbol'], item['session'], item['model_version'])
                        or snapshot.get('symbol') != item['symbol']):
                    raise ValueError('资格阻断主体或版本不符')
                checked = quant_check(candidate, snapshot, instant(d['checked_at']))
                if (checked['status'] != 'blocked' or qualification.get('status') != 'blocked'
                        or any(qualification.get(k) != checked[k] for k in
                               ('version', 'catalog_version', 'target', 'model_version', 'snapshot_sha256',
                                'fields', 'invalid', 'unverified'))):
                    details.append(('failed', '资格阻断与当时有效用途或冻结输入不符'))
                else:
                    details.append(('passed', '按冻结输入和当时用途资格独立复验阻断，未授予新资格'))
            except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error):
                details.append(('insufficient', '资格阻断缺少可回读的冻结输入或用途依据'))
            reasons_to_check = [r for r in reasons if r.get('rule') != 'required_inputs'
                                or '评分输入用途资格未通过' not in r.get('reason', '')
                                or (r.get('source_failure') and not (
                                    r['source_failure'].get('error_type') == 'InputQualificationError'
                                    and r['source_failure'].get('classification') == 'unclassified'
                                    and not any(k in r['source_failure'] for k in ('source', 'http_status', 'provider_code'))))]
        else:
            reasons_to_check = reasons
        for reason in reasons_to_check:
            failure = reason.get("source_failure") or {}
            if (
                failure.get("symbol", item["symbol"]) != item["symbol"]
                or failure.get("target", item["session"]) != item["session"]
            ):
                details.append(("failed", "阻断借用了其他标的或日期的缺失原因"))
                continue
            fields = {v.get("series") for v in failure.get("missing", []) if isinstance(v, dict)}
            if fields and required and item["field_rules_effective"] and fields.isdisjoint(required):
                details.append(("failed", "仅有模型非必需项缺失却阻断了量化评分"))
                continue
            if (failure.get("source") == "tushare" and failure.get("classification") == "target_not_published"
                    and item["symbol"] in {"159361", "563020", "159209", "518850"}):
                try:
                    details.append(_fund_gap(item, d, failure, path))
                except OSError:
                    details.append(("insufficient", "ETF 等待原件不可读"))
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RuntimeError):
                    details.append(("failed", "ETF 等待回执内容、时点或原始数据校验不通过"))
            elif only_index_close_unpublished(failure, item["session"]):
                try:
                    details.append(_index_gap(item, d, failure, path))
                except (KeyError, ValueError, OSError, TypeError):
                    details.append(("insufficient", "原始指数响应未能完整验证"))
            else:
                details.append(("insufficient", "已登记阻断原因，缺少独立原始回执验证"))
        statuses = [v[0] for v in details]
        verdicts.append(
            {
                "id": d.get("id"),
                "checked_at": d.get("checked_at"),
                "status": "failed"
                if "failed" in statuses
                else "insufficient"
                if "insufficient" in statuses
                else "passed",
                "reasons": reasons,
                "verification": [v[1] for v in details],
            }
        )
    return verdicts

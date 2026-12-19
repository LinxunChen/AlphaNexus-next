"""X0599 input/feature freshness and exact snapshot checks in shared inspections."""

import json
from datetime import UTC, datetime
from pathlib import Path

from .observation_models import explain_model, model_for_path
from .observation_models import inputs_for_active_model as inputs_for
from .pipeline import digest
from .storage import connection
from .x0599_runtime import model_path, read_observation


def inspect_observation(audit, primary, now, *, mode="light", source=None, symbol="563020", rereads=None, observation=None):
    model = model_for_path(model_path(primary,symbol),symbol=symbol)
    if observation is None:
        observation = read_observation(primary, now, include_tracking=False,symbol=symbol)
    if observation["status"] == "not_started":
        return None
    score = observation["score"]
    kwargs = {
        "assets": [symbol],
        "impact": symbol+"每日评分/模拟账户",
        "period": observation.get("target"),
        "source": model.VERSION + "必需输入与计算",
    }
    valid = score["status"] == "current"
    audit.add(
        symbol+":model",
        "score",
        "current_score",
        "pass" if valid else "action",
        {"date": score.get("date"), "reason": observation.get("reason")},
        observation.get("target"),
        **kwargs,
    )
    for check in observation.get("checks", []):
        status = check["status"] if observation["status"] != "overdue" else "action"
        # Legacy monitors used the same key for a raw input and a derived factor.
        # Their value/unit shapes distinguish the two without rewriting history.
        factor = check.get('check_kind') == 'factor' or (
            not check.get('check_kind') and 'value' in check and 'unit' not in check)
        audit.add(
            symbol+":model",
            ('factor:' if factor else '') + check["key"],
            "freshness",
            status,
            check,
            ("当日原生价格；季度财报按披露时钟且180天内；DFF仅账户使用" if getattr(model,"MARKET","CN")=="US" else "按当前模型各原始输入的可用时钟、延迟及沿用上限核验；完整窗口"),
            **kwargs,
        )
    account = observation.get("account_check", {})
    audit.add(
        symbol+":model",
        "accounts",
        "current_accounts",
        account.get("status", "action"),
        account,
        "九个账户同目标交易日完成估值，无缺价/现金缺口",
        **kwargs,
    )
    if account.get('skipped_executions'):
        audit.add(symbol + ':model', 'skipped_executions', 'execution_history', 'limit',
                  account['skipped_executions'], '真实跳过成交保留；当前估值单独核验，不追溯成交', **kwargs)
    path = model_path(primary,symbol)
    with connection(path, readonly=True) as conn:
        snapshot_row = conn.execute(
            "SELECT payload FROM score_snapshots WHERE id=?",
            ((score.get("explanation") or {}).get("input_snapshot_id"),),
        ).fetchone()
    snapshot = json.loads(snapshot_row[0]) if snapshot_row else None
    payload = {"observation": observation, "snapshot": snapshot, "captured_at": now.isoformat()}
    if snapshot:
        try:
            target = score["date"]
            model.validate_snapshot(snapshot, target, now)
            actual = score["explanation"]
            calculated = explain_model(model, snapshot, target)
            matches = abs(calculated["score"] - actual["score"]) < 1e-10 and all(
                abs(a["subscore"] - b["subscore"]) < 1e-10
                and a["id"] == b["id"]
                and a["coefficient"] == b["coefficient"]
                for a, b in zip(actual["factors"], calculated["factors"], strict=True)
            )
            audit.add(
                symbol+":model",
                "all" + str(len(model.COEFFICIENTS)),
                "snapshot_recompute",
                "pass" if matches else "action",
                {"snapshot_id": actual["input_snapshot_id"], "score": calculated["score"]},
                actual["score"],
                **kwargs,
            )
            if mode == "deep" and source is not None:

                # A same-date revision is separate evidence, while the old original stays visible.
                revision = score.get('latest_revision')
                if revision and (score.get('admission') or {}).get('record_id') == revision.get('record_id'):
                    with connection(path, readonly=True) as conn:
                        revised = conn.execute('SELECT payload FROM score_snapshots WHERE id=?', (revision['input_snapshot_id'],)).fetchone()
                    if revised:
                        snapshot = json.loads(revised[0])
                        calculated = explain_model(model, snapshot, target)
                def retrieve():
                    verifier = inputs_for(Path(primary), cache=Path(primary).parent/(model.VERSION + "-quality-inputs"),
                                      secrets_file=getattr(source, "secrets_file", None),symbol=symbol)
                    if symbol == "159209" and snapshot.get("input_scope") == "score_only":
                        return verifier.fetch_score(target, session_receipt=snapshot["session_receipt"])
                    if symbol == "518850" and hasattr(verifier, "reread"):
                        return verifier.reread(target, snapshot)
                    return verifier.fetch(target)
                fresh = rereads.fetch('model:'+symbol, digest([model.VERSION, target, snapshot]), retrieve) if rereads else retrieve()
                model.validate_snapshot(fresh, target, datetime.now(UTC))
                if symbol == '159209':
                    from .source_admission import admit
                    admit('model/159209/index_total', fresh['series']['index_total'])
                value = explain_model(model, fresh, target)
                same = abs(value["score"] - calculated["score"]) < 1e-10 and all(
                    abs(a["subscore"] - b["subscore"]) < 1e-10
                    for a, b in zip(value["factors"], calculated["factors"], strict=True)
                )
                audit.add(
                    symbol+":model",
                    "all" + str(len(model.COEFFICIENTS)),
                    "source_reread",
                    "pass" if same else "action",
                    {
                        "original_score": calculated["score"],
                        "fresh_score": value["score"],
                        "capture_path": fresh.get("capture_path"),
                        "reference_factors": [{k:f[k] for k in ('id', 'subscore', 'coefficient')} for f in value['factors']],
                        "reference_score": value['score'],
                        **({'index_delivery': fresh['index_delivery']} if symbol == '159209' else {}),
                    },
                    f"相同来源重读；{len(model.COEFFICIENTS)}项采用值/分数一致；不代表独立互校",
                    **kwargs,
                )
                payload["fresh_snapshot"] = fresh
                if rereads:
                    rereads.acknowledge('model:'+symbol, accepted=same)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            from .source_errors import failure_detail
            if rereads:
                rereads.acknowledge('model:'+symbol, accepted=False)
            audit.add(
                symbol+":model",
                "all" + str(len(model.COEFFICIENTS)),
                "snapshot_recompute" if mode == "light" else "source_reread",
                "action" if failure_detail(exc).get("classification") == "source_value_conflict" else "unknown",
                {"failure": failure_detail(exc)} if failure_detail(exc).get("classification") == "source_value_conflict" else type(exc).__name__,
                "全部必需特征独立重算与来源核验完成",
                evidence={'failure': failure_detail(exc), 'reread': rereads.receipts.get('model:'+symbol) if rereads else None},
                **kwargs,
            )
    audit.add(
        symbol+":model",
        "definition",
        "identity",
        "pass" if score.get("model_version") == model.VERSION else "action",
        {"version": score.get("model_version"), "definition_id": digest(model.definition())},
        model.VERSION,
        **kwargs,
    )
    return payload

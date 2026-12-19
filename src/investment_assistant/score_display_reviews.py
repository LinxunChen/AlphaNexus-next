"""Append-only display reviews bound to an unchanged score history and model."""

import hashlib
import json
from pathlib import Path

from .fixed_score_meaning import QUALITY_ID, audit, validate_review
from .pipeline import digest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "research/contracts/score-quality-v3.json"
SCHEMA = """CREATE TABLE IF NOT EXISTS score_display_reviews(
 id TEXT PRIMARY KEY,created_at TEXT NOT NULL,tracking_id TEXT NOT NULL,
 history_archive_id TEXT NOT NULL,review_version TEXT NOT NULL,payload TEXT NOT NULL,
 UNIQUE(tracking_id,history_archive_id,review_version))"""


def _quality_contract(value):
    if value.get('quality_standard') == 'asset-score-quality-v8':
        return CONTRACT.with_name('score-quality-v8.json')
    if value.get('quality_standard') == 'asset-score-quality-v7':
        return CONTRACT.with_name('score-quality-v7.json')
    if value.get('quality_standard') == 'asset-score-quality-v6':
        return CONTRACT.with_name('score-quality-v6.json')
    if value.get('quality_standard') == 'asset-score-quality-v5':
        return CONTRACT.with_name('score-quality-v5.json')
    if value.get('quality_standard') != QUALITY_ID:
        raise ValueError('unsupported display quality standard')
    return CONTRACT


def install_review(conn, value, now):
    """Explicit writer only. Existing score/history/tracking rows stay immutable."""
    version = conn.execute("SELECT payload FROM tracking_versions WHERE id=?", (value["tracking_id"],)).fetchone()
    history = conn.execute(
        "SELECT payload FROM score_history_archives WHERE id=?", (value["history_archive_id"],)
    ).fetchone()
    if not version or not history:
        raise ValueError("display review needs an existing tracking version and score archive")
    meta, archive = json.loads(version[0]), json.loads(history[0])
    if digest(archive) != value["history_archive_id"]:
        raise ValueError("score history archive integrity differs")
    for key in ["symbol", "model_version", "seed_identity"]:
        if value[key] != meta[key] or archive[key] != meta[key]:
            raise ValueError("display review history/model identity differs")
    meaning = validate_review(value["meaning_review"])
    contract = _quality_contract(value)
    if (
        value["model_definition_id"] != meta["model_definition_id"]
        or meaning["definition"]["mapping"]["model_definition_id"] != meta["model_definition_id"]
        or meaning["asset"] != meta["symbol"]
        or value["quality_contract_sha256"] != hashlib.sha256(contract.read_bytes()).hexdigest()
    ):
        raise ValueError("display review definition or quality contract differs")
    if value['quality_standard'] in {'asset-score-quality-v5', 'asset-score-quality-v6', 'asset-score-quality-v7', 'asset-score-quality-v8'}:
        from .unified_score_quality import verified_review
        checked = verified_review(value['unified_review'], meta['symbol'], meta['model_definition_id'])
        if checked['definition']['sampling_role'] != 'primary':
            raise ValueError('auxiliary review cannot qualify the active display')
    if value.get('effect_review'):
        from .score_effects import evaluate
        from .score_evaluation_view import evaluation_source

        saved = conn.execute('SELECT id,payload FROM score_effect_archives WHERE tracking_id=?',
                             (value['tracking_id'],)).fetchone()
        if not saved or digest(json.loads(saved['payload'])) != saved['id']:
            raise ValueError('effect display requires an unchanged installed archive')
        evidence = json.loads(saved['payload'])
        if any(evidence[k] != meta[k] for k in ('symbol', 'model_version', 'model_definition_id')):
            raise ValueError('effect display archive model differs')
        primary = evaluate(evidence['rows'], evidence['support'], evidence['standard'])
        evaluation_source(value['effect_review'], dict(meta, tracking_id=value['tracking_id']), saved['id'], primary)
    identity = digest(value)
    conn.execute(SCHEMA)
    old = conn.execute(
        "SELECT id FROM score_display_reviews WHERE tracking_id=? AND history_archive_id=? AND review_version=?",
        (value["tracking_id"], value["history_archive_id"], value["review_version"]),
    ).fetchone()
    if old and old[0] != identity:
        raise ValueError("existing display review differs; preserve it and use an explicit new review version")
    conn.execute(
        "INSERT OR IGNORE INTO score_display_reviews VALUES (?,?,?,?,?,?)",
        (
            identity,
            now.isoformat(),
            value["tracking_id"],
            value["history_archive_id"],
            value["review_version"],
            json.dumps(value, ensure_ascii=False, allow_nan=False),
        ),
    )
    return identity


def reviewed_history(conn, history, tracking, now):
    """Pure projection; never patches old archives or scores to change a badge."""
    if not history or history.get("status") != "available":
        return history
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_display_reviews'").fetchone():
        return history
    row = conn.execute(
        "SELECT id,payload FROM score_display_reviews WHERE tracking_id=? AND created_at<=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (tracking.get("tracking_id"), now.isoformat()),
    ).fetchone()
    if row is None:
        return history
    try:
        value = json.loads(row["payload"])
        contract = _quality_contract(value)
        if (
            digest(value) != row["id"]
            or value["history_archive_id"] != history.get("archive_id")
            or value["model_definition_id"] != tracking.get("model_definition_id")
            or any(value[k] != tracking.get(k) for k in ["symbol", "model_version", "seed_identity"])
            or value["quality_contract_sha256"] != hashlib.sha256(contract.read_bytes()).hexdigest()
        ):
            raise ValueError("display review binding differs")
        meaning = validate_review(value["meaning_review"])
        if meaning["asset"] != tracking.get("symbol") or meaning["definition"]["mapping"][
            "model_definition_id"
        ] != tracking.get("model_definition_id"):
            raise ValueError("display meaning belongs to another model")
        import pandas as pd

        from .score_reconstruction import apply_to_history
        history = apply_to_history(conn, history, tracking, now)
        result = dict(history)
        daily = pd.Series({p["date"]: p["score"] for p in history["points"]}, dtype=float)
        quality_key = 'quality_v3'
        if value['quality_standard'] in {'asset-score-quality-v5', 'asset-score-quality-v6', 'asset-score-quality-v7', 'asset-score-quality-v8'}:
            from .unified_score_quality import audit as unified_audit
            from .unified_score_quality import verified_review
            checked = verified_review(value['unified_review'], tracking['symbol'], tracking['model_definition_id'])
            quality = unified_audit(daily, tracking['market'], history['diagnostics']['continuous_mapping'], meaning, checked)
            quality_key = 'quality_v8' if value['quality_standard'] == 'asset-score-quality-v8' else 'quality_v7' if value['quality_standard'] == 'asset-score-quality-v7' else 'quality_v6' if value['quality_standard'] == 'asset-score-quality-v6' else 'quality_v5'
        else:
            continuous = history['diagnostics']['continuous_mapping']
            quality = audit(daily, tracking["market"], continuous, meaning)
            frozen = conn.execute('SELECT payload FROM score_history_archives WHERE id=?',
                                  (value['history_archive_id'],)).fetchone()
            archive = json.loads(frozen[0]) if frozen else {}
            if digest(archive) != value['history_archive_id']:
                raise ValueError('original display review cohort differs')
            frozen_days = pd.Series({p['date']: p['score'] for p in archive['points']}, dtype=float)
            quality['original_acceptance_status'] = audit(frozen_days, tracking['market'], continuous, meaning)['status']
        result["diagnostics"] = dict(
            history["diagnostics"],
            status=quality["status"],
            **{quality_key: quality},
            quality_contract=json.loads(contract.read_text()),
        )
        if (quality.get('current_distribution') or {}).get('missing_dates'):
            result['reason'] = quality['current_distribution']['reason']
        result["display_review_id"] = row["id"]
        result["legacy_diagnostic_status"] = history["diagnostics"]["status"]
        if value.get('effect_review'):
            result['effect_review'] = value['effect_review']
        return result
    except FileNotFoundError as exc:
        name = Path(exc.filename or '').name
        names = {'runtime.json': '历史审核运行环境清单（runtime.json）',
                 'plan.json': '历史审核输入清单（plan.json）',
                 'meaning-review.json': '历史审核报告（meaning-review.json）'}
        return dict(history, display_review_error='缺少' + names.get(name, '已绑定的历史审核文件') + '，评分质量无法复核。',
                    display_review_failure={'classification': 'review_evidence_missing',
                                            'file': name if name in names else None})
    except (OSError, ValueError, KeyError, TypeError):
        return dict(history, display_review_error="分值含义与质量证据未通过版本或完整性核验，保留原始分数及曲线。")

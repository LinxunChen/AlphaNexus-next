"""Immutable historical score archives plus original observations; shared diagnostics."""

import hashlib
import json
import math
from html import escape
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .market_clock import sessions
from .pipeline import digest
from .score_evaluation import smoothness
from .storage import connection

SCHEMA = """CREATE TABLE IF NOT EXISTS score_history_archives(
 id TEXT PRIMARY KEY,created_at TEXT NOT NULL,payload TEXT NOT NULL)"""
QUALITY_CONTRACT = Path(__file__).resolve().parents[2]/"research/contracts/score-quality-v2.json"


def initialize_history(path, now):
    """A writer-only reconstruction. Never called by product GET/read functions."""
    with connection(path, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone():
            return {"status": "not_started"}
        version = conn.execute("SELECT payload FROM tracking_versions ORDER BY rowid DESC LIMIT 1").fetchone()
        if not version:
            return {"status": "not_started"}
        meta = json.loads(version[0])
        synthesis = meta.get("model_version") in {"QQQM-EWPRICE-MACRO4-v1","QQQM-RD-SIMPLE-NEUTRAL-v1","QQQM-RD-CAL-v2", "QQQM-RD-CAL-v3"}
        if meta["symbol"] not in {"563020","518850","BRK-B","159361","159209"} and not synthesis:
            return {"status": "not_required"}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_history_archives'").fetchone():
            for row in conn.execute("SELECT payload FROM score_history_archives"):
                if json.loads(row[0]).get("seed_identity") == meta["seed_identity"]:
                    return {"status": "already_initialized"}
        raw = next(
            (
                json.loads(row[0])
                for row in conn.execute("SELECT payload FROM tracking_inputs ORDER BY rowid")
                if ((meta.get("history_snapshot_id") == digest(json.loads(row[0])))
                    if meta.get("history_snapshot_id") else {"dy", "cn10y", "cn1y"} <= set(json.loads(row[0]).get("series", {})))
            ),
            None,
        )
    if raw is None and not synthesis:
        raise ValueError("历史评分重建缺少冻结种子输入")
    if synthesis:
        points = [{**p, "raw_score": p["score"]} for p in meta["daily_scores"]]
    else:
        from .observation_models import model_for_version, raw_scores
        model = model_for_version(meta["model_version"])
        mapped = model.frames(raw).loc[getattr(model, "SCORE_HISTORY_START", meta["start"]) : meta["boundary"]]
        unclipped = raw_scores(model, mapped)
        points = [
        {
            "date": str(d.date()),
            "score": float(np.clip(v, 0, 10)) if pd.notna(v) else None,
            "raw_score": float(v) if pd.notna(v) else None,
            "record_kind": "historical_rebuild",
        }
            for d, v in unclipped.items()
        ]
    value = {
        "symbol": meta["symbol"],
        "model_version": meta["model_version"],
        "seed_identity": meta["seed_identity"],
        "source_snapshot_id": meta["input_identity"] if synthesis else digest(raw),
        "continuous_mapping": True,
        "points": points,
        "historical_pit": "unverified",
        "created_at": now.isoformat(),
    }
    if synthesis:
        standard=meta.get('quality_standard','asset-score-quality-v2-research')
        contract=QUALITY_CONTRACT.with_name('score-quality-v3.json') if standard=='asset-score-quality-v3' else QUALITY_CONTRACT
        value.update(quality_standard=standard,quality_contract_sha256=hashlib.sha256(contract.read_bytes()).hexdigest())
        if standard=='asset-score-quality-v3':
            value['score_meaning_review']=meta['score_meaning_review']
    with connection(path) as conn:
        conn.execute(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO score_history_archives VALUES (?,?,?)",
            (digest(value), now.isoformat(), json.dumps(value, allow_nan=False)),
        )
    return {"status": "initialized", "points": len(points), "archive_id": digest(value)}


def diagnostics(points, market, continuous_mapping, quality_standard=None,score_meaning_review=None):
    if not points:
        return None
    daily = pd.Series({p["date"]: p["score"] for p in points}, dtype=float)
    result = smoothness(daily, market=market, continuous_mapping=continuous_mapping)
    grid = daily.reindex(sessions(daily.index[0], daily.index[-1], market))
    delta = grid.diff().abs().dropna()
    valid = grid.dropna()
    runs = {"zero": 0, "ten": 0}
    for label, bound in [("zero", 0), ("ten", 10)]:
        length = 0
        for v in grid:
            length = length + 1 if v == bound else 0
            runs[label] = max(runs[label], length)
    result = {
        **result,
        "days": len(grid),
        "valid_days": len(valid),
        "missing_days": int(grid.isna().sum()),
        "average_move": float(delta.mean()) if len(delta) else None,
        "p95_move": float(delta.quantile(0.95)) if len(delta) else None,
        "zero_days": int((valid == 0).sum()),
        "ten_days": int((valid == 10).sum()),
        "zero_fraction": float((valid == 0).mean()) if len(valid) else None,
        "ten_fraction": float((valid == 10).mean()) if len(valid) else None,
        "longest_zero_run": runs["zero"],
        "longest_ten_run": runs["ten"],
    }
    if quality_standard == "asset-score-quality-v2-research":
        from .score_research_diagnostics import quality_auditor
        quality = quality_auditor()(daily, market, continuous=continuous_mapping)
        result.update(status=quality["status"], quality_v2=quality,
                      quality_contract=json.loads(QUALITY_CONTRACT.read_text()))
    if quality_standard=='asset-score-quality-v3':
        from .score_meaning import audit
        quality=audit(daily,market,continuous_mapping,score_meaning_review)
        result.update(status=quality['status'],quality_v3=quality,
            quality_contract=json.loads(QUALITY_CONTRACT.with_name('score-quality-v3.json').read_text()))
    return result


def original_price_source(conn, snapshot_id):
    row = conn.execute(
        """SELECT COALESCE(json_extract(payload,'$.price_source'),json_extract(payload,'$.source'))
        FROM score_snapshots WHERE id=?""", (snapshot_id,),
    ).fetchone()
    return row[0] if row else None


def read_history(conn, symbol, now, tracking):
    points = {p["date"]: {**p, "raw_score": p.get("raw_score")} for p in tracking.get("daily_scores", [])}
    continuous = None
    quality_standard = None
    meaning=None
    archive = None
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_history_archives'").fetchone():
        for row in conn.execute("SELECT id,payload FROM score_history_archives ORDER BY rowid DESC"):
            value = json.loads(row["payload"])
            if value.get("seed_identity") == tracking.get("seed_identity"):
                if digest(value) != row["id"]:
                    return {"status": "unavailable", "reason": "历史曲线档案完整性核验失败", "points": []}
                quality_standard = value.get("quality_standard")
                contract=QUALITY_CONTRACT.with_name('score-quality-v3.json') if quality_standard=='asset-score-quality-v3' else QUALITY_CONTRACT
                if quality_standard and value.get("quality_contract_sha256") != hashlib.sha256(contract.read_bytes()).hexdigest():
                    return {"status": "unavailable", "reason": "历史评分质量合同已变更，待重评", "points": []}
                points = {p["date"]: p for p in value["points"]}
                meaning=value.get('score_meaning_review')
                continuous, archive = value["continuous_mapping"], row["id"]
                break
    originals: list[dict[str, Any]] = []
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_records'").fetchone():
        for row in conn.execute(
            "SELECT * FROM score_records WHERE symbol=? AND model_version=? AND record_kind IN ('original','controlled') AND observed_at<=? ORDER BY rowid",
            (symbol, tracking.get("model_version"), now.isoformat()),
        ):
            r = json.loads(row["payload"])
            if tracking.get("history_source") == "tiingo" and original_price_source(conn, r["input_snapshot_id"]) != "tiingo":
                continue
            point = {
                "date": r["date"],
                "score": r["score"],
                "raw_score": r.get("raw_score"),
                "record_kind": r["record_kind"],
                "observed_at": row["observed_at"],
                "record_id": row["id"],
            }
            if point["date"] not in {p["date"] for p in originals}:
                originals.append(point)
    for p in originals:
        points[p["date"]] = p
    if not points:
        return {"status": "not_started", "points": []}
    market = tracking.get("market", "CN" if symbol in {"563020","518850","159361","159209"} else "US")
    last = min(max(points), now.date().isoformat())
    grid = sessions(min(points), last, market)
    ordered = [points.get(d, {"date": d, "score": None, "raw_score": None, "record_kind": "missing"}) for d in grid]
    valid = [p for p in ordered if p["score"] is not None]
    if any(not math.isfinite(p["score"]) or not 0 <= p["score"] <= 10 for p in valid):
        return {"status": "unavailable", "reason": "历史评分存在无效值", "points": []}
    return {
        "status": "available",
        "symbol": symbol,
        "model_version": tracking.get("model_version"),
        "archive_id": archive,
        "points": ordered,
        "original_observations": sum(p["record_kind"] == "original" for p in originals),
        "diagnostics": diagnostics(ordered, market, continuous, quality_standard,meaning),
        "historical_pit": "unverified",
    }


def render_history(history):
    if not history or history["status"] != "available":
        return ""
    points = history["points"]
    n = len(points)

    def x(i):
        return 44 + 900 * i / max(1, n - 1)

    def y(score):
        return 200 - 16 * score

    grid = "".join(
        f'<line x1="44" x2="944" y1="{y(v)}" y2="{y(v)}" stroke="#e4e9ed"/><text x="34" y="{y(v) + 4}" text-anchor="end">{v}</text>'
        for v in (0, 2, 4, 6, 8, 10)
    )
    paths = []
    for kind in ["historical_rebuild", "original", "controlled"]:
        segments, current = [], []
        for i, p in enumerate(points):
            if p["record_kind"] == kind and p["score"] is not None:
                current.append(f"{x(i):.2f},{y(p['score']):.2f}")
            elif current:
                segments.append(current)
                current = []
        if current:
            segments.append(current)
        for segment in segments:
            dash = ' stroke-dasharray="4 3"' if kind == "historical_rebuild" else ""
            paths.append(
                f'<polyline points="{" ".join(segment)}" fill="none" stroke="#237568" stroke-width="1.5"{dash}/>'
                if len(segment) > 1
                else ""
            )
    dots = "".join(
        f'<circle cx="{x(i):.2f}" cy="{y(p["score"]):.2f}" r="3" fill="#237568"><title>{escape(p["date"])} 原始观察 {p["score"]:.4f}，实际保存于{escape(p.get("observed_at", "未知"))}</title></circle>'
        for i, p in enumerate(points)
        if p["record_kind"] == "original" and p["score"] is not None
    )
    dates = "".join(
        f'<text x="{x(i):.2f}" y="224" text-anchor="{("start" if i == 0 else "end" if i == n - 1 else "middle")}">{points[i]["date"]}</text>'
        for i in sorted({0, n // 2, n - 1})
    )
    d = history["diagnostics"]
    fraction = d["full"]["fraction_lower_bound"]
    if not d["full"]["expected"]:
        return '<details class="score-history"><summary>评分历史与平稳度</summary><p>目前仅一条评分，尚无相邻交易日，平稳度未验证。</p></details>'
    status = {"passed": "通过", "failed": "未通过", "unverified": "未验证"}[d["status"]]
    annual = "；".join(f"{k}年 {v['fraction_lower_bound'] * 100:.2f}%" for k, v in d["annual"].items()) or "无完整年度"
    quality_text = f'共同平稳度：<strong>{status}</strong> · 相邻日变化≤2分 {fraction * 100:.2f}%（要求全期及各完整年度≥90%）；{annual}。'
    if d.get('stage') == 'research_observation_unqualified':
        quality_text = '研究观察 · 未通过正式准入；曲线保留逐日计算与缺失诊断，未授予统一分布、5分含义或原生收益资格。'
    if d.get("quality_v2"):
        q, contract = d["quality_v2"], d["quality_contract"]
        steps, discrimination = contract["daily_step"], contract["discrimination"]
        annual = "；".join(f"{k}年 {v['fraction_le1_lower_bound']*100:.2f}%" for k, v in q["annual"].items()) or "无完整年度"
        quality_text = (f'共同分数质量v2：<strong>{status}</strong> · 相邻日变化≤{steps["maximum_usual_step"]:g}分 '
                        f'{q["full"]["fraction_le1_lower_bound"]*100:.2f}%（要求全期及各完整年度≥{steps["minimum_fraction"]*100:g}%）；{annual}。'
                        f'最大变化≤{steps["maximum_observed_step"]:g}分；全期P95−P05 {q["full"]["central_range"]:.3f}分'
                        f'（要求≥{discrimination["p95_minus_p05_minimum"]:g}）。端点占比、近端点占比及连续天数均按同一合同检查。')
    if d.get('quality_v3'):
        q=d['quality_v3']
        shape=q['shape_diagnostics']['full']
        quality_text=(f'共同分数质量v3：<strong>{status}</strong> · 分值含义审核完成，解释限于相对回报机会，风险另列。'
            f'形态仅作诊断：日变化≤1分{shape["fraction_le1_lower_bound"]*100:.2f}% · 最大{shape["max_move"]:.3f}分 · 最长贴边{shape["longest_near_endpoint_run"]}日。'
            '历史分值审核不代表当天风险预测或独立未来验证。')
    if d.get('quality_v5'):
        q = d['quality_v5']
        full = q['current_distribution']['full_period']
        quality_text = (f'共同分数质量v5：<strong>{status}</strong> · 固定因果映射、原排序/G保持；普通机会分档已审核。'
            f'当前全期CDF偏离{full["uniform_cdf_distance"]*100:.2f}个百分点 · 中位数{full["median"]:.2f}分。'
            '删年敏感性保留诊断，5分不等于固定未来收益或胜率；独立前瞻仍待验证。')
    data = json.dumps(points, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    return f'''<details class="score-history"><summary>评分历史与平稳度 <span>{points[0]["date"]} — {points[-1]["date"]}</span></summary>
<p>历史重建为虚线；上线后的原始观察为圆点/实线（当前{history["original_observations"]}条）。缺分保留空白；不额外平滑分数，不代表历史当时实际出分。</p>
<svg viewBox="0 0 970 236" role="img" aria-label="逐日投资吸引力评分，0至10分，历史重建与原始观察分开">{grid}{"".join(paths)}{dots}<line data-score-history-cursor x1="944" x2="944" y1="35" y2="204" stroke="#9a7b43" stroke-dasharray="3 3" visibility="hidden"/><circle data-score-history-selected r="3" fill="#9a7b43" visibility="hidden"/>{dates}</svg>
<label class="score-history-slider">逐日查分 <input type="range" min="0" max="{n - 1}" value="{n - 1}" aria-label="选择评分日期" data-score-history-point></label><p class="score-history-readout" role="status" aria-live="polite">{points[-1]["date"]} · {points[-1]["score"] if points[-1]["score"] is not None else "缺分"}分</p><script type="application/json" class="score-history-data">{data}</script>
<p>{quality_text}</p>
<p>平均单日变化 {d["average_move"]:.3f}分 · 最大 {d["largest_move"]:.3f}分 · ＞1分 {d["over1"]}次 · ＞2分 {d["over2"]}次。</p>
<p>0分占 {d["zero_fraction"] * 100:.2f}% · 10分占 {d["ten_fraction"] * 100:.2f}% · 最长连续0分 {d["longest_zero_run"]}个交易日。触及上下限会遮住未截断分数的变化，平稳度通过不等于没有跳变。</p></details>'''

"""Explain the frozen v18 output from the record itself, without re-fetching market data."""

from html import escape
from math import expm1, isclose, isfinite, tanh

from .score_numbers import precise

FIELDS = {
    "adj_close": ("黄金 ETF 复权收盘价", "CNY/份", "{:.3f} 元"),
    "DFII10": ("美国十年期实际利率", "percent", "{:.2f}%"),
    "DFII10_chg60": ("实际利率 60 日变化", "percentage_points", "{:+.2f} 个百分点"),
    "ECB_FIXED6_CHANGE": ("六币种美元篮子 60 日涨跌", "log_change", "{:+.2%}"),
}


def matches(record):
    if record.get("symbol") != "518850":
        return False
    from . import gold_treasury_model, gold_v18_model

    return record.get("model_version") in (gold_v18_model.VERSION, gold_treasury_model.VERSION)


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def breakdown(record):
    """Reject incomplete or contradictory records instead of explaining another formula."""
    if not matches(record):
        return None
    from .observation_models import model_for_version
    from .pipeline import digest

    rows = record.get("factors") or []
    if (
        len(rows) != 1
        or rows[0].get("id") != "v18_return_risk"
        or rows[0].get("provenance_kind") != "final_model_output"
    ):
        return None
    row = rows[0]
    ref = row.get("reference") or {}
    required = ("predicted_return", "reference_return", "predicted_drawdown", "reference_drawdown", "stress_gap")
    if not all(_number(ref.get(key)) for key in required) or not _number(record.get("score")):
        return None
    if not all(type(ref.get(key)) is int and ref[key] >= 0 for key in ("mature_cases", "unfinished_cases")):
        return None
    if not all(0 <= ref[key] <= 1 for key in required[2:]):
        return None
    try:
        frozen = model_for_version(record["model_version"]).bundle()
    except (OSError, ValueError):
        return None
    if record.get("model_definition_id") != digest(frozen["model"]):
        return None
    spec = frozen["algorithm"]["parameters"]["dual_speed"]
    penalty, width = spec["penalty"], spec["width"]
    upside = ref["predicted_return"] - ref["reference_return"]
    base = ref["predicted_drawdown"] - ref["reference_drawdown"]
    extra = min(1 - ref["predicted_drawdown"], ref["stress_gap"])
    initial = upside - penalty * base
    total = initial - penalty * extra
    if not isclose(5 + 5 * tanh(total / width), record["score"], abs_tol=1e-10, rel_tol=0):
        return None
    return dict(
        ref=ref,
        upside=upside,
        base=base,
        extra=extra,
        penalty=penalty,
        width=width,
        without=5 + 5 * tanh(initial / width),
        total=total,
    )


def message(info, score):
    if info is None:
        return "原始记录不足以核对收益与回撤的计算过程，保留当日评分。"
    if info["extra"] > 0:
        return f"按收益和基础回撤计算为 {precise(info['without'], 2)} 分。计入额外回撤压力后为 {precise(score, 6)} 分。"
    return "当日未增加额外回撤压力，评分由预测超现金收益和基础回撤共同决定。"


def with_summaries(score):
    """Format the product response only, leaving the original score and its record intact."""
    record = score.get("explanation") or {}
    if not matches(record) or score.get("model_version") != record["model_version"]:
        return score
    if score.get("date") != record.get("date") or score.get("value") != record.get("score"):
        return score
    result = {**score, "summary": message(breakdown(record), score["value"])}
    change = score["change"]
    if change["status"] == "available":
        result["change_summary"] = f"{change['label']} {precise(change['score'], 6, signed=True)} 分。"
    return result


def _inputs(record):
    rows = record["factors"][0].get("inputs") or []
    items = []
    for key, (name, unit, fmt) in FIELDS.items():
        found = [v for v in rows if v.get("series_id") == key]
        v = found[0] if len(found) == 1 else {}
        value = v.get("value")
        if (
            v.get("unit") != unit
            or not _number(value)
            or not v.get("observation_date")
            or (unit == "log_change" and abs(value) > 100)
            or v.get("adopted_session") != record["date"]
        ):
            items.append(f"<li>{name} · 原始依据待核验</li>")
            continue
        shown = fmt.format(expm1(value) if unit == "log_change" else value)
        observed = escape(str(v["observation_date"]))
        items.append(f"<li>{name} <b>{shown}</b> · {observed}</li>")
    return '<ul class="gold-inputs">' + "".join(items) + "</ul>"


def render(record, change):
    info = breakdown(record)
    text = message(info, record["score"])
    current = f'<p class="explanation-summary">{escape(text)}</p>'
    if info:
        r = info["ref"]
        penalty = info["penalty"]
        cost = penalty * info["extra"]
        current += f"""
        <table class="gold-estimates"><thead><tr><th>一年期预测</th><th>本次</th><th>历史平均</th><th>相差</th></tr></thead>
        <tbody><tr><th>超现金收益</th><td>{r["predicted_return"]:.2%}</td><td>{r["reference_return"]:.2%}</td><td>{info["upside"] * 100:+.2f}</td></tr>
        <tr><th>最大回撤</th><td>{r["predicted_drawdown"]:.2%}</td><td>{r["reference_drawdown"]:.2%}</td><td>{info["base"] * 100:+.2f}</td></tr></tbody></table>
        <p class="muted">历史平均取自 {r["mature_cases"]} 个已到期案例。相差一列的单位为百分点。</p>
        <h4>未到期买点的影响</h4>
        <p>{r["unfinished_cases"]} 个未到期月末买点的额外回撤压力为 <strong>{r["stress_gap"] * 100:.2f} 个百分点</strong>。
        模型对回撤按 {penalty:g} 倍计入，额外抵扣收益优势 {cost * 100:.2f} 个百分点。</p>
        <p class="muted">每笔买点只计入历史最大回撤超出模型预期的部分，再对全部未到期买点取平均。价格回升后，先前的最大回撤仍会保留。</p>
        <h4>采用的行情与宏观数据</h4>{_inputs(record)}
        <details class="explanation-inputs"><summary>计算公式与数据口径</summary>
        <p>行情用于计算 60 日趋势和近期下行风险。模型结合实际利率、美元变化以及它们与趋势的交互，联合预测收益和回撤。各项输入没有单独的分值。</p>
        <p>变化均按 60 个境内交易日计算。美元篮子将原始对数变化换算为涨跌幅。各行日期为观察日，采用日为 {escape(record["date"])}。</p>
        <p>回撤合计最高计至 100%。调整后收益优势等于原收益优势减去 {penalty:g} 倍的回撤差额（含额外压力），为 {info["total"]:+.2%}。
        评分 = 5 + 5 × tanh（调整后收益优势 ÷ {info["width"]:.0%}），按未舍入数字计算。</p></details>"""
    if change["status"] == "available":
        before = change.get("previous_score", record["score"] - change["score"])
        delta = change["score"]
        comparison = (
            f'<p class="explanation-summary">{escape(change["label"])} · {precise(delta, 6, signed=True)} 分</p>'
            f"<p>{escape(change['from_date'])}　{precise(before, 6)} 分</p>"
            f"<p>{escape(record['date'])}　{precise(record['score'], 6)} 分</p>"
        )
    else:
        comparison = f'<p class="notice">{escape(change["reason"])}</p>'
    return current, comparison

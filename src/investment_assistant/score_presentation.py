"""One explanation presentation contract; layouts follow actual algorithm structure."""

from html import escape

from . import gold_score_detail
from .score_numbers import change_number, precise, score_number
from .score_history_presentation import render_history
from .score_promotion_display import approved_score
from .score_usage import score_period
from .score_usage_presentation import usage_details
from .time_presentation import beijing_time, date_html


def e(value):
    return escape(str(value), quote=True)


def axis(value, interpretation=None):
    marker = (
        ""
        if value is None
        else f'<span class="score-marker" data-position="{value / 10 * 100!r}" aria-label="{precise(value)}分"></span>'
    )
    interpretation = interpretation or {}
    lower = e(interpretation.get('lower_label', '吸引力较低'))
    upper = e(interpretation.get('upper_label', '吸引力较高'))
    return f'<div class="scale" aria-label="量化评分范围0至10">{marker}</div><div class="scale-labels"><span>0</span><span>5</span><span>10</span></div><p class="muted">{lower} <span class="right">{upper}</span></p>'


def contribution(value):
    return f'<strong class="contribution {"positive" if value > 0 else "negative" if value < 0 else "neutral"}">{precise(value, 3, signed=True)} 分</strong>'


REFERENCE_LABELS = {
    "normal_reference":"初训常态超现金年收益", "economic_gap":"2／8分相对常态收益差", "forecast_value":"模型预期超现金年收益", "initial_mean":"原模型初训均值", "return_coefficient":"原收益系数", "raw_feature":"原始特征值",
    "derived_value": "原始特征值", "center": "映射参考点", "scale": "映射尺度",
    "source_date": "特征原值日期", "carry_sessions": "额外沿用交易日数",
    "endpoint_value": "窗口末原值", "startpoint_value": "窗口初原值", "reference_price": "参照复权价",
    "window_sessions": "窗口交易日数",
    "samples": "有效样本数",
    "includes_today": "包含当日",
    "start": "窗口起日",
    "end": "窗口末日",
    "less": "小于采用值的样本",
    "ties": "与采用值相等的样本",
    "method": "计算方法",
    "mapped_input": "映射采用值",
    "input_unit": "采用值单位",
    "bounds": "固定上下界",
    "direction": "方向",
    "window": "参照窗口",
    "ema12": "12日EMA",
    "ema26": "26日EMA",
    "signal_ema9": "9日信号EMA",
    "ema_adjust": "EMA调整",
    "drawdown_ratio": "内部回撤比例",
    "x": "PCHIP输入节点",
    "y": "PCHIP子分节点",
    "quantile10": "历史10%分位",
    "median": "历史中位数",
    "quantile90": "历史90%分位",
    "width_floor": "宽度下限",
    "width": "实际采用宽度",
    "z": "标准化变化z",
    "change_unit": "变化单位",
    "raw_macro_score": "平滑前宏观分",
    "span": "指数平滑跨度",
    "alpha": "每日更新权重",
    "seed": "中性初值",
    "warmup": "状态预热",
    "missing": "缺失处理",
    "halflife": "风险记忆半衰期",
    "raw_risk_score": "记忆平滑前分数",
    "previous_memory_score": "上一交易日记忆分数",
    "memory_alpha": "当日原分采用权重",
    "memory_initial_score": "记忆初始分数",
    "inflation_pipeline": "通胀预期采用链路",
    "accession": "原始财报编号",
    "equivalent_b_shares": "同报告期末等价B股数",
    "annualized_profit_usd": "12季度平均年化盈利（美元）",
    "interpretation": "解释范围",
}


def reference_text(reference):
    def value_text(key, value):
        if "equivalent_b_shares" in reference and "annualized_profit_usd" in reference:
            if key in {"derived_value", "center", "scale"} and isinstance(value, (int, float)):
                return f"{value * 100:.4f}%"
            if key in {"equivalent_b_shares", "annualized_profit_usd"} and isinstance(value, (int, float)):
                return f"{value:,.2f}"
        return ('是' if value else '否') if isinstance(value, bool) else e(value)

    return (
        "；".join(
            f"{REFERENCE_LABELS.get(key, key)}：{value_text(key, value)}"
            for key, value in reference.items()
        )
        or "原始参照待核验"
    )


def input_timing_note(row):
    if row.get('provenance_kind')=='fixed_model_parameter':
        return ' · 冻结模型参数，非当日来源观察'
    if row.get("series_id") == "financials":
        return " · 原始季度财报；报告期末180个自然日内有效，不按每日数据延用计算"
    if row.get("series_id") == "adj_close":
        return ""
    return f' · 固定延迟 {e(row.get("lag_sessions", "待核验"))} 个交易日 · 额外沿用 {e(row.get("carry_sessions", "待核验"))} 个交易日'


def factor_cards(explanation):
    if explanation["kind"] == "exact_rule":
        branch = explanation["active_branch"]
        rule_rows = "".join(
            f"<li>{e(rule['label'])}：采用值 {e(rule['value'])} {e(rule['unit'])}，阈值 {e(rule['operator'])} {e(rule['threshold'])}；{'满足' if rule['matched'] else '不满足'} · 观察日 {e(rule.get('observation_date', '原始输入快照待核验'))} · 采用日 {e(explanation['date'])}</li>"
            for rule in explanation["conditions"]
        )
        return f'<section class="rule-path"><h4>实际规则路径</h4><ul>{rule_rows}</ul><p>生效分支：{e(branch["description"])}</p><p>规则输出：{explanation["score"]:.4f}分</p></section>'
    rows = []
    bases = []
    groups: dict[str, float] = {}
    for factor in explanation["factors"]:
        group = factor.get("presentation_group")
        if group:
            groups[group] = groups.get(group, 0) + factor["contribution"]
        basis = (
            "".join(
                f"<li>{e(row['label'])}：{e(row['value'])} {e(row['unit'])} · 观察日 {e(row.get('observation_date', row.get('date', '未知')))} · 采用日 {e(row.get('adopted_session', explanation['date']))}{input_timing_note(row)}</li>"
                for row in factor.get("inputs", [])
            )
            or "<li>原始输入快照待核验</li>"
        )
        response = " × 非对称响应" if factor.get("contribution_transform") else ""
        members = ''.join(f"<tr><td>{e(c['label'])}</td><td>{c['subscore']:.4f}</td><td>{c['coefficient']:.6g}</td></tr>" for c in factor.get('components', []))
        component_table = ('<table><thead><tr><th>宏观成员</th><th>当前子分</th><th>内部系数</th></tr></thead><tbody>' + members + '</tbody></table><p>内部先合成截断，再平滑；最终贡献以宏观组的平滑子分计算。</p>') if members else ''
        details = f"<details><summary>原始依据</summary><p>子分 {factor['subscore']:.4f} · 系数 {factor['coefficient']:.6g}{response}</p><ul>{basis}</ul><p>映射：{e(factor.get('mapping', '原始映射待核验'))}</p><p>窗口及参照：{reference_text(factor.get('reference', {}))}</p>{component_table}</details>"
        bases.append(f"<h4>{e(factor['label'])}</h4>{details}")
        rows.append(
            f'<tr><td><span>{e(factor["label"])}</span></td><td class="factor-subscore">{factor["subscore"]:.4f}</td><td class="factor-coefficient">{factor["coefficient"]:.6g}{response}</td><td>{contribution(factor["contribution"])}</td></tr>'
        )
    grouped = "".join(f"<div><p>{e(name)}</p>{contribution(value)}</div>" for name, value in groups.items())
    groups_html = (
        f'<p>从计算中心 {explanation["baseline"]:.3f} 出发</p><div class="model-groups">{grouped}</div>'
        if groups
        else ""
    )
    table = (
        '<table class="factor-table"><thead><tr><th>模型因子</th><th>子分</th><th>系数</th><th>贡献 / 分</th></tr></thead><tbody>'
        + "".join(rows)
        + "</tbody></table>"
    )
    raw, final = explanation['raw_score'], explanation['score']
    status = '低于下限，按0分显示' if raw < 0 else '超过上限，按10分显示' if raw > 10 else '在0—10分范围内，无需截断'
    total = sum(f['contribution'] for f in explanation['factors'])
    adjustment = (f'<div class="score-clipping"><p>计算起点 {explanation["baseline"]:.4f} ＋ 因子贡献合计 {total:+.4f} '
                  f'＝ 未截断分数 <strong>{raw:.4f}</strong></p><p>{status}；最终评分 <strong>{final:.4f}</strong>。</p>'
                  '<p class="muted">上下限只限制最终输出，不是额外因子，不代表投资吸引力加分。显示尾差来自四舍五入。</p></div>')
    if explanation.get('final_score_mapping'):
        mapping = explanation['final_score_mapping']
        anchors = '，'.join(f'{a:g}→{b:g}' for a,b in zip(mapping['source_anchors'], mapping['target_anchors'], strict=True))
        adjustment = (f'<div class="score-clipping"><p>计算起点 {explanation["baseline"]:.4f} ＋ 因子贡献合计 {total:+.4f}'
                      f'＝ 未截断分数 <strong>{raw:.4f}</strong>；原SG041限幅后 {explanation["pre_mapping_score"]:.4f}分。</p>'
                      f'<p>固定末端映射 {e(anchors)}，节点之间按直线计算；刻度调整 '
                      f'{explanation["final_mapping_adjustment"]:+.4f}分，最终评分 <strong>{final:.4f}</strong>。</p>'
                      '<p class="muted">因子贡献按原SG041刻度展示，末端调整单列核对；原排序保持，模拟仓位随最终分数变化。</p></div>')
    basis_panel = (
        '<details class="explanation-inputs"><summary>原始输入、日期与计算口径</summary>'
        + "".join(bases)
        + "</details>"
    )
    meaning=''
    if explanation.get('score_meaning'):
        meaning=f'<p>{e(explanation["score_meaning"])}</p><p>{e(explanation.get("explanation_note",""))}</p>'
        table=table.replace('<th>子分</th>','<th>计算输入</th>').replace('<th>模型因子</th>','<th>计算项</th>')
    return meaning + groups_html + table + adjustment + basis_panel


def change_cards(change):
    if change["status"] != "available":
        return f'<p class="notice">{e(change["reason"])}</p>'
    rows = "".join(
        f'<div class="factor-title"><span>{e(row["label"])}</span>{contribution(row["contribution"])}</div>'
        for row in change["factors"]
    )
    special = (
        "<p>总分仍为上限/下限，内部贡献已有变化。</p>"
        if change["score"] == 0
        and change.get("current_score") in (0, 10)
        and (change.get("current_clip_adjustment") or change.get("previous_clip_adjustment"))
        and any(row["contribution"] for row in change["factors"])
        else ""
    )
    return f'<p>{e(change["label"])} · 总分变化 {precise(change["score"], signed=True)}分</p>{special}{rows}<p class="score-clipping">上下限截断差额的变化：{change["clip_adjustment"]:+.4f}分（用于核对总分变化，不是因子加减分）。</p>'


def yield_revision_detail(review):
    if not review:
        return ''
    day=e(review['source_day'])
    note=(f'{day} 的指数股息率从 {review["first_value"]:.5%} 修订为 {review["actual_value"]:.5%}。'
          f'本期实际量化评分为 {review["original_score"]:.2f}，若沿用项目最早留存的同日值，'
          f'复算为 {review["first_score"]:.2f}。')
    return '<p><strong>指数股息率修订</strong> '+note+'</p>'



def revision_confirmed(score):
    revision = score.get("latest_revision") or {}
    admission = score.get("admission") or {}
    return bool(
        admission.get("status") == "passed"
        and revision.get("record_id") and revision.get("input_snapshot_id")
        and revision.get("model_version") and revision.get("date")
        and admission.get("record_id") == revision["record_id"]
        and admission.get("snapshot_id") == revision["input_snapshot_id"]
        and admission.get("model_version") == revision["model_version"] == score.get("model_version")
        and admission.get("target") == revision["date"] == score.get("date")
    )


def refresh_details(score):
    if gap := score.get("reviewed_gap"):
        return (f'<details class="explanation-evidence"><summary>历史缺分记录</summary>'
                f'<p>{e(gap["summary"])}。</p><p>当日记录（{e(gap["dates"][-1])}） · {e(score["reason"])}</p></details>')
    refresh = score.get("refresh")
    if not refresh:
        return ""
    label = {"current": "原始输入已追上", "pending": "部分来源晚发布，等待有限补查",
             "failed": "最近补查失败，保留原始评分"}.get(refresh["status"], "原始输入等待复核")
    revision = score.get("latest_revision")
    revised = ""
    if revision:
        confirmed = revision_confirmed(score)
        verdict = "本次输入核验通过，仅对应重算记录" if confirmed else "当前未确认这次重算可用"
        revised = (f'<p>原始量化评分 {score["value"]:.4f} 分。{beijing_time(revision["observed_at"])} 补取后复核，'
                   f'重算为 {revision["score"]:.4f} 分。{verdict}。</p>'
                   '<p>原始观察及既有模拟账户保留，重算不会回填过去的交易。</p>'
                   f'<details><summary>查看补取版本拆解</summary>{factor_cards(revision)}</details>')
    return (f'<details class="explanation-evidence"><summary>输入更新检查 · {label}</summary>'
            f'<p>最后检查 {beijing_time(refresh.get("checked_at"))}。{e(refresh.get("reason") or "")}</p>'
            '<p>来源更新状态与模型准入分别判断；模型原有延迟采用、有限延用及公式保持不变。</p>'
            f'{revised}{yield_revision_detail(score.get("yield_revision_review"))}</details>')


def render_score(asset):
    score = asset.get("score", {})
    meaning_review=(asset.get('score_history',{}).get('diagnostics',{}).get('quality_v3') or {}).get('meaning',{})
    interpretation=score.get('display_interpretation') or meaning_review.get('definition',{}).get('display_interpretation',{})
    value = score.get("value")
    if value is None:
        has_model = bool(score.get("model_version") or (score.get("admission") or {}).get("model_version")
                         or score.get("qualification"))
        badge = "当期暂无评分" if has_model else "模型待研究"
        if score.get("qualification") == "research_ready":
            badge = "研究核验通过 / 当期分数缺失"
        note = "当期暂无有效的量化评分。" if has_model else "尚无已准入模型和真实分数。"
        return f'<section class="panel score"><div class="score-heading"><h3>量化评分</h3><p class="badge neutral">{badge}</p></div><div class="score-value">— <small>/ 10</small></div>{axis(None, interpretation)}<p class="empty-model-note">{e(score.get("reason") or note)}</p></section>'
    explanation = score.get("explanation")
    label = "研究观察 · 未通过正式准入" if score.get('qualification') == 'research_observation_unqualified' else "研究参考 · 未上线" if score.get('qualification') == 'research_reference' else "受控验证样例" if score.get("qualification") == "controlled" else "研究观察模型"
    qualified = approved_score(asset, score.get('model_version'), (explanation or {}).get('model_definition_id'))
    if qualified:
        label = "已正式准入"
    verification = ("本版量化评分已通过晋升评审。独立效果按上线后的原始评分跟踪。"
                    if qualified else "历史PIT、独立样本未验证，非正式晋升。")
    gap = score.get("reviewed_gap")
    stale_reason = score.get("reason") or "当期必需输入不合格"
    if stale_reason == "相关输入质量尚未正向核验恢复" and revision_confirmed(score):
        stale_reason = "重算输入已核验，原分仍暂停采用"
    reason = (
        (f'<p class="score-gap-note"><span>{e(gap["label"])}，</span>'
         f'{e(gap["summary"].removeprefix(gap["label"] + "，"))}。</p>') if gap else
        f'<p class="notice">保留上次分数及原日期；{e(stale_reason)}</p>'
        if score["status"] == "stale" and score.get('qualification') != 'research_reference'
        else ""
    )
    delta = score["change"]
    delta_label = f"{delta['label']} {precise(delta['score'], signed=True)}分" if delta["status"] == "available" else delta["reason"]
    opener = (
        '<button class="score-detail-link" type="button" data-open-score>查看量化评分拆解 →</button>'
        if explanation
        else "<p>解释缺失，原始输入快照待核验。</p>"
    )
    period = score_period(asset)
    if period == "本期评分":
        period = "当期评分有效"
    if score.get('qualification') == 'research_reference':
        period = '研究快照待更新' if score['status']=='stale' else '研究快照 · 非原始观察'
    reference = (asset.get("market_timing") or {}).get("read_at") or (asset.get("quote") or {}).get("date")
    change_period = "较前日" if delta.get("sessions") == 1 else "较上次"
    amount = e(score_number(value))
    if delta["status"] == "available":
        change_text = change_number(delta["score"])
        if change_text not in ("微升", "微降", "持平"):
            change_text += "<small>分</small>"
    change = (f'<div class="score-change" title="{e(delta.get("label", "比较区间待核验"))}"><span>{change_period}</span><strong class="{"positive" if delta["score"] > 0 else "negative" if delta["score"] < 0 else "neutral"}">{change_text}</strong></div>'
              if delta["status"] == "available" else f'<span class="score-change-unavailable" title="{e(delta_label)}">暂无可比前值</span>')
    panel = f'<section class="panel score"><div class="score-heading"><h3>量化评分</h3><p class="badge neutral">{label}</p></div><div class="score-result"><div class="score-value">{amount} <small>/ 10</small></div>{change}</div>{axis(value, interpretation)}<div class="score-footer"><p class="score-period">{date_html(score["date"], reference)} · {e(period)}</p><div class="score-actions">{opener}</div></div>{usage_details(score)}{render_history(asset.get('score_history'), gap=gap)}{reason}</section>'

    if not explanation:
        return panel
    meaning_note=('<p>本评分采用已冻结的固定公式。5分是固定公式的计算中心，'
        '不表示常态收益、风险中性或50%胜率；高分的历史回报与风险证据见评分效果。</p>'
        if meaning_review.get('kind')=='fixed_ordinal' else '')
    if interpretation:
        meaning_note=f'<p>{e(interpretation.get("description", ""))}</p><p>{e(interpretation.get("midpoint", ""))}</p>'
    if gold_score_detail.matches(explanation):
        composition, comparison = gold_score_detail.render(explanation, delta)
    else:
        composition = f'<p class="explanation-summary">{e(score["summary"])}</p>{meaning_note}{factor_cards(explanation)}'
        comparison = f'<p class="explanation-summary">{e(score["change_summary"])}</p>{change_cards(delta)}'
    detail = f"""<dialog id="score-detail" aria-labelledby="score-detail-title"><div class="detail-header"><div><p class="eyebrow">量化评分拆解 · {e(asset["symbol"])} · <time>{e(score["date"])}</time></p><h2 id="score-detail-title">量化评分拆解</h2></div><button type="button" data-close-score aria-label="关闭量化评分拆解">关闭 ✕</button></div>
<p>{e(score["model_version"])} · {label} · {e("原始记录" if score["record_kind"] == "original" and gold_score_detail.matches(explanation) else score["record_kind"])}</p><div class="detail-score"><strong>{amount}</strong><small>/ 10</small> <span>详情分数 {precise(value, 6 if gold_score_detail.matches(explanation) else 4)}</span></div>{axis(value, interpretation)}
{refresh_details(score)}<div class="explanation-switch" role="group" aria-label="评分解释视图"><button data-score-view="composition" aria-pressed="true">当前构成</button><button data-score-view="change" aria-pressed="false">{change_period}变化</button></div>
<section data-explanation="composition">{composition}</section><section data-explanation="change" hidden>{comparison}</section>
<details class="explanation-evidence"><summary>记录身份与验证边界</summary><dl class="provenance"><dt>输入快照</dt><dd>{e(explanation["input_snapshot_id"])}</dd><dt>模型定义</dt><dd>{e(explanation.get("model_definition_id", score["model_version"]))}</dd><dt>解释版本</dt><dd>{e(explanation["explanation_version"])}</dd><dt>输出记录</dt><dd>{e(explanation["record_id"])}</dd><dt>{'重建保存时间' if score.get('qualification') == 'research_reference' else '原始保存时间'}</dt><dd>{beijing_time(score.get("observed_at"))}</dd><dt>解释资格</dt><dd>精确分数构成；不是收益归因或经济因果。{verification}{'' if gap else e(score.get('reason') or '')}</dd></dl><a href="{e(score.get('records_url') or '/api/records?asset='+asset['symbol'])}">{'查看研究输入与重建输出' if score.get('qualification') == 'research_reference' else '查看保存的输入与原始输出'}</a></details></dialog>"""
    return panel + detail

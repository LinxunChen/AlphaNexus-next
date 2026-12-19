"""Score-history display; kept outside the frozen calculation implementation."""

import json
from html import escape

from .score_numbers import precise, score_number

CURVE_SOURCE_NOTE = ('历史回测（虚线）用同版模型和留存的历史数据重算过去的评分。'
                     '实盘观察（圆点）是系统上线后实际算出并保存的评分。交易另在模拟账户中跟踪。'
                     '曲线保留逐日分数，缺分处留空。')


def _legend(history):
    extra = '<span><i class="history-reconstructed"></i>事后补算</span>' if history.get('reconstructions') else ''
    return ('<span class="history-legend"><span><i class="history-dashed"></i>历史回测</span>'
            f'<span><i class="history-original"></i>实盘观察</span>{extra}</span>')


def _chart(history, *, compact=False, explore=False):
    points = history["points"]
    n = len(points)

    def x(i):
        return 44 + 900 * i / max(1, n - 1)

    def y(score):
        return 200 - 16 * score

    grid = "".join(
        f'<line x1="44" x2="944" y1="{y(v)}" y2="{y(v)}" stroke="#e4e9ed"/><text x="34" y="{y(v) + 4}" text-anchor="end">{v}</text>'
        for v in ((0, 5, 10) if compact else (0, 2, 4, 6, 8, 10))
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
            if len(segment) > 1:
                dash = ' stroke-dasharray="4 3"' if kind == "historical_rebuild" else ""
                paths.append(f'<polyline points="{" ".join(segment)}" fill="none" stroke="#237568" '
                             f'stroke-width="2" vector-effect="non-scaling-stroke"{dash}/>')
            elif kind != 'original':
                cx, cy = segment[0].split(',')
                paths.append(f'<circle class="history-single-point" cx="{cx}" cy="{cy}" r="2" '
                             'stroke="#237568" fill="white" vector-effect="non-scaling-stroke"/>')
    dots = "".join(
        f'<circle cx="{x(i):.2f}" cy="{y(p["score"]):.2f}" r="3" fill="#237568"><title>{escape(p["date"])} 实盘观察 {precise(p["score"])}，实际保存于{escape(p.get("observed_at") or "未知")}</title></circle>'
        for i, p in enumerate(points)
        if p["record_kind"] == "original" and p["score"] is not None
    )
    for i, point in enumerate(points):
        if point['record_kind'] == 'reconstructed' and point['score'] is not None:
            px, py = x(i), y(point['score'])
            dots += (f'<path d="M {px:.2f} {py-4:.2f} l 4 4 -4 4 -4 -4 Z" fill="#fff" stroke="#9a7b43">'
                     f'<title>{escape(point["date"])} 事后补算 {precise(point["score"])}</title></path>')
    dates = "".join(
        f'<text x="{x(i):.2f}" y="224" text-anchor="{("start" if i == 0 else "end" if i == n - 1 else "middle")}">{points[i]["date"]}</text>'
        for i in sorted({0, n // 2, n - 1})
    )
    data = json.dumps(points, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    selected = points[-1]
    selected_value = precise(selected["score"]) if selected["score"] is not None else '缺分'
    kind_labels = {"historical_rebuild": "历史回测", "original": "实盘观察", "controlled": "受控记录", "missing": "缺失", "reconstructed": "事后补算"}
    selected_kind = kind_labels.get(selected["record_kind"], "受控记录")
    selected_note = (f'未截断 {precise(selected["raw_score"])}' if selected.get("raw_score") is not None else '')
    if selected.get("observed_at"):
        from .time_presentation import beijing_time

        selected_note += (' · ' if selected_note else '') + '实际保存于 ' + beijing_time(selected['observed_at'])
    if selected.get('reconstructed_at'):
        from .time_presentation import beijing_time
        selected_note = '事后补算于 ' + beijing_time(selected['reconstructed_at']) + '，仅供回顾。模拟成交沿用当时记录'
    heading = '<span>逐日量化评分 <small>0—10 分</small></span>' + _legend(history)
    if explore:
        buttons = ''.join(f'<button type="button" data-months="{months}" aria-pressed="{str(not months).lower()}">'
                          f'{label}</button>' for months, label in [(3, '近 3 个月'), (12, '近 1 年'), (0, '全部')])
        heading = ('<h3>评分走势</h3><div class="history-ranges" role="group" aria-label="展示时段">'
                   + buttons + '</div>')
    view = 'viewBox="0 24 970 188" preserveAspectRatio="none"' if compact else 'viewBox="0 0 970 236"'
    axis = ('<span class="history-levels" aria-hidden="true"><i>10</i><i>5</i><i>0</i></span>'
            if compact else '')
    if compact:
        dates = ''
        date_axis = (f'<div class="history-date-axis"><time>{escape(points[0]["date"])}</time>'
                     f'<time>{escape(points[-1]["date"])}</time></div>')
    else:
        date_axis = '<p class="history-scroll-hint">左右滑动查看完整曲线</p>'
    return f'''<div class="history-chart-heading">{heading}</div>
<div class="history-chart">{axis}
<svg {view} role="img" aria-label="逐日量化评分，0至10分，虚线为历史回测，圆点为实盘观察">{grid}{"".join(paths)}{dots}<line data-score-history-cursor x1="944" x2="944" y1="35" y2="204" stroke="#9a7b43" stroke-dasharray="3 3" visibility="hidden"/><circle data-score-history-selected r="3" fill="#9a7b43" visibility="hidden"/>{dates}</svg>
</div>{date_axis}<div class="history-inspector"><div class="score-history-readout" role="status" aria-live="polite"><div><time data-history-date>{selected["date"]}</time><span class="history-kind" data-history-kind>{selected_kind}</span></div><strong data-history-value>{selected_value}</strong><small data-history-unit>{'分' if selected['score'] is not None else ''}</small><p data-history-note>{selected_note}</p></div>
<label class="score-history-slider"><span>逐日查分<small>拖动滑块或使用 ← → 键</small></span><input type="range" min="0" max="{n - 1}" value="{n - 1}" aria-label="选择量化评分日期" data-score-history-point></label></div><script type="application/json" class="score-history-data">{data}</script>'''


def render_history(history, *, gap=None):
    if not history or history['status'] != 'available' or not history.get('points'):
        return ''
    if history.get('four_check_display'):
        return _quality_history(history, history['four_check_display'], gap=gap)
    points = history['points']
    d = history["diagnostics"]
    fraction = d["full"]["fraction_lower_bound"]
    if not d["full"]["expected"]:
        return '<details class="score-history"><summary><span class="history-title">量化评分历史与平稳度</span><span class="history-toggle" aria-hidden="true"></span></summary><div class="history-body"><p>目前仅一条评分，尚无相邻交易日，平稳度未验证。</p></div></details>'
    status = {"passed": "通过", "failed": "未通过", "unverified": "未验证"}[d["status"]]
    annual = "；".join(f"{k}年 {v['fraction_lower_bound'] * 100:.2f}%" for k, v in d["annual"].items()) or "无完整年度"
    step_label = "相邻日变化 ≤ 2 分"
    band_panel=''
    method = f'共同平稳度：<strong>{status}</strong>。要求全期及各完整年度的相邻日变化≤2分比例≥90%；{annual}。'
    if d.get("quality_v2") and not (d.get("quality_v7") or d.get("quality_v6") or d.get("quality_v5")):
        q, contract = d["quality_v2"], d["quality_contract"]
        steps, limits = contract["daily_step"], contract["discrimination"]
        fraction = q["full"]["fraction_le1_lower_bound"]
        step_label = f'相邻日变化 ≤ {steps["maximum_usual_step"]:g} 分'
        annual = "；".join(f"{k}年 {v['fraction_le1_lower_bound']*100:.2f}%" for k, v in q["annual"].items()) or "无完整年度"
        method = (f'共同分数质量v2：<strong>{status}</strong>。全期及各完整年度的{step_label}比例须≥{steps["minimum_fraction"]*100:g}%；{annual}。'
                  f'最大变化须≤{steps["maximum_observed_step"]:g}分；全期P95−P05 {q["full"]["central_range"]:.3f}分（要求≥{limits["p95_minus_p05_minimum"]:g}）。'
                  f'端点占比 {q["full"]["endpoint_fraction"]*100:.2f}%（上限{limits["exact_endpoint_total_fraction_maximum"]*100:g}%）；'
                  f'近端点占比 {q["full"]["near_endpoint_fraction"]*100:.2f}%（上限{limits["near_endpoint_total_fraction_maximum"]*100:g}%）；'
                  f'最长连续近端点 {q["full"]["longest_near_endpoint_run"]}日（上限{limits["longest_near_endpoint_run_maximum_sessions"]}日）。')
    if d.get('quality_v3') and not (d.get('quality_v7') or d.get('quality_v6') or d.get('quality_v5')):
        q=d['quality_v3']
        shape=q['shape_diagnostics']['full']
        method=(f'旧版分数质量v3：<strong>{"审核完成" if q["status"] == "passed" else "未通过"}</strong> · 分值含义审核完成，解释限于相对回报机会，风险另列。'
            f'形态仅作诊断：日变化≤1分{shape["fraction_le1_lower_bound"]*100:.2f}% · 最大{shape["max_move"]:.3f}分 · 最长贴边{shape["longest_near_endpoint_run"]}日。'
            '历史分值审核不代表当天风险预测或独立未来验证。')
        if q['meaning'].get('kind')=='fixed_ordinal':
            meaning=q['meaning']
            bands=''.join(f'<tr><th>{b["bounds"][0]:g}—{b["bounds"][1]:g}分</th><td>{b["n"]}次</td>'
                f'<td>{"—" if b["actual_mean"] is None else format(b["actual_mean"]*100,"+.2f")+"%"}</td>'
                f'<td>{"—" if b["risk"]["principal_loss_frequency"] is None else format(b["risk"]["principal_loss_frequency"]*100,".2f")+"%"}</td>'
                f'<td>{"—" if b["risk"]["mean_holding_drawdown"] is None else format(b["risk"]["mean_holding_drawdown"]*100,".2f")+"%"}</td>'
                f'<td>{"充足" if b["sufficient"] else "不足"}</td></tr>' for b in meaning['bands'])
            method=(f'旧版分数质量v3：<strong>{"审核完成" if q["status"] == "passed" else "未通过"}</strong> · 固定评分的限定含义审核完成。'
                '5分是原公式计算中心，不代表常态收益、风险中性或50%胜率；分数仅作历史排序参考，未提供数值收益预测。'
                f'形态仅作诊断：日变化≤1分{shape["fraction_le1_lower_bound"]*100:.2f}% · 最大{shape["max_move"]:.3f}分 · 最长贴边{shape["longest_near_endpoint_run"]}日。')
            interpretation=meaning['definition'].get('display_interpretation')
            if interpretation:
                method=(f'旧版分数质量v3：<strong>{"审核完成" if q["status"] == "passed" else "未通过"}</strong> · 固定评分的限定含义审核完成。'
                    f'{escape(interpretation.get("description", ""))}{escape(interpretation.get("midpoint", ""))}'
                    f'形态仅作诊断：日变化≤1分{shape["fraction_le1_lower_bound"]*100:.2f}% · 最大{shape["max_move"]:.3f}分 · 最长贴边{shape["longest_near_endpoint_run"]}日。')
            band_panel=('<div class="effect-table-wrap"><table class="effect-table"><thead><tr><th>固定分档</th><th>一年到期</th><th>平均超现金收益</th><th>一年后亏损比例</th><th>平均持有最大回撤</th><th>支持量</th></tr></thead><tbody>'
                +bands+'</tbody></table></div><p>分档样本不足、风险及删年依赖保留；旧版审核完成不等于评分效果通过或未来校准。收益与风险检查见评分效果。</p>')
    if (d.get('quality_v7') or d.get('quality_v6') or d.get('quality_v5')):
        q = d.get('quality_v7') or d.get('quality_v6') or d['quality_v5']
        full = q['current_distribution']['full_period']
        interpretation = q['meaning']['definition'].get('display_interpretation', {})
        version = 'v7' if d.get('quality_v7') else 'v6' if d.get('quality_v6') else 'v5'
        method = (f'共同分数质量{version}：<strong>{status}</strong>。固定因果映射、严格顺序及原G保持，普通机会分档审核完成。'
            + (f'当前全期中位数{full["median"]:.2f}分，累计分布最大偏离{full["uniform_cdf_distance"]*100:.2f}个百分点。'
               if full else escape(q['current_distribution']['reason'])) +
            f'{escape(interpretation.get("midpoint", ""))}'
            '删年敏感性保留警示；历史审核不等于每个年份稳定，独立前瞻仍待验证。')
        if d.get('quality_v7'):
            method = '评分检查：' + '；'.join(f'{k}：{v["status"]}' for k, v in q['four_checks'].items() if k != '策略')
        if d.get('quality_v6'):
            method += '分布形状仅作诊断，分数区域的解释与自动用途受实际证据支持限制。'
    if history.get('display_review_error'):
        status='未验证'
        method=escape(history['display_review_error'])+'原形态统计仅作诊断，不认证新版质量。'
    reviewed=bool((d.get("quality_v7") or d.get("quality_v6") or d.get("quality_v5")) or d.get("quality_v3") or history.get('display_review_error'))
    title = "量化评分历史与质量" if reviewed else "量化评分历史与平稳度"
    badge = "必要审核" if reviewed else "平稳度"
    badge_status='unverified' if history.get('display_review_error') else d['status']
    if d.get('quality_v3') and not (d.get('quality_v7') or d.get('quality_v6') or d.get('quality_v5')) and not history.get('display_review_error'):
        badge = "旧版审核"
        status = "完成" if d['quality_v3']['status'] == 'passed' else "未通过"
        badge_status = 'unverified'
        method += '新版“5分代表普通机会”目标尚未验收；旧版审核完成不授予该资格。'
    if (d.get('quality_v7') or d.get('quality_v6') or d.get('quality_v5')) and not history.get('display_review_error'):
        badge = '质量'
    method_title="分值含义、质量与数据口径" if reviewed else "平稳度判定与数据口径"
    badges = f'<span class="history-state {badge_status}">{badge}{status}</span>'
    if history.get('reconstructions'):
        dates_text = '、'.join(p['date'] for p in history['reconstructions'])
        method += ('<br>事后补算：' + escape(dates_text) + '，使用真实历史输入与同版模型，仅补充曲线和分布检查。'
                   '空心菱形标记补算点。实盘观察的缺口和模拟账户记录按原样保留。')
    if d['full'].get('unknown', 0):
        step_label += f'（下界，{d["full"]["unknown"]} 对未知）'
    return f'''<details class="score-history"><summary><span class="history-title">{title}<span class="history-period">{points[0]["date"]} — {points[-1]["date"]}</span></span>{badges}<span class="history-toggle" aria-hidden="true"></span></summary>
<div class="history-body">{_chart(history)}
<dl class="history-stats"><div><dt>{step_label}</dt><dd>{fraction * 100:.2f}<small>%</small></dd></div><div><dt>平均单日变化</dt><dd>{d["average_move"]:.3f}<small>分</small></dd></div><div><dt>最大单日变化</dt><dd>{d["largest_move"]:.3f}<small>分</small></dd></div><div><dt>缺分交易日</dt><dd>{d["missing_days"]}<small>/ {d["days"]} 日</small></dd></div></dl>
<details class="history-method"><summary>{method_title}</summary><p>{method}连续映射核验：{'通过' if d['continuous_mapping'] is True else '未通过' if d['continuous_mapping'] is False else '未验证'}。</p>{band_panel}
<p>单日变化＞1分 {d["over1"]}次 · ＞2分 {d["over2"]}次。0分占 {d["zero_fraction"] * 100:.2f}% · 10分占 {d["ten_fraction"] * 100:.2f}% · 最长连续0分 {d["longest_zero_run"]}个交易日。触及上下限会遮住未截断分数的变化，平稳度通过不等于没有跳变。</p>
<p>{CURVE_SOURCE_NOTE}</p></details></div></details>'''


def _distribution(value):
    dist = value.get('daily_distribution') or {}
    n = dist.get('n', 0)
    source = escape(dist.get('subject_label') or '')
    count = f'{source} · ' if source else ''
    heading = (f'<div class="history-quality-heading"><h3>逐日分布</h3>'
               f'<small>{count}{n:,} 个有效评分日</small></div>')
    if not n:
        return heading + '<p>暂无有效评分。</p>'
    rows = []
    for key, label in [('low', '低于 4 分'), ('mid', '4–6 分'), ('high', '高于 6 分')]:
        days = dist[key]
        pct = 100 * days / n
        rows.append(f'<li><span>{label}</span><svg class="history-bar" aria-hidden="true" focusable="false">'
                    f'<rect width="{pct:.4f}%" height="7" rx="3.5"/></svg>'
                    f'<small>{days:,} 天</small><b>{pct:.1f}%</b></li>')
    peak = dist.get('peak')
    detail = (f'<p>最密的 2 分区间为 {peak["lo"]:.2f}–{peak["hi"]:.2f} 分，占 {100*peak["n"]/n:.1f}%。</p>'
              if peak else '')
    return heading + '<ul class="history-bands">' + ''.join(rows) + '</ul>' + detail


def _quality_method(history, value):
    from .score_meaning_v7 import policy
    from .score_rank_support import rules

    rank = rules()['full']
    meaning = policy()
    support = meaning['support']
    tolerance = 100 * meaning['semantic_rules']['neutral_tolerance']
    spread = 100 * meaning['semantic_rules']['minimum_delta']
    dist = value.get('daily_distribution') or {}
    missing = value.get('missing_score_dates') or []
    original_gaps = value.get('original_missing_dates') or []
    rebuilt = history.get('reconstructions') or []
    original_coverage = (f'缺实盘分 {len(original_gaps)} 日' if value.get('original_coverage_known')
                         else '实盘观察的缺失天数待核对')
    paragraphs = [
        '<strong>样本数</strong> 每个月末取一次完整评分，按回测规则模拟买入。持满一年且取得收益后，计为 1 个样本。相邻月份的持有期可以重叠。',
        f'<strong>序准</strong> 按评分排名分三组，比较一年超现金收益和风险。至少 {rank["minimum_total"]} 个样本，每组至少 '
        f'{rank["minimum_n_per_group"]} 个，合计覆盖至少 {rank["minimum_entry_years"]} 个买入年份。高分组平均超现金收益须为正且高于全部样本。'
        '逐个剔除样本或剔除影响最大的约 5% 样本后，仍须保有高分优势。',
        f'<strong>值准</strong> 固定分为低、中、高三档，每档至少 {support["minimum_n"]} 个样本，各覆盖至少 '
        f'{support["minimum_years"]} 个买入年份。中档平均超现金收益与全部样本均值之差应在 ±{tolerance:g} 个百分点内。',
        f'<strong>两项评级的共同要求</strong> 三组平均超现金收益由低到高递增，高低组相差至少 {spread:g} 个百分点。'
        '高分组的本金亏损比例、平均亏损负担、平均持有期最大回撤均不高于全部样本。',
        f'<strong>分布</strong> 每个有效评分日计一次，4 分和 6 分都归入中档。曲线含 {history["original_observations"]} 个实盘观察日，'
        f'{original_coverage}，事后补算 {len(rebuilt)} 日，曲线仍缺分 {len(missing)} 日。',
    ]
    concentration = dist.get('concentration_review')
    if concentration:
        limit = concentration['threshold'] * 100
        current = '已达到复核条件' if concentration['review_triggered'] else '未达到复核条件'
        paragraphs.append(f'最密的 {concentration["width"]:g} 分区间占比超过 {limit:g}% 时复核评分集中的原因，本次{current}。')
    if dist.get('invalid_n'):
        paragraphs.append(f'另有 {dist["invalid_n"]} 日评分无效，未计入分布。')
    sample = value.get('sample_example')
    if sample:
        paragraphs.append(f'<strong>样本举例</strong> {escape(sample["signal_date"])} 月末评分为 {escape(score_number(sample["score"], 2))}，'
                          f'{escape(sample["entry_date"])} 模拟买入，持有至 {escape(sample["exit_date"])}，计为 1 个样本。')
    if history.get('model_version'):
        paragraphs.append('<strong>模型版本</strong> ' + escape(history['model_version']))
    release = value.get('release_acceptance') or {}
    original = value.get('original_review') or {}
    if release.get('status') == 'passed':
        paragraphs.append(f'<strong>{escape(release["label"])}</strong> {escape(release["quality_standard"])}。{escape(release["scope"])}')
        if release.get('stage') == 'research_observation_unqualified':
            paragraphs.append('研究观察未通过正式准入。')
    else:
        if release.get('reason'):
            paragraphs.append(escape(release['reason']))
        if original.get('status') == 'passed':
            paragraphs.append(f'<strong>原版审核通过</strong> {escape(original.get("standard") or "原版标准")}。')
    if value.get('current_quality_reason'):
        paragraphs.append(escape(value['current_quality_reason']))
    if value.get('review_error'):
        paragraphs.append('质量资料待核验：' + escape(value['review_error']))
    elif value.get('current_quality_status') == 'failed':
        paragraphs.append('当前质量异常，逐项检查见评分依据。')
    if value.get('error'):
        paragraphs.append(escape(value['error']))
    if value.get('scope'):
        paragraphs.append(escape(value['scope']))
    if original_gaps:
        paragraphs.append('缺实盘分日期 ' + '、'.join(map(escape, original_gaps)) + '。')
    if missing:
        paragraphs.append('当前曲线缺分日期 ' + '、'.join(map(escape, missing)) + '。')
    if rebuilt:
        paragraphs.append('空心菱形为事后补算，日期为 ' + '、'.join(escape(p['date']) for p in rebuilt) + '。')
    paragraphs.append(CURVE_SOURCE_NOTE)
    ranks = value.get('ratings') or value['checks']
    paragraphs.append('<strong>当前规范评分质量</strong> ' + '；'.join(
        f'{name} {escape(ranks[name]["status"])}，{escape(ranks[name]["reason"])}' for name in ('序准', '值准')))
    archive = value['checks'].get('分布') or {}
    if archive.get('reason'):
        cutoff = value.get('distribution_through')
        text = archive['reason'].replace('当前完整原生日历', '冻结期间完整原生日历') if cutoff else archive['reason']
        dated = f'（截至 {escape(cutoff)}）' if cutoff else ''
        paragraphs.append(f'<strong>归档分布检查{dated}</strong> {escape(text)}')
    warnings = list(value.get('pressure_evidence', []))
    for check in value['checks'].values():
        for item in check.get('warnings') or []:
            warnings.append(str(item.get('reason') or item.get('test') or item.get('kind')))
    stress = ''
    if warnings:
        stress = (f'<details class="history-pressure"><summary>压力诊断提示（{len(warnings)} 条）</summary><ul>'
                  + ''.join(f'<li>{escape(note)}</li>' for note in warnings) + '</ul></details>')
    return ('<details class="history-method"><summary>样本口径与研究限制</summary>'
            + ''.join(f'<p>{p}</p>' for p in paragraphs) + stress + '</details>')


def _promotion_distribution(value):
    full, recent = value["daily_distribution"], value["recent_daily_distribution"]
    intervals = (("full", "全期", full), ("recent", "近 12 个月", recent))
    if not full["n"]:
        return '<div class="history-quality-heading"><h3>逐日分布</h3></div><p>暂无有效评分。</p>'
    head = "".join(f'<th scope="col">{label}<small>{d["n"]:,} 个有效评分日</small></th>'
                   for _, label, d in intervals)
    rows = []
    for key, band in (("low", "低于 4 分"), ("mid", "4–6 分"), ("high", "高于 6 分")):
        cells = []
        for window, _, d in intervals:
            count = d[key]
            share = f'{count / d["n"]:.1%}' if d["n"] else "—"
            cells.append(f'<td data-window="{window}" data-band="{key}">'
                         f'{count:,} 天 · {share}<small>覆盖 {d["months"][key]} 个月</small></td>')
        rows.append(f'<tr><th scope="row">{band}</th>{"".join(cells)}</tr>')
    notes = []
    for _, label, d in intervals:
        peak = d.get("peak")
        if peak:
            notes.append(f'{label}最密 2 分区间 {peak["lo"]:.2f}–{peak["hi"]:.2f} 分，占 '
                         f'{peak["n"]/d["n"]:.1%}，缺分 {d["missing_n"]} 天。')
    return ('<div class="history-quality-heading"><h3>逐日分布</h3>'
            f'<small>曲线截至 {escape(full["end"])}</small></div>'
            '<table class="promotion-bands"><thead><tr><th scope="col">分档</th>' + head
            + '</tr></thead><tbody>' + "".join(rows) + '</tbody></table>'
            + ''.join(f'<p>{note}</p>' for note in notes))


def _promotion_method(history, value, review, gap):
    from .score_promotion_metrics import RULES

    support, distribution = RULES["support"], RULES["distribution"]
    g = sorted(set(value.get("original_missing_dates") or []).union(gap["dates"] if gap else ()))
    original = (f'缺实盘分 {len(g)} 日' if value.get("original_coverage_known") or gap
                else '原始观察缺口待核')
    gap_days = '、'.join(escape(day) for day in g)
    release = value.get('release_acceptance') or {}
    historical = ''
    if release.get('status') == 'passed':
        historical = (f'<p><strong>原上线验收</strong> {escape(release["label"])} · '
                      f'{escape(release.get("quality_standard") or "")}。{escape(release.get("scope") or "")}</p>')
    return ('<details class="history-method"><summary>研究口径与证据来源</summary>'
            f'<p><strong>报告标准</strong> {escape(review["standard_id"])} · {escape(history["model_version"])}</p>'
            f'<p>序准按排名、值准按实际分数分成三档。逐日买入并持满一年，每组至少 '
            f'{support["min_days"]} 笔，覆盖 {support["min_months"]} 个买入月。分布用全部有效评分日，'
            f'每档同样至少 {support["min_days"]} 天、{support["min_months"]} 个月。近一年任一端只出现 '
            f'0–{distribution["sparse_months"]} 个月，或最密两分区间占比超过 '
            f'{distribution["investigate_above"]:.0%}，须调查原因。</p>'
            '<p>调仓验算检查费后回测能否复现。启用策略另须验证独立期间能否跑赢固定 75% 仓位。</p>'
            + historical + f'<p>{CURVE_SOURCE_NOTE}</p><p>{original}'
            + (f'（{gap_days}）' if gap_days else '') + '。</p></details>')


def _quality_history(history, value, *, gap=None):
    from .score_check_display import render, render_acceptance

    review = history.get('promotion_review')
    points = history['points']
    period = f'{escape(points[0]["date"])} — {escape(points[-1]["date"])}'
    if value.get('original_coverage_known'):
        period += f' · 缺实盘分 {len(value["original_missing_dates"])} 日'
    if review is not None:
        from .score_promotion_display import assessment, brief_assessment
        from .score_promotion_display import badges as render_badges

        badges = render_badges(review)
        acceptance = render_acceptance(value, badges, historical=True)
        missing = f'<span class="history-gap">{escape(gap["label"])}</span>' if gap else ''
        return f'''<details class="score-history history-quality history-trend">
<summary><span class="history-title">量化评分历史与质量{acceptance}</span>
<span class="history-spark" aria-hidden="true"></span>{badges}{missing}{_legend(history)}
<span class="history-toggle" aria-hidden="true"></span></summary>
<div class="history-body"><div class="history-visuals">
<section class="history-daily">{_chart(history, compact=True, explore=True)}</section>
{brief_assessment(review)}</div>
<details class="history-report"><summary>查看完整报告与逐日分布<span class="history-toggle"></span></summary>
{assessment(review)}
<details class="history-distribution"><summary>逐日分布</summary>{_promotion_distribution(value)}</details>
{_promotion_method(history, value, review, gap)}</details></div></details>'''
    else:
        ratings = value.get('ratings') or value['checks']
        notes = value.get('summary_notes') or {}
        reasons = ''.join(f'<div><dt>{name}</dt><dd>{escape(notes.get(name) or ratings[name]["reason"])}</dd></div>'
                          for name in ('序准', '值准'))
        scope = notes.get('研究说明') or value.get('scope')
        scope_line = f'<p class="history-scope"><b>研究说明</b> {escape(scope)}</p>' if scope else ''
        end = value.get('evidence_period_end')
        cutoff = f'<small>收益样本截至 {escape(end)}</small>' if end else ''
        badges = render(value)
        evidence = (f'<div class="history-quality-heading"><h3>评分依据</h3>{cutoff}</div>'
                    f'<dl class="history-quality-reasons">{reasons}</dl>{scope_line}')
        distribution = _distribution(value)
        method = _quality_method(history, value)
    return f'''<details class="score-history history-quality"><summary><span class="history-title" title="量化评分历史与质量">量化评分历史<span class="history-quality-suffix">与质量</span>{render_acceptance(value, badges)}<span class="history-period">{period}</span></span>{badges}<span class="history-toggle" aria-hidden="true"></span></summary>
<div class="history-body">{evidence}<div class="history-visuals">
<section class="history-distribution">{distribution}</section>
<section class="history-daily">{_chart(history, compact=True)}</section></div>
{method}</div></details>'''

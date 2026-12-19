"""Single-source V16 reader: hierarchical weights, choices and measured trade-offs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np

from alphanexus.backtest.portfolio_research import _load_input_snapshot
from alphanexus.backtest.portfolio_research_reassessment import prepared_batch, write_json
from alphanexus.backtest.portfolio_strategy import portfolio_config_hash
from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells, fingerprint, validate_cells
from alphanexus.backtest.static_allocation_research import RebalancePolicy
from alphanexus.backtest.static_allocation_v14 import monthly_3_30_policy
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config
from alphanexus.reporting.static_allocation_v14 import _write_curve_artifacts

SCHEMA = "static-allocation-reader-v5"
REQUIRED_STYLES = frozenset(("少改动型", "稳健防守型", "全局均衡型", "收益增强型"))
ASSETS = (
    ("股票", "美股", "VOO", "标普500"),
    ("股票", "美股", "QQQ", "纳斯达克100"),
    ("股票", "美股", "BRK-B", "伯克希尔"),
    ("股票", "A股", "563020", "红利低波"),
    ("股票", "A股", "159209", "红利质量"),
    ("股票", "A股", "159361", "中证A500"),
    ("短债现金", "人民币", "cash_cny", "人民币短债现金"),
    ("短债现金", "美元", "cash_usd", "美元短债现金"),
    ("黄金", "黄金", "518880", "黄金ETF"),
)


def pct(value, digits=2):
    return f"{float(value):.{digits}%}"


def weight(value):
    return f"{value * 100:.3f}".rstrip("0").rstrip(".") + "%"


def pp(value):
    return f"{value * 100:+.2f}"


def table(headers, rows):
    return "\n".join(
        [
            "| " + " | ".join(headers) + " |",
            "|" + "---|" * len(headers),
            *("| " + " | ".join(str(v) for v in row) + " |" for row in rows),
        ]
    )


def display_name(style):
    return {
        "全局均衡型": "均衡首选",
        "全局均衡型（并列领跑2）": "均衡备选A",
        "全局均衡型（并列领跑3）": "均衡备选B",
        "收益增强型／结构精简型": "收益增强型",
    }.get(style, style)


def hierarchical_weights(cells):
    validate_cells(cells)
    a = allocation_from_cells(cells)
    groups = {"股票": cells["B50"], "短债现金": cells["B52"], "黄金": cells["B54"]}
    regions = {
        "美股": cells["B50"] * cells["C50"],
        "A股": cells["B50"] * cells["D50"],
        "人民币": a["cash_cny"],
        "美元": a["cash_usd"],
        "黄金": a["518880"],
    }
    for group, total in groups.items():
        if not np.isclose(sum(a[key] for g, _, key, _ in ASSETS if g == group), total):
            raise ValueError("大类与小类权重不一致")
    return [
        {
            "class": group,
            "class_weight": groups[group],
            "region": region,
            "region_weight": regions[region],
            "asset": key,
            "label": label,
            "weight": a[key],
        }
        for group, region, key, label in ASSETS
    ]


def validate_evidence(result_path, result, human):
    styles = [row["style"] for row in result["representatives"]]
    if not REQUIRED_STYLES.issubset(styles) or len(styles) != len(set(styles)):
        raise ValueError("四类候选缺失或风格重复，不能生成完整研究报告")
    if not all(
        (
            result["search"].get("search_complete"),
            result["search"].get("review_complete"),
            result["historical_compatibility"].get("complete"),
        )
    ):
        raise ValueError("搜索、完整复核或历史审计尚未完成")
    if result["search"].get("invalid_candidates_sent_to_replay") != 0:
        raise ValueError("存在非法配置回放")
    expected = hashlib.sha256(result_path.read_bytes()).hexdigest()
    if human.get("source_result_sha256") != expected or human.get("research_id") != result["research_id"]:
        raise ValueError("人工诊断与本轮结果不匹配")
    payload = {k: v for k, v in human.items() if k != "content_sha256"}
    if fingerprint(payload) != human.get("content_sha256"):
        raise ValueError("人工诊断内容已变化")
    path = Path(human["input_snapshot"])
    if hashlib.sha256(path.read_bytes()).hexdigest() != human["input_snapshot_sha256"]:
        raise ValueError("人工诊断输入已变化")
    if human.get("changes_candidate_classification") is not False:
        raise ValueError("人工校正不能改变候选等级")
    for row in result["representatives"]:
        if not row["classification"]["strong_recommendation_passed"]:
            raise ValueError("最终名单包含未通过完整复核的配置")
        actual = allocation_from_cells(row["parameters"])
        if any(abs(actual[k] - row["allocation"][k]) > 1e-10 for k in actual):
            raise ValueError("候选参数与资产权重不一致")
    growth = [r for r in result["representatives"] if "收益增强型" in r["style"]]
    if growth and growth[0]["summary"]["annualized_return"] + 1e-9 < max(
        r["summary"]["annualized_return"] for r in result["representatives"]
    ):
        raise ValueError("收益增强队列漏掉了收益更高的已通过候选")


def reader_diagnostics(result_path, result, human):
    config = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    if portfolio_config_hash(config) != result["config_hash"]:
        raise ValueError("正式配置已变化，不能用新配置重放旧报告")
    primary = next(r for r in result["representatives"] if r["style"] == "全局均衡型")
    baseline = result["baseline"]
    correction = next(
        r
        for r in human["a_share_core_representation"]["primary_controlled_variants"]
        if abs(r["a500_share"] - 0.1) < 1e-12
    )
    if not correction["strong_recommendation_passed"]:
        raise ValueError("A500人工校正方案未通过复核")
    raw = _load_input_snapshot(result_path.with_name("input-snapshot.json.gz"), expected_spec_hash=None)
    batch = prepared_batch(raw, config, result["sample"]["start"], result["sample"]["end"])
    core = float(config["portfolio_layer"]["core_weight"])
    policy = monthly_3_30_policy(core)
    bp, qp = baseline["parameters"], primary["parameters"]
    major = {k: qp[k] if k in ("B50", "B52", "B54") else v for k, v in bp.items()}
    internal = {k: v if k in ("B50", "B52", "B54") else qp[k] for k, v in bp.items()}
    attribution_cells = [bp, major, internal, qp]
    attribution = batch_summaries(
        batch, replay_batch(batch, [allocation_from_cells(p) for p in attribution_cells], policy)
    )
    major_controls = major_allocation_controls(bp, qp)
    major_summaries = batch_summaries(
        batch, replay_batch(batch, [allocation_from_cells(r["parameters"]) for r in major_controls], policy)
    )
    for row, summary in zip(major_controls, major_summaries, strict=True):
        row["summary"] = summary
    variants = human["a_share_core_representation"]["primary_controlled_variants"]
    candidates = [baseline, *result["representatives"], *variants]
    replay = replay_batch(batch, [allocation_from_cells(r["parameters"]) for r in candidates], policy)
    recomputed = batch_summaries(batch, replay)
    for actual, expected in zip(recomputed, candidates, strict=True):
        for key in ("annualized_return", "max_drawdown", "sharpe_ratio"):
            if abs(actual[key] - expected["summary"][key]) > 1e-9:
                raise ValueError(f"图表重放与候选证据不一致：{key}")
    hold = batch_summaries(
        batch,
        replay_batch(batch, [primary["allocation"]], RebalancePolicy("buy_and_hold", "不主动再平衡", "buy_and_hold")),
    )[0]
    result_data = {
        "schema": SCHEMA,
        "source_result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
        "human_content_sha256": human["content_sha256"],
        "config_hash": result["config_hash"],
        "core_weight": core,
        "attribution_parameters": attribution_cells,
        "attribution": attribution,
        "attribution_note": "同规则单独改变大类或内部结构；不是因果预测，未单独认证为推荐",
        "major_controls": major_controls,
        "major_controls_note": "固定两套内部结构，分别改变股票与现金、黄金与现金；仅解释敏感性，未完成候选稳健性复核，不参与选优",
        "buy_and_hold": hold,
        "curve_summary_max_error": max(
            abs(a[k] - e["summary"][k])
            for a, e in zip(recomputed, candidates, strict=True)
            for k in ("annualized_return", "max_drawdown", "sharpe_ratio")
        ),
    }
    write_json(result_path.with_name("reader-diagnostics.json"), result_data)
    correction_index = len(result["representatives"]) + 1 + variants.index(correction)
    human_curve = [
        {"trade_date": str(d), "nav": float(v)}
        for d, v in zip(batch.dates, replay["navs"][correction_index], strict=True)
    ]
    return result_data, correction, human_curve


def major_allocation_controls(baseline, primary):
    """Fixed contrasts distinguish a small endpoint change from class importance."""
    rows = []
    for background, source in (("基准内部结构", baseline), ("均衡内部结构", primary)):
        for axis, triples in (
            ("股票替换现金", ((.32, .56, .12), (.42, .46, .12), (.52, .36, .12))),
            ("黄金替换现金", ((.42, .58, .0), (.42, .52, .06), (.42, .46, .12))),
        ):
            for stocks, cash, gold in triples:
                cells = {**source, "B50": stocks, "B52": cash, "B54": gold}
                validate_cells(cells)
                rows.append({"background": background, "axis": axis, "parameters": cells})
    return rows


def result_table(rows):
    return table(
        ["方案", "年化收益", "最大回撤", "夏普", "年化换手"],
        [
            [
                label,
                pct(row["summary"]["annualized_return"]),
                pct(row["summary"]["max_drawdown"]),
                f"{row['summary']['sharpe_ratio']:.3f}",
                pct(row["summary"]["annualized_turnover_subsequent"]),
            ]
            for label, row in rows
        ],
    )


def validate_reader_coverage(sections, rows, *, leaf_table, correction_table):
    """Reject evidence omissions; prose quality still requires editorial review."""
    if len(sections) != 10 or any(not section.strip() for section in sections):
        raise ValueError("报告十章职责缺失")
    checks = {
        "candidate_metrics": result_table(rows) in sections[2],
        "hierarchical_parameters": parameter_tables(rows) in sections[3],
        "whole_asset_weights": bool(leaf_table.strip()) and leaf_table in sections[3],
        "controlled_correction": bool(correction_table.strip()) and correction_table in sections[7],
        "curve_reference": "equity-curves.svg" in sections[4],
        "appendix_reference": "technical-appendix.md" in sections[9],
        "asset_analysis_coverage": all(
            (label if asset.startswith("cash_") else asset) in sections[6]
            for _, _, asset, label in ASSETS
        ),
    }
    if missing := [key for key, passed in checks.items() if not passed]:
        raise ValueError("报告内容覆盖不完整：" + ", ".join(missing))
    return {
        "standard": "static-allocation-report-quality-v1",
        "checks": checks,
        "candidate_rows": len(rows),
        "asset_count": len(ASSETS),
        "editorial_judgment": "requires_human_review",
    }


def parameter_tables(rows):
    blocks = []
    groups = [
        ("大类：占核心仓", ["股票", "短债现金", "黄金"], ["B50", "B52", "B54"]),
        ("地区与币种：占所属大类", ["美股／A股（股票内）", "人民币／美元（现金内）"], [("C50", "D50"), ("C52", "D52")]),
        ("美股小类：占美股", ["VOO", "QQQ", "BRK-B"], ["O2", "O4", "O6"]),
        ("A股小类：占A股", ["红利低波", "红利质量", "A500"], ["O8", "O9", "O10"]),
    ]
    for title, headers, keys in groups:
        blocks += [
            f"### {title}",
            table(
                ["配置", *headers],
                [
                    [
                        label,
                        *(
                            "／".join(weight(row["parameters"][k]) for k in key)
                            if isinstance(key, tuple)
                            else weight(row["parameters"][key])
                            for key in keys
                        ),
                    ]
                    for label, row in rows
                ],
            ),
        ]
    return "\n\n".join(blocks)


def share_image(path, quant_cells, human_cells, *, core, date_label, sample_label='见本轮主报告', diagnostic=False):
    """Merged class/region cells; every numeric column has one denominator."""
    from PIL import Image, ImageDraw, ImageFont

    q, h = hierarchical_weights(quant_cells), hierarchical_weights(human_cells)
    width, height = 1740, 1110
    im = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(im)
    font_path = "/System/Library/Fonts/Hiragino Sans GB.ttc"

    def text(x, y, value, size=25, color="#183447"):
        draw.text((x, y), str(value), font=ImageFont.truetype(font_path, size), fill=color)

    text(56, 34, "V16程序诊断｜非配置建议" if diagnostic else "核心仓投资配置｜量化首选与人工校正", 42)
    text(58, 99, f"V16 · {date_label}　核心仓占全部可投资产 {weight(core)}", 25, "#526575")
    xs = [50, 245, 465, 870, 1130, 1390, 1690]
    y0, rh = 225, 72
    draw.rectangle((50, 162, 1690, y0), fill="#183e50")
    for x, label in zip(
        xs, ["大类", "地区／币种", "资产", "量化：核心内", "人工：核心内", "人工：全资产"], strict=False
    ):
        text(x + 16, 179, label, 24, "white")
    for i, (qr, hr) in enumerate(zip(q, h, strict=True)):
        y = y0 + i * rh
        fill = "#eef4f6" if i % 2 == 0 else "white"
        if abs(qr["weight"] - hr["weight"]) > 1e-12:
            fill = "#fff3dc"
        draw.rectangle((xs[2], y, xs[-1], y + rh), fill=fill)
        code = "" if hr["asset"].startswith("cash_") else f" {hr['asset']}"
        text(xs[2] + 16, y + 23, hr["label"] + code, 23)
        for x, value in zip(xs[3:6], [qr["weight"], hr["weight"], hr["weight"] * core], strict=True):
            text(x + 40, y + 21, weight(value), 27)
        draw.line((xs[2], y + rh, xs[-1], y + rh), fill="#d5dee4")
    for level, col in [("class", 0), ("region", 1)]:
        first = 0
        while first < len(h):
            last = first + 1
            while last < len(h) and h[last][level] == h[first][level]:
                last += 1
            ya, yb = y0 + first * rh, y0 + last * rh
            draw.rectangle((xs[col], ya, xs[col + 1], yb), fill="#e7eef2", outline="#cbd7df")
            total = h[first][level + "_weight"]
            compact = last - first == 1
            text(xs[col] + 18, (ya + yb) / 2 - (29 if compact else 34), h[first][level], 23 if compact else 26)
            text(xs[col] + 18, (ya + yb) / 2 + 4, weight(total), 23 if compact else 26)
            first = last
    y = y0 + len(h) * rh
    draw.rectangle((50, y, 1690, y + 65), fill="#183e50")
    text(70, y + 17, "合计", 27, "white")
    for x, value in zip(xs[3:6], [1.0, 1.0, core], strict=True):
        text(x + 40, y + 17, weight(value), 27, "white")
    text(58, y + 90, "大类、地区和前两列比例均以核心仓为分母；橙色行是人工调整项。", 24)
    text(58, y + 137, "月度检查；全资产偏离 3 个百分点或相对目标偏离 30% 时再平衡。", 24)
    text(58, y + 184, f"样本：{sample_label}。精确比例是研究参考；历史回撤不等于未来损失上限。", 22, "#526575")
    im.save(path)


def render_reader(result_path):
    # Legacy table/appendix helpers retain the full machine-to-human evidence.
    from alphanexus.reporting.static_allocation_v16 import (
        REPORT_SECTIONS,
        _certification_is_current,
        _write_technical_appendix,
    )

    result = json.loads(result_path.read_text())
    out = result_path.parent
    human_path = out / "human-correction-audit.json"
    human = json.loads(human_path.read_text())
    validate_evidence(result_path, result, human)
    diagnostics, correction, human_curve = reader_diagnostics(result_path, result, human)
    cert_path = out / "certification.json"
    cert = json.loads(cert_path.read_text()) if cert_path.exists() else {}
    certified = _certification_is_current(cert, result_path)
    reps = result["representatives"]
    primary = next(r for r in reps if r["style"] == "全局均衡型")
    growth = next(row for row in reps if row["style"] == "收益增强型")
    ranked = sorted(
        reps,
        key=lambda r: [
            "全局均衡型",
            "稳健防守型",
            "收益增强型",
            "少改动型",
            "全局均衡型（并列领跑2）",
            "全局均衡型（并列领跑3）",
        ].index(r["style"]),
    )
    baseline = result["baseline"]
    q, b, h = primary["summary"], baseline["summary"], correction["summary"]
    qp, bp, hp = primary["parameters"], baseline["parameters"], correction["parameters"]
    core = diagnostics["core_weight"]
    selection = result["search"]["balanced_selection"]
    wins = selection["winner_counts"].get(primary["robust_selection"]["allocation_identity"], 0)
    rows = [("正式基准", baseline), *[(display_name(r["style"]), r) for r in ranked], ("人工校正", correction)]
    chart, echarts = _write_curve_artifacts(
        result,
        out,
        [
            *[{**r, "style": display_name(r["style"])} for r in ranked],
            {"style": "人工校正", "curve": human_curve},
        ],
    )
    appendix = _write_technical_appendix(
        output=out, result=result, candidates=reps, certification=cert, certified=certified, human_correction=human
    )
    burden = table(
        ["方案", "再平衡次数", "年化换手", "累计模型交易费（元）", "年化成本拖累"],
        [
            [label, row["summary"]["strategy_rebalance_count"],
             pct(row["summary"]["annualized_turnover_subsequent"]),
             f'{row["summary"]["total_transaction_cost"]:.2f}',
             (pp(row["annualized_cost_drag"]) + "个百分点") if "annualized_cost_drag" in row else "见累计费用"]
            for label, row in rows
        ],
    )
    appendix_text = appendix.read_text().replace("六维木桶法", "六维均衡法").replace("完整复核", "全部入选检查")
    appendix_text = appendix_text.replace(
        "## 5. 搜索覆盖与集中度诊断",
        "### 交易负担与成本\n\n初始本金100万元；累计模型费用包含初建仓。年化换手不含初建仓；成本拖累来自同规则零费用对照。\n\n"
        + burden + "\n\n## 5. 搜索覆盖与集中度诊断",
    )
    appendix.write_text(appendix_text)
    major_table = table(
        ["固定内部结构", "改变的大类", "股票／现金／黄金", "年化收益", "最大回撤"],
        [
            [row["background"], row["axis"],
             "／".join(weight(row["parameters"][k]) for k in ("B50", "B52", "B54")),
             pct(row["summary"]["annualized_return"]), pct(row["summary"]["max_drawdown"])]
            for row in diagnostics["major_controls"]
        ],
    )
    appendix.write_text(appendix_text + "\n\n## 大类比例的固定结构对照\n\n"
                        + diagnostics["major_controls_note"] + "。比例均以核心仓为分母，使用同一冻结输入与月度3／30规则。\n\n"
                        + major_table + "\n")
    date_label = str(result["generated_at"])[:10]
    share_image(out / "allocation-share.png", qp, hp, core=core, date_label=date_label, sample_label=result["sample"]["start"] + "—" + result["sample"]["end"])
    sample = result["sample"]
    p = result["protocol"]
    r = primary["robust_selection"]
    sections = []
    sections.append(f"""**核心仓以时间积累财富，卫星仓为判断保留空间。** 两者分工，让长期持有不必随每一次市场判断改变。

| 仓位 | 本研究占比 | 任务 |
|---|---|---|
| 核心仓 | {weight(core)} | 承担长期财富积累，以分散配置和再平衡维持风险水平，减少对择时与单一判断的依赖。 |
| 卫星仓 | {weight(1 - core)} | 承接行业、主题或阶段性机会，容纳更主动的判断；其风险仍须与核心仓合并计算。 |

本报告只研究核心仓。选择配置时，遵循以下原则：

| 思路 | 本研究怎样落实 |
|---|---|
| 全球配置，让增长有多个来源 | 企业盈利提供增长，现金留出余地，黄金分散风险。将资产分布于不同市场、币种与收益来源，减少对单一繁荣的依赖。本资产池侧重中美，尚未覆盖全球主要市场。 |
| 纪律再平衡，在涨跌之间守住尺度 | 涨多的适度兑现，落后的按目标补回，以规则落实相对高抛低吸。首先守住风险预算；持续单边上涨时，也接受少赚一些。 |
| 稳健性优先，让历史接受检验 | 先定规则，再看结果；用跨期检验、压力测试和参数敏感性筛选高收益，减少对单段行情与精确权重的依赖。同口径对照与独立复算保证可检验性，样本外表现继续检验长期适用性。 |

长期增长是组合目标，并非每项资产的共同属性。指数更新成份股能减少单家企业失败的影响；伯克希尔仍须按单一公司看待。""")
    sections.append(f"""### 2.1 研究背景与候选资产

{
        table(
            ["资产", "作用与区别"],
            [
                [
                    "VOO（标普500 ETF）／QQQ（纳斯达克100 ETF）／BRK-B（伯克希尔）",
                    "美国宽基／成长风格／单一公司。三者不是等价替代。",
                ],
                [
                    "563020（红利低波 ETF）／159209（红利质量 ETF）／159361（中证A500 ETF）",
                    "红利低波／红利质量／A股宽基。前两者有共同的红利倾向。",
                ],
                ["518880（黄金 ETF）", "独立于企业盈利的风险来源，自身也会大幅波动。"],
                ["人民币／美元短债现金", "流动性与再平衡资金；美元部分另有汇率风险。"],
            ],
        )
    }

{
        table(
            ["研究设置", "本轮口径"],
            [
                ["样本", f"{sample['start']}—{sample['end']}；{sample['valuation_days']:,}个估值日。"],
                ["研究对象", f"核心仓占全部可投资产{weight(core)}；人民币计价。卫星仓不合入组合收益。"],
                [
                    "正式基准",
                    f"股票{weight(bp['B50'])}、短债现金{weight(bp['B52'])}、黄金{weight(bp['B54'])}，来自冻结正式配置。",
                ],
                ["历史代理", "两只红利ETF早期共用515180（中证红利 ETF）；A500早期用510300（沪深300 ETF）。"],
                ["成交", "收盘后决策，下一当地开盘成交；统一前复权价格、汇率和现金利率。"],
                ["成本", "境内佣金0.012%，每笔最低5元；美股佣金和换汇费基线为零，另做成本压力。"],
                ["现金", "人民币按Shibor 3M、美元按SOFR计息；不是某只实际短债产品的净收益。"],
                ["再平衡", "每月检查；全资产偏离3个百分点或相对目标偏离30%时恢复目标。"],
                [
                    "搜索范围",
                    f"大类1个百分点，组内25点粗网格、5点分层抽样与联动精炼；{result['search']['total_unique_allocations']:,}套去重配置。",
                ],
            ],
        )
    }

### 2.2 研究方法

**同一套数据与约束，分别寻找四种取舍。** 先排除比例不合规的配置，再按各类目标筛选和排序，逐个检查收益、风险与稳定性，保留满足要求的代表方案。四类方案的选择顺序不同，不能用同一个排名回答所有偏好。

{
        table(
            ["方案类型", "选择顺序", "适合的偏好"],
            [
                ["少改动型", "与基准的配置距离 → 换手 → 收益", "减少调整，不强求明显超额收益。"],
                [
                    "稳健防守型",
                    "严重回撤均值 → 下跌捕获率 → 收益 → 换手",
                    "先要求前两项不差于基准，再争取更好的下跌体验。",
                ],
                ["全局均衡型", "六项指标中最大差距 → 平均差距 → 换手 → 美元现金比例", "收益达到改善要求后，兼顾收益、下跌幅度与波动效率。"],
                ["收益增强型", "收益 → 夏普 → 换手", "满足风险与稳定性要求后，优先争取更高收益。"],
            ],
        )
    }

#### 全局均衡型：收益达标后的六维均衡法

均衡型先要求年化收益高于基准{p["minimum_balanced_return_improvement"] * 100:.1f}个百分点，最大回撤和夏普不差于基准。
再比较**全期与不利持有窗口的收益、回撤、夏普（承担波动获得收益的效率）**六项。每项都与候选中的最好成绩比较，把差距换成统一刻度，优先选择“落后最多的那一项”仍较小的组合。这一最大差距衡量攻守是否失衡，不表示未来最大亏损。

**一个简例。** 假设三套方案都已过门槛，只演示收益、回撤两项，其余四项相同。每少赚0.5个百分点记1格差距，每多跌1个百分点也记1格。下面的最好成绩分别是年化10%、回撤8%，不要求同一组合同时做到。

| 示意方案 | 年化收益／回撤深度 | 收益差距／回撤差距 | 最大差距 |
|---|---|---|---|
| A：收益最高 | 10%／12% | 0格／4格 | 4格 |
| B：攻守均衡 | 9.5%／9% | 1格／1格 | 1格，优先 |
| C：回撤最浅 | 8%／8% | 4格／0格 | 4格 |

这是算法示意，不是实测配置。B比C赚得多，所以此法并不会一味偏向低收益；但它愿意放弃A的一部分收益，换取更小的风险差距。

**收益较高与收益排第一是两种目标。** 本轮均衡首选年化{pct(q['annualized_return'])}，高于基准{pct(b['annualized_return'])}；收益增强型年化{pct(next(x for x in reps if x['style'] == '收益增强型')['summary']['annualized_return'])}。若偏好是“风险与稳健性过关后，收益越高越好”，应按收益增强队列选择，不能把均衡算法解释成收益优先。

不利持有窗口：每个月末回看24和36个月，各项取表现较差的四分之一窗口的平均，再取两个期限中较差者；回撤底线另看单个最坏窗口。实际刻度为收益0.5个百分点、回撤1个百分点、夏普0.03；27组刻度检验用来观察偏好变化是否会换冠军。公式及六项明细见附件。

### 2.3 配置约束

{
        table(
            ["底线", "比例分母"],
            [
                ["短债现金≥30%", "核心仓"],
                ["美元现金≤30%", "全部短债现金"],
                ["美股＋美元现金≤60%", "核心仓"],
                ["黄金≤10%", "全部可投资产；本轮卫星黄金设为0"],
                ["非负、无杠杆、各层合计100%；参数为整数百分点", "各自所属层级"],
            ],
        )
    }

以上条件在回测前过滤。标的数量和集中度用于解释结果，没有另设隐藏上限。

### 2.4 候选准入标准

各类候选都要接受以下检查。一般候选使用保留条件，列入主推荐还须满足更严格的回撤和权重稳定性要求。

{
        table(
            ["约束维度", "比较方式与入选要求"],
            [
                [
                    "跨期回撤",
                    "全期、2020—2021／2022—2023／2024—2025／2026阶段及24／36月滚动窗口：回撤最多比同段基准深2个百分点，主推荐收紧至1.5个百分点。",
                ],
                ["年度超额收益", "完整年度不得连续两年比基准少赚2个百分点。"],
                [
                    "成本与利率压力",
                    "两档成本压力：额外滑点／汇兑成本分别加5／10基点、10／20基点。三档利率压力：人民币、美元及两者利率各降1个百分点。5种情景均满足风险要求，且相对同场景基准不能收益更低、回撤更深。",
                ],
                [
                    "汇率压力",
                    "人民币每年升值2%和4%时，收益、夏普均不落后同场景基准；升值6%只作风险观察。",
                ],
                ["真实ETF共同期", "在真实ETF均已上市的共同区间，相对基准不能收益更低且回撤更深。"],
                ["参数敏感性", "主要参数上下1或2个百分点：有效邻近配置至少70%满足基本要求，主推荐至少80%。"],
            ],
        )
    }

这些检查使用同一段历史的不同切片，能识别对条件敏感的方案，但不等于多份独立样本。逐项结果见[完整技术附件](technical-appendix.md)。""")
    profiles = []
    for label, row in rows[1:-1]:
        cells, s = row["parameters"], row["summary"]
        if label == "均衡首选":
            advantage = (
                f"年化比基准高{(s['annualized_return'] - b['annualized_return']) * 100:.2f}个百分点；六项指标中最大的落后幅度最小。"
            )
            cost = f"不利滚动回撤差{pp(r['rolling_drawdown_delta'])}个百分点；成长与红利倾向鲜明。"
        elif label == "稳健防守型":
            advantage = f"现金{weight(cells['B52'])}；严重回撤均值{pct(row['severe_drawdown_mean'])}、下跌捕获率{row['downside_capture_ratio']:.1f}%，均优于基准。"
            cost = f"年化较基准{pp(s['annualized_return'] - b['annualized_return'])}个百分点、较均衡低{(q['annualized_return'] - s['annualized_return']) * 100:.2f}个百分点；A股仅保留红利低波。"
        elif label == "收益增强型":
            advantage = f"合格队列中收益领先；比均衡首选高{(s['annualized_return'] - q['annualized_return']) * 100:.2f}个百分点。"
            safety = row["classification"]["drawdown_safety"]
            margin = float(p["recommendation_drawdown_allowance"]) + float(safety["worst_drawdown_delta"])
            cost = f"最大回撤{pct(s['max_drawdown'])}；最差窗口距1.5个百分点推荐线仅{margin * 100:.3f}个百分点余量，下跌捕获率{row['downside_capture_ratio']:.1f}%。"
        elif label == "少改动型":
            advantage = "与正式基准的配置距离最小。"
            cost = f"年化增益仅{(s['annualized_return'] - b['annualized_return']) * 100:.2f}个百分点；不能据此认定值得立即换仓。"
        else:
            advantage = f"股票／现金／黄金{weight(cells['B50'])}／{weight(cells['B52'])}／{weight(cells['B54'])}。"
            cost = f"六项指标最大差距{row['robust_selection']['maximum_regret']:.2f}；用于比较偏好变化，不与首选等权推荐。"
        profiles.append([label, advantage, cost])
    sections.append(f"""**核心仓默认推荐均衡型，长期结构可采用保留少量A500的人工方案。** 收益增强型适合愿意增加股票与汇率风险、且明确把收益排在首位的持有人；防守型侧重下跌体验，少改动型侧重减少调整。

{result_table(rows)}

收益与风险均为核心仓、扣除模型成本后的同口径历史表现。所有候选和人工校正均满足入选条件；正式基准为对照。

{table(["方案", "值得选它的理由", "主要代价"], profiles)}

### 均衡型与收益增强型：核心仓怎样选

收益增强型历史年化多{(growth['summary']['annualized_return'] - q['annualized_return']) * 100:.2f}个百分点，最大回撤深{(q['max_drawdown'] - growth['summary']['max_drawdown']) * 100:.2f}个百分点；最差窗口距离推荐回撤限制仅余{(float(p['recommendation_drawdown_allowance']) + float(growth['classification']['drawdown_safety']['worst_drawdown_delta'])) * 100:.3f}个百分点。它满足条件，但承受不利情景的余量更小。

| 风险来源（占核心仓） | 均衡型 | 收益增强型 |
|---|---|---|
| 股票 | {weight(qp['B50'])} | {weight(growth['parameters']['B50'])} |
| 短债现金 | {weight(qp['B52'])} | {weight(growth['parameters']['B52'])} |
| 美股＋美元现金 | {weight(qp['B50'] * qp['C50'] + qp['B52'] * qp['D52'])} | {weight(growth['parameters']['B50'] * growth['parameters']['C50'] + growth['parameters']['B52'] * growth['parameters']['D52'])} |
| QQQ | {weight(qp['B50'] * qp['C50'] * qp['O4'])} | {weight(growth['parameters']['B50'] * growth['parameters']['C50'] * growth['parameters']['O4'])} |

收益增强主要增加整体股票和美元资产比例，QQQ的最终仓位反而略低。选择它，应是愿意承受更多市场与汇率波动，不能只看多出的历史收益。

**核心仓占{weight(core)}、另留{weight(1 - core)}卫星仓时，优先均衡型更合适。** 主要资产保留较多缓冲，主动收益诉求由较小仓位承接；若卫星仓也偏股票或成长，这一分工更有必要。只有在合并两仓后仍愿意承担更高风险，并接受额外收益可能不再出现时，才优先考虑收益增强型。

均衡型的推荐依据是上述取舍。它在27组比较尺度中赢{wins}组，支持作为当前研究的默认参考，尚不足以证明唯一最优或未来仍领先。

主方案也有明确短板：严重回撤均值{pct(primary["severe_drawdown_mean"])}，基准为{pct(baseline["severe_drawdown_mean"])}；下跌捕获率{primary["downside_capture_ratio"]:.1f}%，基准100%。
全期最大回撤改善，不代表每次下跌都更好受。

**人工校正保留少量A500。** A股内部改为红利低波{weight(hp["O8"])}、红利质量{weight(hp["O9"])}、A500{weight(hp["O10"])}。
相对量化首选，历史年化收益差{pp(h["annualized_return"] - q["annualized_return"])}个百分点、最大回撤差{pp(h["max_drawdown"] - q["max_drawdown"])}个百分点。
它换来一小部分宽基覆盖；不足以消除整个组合的风格集中。""")
    leafrows = hierarchical_weights(hp)
    qa = allocation_from_cells(qp)
    leaf = table(
        ["层级", "资产", "量化：核心内", "人工：核心内", "人工：全资产"],
        [
            [
                f"{v['class']} · {v['region']}",
                f"{v['label']}" + (f"（{v['asset']}）" if not v["asset"].startswith("cash_") else ""),
                weight(qa[v["asset"]]),
                weight(v["weight"]),
                weight(v["weight"] * core),
            ]
            for v in leafrows
        ]
        + [["合计", "", "100%", "100%", weight(core)]],
    )
    sections.append(
        parameter_tables(rows)
        + f"""

### 首选与人工校正：折算到每项资产

{leaf}

核心仓占全部可投资产{weight(core)}；各项核心比例乘{core:g}即为全资产比例。卫星仓另占{weight(1 - core)}。
小数来自层级相乘，不表示研究能识别到千分之一的最优比例。

![分层配置分享表](allocation-share.png)"""
    )
    sections.append(
        "![累计收益曲线](equity-curves.svg)\n\n所有方案使用同一份月末净值，起点100，保留期末值。交互图可点击图例单独比较；回撤指标仍按每日净值计算。"
    )
    attribution = diagnostics["attribution"]
    major_stock_rows = [row for row in diagnostics["major_controls"]
                        if row["background"] == "均衡内部结构" and row["axis"] == "股票替换现金"]
    sections.append(f"""**先确定大类风险预算，再选择股票内部结构。** 股票与现金的比例决定承担多少市场波动；内部结构决定这些风险主要来自哪些地区和风格。

### 大类比例决定收益与风险的幅度

固定均衡方案的地区、币种和股票小类，黄金保持12%，只在股票与现金之间移动资金：

{table(["股票／现金／黄金", "年化收益", "最大回撤"], [["／".join(weight(row['parameters'][k]) for k in ('B50', 'B52', 'B54')), pct(row['summary']['annualized_return']), pct(row['summary']['max_drawdown'])] for row in major_stock_rows])}

增加股票明显提高了这段历史的收益，也加深了回撤。这组对照只解释比例变化的影响，未接受候选的全部入选检查；其中收益更高的比例不自动成为推荐。基准内部结构及黄金替换现金的对照见附件。

### 从正式基准到均衡方案，改善来自哪里

大类从43／47／10变为42／46／12，改动较小；美股内部从VOO／QQQ／伯克希尔40／35／25变为0／75／25，A股宽基也明显缩减。将两个层级分别替换，可判断这次调整的收益来源：

{
        table(
            ["调整", "年化收益", "较基准变化", "最大回撤"],
            [
                [
                    label,
                    pct(s["annualized_return"]),
                    pp(s["annualized_return"] - b["annualized_return"]) + "个百分点",
                    pct(s["max_drawdown"]),
                ]
                for label, s in zip(
                    ["正式基准", "只改股票／现金／黄金", "只改地区、币种与股票小类", "全部改为均衡首选"],
                    attribution,
                    strict=True,
                )
            ],
        )
    }

{
        table(
            ["判断", "本轮证据", "配置含义"],
            [
                [
                    "这次收益增量主要来自内部结构变化。",
                    f"股票{weight(bp['B50'])}→{weight(qp['B50'])}，现金{weight(bp['B52'])}→{weight(qp['B52'])}，黄金{weight(bp['B54'])}→{weight(qp['B54'])}。",
                    f"单改大类年化增益{pp(attribution[1]['annualized_return'] - b['annualized_return'])}个百分点，单改内部结构增益{pp(attribution[2]['annualized_return'] - b['annualized_return'])}个百分点。",
                ],
                [
                    "现金承担主要防守，但有增长和购买力代价。",
                    f"首选现金{weight(qp['B52'])}，全资产对应{weight(qp['B52'] * core)}。",
                    "市场持续上涨时会拖累；实际净收益若低于模型利率，需重算。",
                ],
                [
                    "黄金接近既定上限，不能外推为越多越好。",
                    f"首选黄金{weight(qp['B54'])}，全资产{weight(qp['B54'] * core)}，上限10%。",
                    "这是带上限的搜索结果。卫星仓若也持有黄金，需要合并计算。",
                ],
            ],
        )
    }

这次大类调整幅度小，不能据此推断大类配置不重要。两层变化又存在相互影响，收益增量不能简单相加；42／46／12也不代表每一个百分点都已被证明长期最优。""")
    sections.append(f"""**股票配置的主要取舍是：美股偏成长，A股偏红利。** 下表结合产品机制解释配置作用；各项比例均以所属股票组为分母。

### 美股：增长集中在QQQ，伯克希尔提供不同的经营暴露

| 标的与量化比例 | 买的是什么，本轮怎样用 | 需要接受的代价 |
|---|---|---|
| [VOO（标普500 ETF）](https://investor.vanguard.com/investment-products/etfs/profile/voo)：{weight(qp['O2'])} | 美国大盘宽基，行业覆盖比QQQ广。本轮均衡方案把它让位给QQQ与伯克希尔，表达的是风格取舍；收益增强型仍保留20%。 | 不持有会削弱市场覆盖；加入VOO也不能完全分散QQQ，因为两者的大型公司存在重叠。零配置不等于产品差。 |
| [QQQ（纳斯达克100 ETF）](https://www.invesco.com/qqq-etf/en/home.html)：{weight(qp['O4'])} | 跟踪纳斯达克上市的大型非金融公司，承担美股主要增长任务；不是纯科技指数，也不是整个美国市场。占核心仓{weight(qa['QQQ'])}，它是本方案最显著的股票风格倾向。 | 估值下降、利率上升或增长预期落空，都可能压低价格；多家公司的共同成长暴露，不能靠“持有100家公司”消除。 |
| [BRK-B（伯克希尔）](https://www.berkshirehathaway.com/2025ar/2025ar.pdf)：{weight(qp['O6'])} | 保险、铁路、能源及其他经营业务，加上投资组合，盈利来源与QQQ不同。它提供的是另一种股票暴露，占核心仓{weight(qa['BRK-B'])}。 | 仍是一家上市公司；承保巨灾、资本配置、监管与管理判断会影响价值。业务多元不等于指数分散，也不能代替现金防守。 |

股票占核心仓{weight(qp['B50'])}、美股占股票{weight(qp['C50'])}、QQQ占美股{weight(qp['O4'])}，三层相乘得到核心仓{weight(qa['QQQ'])}的QQQ暴露。看风险应看这一最终比例，而不是只看基金数量。

### A股：两种红利筛法，外加少量宽基覆盖

| 标的与量化比例 | 倾向及理由 | 风险与证据强弱 |
|---|---|---|
| [563020（红利低波 ETF）](https://www.sse.com.cn/disclosure/fund/announcement/c/new/2025-08-01/563020_20250801_ZRMC.pdf)：{weight(qp['O8'])} | 在红利股票中增加低波动筛选，适合承担A股相对稳健的部分；防守型把A股全部分给它，说明本样本的下跌指标偏好这一结构。 | 低波动是历史特征，不是回撤承诺。高股息可能来自股价下跌，未来分红也可能下降；分红是总回报的一部分，不是额外送出的收益。 |
| [159209（红利质量 ETF）](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/932315_Index_Methodology_cn.pdf)：{weight(qp['O9'])} | 跟踪中证全指红利质量指数，除分红外，还看盈利持续性、净资产收益率及其变化，非金融企业另看经营现金流与负债。侧重分红背后的经营能力。 | 财务质量会变化，优质企业也可能买贵；它与低波红利仍共享红利风格。早期两者使用同一代理，50／50的精确分工证据弱于“偏红利”这个方向。 |
| [159361（中证A500 ETF）](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/000510_Index_Methodology_cn.pdf)：{weight(qp['O10'])} | 从各行业选择代表性公司，减少只押红利风格的依赖。量化为零，人工方案保留A股10%，是在历史成绩之外给市场覆盖留一点位置。 | 承担一般股票市场风险，行业覆盖广不等于防跌。早期用沪深300代理，也不能把完整样本表现全归于A500自身。 |

两只红利ETF不是两个独立的防守资产。人工45／45／10仍明显偏红利；加入的A500只占核心仓1.47%，应理解为小幅修正。

### 黄金与现金：作用不同，不用同一个“长期上涨”理由解释

| 资产与核心仓比例 | 配置理由 | 主要风险 |
|---|---|---|
| [518880（黄金 ETF）](https://www.huaan.com.cn/funds/518880/index.shtml)：{weight(qa['518880'])} | 跟踪国内黄金现货，提供不同于企业盈利的价格暴露。人民币金价同时受到国际金价和汇率影响。 | 没有企业利润或利息支撑；实际利率、美元与市场预期变化会带来大幅波动，不能假定每次股市下跌都上涨。 |
| 人民币短债现金：{weight(qa['cash_cny'])} | 与人民币生活开支匹配，缓冲净值波动，也为再平衡提供资金；是大类防守的主要来源。 | 长期实际收益可能低于通胀。模型用Shibor 3M计息，真实产品的信用、期限、费用与流动性须另核对。 |
| 美元短债现金：{weight(qa['cash_usd'])} | 保留美元流动性和利息收入，同时提供币种分散。与美股合计占核心仓{weight(qp['B50'] * qp['C50'] + qa['cash_usd'])}，应合并看。 | 美元计价平稳，不代表人民币计价平稳；人民币升值可能抵消利差。模型用SOFR，不能直接当作账户可获得的净收益。 |

上述配置作用是基于产品机制的分析，比例和表现来自本轮回测。[Nasdaq的长期研究](https://indexes.nasdaq.com/docs/NDX%20Research%202022.pdf)记录2000—2002年纳斯达克100峰谷跌幅超过80%，提醒我们：本样本没有覆盖的长期成长风格风险，仍需保留在判断中。""")
    variants = human["a_share_core_representation"]["primary_controlled_variants"]
    correction_table = table(
            ["A500占A股", "占核心仓", "年化收益", "最大回撤", "相对量化年化差", "入选条件"],
            [
                [
                    weight(v["a500_share"]),
                    weight(v["parameters"]["B50"] * v["parameters"]["D50"] * v["a500_share"]),
                    pct(v["summary"]["annualized_return"]),
                    pct(v["summary"]["max_drawdown"]),
                    pp(v["summary"]["annualized_return"] - q["annualized_return"]) + "个百分点",
                    "通过" if v["strong_recommendation_passed"] else "未通过",
                ]
                for v in variants
            ],
        )
    sections.append(f"""**长期结构建议采用A500占A股10%的人工方案：付出较小的历史收益代价，保留少量宽基覆盖。** 这是结构判断，量化排名仍支持原方案。

{correction_table}

{
        table(
            ["判断", "依据", "影响"],
            [
                [
                    "10%是温和修正，不是新的数学最优。",
                    f"相对基准年化{pp(h['annualized_return'] - b['annualized_return'])}个百分点、回撤{pp(h['max_drawdown'] - b['max_drawdown'])}个百分点；相对量化年化{pp(h['annualized_return'] - q['annualized_return'])}个百分点。",
                    "保留主要收益结构，同时接受一小部分宽基的历史代价。",
                ],
                [
                    "这点A500不能修复全部泛化风险。",
                    f"仅占核心仓{weight(hp['B50'] * hp['D50'] * hp['O10'])}、全资产{weight(core * hp['B50'] * hp['D50'] * hp['O10'])}。",
                    "美股成长集中、红利倾向和样本周期短的问题仍在。",
                ],
                [
                    "更高宽基比例要对应更强的市场覆盖诉求。",
                    "20%—40%的历史代价见上表；其他参数均固定。",
                    "不能因为某档通过门槛，就说它与10%同样值得主推。",
                ],
            ],
        )
    }

五档内部排名只回答“加多少A500”，不能冒充完整搜索的稳定性。六项差值、尺度检验和双向汇率压力留在技术附件。""")
    sections.append(f"""### 日常执行

1. **固定目标，按月检查。** 七个风险标的及两种现金逐项检查。全资产绝对偏离3个百分点，或相对目标偏离30%，触发后恢复目标；目标为零仅用绝对阈值。
2. **先核对实际产品与费用。** 模型现金用利率代理，不能直接替代短债基金、存款或货币基金；交易、换汇、税费与整手约束会影响净收益。
3. **变化影响前提时再研究。** 家庭现金流、生活币种、风险承受、产品角色或真实成本变化，比短期排名变化更值得重做配置。

本样本中，均衡首选再平衡相对不主动再平衡的年化收益差为{pp(q["annualized_return"] - diagnostics["buy_and_hold"]["annualized_return"])}个百分点。
执行这条规则的主要理由是维持风险比例。相对高抛低吸是机制，不是必然的额外收益。机制解释可参见[Investor.gov](https://www.investor.gov/introduction-investing/getting-started/asset-allocation)。

### 定期评估与配置更新

**每季度评估执行与新增表现，每年系统审阅配置。** 季度寻优可作为观察，不必每季跟换冠军。固定起点、向后增加数据，称为“扩展窗口”：保留旧周期，逐步积累新证据。一季度只占当前总历史时长的不足4%，能更新判断，却不会自动解决样本短和旧风格占优的问题。

| 环节 | 建议做法 | 它回答什么 |
|---|---|---|
| 每季度先验收旧方案 | 保留上季冻结的比例，单独记录新增季度的净收益、回撤、偏离与实际成本，并与冻结基准比较。 | 过去选出的配置，在后来发生的行情里表现怎样？单季只积累证据，不据此判断长期成败。 |
| 再决定是否重跑 | 检查产品变化、现金收益、数据修订及旧方案的风险边界。希望持续观察时，可固定规则做季度离线寻优；常规完整审阅可放在年度。 | 新证据是否改变配置理由，还是只改变名次？ |
| 新方案先作挑战者 | 旧方案和新方案用相同截止日、相同成本重放；同时保留旧方案真正事前冻结的新增季度记录。小幅优势不足以证明值得支付换仓成本。 | 改进来自结构、更多风险，还是近期行情？ |
| 需要按季换目标时另作研究 | 在每个历史季末只用当时可用数据选参数，下一季度才执行；连续保留持仓和换仓成本，再与固定配置比较。 | “季度重新选参数”这套动态规则本身，是否优于静态持有？ |

新季度一旦进入寻优，就成为已用数据；不能再拿它充当新冠军的独立验证。滚动短窗口或增加近期权重会更快响应，也会增加噪声，须另立合同比较，不能临时追着近期赢家改规则。

执行时需合并检查卫星仓的黄金、美元和股票风格暴露，避免两仓分别分散、合起来却集中于同一种风险。""")
    pbo = cert.get("selection_bias_diagnostic", {})
    pbo_text = pct(pbo["pbo"]) if "pbo" in pbo else "待独立认证"
    sections.append(
        table(
            ["问题", "本轮能给出的答案"],
            [
                [
                    "计算是否可信？",
                    f"批量与参考引擎、候选的全部入选条件和冻结输入经过独立检查；认证{'通过' if certified else '待完成'}。",
                ],
                [
                    "最优是否稳定？",
                    f"{result['search']['total_unique_allocations']:,}套搜索，六维比较{selection['eligible_count']:,}套；首选赢{wins}/27组尺度。支持默认选择，不支持唯一最优。",
                ],
                [
                    "当前共同样本够不够？",
                    "足以比较这段历史内的取舍，不足以证明跨越不同利率、估值和风格长周期仍保持同样优势。滚动窗口重叠，1,742个估值日不是1,742次独立验证。",
                ],
                [
                    "独立样本外验收完成了吗？",
                    "没有。当前方案是在整段历史里选出的，滚动切片与重复重抽样仍使用已看过的数据。尚无新样本证明整套选优流程能保持优势。",
                ],
                [
                    "代理历史解决了什么？",
                    f"补足组合共同期；真实ETF共同期仅从{result['proxy_identifiability']['all_real_common_start']}开始。补长时间不等于补全产品经历。",
                ],
                [
                    "搜索越多是否越可靠？",
                    f"覆盖更广，也更容易选中历史巧合。试跑池PBO为{pbo_text}，只诊断平均对数收益的选优偏差，不是六维完整流程的未来失败率。",
                ],
                [
                    "怎样使用这些精确比例？",
                    "可以把它作为有明确取舍的研究参考；不能把样本最大回撤当作未来上限，也不能认为每个整数比例已被证明长期最优。",
                ],
            ],
        )
        + "\n\n最值得保留的是配置框架与执行纪律；最需要继续检验的是精确的股票风格比例。完整证据见[完整技术附件](technical-appendix.md)。"
    )
    lead = f"""# 核心仓位静态投资配置 V16：寻找没有明显短板的组合

研究更新：{date_label}｜样本截止：{sample["end"]}｜{SCHEMA}

**均衡目标下的核心仓参考：股票{weight(qp["B50"])}、短债现金{weight(qp["B52"])}、黄金{weight(qp["B54"])}。**
大类偏防守，股票内部偏成长与红利。量化方案年化{pct(q["annualized_return"])}、最大回撤{pct(q["max_drawdown"])}；建议的人工方案保留A股内部10%的A500，年化{pct(h["annualized_return"])}、最大回撤{pct(h["max_drawdown"])}。
它是既定研究范围内的均衡首选，尚不能证明未来唯一最优。防守、收益增强和少改动方案均在下文比较。
"""
    content = (
        lead
        + "\n"
        + "\n\n".join(
            f"## {i}. {title}\n\n{body}"
            for i, (title, body) in enumerate(zip(REPORT_SECTIONS, sections, strict=True), start=1)
        )
        + "\n"
    )
    quality = validate_reader_coverage(sections, rows, leaf_table=leaf, correction_table=correction_table)
    path = out / "report.md"
    path.write_text(content)
    model = {
        "schema": SCHEMA,
        "research_id": result["research_id"],
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
        "rows": [{"label": label, "parameters": row["parameters"], "summary": row["summary"]} for label, row in rows],
        "core_weight": core,
        "hierarchy": leafrows,
        "diagnostics": diagnostics,
        "quality_checks": quality,
    }
    write_json(out / "reader-model.json", model)
    if len(sections) != 10 or any(result_table([row]).splitlines()[-1] not in content for row in rows):
        raise ValueError("报告章节或候选行不完整")
    return {
        "report": str(path),
        "technical_appendix": str(appendix),
        "chart": str(chart),
        "echarts": str(echarts),
        "human_correction_audit": str(human_path),
        "share_image": str(out / "allocation-share.png"),
        "reader_model": str(out / "reader-model.json"),
        "reader_diagnostics": str(out / "reader-diagnostics.json"),
    }

"""Aggregate completed evidence; no additional search or simulation."""

import gzip
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-integration-v23"
CASES = ["capped_proxy_39m", "native_returns_33m", "strict_native_21m"]


def load(path):
    return json.loads(path.read_text())


def pct(value):
    return f"{value * 100:.2f}%"


def quality(cases):
    values = [c["quality"]["status"] for c in cases.values()]
    return "失败" if "failed" in values else "通过" if all(v == "passed" for v in values) else "未验证"


def checks(row):
    if "checks" not in row:
        return "未进入邻域复核"
    v = list(row["checks"].values())
    return "失败" if any(x is False for x in v) else "已知通过/长期未知" if any(x is None for x in v) else "通过"


def metrics_tuple(row):
    a = row["scenarios"]["lag0_cost0"]["metrics"]
    return a["cagr"], a["max_drawdown"], row["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"]


def main():
    selection = load(OUT / "selection.json")
    pool = {m["id"]: m for m in load(OUT / "candidate-pool.json")}
    rows = {mid: load(OUT / f"{mid}-review.json") for mid in selection["selected"]}
    rows.update(json.load(gzip.open(OUT / "two-factor-reviews.json.gz", "rt")))
    show = ["SF008", "SF013", "SF036", "SG010", "SG041", "SG043", "SG006"]
    old_pool = load(OUT.parent / "simple-frontier-v22/candidate-pool.json")
    aliases = {}
    for mid, m in pool.items():
        match = [
            old["id"]
            for old in old_pool
            if all(m.get(k) == old.get(k) for k in ("mode", "coefficients", "pair", "gamma", "scale"))
        ]
        if match:
            aliases[mid] = match
    (OUT / "historical-aliases.json").write_text(json.dumps(aliases, ensure_ascii=False, indent=2) + "\n")
    text = [
        "# 563020 三因子内整合 v23",
        "",
        "结论：未找到同时达到SF013严格收益、SF036回撤以及两者较高延迟成本收益的完整组合。SG010保持三项线性结构、对SF036有小幅均衡改善；SG041仅两因子、相对SF008收益提高而回撤/压力近似持平；SG043严格收益近似SF013且回撤更浅，但主收益和压力收益下降。共同经济v1、质量v2、月频与代理18个月不变，线上未改。",
        "",
        "## 事前范围、选择与边界",
        "",
        "62个固定配方=5控制＋57候选路径：17期限利差替代股债利差的线性组合、16三项内单交互、12单个平滑非对称价格映射、8单项技术表达替换、4国债收益变化对照。SG007与旧SF035精确同公式，非新发现；5控制也有旧别名。没有增加数据来源或未来拟合阈值，没有时间状态。",
        "SF013包含年线/股息/股债利差，SF036包含年线/股息/期限利差变化，合并有四基础表达，故未直接融合/平均两父模型，也未把两个不同利差信息打包成一项。主候选始终最多3表达；共同96表达邻域的扰动按原规则可能临时增加小权重第四表达，仅用于稳健性测试、不作为候选，不缩小分母来满足项数限制。",
        "经济仍用39/33/21月固定样本，截止2026-09-30；当前431日曲线至2026-10-16单独记录，10月不进入回测。代理含全部预热最多18个月，严格原生不使用代理，早期69个月中证红利旁证不使用。原生36月、严格24/36月、部分年度、PIT及独立样本不足均保留未知。",
        f"62×3×6=1116初筛场景，28个质量通过且经济收益/回撤初筛通过，23个非父模型通过主共同约束及三样本所有已知检查。事前主选择为{selection['selected']}。目标筛选只决定研究展示，不改共同经济排序或硬门槛；共同排名仍单独保存。完整三目标目标达成者{selection['meet_three_parent_targets']}，兼保SF013主收益者{selection['also_preserve_SF013_main_return']}。",
        "主选择没有包含所有两因子版本，故在看到初筛后公开补充审计固定池内全部四个非父两因子版本SG034/035/040/041（含失败），没有新造公式/调参，也没有改变主选择、门槛或声称独立验证。补充脚本/子集登记单独绑定。",
        "",
        "## 经济表现",
        "",
        "最大回撤用正数损失表示。压力=额外延迟一个月、单边成本0.1%。主约束为共同6项；原生段长期不足不写成完整通过。",
        "",
        "| 策略 | 基础因子数 | 主年化 | 主回撤 | 严格年化 | 严格回撤 | 严格压力年化 | 主约束 | 三样本质量 |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    base = rows["SF008"]
    a = base[CASES[0]]["scenarios"]["lag0_cost0"]["baseline"]
    b = base[CASES[2]]["scenarios"]["lag0_cost0"]["baseline"]
    s = base[CASES[2]]["scenarios"]["lag1_cost0.001"]["baseline"]
    text.append(
        f"| 固定75% | — | {pct(a['cagr'])} | {pct(-a['max_drawdown'])} | {pct(b['cagr'])} | {pct(-b['max_drawdown'])} | {pct(s['cagr'])} | 基准 | 不适用 |"
    )
    for mid in show:
        cs = rows[mid]
        a, b = cs[CASES[0]], cs[CASES[2]]
        text.append(
            f"| {mid} | {len(pool[mid]['coefficients'])} | {pct(a['metrics']['cagr'])} | {pct(-a['metrics']['max_drawdown'])} | {pct(b['metrics']['cagr'])} | {pct(-b['metrics']['max_drawdown'])} | {pct(b['scenarios']['lag1_cost0.001']['metrics']['cagr'])} | {checks(a)} | {quality(cs)} |"
        )
    text += [
        "",
        "展示模型均三样本质量通过、主共同约束通过、六场景所有已知经济检查通过。原生33/21月长期检查仍有None。SG046为共同排序选中的技术替换代表，但严格收益4.36%偏弱，不优先推荐；并未删掉其研究记录。",
        "",
        "- SG010对SF036：主年化+0.0068个百分点（近似持平）、严格年化+0.0413、回撤改善0.3200、严格压力+0.0975。相对SF013主收益仍少0.8328个百分点、严格收益少0.3240；这是防守/压力侧的小幅改进。",
        "- SG041对SF008：主年化+0.1803、严格年化+0.3933、回撤改善仅0.0052、压力仅+0.0040个百分点，后二者近似持平。保持两项输入，但增加一个平滑非线性价格映射，不能声称运算复杂度完全没增加。",
        "- SG043对SF013：严格年化只高0.0018个百分点，近似相同；回撤改善0.8451个百分点，但主年化少0.5603、压力少0.0959，不是全面升级。",
        "- SG006严格压力4.23%为本轮最高，但严格基础年化4.53%低于SF008，主收益8.32%也损失较多，只作为压力侧对照。",
        "",
        "## 分数与交易质量",
        "",
        "下表统一为严格原生注册信号2024-12-31—2026-09-30；完整质量同时检查全期/每个完整年度/另两样本。换手为年化单边成交额，反向配对为20原生交易日FIFO反向金额比例，不是交易次数。",
        "",
        "| 策略 | 日变≤1分 | 最大单日 | 中央90%跨度 | 0/10分占比 | 近端点占比 | 最长近端点日 | 年化换手 | 反向配对 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mid in show:
        r = rows[mid][CASES[2]]
        q, t = r["quality"]["full"], r["trade"]
        text.append(
            f"| {mid} | {pct(q['fraction_le1_lower_bound'])} | {q['max_move']:.3f} | {q['central_range']:.3f} | {pct(q['endpoint_fraction'])} | {pct(q['near_endpoint_fraction'])} | {q['longest_near_endpoint_run']} | {pct(t['annual_one_way_turnover'])} | {pct(t['opposite_matched_20session_fraction'])} |"
        )
    text += [
        "",
        "所有展示版本都符合原分数质量门槛，但不代表质量每项都优于父模型。SG010开始有2.12%的0/10分，仍低于5%上限；其换手高于SF036。SG043最大跳变和反向配对较SF013低；SG041换手较SF008高约9.24个百分点。没有把更顺等同于不调仓，多数严格原生仍20次月频交易。",
        "",
        "## 简单公式",
        "",
        "记a=A−5、d=D−5、e=E−5、t=T−5。A为年线反向，D为绝对指数股息率，E为股债利差，T为期限利差60日变化反向，均沿用原有限连续映射和来源两交易日对齐；技术用563020及有限期代理价格。指数股息率不是ETF实际到手分红。最后统一裁剪0—10。",
        "",
        "- SG010：5+a+0.75d+0.5t，只有三项线性相加；即SF008增加期限利差项，或SF036把股息系数0.5调为0.75。",
        "- SG041：令u=1.25a，分数=5+u×[1+0.25tanh(u/5)]+0.75d。两基础因子加一个平滑非对称响应；便宜一侧正贡献略放大，昂贵一侧负贡献略收敛；没有时间平滑或状态记忆。",
        "- SG043：在SG041裁剪前加0.25t，仍三个基础因子。",
        "- SG006：5+0.75a+0.75d+0.75t，只提高防守/压力，不作为收益全面增强。",
        "T的原始期限利差是国债10年−1年收益率，子分=5−5tanh(其60日变化/1%)。这是沿用的历史研究假设；金融叙事不是收益证明。不同期限利率已在冻结输入中，未新增外部来源。",
        "",
        "## 单项、联合与映射删除",
        "",
        "全部主代表及四个两因子补充均对每项、每对、全体进行删除，删除保留其余权重而不重拟合；额外映射也单独删除。删除后分数质量失败仍保留，不能把删项经济增量当成独立因果。",
        "",
        "SG010删除控制：",
        "",
        "| 删除 | 严格年化 | 严格回撤 | 严格压力 | 严格质量 |",
        "|---|---:|---:|---:|---|",
    ]
    parent = rows["SG010"][CASES[2]]
    for label, r in [("完整SG010", parent), *parent["ablations"].items()]:
        a = r["scenarios"]["lag0_cost0"]["metrics"]
        q = {"passed": "通过", "failed": "失败", "unverified": "未验证"}[r["quality"]["status"]]
        text.append(
            f"| {label} | {pct(a['cagr'])} | {pct(-a['max_drawdown'])} | {pct(r['scenarios']['lag1_cost0.001']['metrics']['cagr'])} | {q} |"
        )
    text += [
        "",
        "SG010删期限利差项精确回到SF008，严格收益/回撤/压力分别退步0.1359/0.2135/0.3679个百分点；主收益则恢复0.1844个百分点。单独删年线或股息也使严格三项退步，联合删除后区分度不足。其新增项在严格原生有条件增量，但不是主样本无代价。",
        "",
        "额外映射的必要性与代价：",
        "",
        "| 模型/删除 | 严格年化 | 严格回撤 | 严格压力 | 三样本质量 |",
        "|---|---:|---:|---:|---|",
    ]
    increments = {}
    for mid in ("SG041", "SG043"):
        cs = rows[mid]
        for label, mapping in (
            (mid, cs),
            (mid + "删除额外非对称映射", {c: r["ablations"]["remove_mapping_or_interaction"] for c, r in cs.items()}),
        ):
            r = mapping[CASES[2]]
            a = r["scenarios"]["lag0_cost0"]["metrics"]
            text.append(
                f"| {label} | {pct(a['cagr'])} | {pct(-a['max_drawdown'])} | {pct(r['scenarios']['lag1_cost0.001']['metrics']['cagr'])} | {quality(mapping)} |"
            )
    text += [
        "",
        "删除SG041额外映射后，严格最长近端点27日，超过20日；删除SG043映射后，也有端点/连续贴边失败。额外映射让质量合格、收益提高，但回撤及压力不是每项都改善，故不把它称为无代价平滑。SG041加入期限利差项成为SG043后，严格收益、回撤、压力共同改善，但主收益略降；其他单/联合删项见完整JSON。",
        "",
        "## 判断与验证",
        "",
        "优先保留SG010作为三项线性的均衡对照，SG041作为两项收益对照，SG043作为接近SF013收益同时防守更好的取舍对照。额外交互的增量有限，未继续套多层映射或增加第四因子。三者尚不能同时满足全部父目标，不自动替换线上；同历史多轮寻优不能当作独立验证。",
        "",
        "1116初筛经济场景；7主代表126场景、828主删项场景，加四两因子补充360场景，共1314主/删项场景批量/逐日参考对账，误差≤1.45e-15。SF008/SF013/SF036旧指标及9条完整净值复现；11模型共同诊断齐备，包括不同起点、同均仓位、3/30、零现金、成本延迟、分数后续表现和交易质量。3项针对测试与本轮ruff/编译通过。src、旧报告和两库旧保护行另有保全记录；无业务全套测试、服务重启或发布。",
        "",
        "完整三样本六场景表：563020-simple-integration-v23-full-evaluation.md。证据目录为data/local-artifacts/score-research/563020/simple-integration-v23，包含全部失败/删项/逐年质量/映射删除、后验补充登记及当前431日曲线。",
    ]
    # Matched deletions quantify increments without any weight refit.
    for mid, cs in rows.items():
        result = {}
        full = metrics_tuple(cs[CASES[2]])
        for label, deleted in cs[CASES[2]]["ablations"].items():
            delta = [a - b for a, b in zip(full, metrics_tuple(deleted), strict=True)]
            result[label] = {
                "strict_cagr_drawdown_stress_delta": delta,
                "joint_nonnegative_increment": all(v >= -1e-12 for v in delta) and any(v > 1e-12 for v in delta),
            }
        increments[mid] = result
    (OUT / "increment-summary.json").write_text(json.dumps(increments, ensure_ascii=False, indent=2) + "\n")
    (ROOT / "research/score-framework/reports/563020-simple-integration-v23.md").write_text("\n".join(text) + "\n")
    full = [
        "# v23 完整三样本六场景指标与约束",
        "",
        "压力lag1为额外一个月，成本为单边。回撤以正数展示，未知不伪装通过。",
        "",
    ]
    for mid, cs in rows.items():
        full += [
            f"## {mid}",
            "",
            json.dumps(pool[mid], ensure_ascii=False),
            "",
            "| 样本/场景 | 年化 | 总收益 | 回撤 | 波动率 | Sharpe | 换手 | 平均仓位 | 场景检查 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for case, r in cs.items():
            for scene, value in r["scenarios"].items():
                m = value["metrics"]
                status = (
                    "失败"
                    if any(v is False for v in value["checks"].values())
                    else "已知通过/有未知"
                    if any(v is None for v in value["checks"].values())
                    else "通过"
                )
                full.append(
                    f"| {case}/{scene} | {pct(m['cagr'])} | {pct(m['total_return'])} | {pct(-m['max_drawdown'])} | {pct(m['volatility'])} | {m['sharpe']:.3f} | {pct(m['turnover'])} | {pct(m['average_weight'])} | {status} |"
                )
            full += [
                "",
                f"{case}: 共同约束 `{r.get('checks', '未进入邻域')}`；邻域 `{r.get('neighbors', '未进入邻域')}`；质量 `{r['quality']['status']}`。",
                "",
            ]
    (ROOT / "research/score-framework/reports/563020-simple-integration-v23-full-evaluation.md").write_text(
        "\n".join(full) + "\n"
    )
    print("reports", len(rows))


if __name__ == "__main__":
    main()

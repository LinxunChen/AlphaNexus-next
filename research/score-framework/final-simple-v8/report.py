# ruff: noqa: E402
"""Final evidence aggregation and close-out, without additional search."""

import gzip
import json
from collections import defaultdict

import run

ROOT, OUT = run.ROOT, run.OUT
CASES = run.CASES


def load(path):
    return json.loads(path.read_text())


def pct(value):
    return f"{value * 100:.2f}%"


def quality(cases):
    flags = [r["quality"]["status"] for r in cases.values()]
    return "失败" if "failed" in flags else "通过" if all(v == "passed" for v in flags) else "未验证"


def main():
    selected = load(OUT / "selection.json")
    pool = {m["id"]: m for m in load(OUT / "candidate-pool.json")}
    screen = json.load(gzip.open(OUT / "screen.json.gz", "rt"))
    qualified = json.load(gzip.open(OUT / "qualified-reviews.json.gz", "rt"))
    reviews = {mid: load(OUT / f"{mid}-review.json") for mid in selected["selected"]}
    family = defaultdict(lambda: [0, 0])
    for mid, cs in screen.items():
        family[pool[mid]["family"]][0] += 1
        family[pool[mid]["family"]][1] += int(quality(cs) == "通过")

    def strict(mid):
        r = qualified[mid][CASES[2]]
        return r["metrics"]["cagr"], r["metrics"]["max_drawdown"], r["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"]

    dominance = {}
    for parent in ("SG010", "SG041"):
        candidates = [
            mid for mid in selected["fully_known_eligible"] if parent != "SG041" or len(pool[mid]["coefficients"]) == 2
        ]
        dominance[parent] = [
            mid
            for mid in candidates
            if all(a >= b - 1e-12 for a, b in zip(strict(mid), strict(parent), strict=True))
            and any(a > b + 1e-12 for a, b in zip(strict(mid), strict(parent), strict=True))
        ]
    increments = {}
    for mid, cs in reviews.items():
        full = strict(mid)
        increments[mid] = {}
        for label, deleted in cs[CASES[2]]["ablations"].items():
            m = deleted["scenarios"]["lag0_cost0"]["metrics"]
            v = m["cagr"], m["max_drawdown"], deleted["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"]
            delta = [a - b for a, b in zip(full, v, strict=True)]
            increments[mid][label] = {
                "strict_cagr_drawdown_stress_delta": delta,
                "joint_nonnegative_increment": all(v >= -1e-12 for v in delta) and any(v > 1e-12 for v in delta),
            }
    run.dump(OUT / "final-increments.json", increments)
    run.dump(OUT / "dominance-audit.json", dominance)
    # Controls and new candidates keep one shared main-sample economic ranking.
    ranking = run.ranking(reviews, pool, load(OUT / "preregistration.json"))
    run.dump(OUT / "combined-shared-ranking.json", ranking)
    text = [
        "# 563020 简单模型最终探索与收尾 v24",
        "",
        "结论：本轮75个事前固定配方未产生值得替换SG010/SG041/SG043的新增候选。没有模型同时达到SF013严格原生收益、SG010回撤与延迟成本收益；没有新增模型同时改善SG010严格三项，新的两因子版本也未同时改善SG041严格三项。建议按用户要求结束本次同历史探索，保留三个不同取舍的旧候选；不增加新搜索、不改线上。有限搜索失败不是数学上不存在更优模型的证明。",
        "",
        "## 冻结范围与共同规则",
        "",
        "75固定路径=5旧控制＋70新结构：36最终总分软映射、18与旧价格非对称映射在中性点曲率匹配的替代（平方根/有理/反正切）、6对称asinh年线映射、4期限利差贡献限制、6股息率/价格分歧惩罚。只保留旧锚点年线系数1或1.25、股息系数0.75、期限项0/0.25/0.5，没有新增细系数网格、数据来源、未来拟合阈值或时间状态。每个新配方最多3基础表达、只增加一层映射，不叠多层、不打包第四输入。",
        "共同经济v1与分数质量v2不变：月末决策/次日开盘，0/5/10映射50/75/100%，75%对照；成本0/0.05%/0.1%，延迟一个月，阶段/年度/至少80%合法邻域检查。邻域仍在96表达全集进行5%总系数转移，映射参数另扰动±20%，未知保留。邻域可能临时出现第四个小权重表达，仅作既定稳健性诊断，不作为候选；没有缩小分母。",
        "质量仍要求至少95%日变化≤1、最大≤2、精确端点≤5%、近端点≤20%、连续近端点≤20交易日，全期P95−P05≥4，并核对完整年度。通过是这些数值要求通过，不是保证未来始终通过。",
        "固定主39月、原生收益33月、严格原生21月，收益截至2026-09-30；代理含全部预热最多18个月，严格原生不使用代理，不引用旧69个月旁证。当前431日评分延伸至10月16日仅作曲线。原生36月、严格24/36月、部分完整年度、PIT、独立样本与反复使用同历史的限制不变。",
        f"75×3×6=1350经济初筛场景；49个三样本质量及六场景收益/回撤初筛通过，44非父模型完成主共同约束和三样本已知检查。事前选择{selected['selected']}，两因子代表也事前纳入；本轮没有结果后的补充选模、扩池或调参。共同排序与用户关注的严格原生研究目标分别保存，未改变共同主收益分档排序。",
        "",
        "| 固定机制 | 数量 | 三样本质量通过数 |",
        "|---|---:|---:|",
    ]
    text += [f"| {name} | {values[0]} | {values[1]} |" for name, values in family.items()]
    text += [
        "",
        "## 收益与回撤结果",
        "",
        "回撤用正数损失；压力=额外延迟一个月＋单边成本0.1%。所有展示模型三样本新质量通过、主样本共同6约束通过、三样本六场景已知经济检查通过；原生长期None仍未验证，不写成全面资格完成。",
        "",
        "| 策略 | 因子数 | 主年化 | 主回撤 | 严格年化 | 严格回撤 | 严格压力年化 | 主约束 | 质量 |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    base = reviews["SG010"]
    bm = base[CASES[0]]["scenarios"]["lag0_cost0"]["baseline"]
    bn = base[CASES[2]]["scenarios"]["lag0_cost0"]["baseline"]
    bs = base[CASES[2]]["scenarios"]["lag1_cost0.001"]["baseline"]
    text.append(
        f"| 固定75% | — | {pct(bm['cagr'])} | {pct(-bm['max_drawdown'])} | {pct(bn['cagr'])} | {pct(-bn['max_drawdown'])} | {pct(bs['cagr'])} | 基准 | 不适用 |"
    )
    for mid, cs in reviews.items():
        a, n = cs[CASES[0]], cs[CASES[2]]
        text.append(
            f"| {mid} | {len(pool[mid]['coefficients'])} | {pct(a['metrics']['cagr'])} | {pct(-a['metrics']['max_drawdown'])} | {pct(n['metrics']['cagr'])} | {pct(-n['metrics']['max_drawdown'])} | {pct(n['scenarios']['lag1_cost0.001']['metrics']['cagr'])} | 通过 | {quality(cs)} |"
        )
    text += [
        "",
        "- SH049为新配方严格收益最高：5.06368%相对SG043的5.05698%，仅高0.00670个百分点；主收益低0.00928个百分点、严格回撤略深、压力低0.00098个百分点。不值得为此替换原已合格映射。",
        "- SH057为新配方压力最高：4.06497%相对SG010的4.06351%，仅高0.00146个百分点，严格基础收益低0.05903个百分点、主收益低0.08970、回撤略深。",
        "- SH048为事前共同排序选中的两因子代表：相对SG041主年化+0.01786个百分点，但严格年化−0.01741，回撤/压力微升；均属于微小取舍。SH047有理映射也近似父模型，无三项共同增量。",
        "- 最终总分软映射SH019虽合格、换手较低，但严格收益4.67%、压力3.68%均低于SG041，不因曲线更顺而优先。",
        "",
        "## 最终保留不超过三个候选",
        "",
        "以下为按用户本轮的简单结构/严格原生风险取舍保留，非重新定义共同排名。若只按共同主样本排序，SF013依然领先；其严格回撤10.17%较深、单日最大1.924分更接近上限，因此不把它当成均衡选择。旧研究与排名保留。",
        "",
        "| 候选 | 保留理由 | 主要代价 |",
        "|---|---|---|",
        "| SG010 | 3项纯线性，防守/压力较均衡；本轮没有新增候选三项共同优于它 | 主年化8.69%、严格年化4.73%，低于收益侧候选；严格有2.12%端点 |",
        "| SG041 | 2基础因子＋1层非对称映射，严格年化4.99%，结构输入最少 | 严格压力3.70%低于SG010，换手高于原SF008 |",
        "| SG043 | 3基础因子＋1层映射，严格收益近似SF013而回撤更浅 | 主年化8.96%少于SF013，压力3.88%低于SG010 |",
        "",
        "本轮新增SH不进入优先候选池。按用户“最后一轮”的要求，停止同历史映射/参数探索，交付这些明确取舍；没有承诺未来收益，也没有将同历史重复搜索作为独立验证。线上仍是原研究观察模型，不因本报告替换。",
        "",
        "## 分数质量和交易诊断",
        "",
        "统一严格原生注册信号期2024-12-31—2026-09-30；中央范围为P95−P05。换手为年化单边成交额，反向为20交易日FIFO反向匹配金额比例。",
        "",
        "| 策略 | 日变≤1分 | 最大单日 | 中央范围 | 端点占比 | 近端点占比 | 最长近端点日 | 换手 | 反向配对 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mid in ("SG010", "SG041", "SG043", "SF013", "SH049", "SH057", "SH048"):
        r = reviews[mid][CASES[2]]
        q, t = r["quality"]["full"], r["trade"]
        text.append(
            f"| {mid} | {pct(q['fraction_le1_lower_bound'])} | {q['max_move']:.3f} | {q['central_range']:.3f} | {pct(q['endpoint_fraction'])} | {pct(q['near_endpoint_fraction'])} | {q['longest_near_endpoint_run']} | {pct(t['annual_one_way_turnover'])} | {pct(t['opposite_matched_20session_fraction'])} |"
        )
    text += [
        "",
        "没有通过增加日内/周频交易来争取收益，也没有把日分数变化等同实际每日交易。多数严格原生仍20次月频调仓，平稳度与成交金额分开记录。",
        "",
        "## 算法和删项证据",
        "",
        "记a为年线反向子分−5、d为指数股息率子分−5、t为期限利差60日变化反向子分−5，沿用已登记映射、对齐、原生价格与限期代理。最终裁剪0—10。",
        "",
        "- SG010 = 5+a+0.75d+0.5t。",
        "- SG041：u=1.25a，分数=5+u×[1+0.25tanh(u/5)]+0.75d。",
        "- SG043：SG041裁剪前加0.25t。",
        "- SH049：用u+0.5×(sqrt(u²+25)−5)替换SG043的价格贡献；根式和旧tanh映射在中性点的二次增益匹配，没有根据收益拟合曲率。",
        "- SH048：用u+0.25u×(2/π)atan(πu/10)替换SG041价格贡献。",
        "- SH057：SG010价格贡献改为5asinh(a/5)，宏观/股息项不变。",
        "单个映射在数学运算上可以有多次乘加，但只对同一贡献或总分作一层函数变换，没有新增基础信息。指数股息率仍不是ETF实际到手分红率。",
        "",
        "10个完整代表已做每个单项、每对、全体联合删除及额外映射删除，不重拟合其余权重；删除后资格失败也保留。映射存在与映射替换有增量是两回事：",
        "",
        "| 模型/映射删除 | 严格年化 | 严格回撤 | 严格压力 | 三样本质量 |",
        "|---|---:|---:|---:|---|",
    ]
    for mid in ("SH049", "SH057", "SH048"):
        cs = reviews[mid]
        for label, subset in (
            (mid, cs),
            (mid + "删额外映射", {c: r["ablations"]["remove_added_mapping"] for c, r in cs.items()}),
        ):
            r = subset[CASES[2]]
            m = r["scenarios"]["lag0_cost0"]["metrics"]
            text.append(
                f"| {label} | {pct(m['cagr'])} | {pct(-m['max_drawdown'])} | {pct(r['scenarios']['lag1_cost0.001']['metrics']['cagr'])} | {quality(subset)} |"
            )
    text += [
        "",
        "SH049/SH048删除映射后的线性版本质量失败，说明需要控制贴边；但旧SG043/SG041的tanh映射已解决这些问题，不能据此把替代映射包装成新增优势。SH057删映射精确回SG010，后者本身合格，新增映射没有必要。",
        "",
        "单项与联合删除示例：SG010删期限利差回SF008，严格收益/回撤/压力退步0.1359/0.2135/0.3679个百分点，主收益恢复0.1844；SG043删期限项回SG041，严格三项有增量、主收益略降。完整所有删除数值、分数质量、主/原生六场景均存JSON，不能将条件差额相加当成独立收益归因。",
        "",
        "## 验证与交付",
        "",
        "1350初筛场景；10个事前代表180主参考场景＋1116删项场景=1296场景批量/逐日对账，最大误差1.03e-15。4父控制旧指标和12条完整净值复现；全体代表有不同起点、同均仓位、3/30、零现金、成本延迟、分数后续收益/风险、末5日敏感度、换手及反向诊断。4针对测试、全部本轮ruff和编译通过；并核对旧报告、源码和业务保护记录，未运行业务全套测试、未重启服务或发布。",
        "",
        "证据：data/local-artifacts/score-research/563020/final-simple-v24。完整三样本六场景指标及约束附件：563020-final-simple-v24-full-evaluation.md。失败池、所有删除、逐年质量、排名及当前曲线完整保留。",
    ]
    (ROOT / "research/score-framework/reports/563020-final-simple-v24.md").write_text("\n".join(text) + "\n")
    full = ["# v24 完整评价", "", "成本为单边；lag1为额外一个月；回撤正数为损失。原生长期未知不充作通过。", ""]
    for mid, cs in reviews.items():
        full += [
            f"## {mid}",
            "",
            json.dumps(pool[mid], ensure_ascii=False),
            "",
            "| 样本/场景 | 年化 | 总收益 | 回撤 | 波动率 | Sharpe | 换手 | 平均仓位 | 场景检查 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for case, r in cs.items():
            for scenario, value in r["scenarios"].items():
                m = value["metrics"]
                status = (
                    "失败"
                    if any(v is False for v in value["checks"].values())
                    else "已知通过/有未知"
                    if any(v is None for v in value["checks"].values())
                    else "通过"
                )
                full.append(
                    f"| {case}/{scenario} | {pct(m['cagr'])} | {pct(m['total_return'])} | {pct(-m['max_drawdown'])} | {pct(m['volatility'])} | {m['sharpe']:.3f} | {pct(m['turnover'])} | {pct(m['average_weight'])} | {status} |"
                )
            full += [
                "",
                f"{case}：共同约束 `{r['checks']}`；邻域 `{r['neighbors']}`；质量 `{r['quality']['status']}`。",
                "",
            ]
    (ROOT / "research/score-framework/reports/563020-final-simple-v24-full-evaluation.md").write_text(
        "\n".join(full) + "\n"
    )
    run.dump(
        OUT / "closeout.json",
        {
            "search_closed": True,
            "no_outcome_driven_extension": True,
            "goal_pass": selected["meet_three_parent_targets"],
            "strict_joint_improvements": dominance,
            "recommended": ["SG010", "SG041", "SG043"],
            "new_SH_promoted_to_shortlist": [],
            "shared_main_ranking_preserved": [r["candidate_id"] for r in ranking],
            "formal_promotion": False,
            "live_model_changed": False,
        },
    )
    print("closeout reports", len(reviews))


if __name__ == "__main__":
    main()

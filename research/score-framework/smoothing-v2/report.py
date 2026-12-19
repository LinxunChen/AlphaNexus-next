"""Evidence-only reports: unchanged metrics, full checks and negative results retained."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
B = ROOT / "data/local-artifacts/score-research/563020/smoothing-v18-final"
REPORTS = ROOT / "research/score-framework/reports"
summary = json.loads((B / "summary.json").read_text())
reg = json.loads((B / "preregistration.json").read_text())
models = {x["id"]: x for x in reg["models"]}
selected = summary["reviewed"]
rows = {mid: json.loads((B / f"{mid}-review.json").read_text()) for mid in selected}
audits = json.loads((B / "native-current-audits.json").read_text())
shared = json.loads((B / "shared-reaudit.json").read_text())
cases = ["capped_proxy_39m", "native_returns_33m", "strict_native_21m"]
labels = ["主样本39月（含封顶代理）", "自身收益33月（预热含代理）", "严格原生21月"]


def P(x):
    return "未验证" if x is None else f"{x * 100:.2f}%"


def N(x):
    return "未验证" if x is None else f"{x:.3f}"


def V(x):
    return "通过" if x is True or x == "passed" else "失败" if x is False or x == "failed" else "未验证"


def table(headers, values):
    return (
        ["|" + "|".join(headers) + "|", "|" + "|".join(["---"] * len(headers)) + "|"]
        + ["|" + "|".join(map(str, v)) + "|" for v in values]
        + [""]
    )


def economics():
    values = []
    base = rows["X0599"]
    m = base[cases[0]]["baseline"]
    s = base[cases[2]]["baseline"]
    pressure = base[cases[2]]["scenarios"]["lag1_cost0.001"]["baseline"]
    values.append(
        [
            "固定75/25",
            P(m["cagr"]),
            P(-m["max_drawdown"]),
            P(s["cagr"]),
            P(-s["max_drawdown"]),
            P(pressure["cagr"]),
            P(s["turnover"]),
            "基线",
        ]
    )
    for mid in ["X0599", "SQ050", "SQ060", "SQ005"]:
        m = rows[mid][cases[0]]["metrics"]
        s = rows[mid][cases[2]]["metrics"]
        pr = rows[mid][cases[2]]["scenarios"]["lag1_cost0.001"]["metrics"]
        values.append(
            [
                mid,
                P(m["cagr"]),
                P(-m["max_drawdown"]),
                P(s["cagr"]),
                P(-s["max_drawdown"]),
                P(pr["cagr"]),
                P(s["turnover"]),
                V(audits[mid]["status"]),
            ]
        )
    return table(
        [
            "策略",
            "主年化",
            "主回撤",
            "严格原生年化",
            "严格原生回撤",
            "原生延迟＋0.10%成本年化",
            "原生年化单边换手",
            "新分数质量",
        ],
        values,
    )


def scoretable():
    return table(
        ["策略", "变化≤1分", "最大跳变", "精确0/10占比", "接近两端占比", "最长接近两端", "P95−P05", "新审计"],
        [
            [
                mid,
                P(audits[mid]["full"]["fraction_le1_lower_bound"]),
                N(audits[mid]["full"]["max_move"]),
                P(audits[mid]["full"]["endpoint_fraction"]),
                P(audits[mid]["full"]["near_endpoint_fraction"]),
                audits[mid]["full"]["longest_near_endpoint_run"],
                N(audits[mid]["full"]["central_range"]),
                V(audits[mid]["status"]),
            ]
            for mid in ["X0599", "SQ050", "SQ060", "SQ005"]
        ],
    )


text = [
    "# X0599平滑、区分度与交易代价｜2026-10-18",
    "",
    "**结论：能明显改善分数，但本轮未找到同时保住X0599收益、回撤和延迟成本的升级版；不改线上。**",
    "",
    "固定61个配方（原版＋60个变体），三个样本共183组、计划1098种执行场景；179组可计算、1074种场景实际完成，4组因首次信号预热不足保留未知，对应24场景未伪造。7个配方的三个样本分数质量均通过，其中按预登记选取3个深入复核；总共7个代表完成完整共同检查、邻域、诊断与删项。相同配方和门槛格式整理后做一次确认回放，不增加唯一搜索次数。",
    "",
    "## 为什么原来的平稳通过还很跳",
    "",
    "纳斯达克原V2是95%／1分，后来V3主动放宽成90%／2分，原文明确它只是宽松筛选。R006当时还出现过约6.7分单次跳变；此前只看通过比例，无法处理尾部大跳和被0／10截断遮住的变化。旧报告还表明：EMA会引入旧状态和滞后；简单压小所有系数可能牺牲收益和分数作用。参见[共同标准与回查](../smoothing-v2/standard.md)。",
    "",
    "## 共同研究标准",
    "",
    "原75%基线、50%—100%仓位映射、月末决策／次日复权开盘、收益风险六项及排序均不变。附加要求：全期与完整年各≥95%日变化≤1分，最大≤2分；精确0／10合计≤5%，接近两端（≤0.5／≥9.5）合计≤20%，最长连续接近两端≤20交易日；全期P95−P05≥4分。逐年跨度仅观察，不逼迫平静年份拉满。缺分不填零、不跨缺口连线。标准是本次用户体验要求，不声称行业最优。",
    "",
    "QQQ R006、QQQM R006、563020 X0599已经按同一新标准复审，三者均有已失败体验项，原始观察和旧资格不改写。QQQ还保留5日历史缺分；QQQM不足完整年，长期资格未验证。详情在独立v2台账。",
    "",
    "## 策略比较",
    "",
    "主样本39月：2023-07-03—2026-09-30；严格原生21月：2025-01-02—2026-09-30。含代理数据仍限上市前18个月，包含全部新增处理的预热，不向前补更早资料。两组不能混称同一段表现。",
    "",
]
text += economics()
text += [
    "所有已深入复核配方的主样本共同经济六项均通过；33月缺完整36月、21月另缺可判定的连续完整年，因此原生长期资格仍为未验证。新分数质量通过不覆盖这些缺口。延迟成本列为额外滞后一月叠加单边0.10%摩擦，基线同场景。",
    "",
    "SQ050在候选中较好保留主收益，但严格原生年化比X0599少约1.39个百分点、回撤深约1.66个百分点，联合压力收益也较低；不是全面升级。SQ060即时分组融合在区分度和换手上更简洁，但原生收益与回撤代价更大。仅加EMA5的联合压力收益更高，却仍长期接近两端，且原始场景收益／回撤退步。",
    "",
    "“保住X0599”按三样本×六场景逐格检查年化不低、回撤不深、换手不增（1e-10容差），只有原X0599自身满足；没有用允许小幅退步的事后容差制造赢家。完整优化目标、指标、约束与所有代表详见[完整评估附件](563020-smoothing-v18-full-evaluation.md)。",
    "",
    "## 肉眼与数值一起看",
    "",
    "下表与图是严格原生2025-01-02—2026-10-16的431日历史重建；多出的10月半月只用于当前曲线复核，不混进冻结21个完整月经济排名。不称为独立留出验证。",
    "",
]
text += scoretable()
text += [
    "SQ005精确触端已是0%，但仍47.10%时间在接近两端区间，连续最长101天。这正说明不能只把“0分少了”当作区分度改善。SQ050与SQ060能通过更严格审计，但经济代价没有消失。",
    "",
    "![严格原生分数对照](../../../data/local-artifacts/score-research/563020/smoothing-v18-final/score-comparison.png)",
    "",
    "## 是否会反复交易",
    "",
    "每日跳分不直接每日交易，主合同每月最多一次定期调仓；但X0599严格原生21月发生20次后续调仓，年化单边换手186.81%，月末目标有7次方向反转，最大月末目标变化50个百分点。月末最后五个交易日的目标范围平均5.95个百分点、最坏28.23个百分点，日期敏感性值得正视。",
    "",
    "只把执行改成已有月度3/30诊断，X0599调仓由20次降到12次，但换手仍184.20%，主要省了小额交易，没解决大额来回切换。SQ060年化换手94.19%，月末五日最大目标范围8.08个百分点；它的交易幅度确实改善，但不能忽略收益和回撤代价。主执行规则未改。",
    "",
    "## 结构与删项",
    "",
    "令各原子分偏离中性5的加权贡献为q，原X0599为clip(5＋Σq,0,10)，7叶子及系数固定。",
    "",
    "- SQ005：对原截断分递推EMA5，当前权重1/3，上一平滑分2/3；首个完整值初始化。不新增信息，贴边未解决。",
    "- SQ050：先以5＋5×tanh((原未截断分−5)/10)柔化，再每交易日最多向该目标移动1分；需保存上日状态。",
    "- SQ060：技术组qT=250日回撤反向＋MA60反向＋60日动量反向；快变组qF=股息率变化＋国债利率变化＋期限利差变化，绝对股债利差为qV。分数为5＋5×tanh((5×tanh(qT/5)＋5×tanh(qF/5)＋qV)/10)。不依赖昨日总分，仍使用原因子既定的历史窗口。",
    "",
    "每个代表都完成7项单独中性化、技术组和快变组联合删除，以及新运算删除；SQ060另补两组分别删除的四格对照（结果后固定登记，仅诊断、不进寻优排名）。SQ050去掉限速恰好回到SQ013，删除所有新操作回到X0599；这些匹配对照能拆清软映射与记忆／限速的代价，不能把联合模型全部效果归于某个新操作。完整数值在附件。",
    "",
    "## 验证与边界",
    "",
    "新研究5项针对性测试覆盖恒定5分不能伪装区分度、缺分分母、所有61个映射的因果前缀与限速边界、软映射对负分仍有区别、短样本完整输入不冒称完整年度。1074组批量与逐日参考核对，最大误差约1.6e-15；原X0599三组完整每日净值复现。追加36组固定删项诊断不计新候选。生产源码、既有原始评分／账户和54份旧研究报告保护通过；本轮未写业务库、未重启服务。",
    "",
    "历史已被多轮搜索，且缺历史PIT与独立未来证据；通过这些历史检查不能认作未来优胜或正式晋升。本轮建议保留线上X0599，保留SQ050／SQ060作为下一轮收益代价的参照，不宣称已经找到平滑且无代价的新模型。",
    "",
    "方法参考：[NIST指数平滑](https://www.itl.nist.gov/div898/handbook/pmc/section4/pmc431.htm)、[pandas因果递推定义](https://pandas.pydata.org/docs/reference/api/pandas.DataFrame.ewm.html)。本轮不靠任何全样本分位重标定或未来数据训练来做漂亮曲线。",
    "",
    f"实验`{summary['experiment_id']}`，证据目录`{B.relative_to(ROOT)}`。原失败、初版、最终确认和代码快照均保留。",
]
full = [
    "# X0599分数质量研究：完整经济、约束与诊断｜2026-10-18",
    "",
    "优化目标不变：同条件75%标的＋25%现金，收益更高、回撤更浅，阶段/完整年度/成本/邻域约束，原排序。新质量合同另行审计。全部百分比使用原JSON完整精度生成；表内仅展示四舍五入。未知不当通过。",
    "",
]
for mid, c in rows.items():
    full += [
        f"## {mid}",
        "",
        f"算法参数：`{json.dumps(models[mid], ensure_ascii=False)}`。7个真实输入叶子；额外非线性运算或时序状态按参数明确，不隐藏复杂度。",
        "",
    ]
    for case, label in zip(cases, labels, strict=True):
        r = c[case]
        m = r["metrics"]
        b = r["baseline"]
        full += [f"### {label}", ""]
        full += table(
            ["方案", "年化", "累计", "回撤", "波动率", "夏普", "年化单边换手", "平均仓位", "较差持有期超额"],
            [
                [
                    mid,
                    P(m["cagr"]),
                    P(m["total_return"]),
                    P(-m["max_drawdown"]),
                    P(m["volatility"]),
                    N(m["sharpe"]),
                    P(m["turnover"]),
                    P(m["average_weight"]),
                    P(m["worst_rolling_excess"]),
                ],
                [
                    "固定75/25",
                    P(b["cagr"]),
                    P(b["total_return"]),
                    P(-b["max_drawdown"]),
                    P(b["volatility"]),
                    N(b["sharpe"]),
                    P(b["turnover"]),
                    P(b["average_weight"]),
                    "—",
                ],
            ],
        )
        full += table(["共同检查", "结果"], [[k, V(v)] for k, v in r["checks"].items()])
        n = r["neighbors"]
        full += [
            f"邻域：{n['passed']}/{n['count']}，未知{n['unknown']}，通过比例{P(n['fraction'])}；原始系数扰动{n['original_coefficient_neighbors']}，变换参数扰动{n['transform_parameter_neighbors']}。共同阈值≥80%。",
            "",
        ]
        full += table(
            [
                "场景",
                "候选年化",
                "基线年化",
                "候选回撤",
                "基线回撤",
                "换手",
                "交易次数不含初始",
                "最坏额外阶段回撤",
                "收益/回撤/阶段/年度",
            ],
            [
                [
                    name,
                    P(v["metrics"]["cagr"]),
                    P(v["baseline"]["cagr"]),
                    P(-v["metrics"]["max_drawdown"]),
                    P(-v["baseline"]["max_drawdown"]),
                    P(v["metrics"]["turnover"]),
                    v["metrics"]["trade_count_ex_initial"],
                    P(v["window_guard"]["worst_extra_drawdown"]),
                    "/".join(V(x) for x in v["checks"].values()),
                ]
                for name, v in r["scenarios"].items()
            ],
        )
        q = r["quantitative_constraints"]
        full += ["完整24/36月窗口，阶段额外回撤≤2个百分点；缺窗口未验证。", ""]
        full += table(
            ["窗口", "数目", "最坏额外回撤", "较差持有期超额"],
            [
                [h, v["count"], P(v["worst_extra_drawdown"]), P(v["bottom_quarter_mean_excess"])]
                for h, v in q["rolling"].items()
            ],
        )
        full += table(
            ["预登记阶段", "候选回撤", "基线回撤", "额外回撤"],
            [
                [
                    v["start"] + "—" + v["end"],
                    P(-v["candidate_drawdown"]),
                    P(-v["baseline_drawdown"]),
                    P(v["extra_drawdown"]),
                ]
                for v in q["stages"]
            ],
        )
        full += table(
            ["完整年", "候选收益", "基线收益", "差额"],
            [[v["year"], P(v["candidate_return"]), P(v["baseline_return"]), P(v["excess"])] for v in q["annual"]],
        )
        qa = r["score_quality_v2"]
        full += [
            f"新质量：{V(qa['status'])}，原v1平稳：{V(r['smoothness']['status'])}。以下每个质量窗口的通过比例、分布与失败项均保留；缺完整年度不自动通过。",
            "",
        ]
        full += table(
            ["窗口", "≤1分比例", "最大变化", "端点占比", "近端点占比", "最长近端点", "中央跨度", "失败项"],
            [
                [
                    name,
                    P(v["fraction_le1_lower_bound"]),
                    N(v["max_move"]),
                    P(v["endpoint_fraction"]),
                    P(v["near_endpoint_fraction"]),
                    v["longest_near_endpoint_run"],
                    N(v["central_range"]),
                    ",".join(k for k, x in v["checks"].items() if x is False) or "无已失败项",
                ]
                for name, v in [("全期", qa["full"]), *qa["annual"].items()]
            ],
        )
        full += table(
            ["父模型保留检查", "年化不低", "回撤不深", "换手不增"],
            [[k, *[V(v[x]) for x in ("return", "drawdown", "turnover")]] for k, v in r["x0599_preservation"].items()],
        )
        d = r["diagnostics"]
        full += table(
            ["诊断", "年化", "回撤", "换手", "相对同规则基线年化"],
            [
                [
                    name,
                    P(v["metrics"]["cagr"]),
                    P(-v["metrics"]["max_drawdown"]),
                    P(v["metrics"]["turnover"]),
                    P(v["metrics"]["cagr"] - v["baseline"]["cagr"]),
                ]
                for name, v in d.items()
                if name in ("monthly_3_30", "zero_cash_interest")
            ],
        )
        avg = d["same_average_weight"]
        full += [
            f"同平均仓位{P(avg['weight'])}事后对照：年化{P(avg['metrics']['cagr'])}，回撤{P(-avg['metrics']['max_drawdown'])}；非新增策略或选参。",
            "",
        ]
        full += table(
            ["单项／联合删项（不重分配系数）", "年化", "回撤", "换手", "年化相对本模型"],
            [
                [
                    k,
                    P(v["metrics"]["cagr"]),
                    P(-v["metrics"]["max_drawdown"]),
                    P(v["metrics"]["turnover"]),
                    P(v["metrics"]["cagr"] - m["cagr"]),
                ]
                for k, v in d["single_and_joint_ablations"].items()
            ],
        )
        full += table(
            ["重建起始月序号", "收益口径", "同起点收益差", "额外回撤"],
            [
                [v["month"], "年化" if v["annualized"] else "累计", P(v["excess_return"]), P(v["extra_drawdown"])]
                for v in d["all_reentries"]
            ],
        )
        full += table(
            ["前瞻月数", "分档", "样本数", "平均年化", "超现金", "亏损比例", "平均回撤"],
            [
                [
                    v["horizon_months"],
                    v["bin"],
                    v["count"],
                    P(v["mean_annualized_return"]),
                    P(v["mean_excess_to_cash"]),
                    P(v["loss_fraction"]),
                    P(-v["mean_holding_drawdown"]) if v["mean_holding_drawdown"] is not None else "未验证",
                ]
                for v in r["score_meaning"]["groups"]
            ],
        )
        full += [
            f"月末日期敏感性与目标反转：`{json.dumps(r['trade_diagnostics'])}`。历史知识时间／独立证据未验证，正式晋升否。",
            "",
        ]
extra = json.loads((B / "group-deletion-diagnostics.json").read_text())
full += [
    "## 结果后固定登记：SQ060两组分别删除补充诊断",
    "",
    "补足技术组与快变组四格单项／联合删除；不进入候选排名，未更改本轮选择。两种派生对照×三样本×六场景共36项，联合删除和删除全部新操作在SQ060完整复核内已有。",
    "",
]
for mid, caseset in extra.items():
    for case, scene in caseset.items():
        full += table(
            [mid + " / " + case, "年化", "回撤", "换手"],
            [
                [name, P(v["metrics"]["cagr"]), P(-v["metrics"]["max_drawdown"]), P(v["metrics"]["turnover"])]
                for name, v in scene.items()
            ],
        )
for p, v in [(REPORTS / "563020-smoothing-v18.md", text), (REPORTS / "563020-smoothing-v18-full-evaluation.md", full)]:
    with p.open("x") as f:
        f.write("\n".join(v) + "\n")
report = {
    "summary": summary,
    "reports": {
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in [REPORTS / "563020-smoothing-v18.md", REPORTS / "563020-smoothing-v18-full-evaluation.md"]
    },
    "score_quality_contract": reg["files"]["research/contracts/score-quality-v2.json"],
    "full_evidence_directory": str(B.relative_to(ROOT)),
    "old_evidence_unchanged": True,
    "formal_promotion": False,
    "online_changed": False,
}
with (REPORTS / "563020-smoothing-v18.json").open("x") as f:
    json.dump(report, f, ensure_ascii=False, indent=2)
registry = {
    "standard_id": "asset-score-quality-v2-research",
    "economic_standard_unchanged": "asset-score-evaluation-v1",
    "contract_sha256": reg["files"]["research/contracts/score-quality-v2.json"],
    "auditor_sha256": reg["files"]["research/score-framework/common/score_quality.py"],
    "assets": [],
    "updates_live_admission_or_accounts": False,
}
for asset, qa in shared.items():
    registry["assets"].append(
        {
            "asset_model": asset,
            "new_score_quality_status": qa["status"],
            "input_complete": qa["input_complete"],
            "complete_years": list(qa["annual"]),
            "evidence": str((B / "shared-reaudit.json").relative_to(ROOT)),
            "evidence_sha256": hashlib.sha256((B / "shared-reaudit.json").read_bytes()).hexdigest(),
            "live_replaced": False,
            "historical_pit": "unverified",
            "economic_v1_conclusion_not_rewritten": True,
        }
    )
with (ROOT / "research/score-framework/quality-registry-v2.json").open("x") as f:
    json.dump(registry, f, ensure_ascii=False, indent=2)
print(json.dumps(report["summary"], ensure_ascii=False))

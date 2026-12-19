# ruff: noqa: E402
"""Immutable-input report: no new candidates, fitting or ranking changes."""

import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import gzip
import json
import sqlite3

import models
import run

B, R = run.OUT, run.ROOT
assert json.loads((B / "status.json").read_text())["status"] == "complete"
reg = json.loads((B / "preregistration.json").read_text())
selection = json.loads((B / "selection.json").read_text())
ids = selection["selected"]
screen = json.load(gzip.open(B / "screen.json.gz", "rt"))
reviews = {mid: json.loads((B / f"{mid}-review.json").read_text()) for mid in ids}
# Current observation snapshot is immutable; these curves never extend the economic sample.
with sqlite3.connect(
    f"file:{R / 'data/local-artifacts/x0599-remediation-v2/563020-observation.sqlite.before'}?mode=ro", uri=True
) as c:
    rec = json.loads(c.execute("select payload from score_records order by rowid desc limit 1").fetchone()[0])
    snap = json.loads(
        c.execute("select payload from score_snapshots where id=?", (rec["input_snapshot_id"],)).fetchone()[0]
    )
from investment_assistant.x0599_model import frames

f = frames(snap)
curves = {}
audits = {}
for mid in ids:
    m = next(x for x in models.pool() if x["id"] == mid)
    s = models.path(f, m).loc["2025-01-02":"2026-10-16"]
    s.index = s.index.strftime("%Y-%m-%d")
    curves[mid] = s.to_dict()
    audits[mid] = run.audit(s, "CN")
run.dump(B / "current-curves.json", curves)
run.dump(B / "current-quality.json", audits)
comparisons = {}
for mid, cases in screen.items():
    if any("metrics" not in c for c in cases.values()):
        continue
    full = all(
        c["scenarios"][name]["metrics"][k] >= screen["X0599"][case]["scenarios"][name]["metrics"][k] - 1e-10
        for case, c in cases.items()
        for name in c["scenarios"]
        for k in ("cagr", "max_drawdown")
    ) and all(
        c["scenarios"][name]["metrics"]["turnover"]
        <= screen["X0599"][case]["scenarios"][name]["metrics"]["turnover"] + 1e-10
        for case, c in cases.items()
        for name in c["scenarios"]
    )
    goal = (
        all(
            cases[case]["metrics"]["cagr"] >= screen["SR008"][case]["metrics"]["cagr"] - 1e-10
            and cases[case]["metrics"]["max_drawdown"] >= screen["SR024"][case]["metrics"]["max_drawdown"] - 1e-10
            for case in (run.CASES[0], run.CASES[2])
        )
        and cases[run.CASES[2]]["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"]
        >= screen["X0599"][run.CASES[2]]["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"] - 1e-10
    )
    comparisons[mid] = {
        "quality_all_three": mid in selection["quality_pass"],
        "preserve_X_all_scenes": full,
        "combined_parent_goal": goal,
    }
run.dump(B / "parent-comparisons.json", comparisons)


def pct(v):
    return f"{100 * v:.2f}%"


lines = [
    "# 563020融合、总分保序映射与T0619复审 v20",
    "",
    "2026-10-18。只研究，线上X0599及既有账户/观察/历史证据未改。",
    "",
    "结论：17个融合结构、18个总分单调映射及5个旧模型对照，共40配方。14个新融合通过三样本新分数质量初筛；总分映射无一同时通过三样本质量。按事前规则完整复核9代表。没有兼得SR008收益、SR024防守及X0599延迟成本收益的合格升级。新结构无新信息因子，不把增加运算当成真实信息增量。",
    "",
    "主样本2023-07—2026-09共39月，自身收益含代理预热33月，严格原生2025-01—2026-09共21月。中证红利补齐含所有预热最多18个月，原冻结输入未扩展。原生24/36月/连续完整年不足继续未知；同历史多轮选择、PIT及独立样本资格仍未验证。经济v1与质量v2不放松。",
    "",
    "## 月频经济对照",
    "",
    "|策略|叶子|主年化/回撤|严格原生年化/回撤|严格原生一月延迟+0.10%成本年化|严格原生年化换手|20交易日反向配对率|主经济/三样本质量|",
    "|---|---:|---:|---:|---:|---:|---:|---|",
]
for mid in ids:
    a = reviews[mid][run.CASES[0]]
    n = reviews[mid][run.CASES[2]]
    m = a["metrics"]
    nm = n["metrics"]
    lines.append(
        f"|{mid}|{a['active_expression_count']}|{pct(m['cagr'])}/{pct(-m['max_drawdown'])}|{pct(nm['cagr'])}/{pct(-nm['max_drawdown'])}|{pct(n['scenarios']['lag1_cost0.001']['metrics']['cagr'])}|{pct(nm['turnover'])}|{pct(n['trade']['opposite_matched_20session_fraction'])}|{'通过' if all(v is True for v in a['checks'].values()) else '未全部通过'}/{'通过' if mid in selection['quality_pass'] else '失败'}|"
    )
base = reviews["X0599"][run.CASES[2]]["scenarios"]["lag0_cost0"]["baseline"]
mb = reviews["X0599"][run.CASES[0]]["scenarios"]["lag0_cost0"]["baseline"]
sb = reviews["X0599"][run.CASES[2]]["scenarios"]["lag1_cost0.001"]["baseline"]
lines += [
    f"|固定75%|—|{pct(mb['cagr'])}/{pct(-mb['max_drawdown'])}|{pct(base['cagr'])}/{pct(-base['max_drawdown'])}|{pct(sb['cagr'])}|{pct(base['turnover'])}|—|对照|",
    "",
    "经济通过仅完整主样本历史资格；原生长期不足未知，不能称全部验证。反向配对率沿用v19：20交易日内FIFO配对相反方向标准化成交金额，乘2后除非首次总成交金额，每单位只配对一次；是反复操作量而非损失率。年化换手不是交易次数。完整附件另列实际次数、最大单笔与年化反向配对金额。",
    "",
    "## 结构与删项",
    "",
    "HY016以技术组原始中心贡献T形成平滑门控g=(1+tanh(T/5))/2，输出g×SR008+(1−g)×SR024；只依赖当日已可见因子，无状态、无拟合门槛。HY008先把技术单叶贡献限幅，再做方向×RMS融合；HY007用SR024技术组和SR008快变组交叉组合。另有固定混合、几何/调和融合、连续防守融合及相反次序嵌套。只比较三种混合系数作为控制，不把全轮变成微调。",
    "",
    "删除保留原系数且不重分配：每叶单项、技术/快变组分别及联合；新结构A/B分别移除时用对应另一父路径替代，共同移除回到SQ060；适用时移除最后软映射。联合删除是明确定义的对照，不声称非线性结构存在唯一可加归因。",
    "",
    "|结构/删项|严格原生年化|回撤|延迟高成本年化|严格原生分数质量|",
    "|---|---:|---:|---:|---|",
]
for mid in [x for x in ids if x.startswith("HY")]:
    r = reviews[mid][run.CASES[2]]
    for name in ("remove_A", "remove_B", "remove_A_and_B", "drop_technical", "drop_fast", "drop_technical_and_fast"):
        sc = r["ablations"][name]
        m = sc["lag0_cost0"]["metrics"]
        q = r["ablation_quality"][name]["status"]
        lines.append(
            f"|{mid}/{name}|{pct(m['cagr'])}|{pct(-m['max_drawdown'])}|{pct(sc['lag1_cost0.001']['metrics']['cagr'])}|{q}|"
        )
lines += [
    "",
    "## 总分映射能否保序且平滑",
    "",
    "不是所有旧探索都在因子维度。已有整分数EMA/限速、原始总分tanh、分组/单叶处理。本轮专门比较原始R=5+Σw(s−5)和截断S=clip(R,0,10)，分别接tanh、arctan、rational严格递增函数，3个事前尺度，共18组；不使用全样本拟合分位，不作事后调形。每个映射验证无排序反转、等输入仍等输出、不同输入严格保序。",
    "",
    "固定递增变换只能压缩数值差，不识别哪次日变化是噪声。若输入是最终0分，所有原来0分仍然并列，变成1分也未恢复这些日期的区分。若输入是截断前R，可以重新区分不同负数，保留R的次序及原S非并列的高低关系，但拆开了原S的并列。因此必须明确保留的是哪一层排序。",
    "",
    "**现有样本的严格限制（不是18次搜索失败的泛化推断）：**主样本和33月样本含2024-10-08→10-09的0→8.4415，以及2024-01-19→01-22的6.3272→10。若同一个严格递增f让所有日变化≤2，则f(8.4415)−f(0)≤2且f(10)−f(6.3272)≤2。两区间重叠，所以f(10)−f(0)≤4−[f(8.4415)−f(6.3272)]<4。中央90%范围更不可能≥4。故对已截断S的固定严格保序映射，当前完整样本下两硬门槛数学上冲突。若允许把中间区间压成同分，则改变了严格次序；若用EMA、随时间变化的映射，则不再属于同一个固定保序函数。该两区间证据不证明严格原生单段或原始R映射同样不可能。",
    "",
    "保序不等于保经济效果：共同仓位仍50%+5%×新分数；映射分值就改变仓位。用逆映射还原原仓位虽能保原交易，却不能解决原交易幅度。",
    "",
    "MP012=5+5×tanh((R−5)/15)，直接映射原始总分，不处理单因子。严格原生段可过新质量，但主样本最大跳分3.021>2，故整体失败。该结果只否定本有限池的全样本通过，不证明所有原始总分的单调映射都不可能。",
    "",
    "## T0619复算与当前431日分数",
    "",
    "T0619=clip[5+3×(250日回撤反向子分−5)+0.5×(股息率60日变化子分−5)+1×(MA60反向子分−5)+2.25×(绝对股债利差子分−5),0,10]。四叶子原系数复算，经济指标与原冻结研究一致。因子少不保证平滑，敏感度合计6.75，且仍硬截断，放大/贴边问题保留。",
    "",
    "以下2025-01-02—2026-10-16共431日，全部严格原生；新日期只画曲线不延长经济排序样本。",
    "",
    "|策略|日变化≤1|最大日变化|0分占比|近端点占比|最长近端点|P95−P05|新质量|",
    "|---|---:|---:|---:|---:|---:|---:|---|",
]
for mid in ids:
    a = audits[mid]["full"]
    lines.append(
        f"|{mid}|{pct(a['fraction_le1_lower_bound'])}|{a['max_move']:.3f}|{pct(a['zero_fraction'])}|{pct(a['near_endpoint_fraction'])}|{a['longest_near_endpoint_run']}|{a['central_range']:.3f}|{audits[mid]['status']}|"
    )
lines += [
    "",
    "![分数曲线](../../../data/local-artifacts/score-research/563020/fusion-v20/score-comparison.png)",
    "",
    "## 验证",
    "",
    "冻结40配方×3样本×6场景=720组，完整复核9代表，批量/逐日逐格验证；单项与联合删除另独立对账。T0619与X0599三条完整每日净值复现。五个针对测试覆盖因果前缀、有效范围、缺因子传播、严格单调与并列、T原公式及删除定义。输入、代码、合同、选择规则均绑定preregistration。业务源码/旧记录/旧报告保护另有证据；未修改线上，也未把研究测试说成业务全套测试。",
    "",
    "权威证据：data/local-artifacts/score-research/563020/fusion-v20；完整指标与约束、全部年度/阶段、诊断/删项及排名见同名full-evaluation附件与JSON。",
]
rp = R / "research/score-framework/reports/563020-fusion-v20.md"
rp.write_text("\n".join(lines) + "\n")
full = ["# 563020融合v20完整评估", "", "未知与失败保留；原生长期和独立资格不足不以主样本通过替代。", ""]
for mid in ids:
    full += [f"## {mid}", ""]
    for case, r in reviews[mid].items():
        full += [
            f"### {case}",
            "",
            "|场景|年化|总收益|回撤|波动|夏普|年化换手|平均仓位|费用/初始资金|约束|",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for name, sc in r["scenarios"].items():
            m = sc["metrics"]
            full.append(
                f"|{name}|{pct(m['cagr'])}|{pct(m['total_return'])}|{pct(-m['max_drawdown'])}|{pct(m['volatility'])}|{m['sharpe']:.4f}|{pct(m['turnover'])}|{pct(m['average_weight'])}|{pct(m['cost_paid'])}|{json.dumps(sc['checks'], ensure_ascii=False)}|"
            )
        for name in ("neighbors", "quality", "trade", "quantitative_constraints", "score_meaning", "diagnostics"):
            full += ["", f"#### {name}", "", "```json", json.dumps(r[name], ensure_ascii=False, indent=2), "```"]
        full += ["", "#### 单项/联合删除", "", "|删除|场景|年化|回撤|换手|质量|", "|---|---|---:|---:|---:|---|"]
        for name, scenes in r["ablations"].items():
            if scenes.get("status") == "missing":
                full.append(f"|{name}|缺输入|未知|未知|未知|未知|")
                continue
            for scene, sc in scenes.items():
                m = sc["metrics"]
                full.append(
                    f"|{name}|{scene}|{pct(m['cagr'])}|{pct(-m['max_drawdown'])}|{pct(m['turnover'])}|{r['ablation_quality'][name]['status']}|"
                )
fp = R / "research/score-framework/reports/563020-fusion-v20-full-evaluation.md"
fp.write_text("\n".join(full) + "\n")
run.dump(
    B / "report-summary.json",
    {"selected": ids, "comparisons": comparisons, "reports": {str(p.relative_to(R)): run.sha(p) for p in (rp, fp)}},
)
print("reports generated", ids)

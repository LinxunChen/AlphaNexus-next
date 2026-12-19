# ruff: noqa: E402
"""Evidence-only reporting and post-selection quality diagnostics; never searches."""

import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import gzip
import json
import sqlite3

import models
import run

B, R = run.OUT, run.ROOT
sel = json.loads((B / "selection.json").read_text())
ids = sel["selected"]
screen = json.load(gzip.open(B / "screen.json.gz", "rt"))
reviews = {mid: json.loads((B / f"{mid}-review.json").read_text()) for mid in ids}
weekly = json.loads((B / "weekly.json").read_text())
_, data = run.read_frozen(run.SOURCE)
# Quality of prespecified deletions: diagnostics only, not additional candidates.
audit_drop = {}
for mid in ids:
    if not (mid.startswith("SR") or mid == "SQ060"):
        continue
    m = next(x for x in models.pool() if x["id"] == mid)
    audit_drop[mid] = {}
    for case, (inputs, frame) in data.items():
        groups = {
            "technical": tuple(k for k in models.COEFFICIENTS if models.old.technical(k)),
            "fast": tuple(k for k in models.COEFFICIENTS if models.old.fast(k)),
        }
        drops = (
            {k: (k,) for k in models.COEFFICIENTS}
            | groups
            | {"technical_and_fast": groups["technical"] + groups["fast"]}
        )
        paths = {
            "drop_" + name: models.path(frame, m, {k: v for k, v in models.COEFFICIENTS.items() if k not in keys})
            for name, keys in drops.items()
        }
        paths.update({name: models.path(frame, am) for name, am in models.deletions(m).items()})
        audit_drop[mid][case] = {name: run.audit(run.scope(v, inputs), "CN") for name, v in paths.items()}
run.dump(B / "ablation-quality.json", audit_drop)
# Current 431-day frozen reconstruction is a score-only diagnostic, never an economic holdout.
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
    v = models.path(f, m).loc["2025-01-02":"2026-10-16"]
    v.index = v.index.strftime("%Y-%m-%d")
    curves[mid] = v.to_dict()
    audits[mid] = run.audit(v, "CN")
run.dump(B / "current-curves.json", curves)
run.dump(B / "current-quality.json", audits)
# No new cutoff: original preregistered parent comparisons.
comparisons = {}
for mid, cases in screen.items():
    if any("metrics" not in c for c in cases.values()):
        continue
    preserved = all(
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
    focus = (
        all(
            cases[case]["metrics"][k] > screen["SQ060"][case]["metrics"][k]
            for case in (run.CASES[0], run.CASES[2])
            for k in ("cagr", "max_drawdown")
        )
        and cases[run.CASES[2]]["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"]
        >= screen["X0599"][run.CASES[2]]["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"] - 1e-10
    )
    comparisons[mid] = {
        "quality_all_three": mid in sel["quality_pass"],
        "preserve_X0599_all_cases_all_scenes": preserved,
        "improve_SQ060_main_native_return_DD_and_preserve_X_strict_stress": focus,
    }
run.dump(B / "parent-comparisons.json", comparisons)


def pct(x):
    return f"{x * 100:.2f}%"


lines = [
    "# 563020结构响应与周频对照 v19",
    "",
    "2026-10-18。仅研究，线上X0599及历史观察/账户未改。",
    "",
    "结论：28个新结构加3个原对照，7个新结构通过三样本分数质量初筛；按事前规则选SR008、SR024及3个原模型完整复核。未发现满足本轮复合目标的替代版。SR008收回部分收益和延迟成本收益，但严格原生回撤更深；SR024轻微改善原始收益/回撤，但延迟成本收益变差。",
    "",
    "共同经济v1与分数质量v2均未放松，月频仍为主执行/排名。冻结主样本39个月（2023-07—2026-09）、自身收益含代理预热33个月、严格原生21个月（2025-01—2026-09）。代理含全部预热最多18个月。原生24/36个月及连续完整年不足如实未知；同历史反复搜索、PIT与独立样本资格未解决。最新431日仅画分数，不增加经济验证期。",
    "",
    "## 月频效果（策略为行）",
    "",
    "|策略|主年化|主回撤|严格原生年化|严格原生回撤|严格原生延迟1月＋0.10%成本年化|严格原生年化换手|主经济约束|三样本分数质量|",
    "|---|---:|---:|---:|---:|---:|---:|---|---|",
]
for mid in ids:
    r = reviews[mid]
    a = r[run.CASES[0]]
    n = r[run.CASES[2]]
    m = a["metrics"]
    nm = n["metrics"]
    lines.append(
        f"|{mid}|{pct(m['cagr'])}|{pct(-m['max_drawdown'])}|{pct(nm['cagr'])}|{pct(-nm['max_drawdown'])}|{pct(n['scenarios']['lag1_cost0.001']['metrics']['cagr'])}|{pct(nm['turnover'])}|{'通过' if all(a['checks'].values()) else '未全通过'}|{'通过' if mid in sel['quality_pass'] else '失败'}|"
    )
base = reviews["X0599"][run.CASES[2]]["scenarios"]["lag0_cost0"]["baseline"]
mainbase = reviews["X0599"][run.CASES[0]]["scenarios"]["lag0_cost0"]["baseline"]
stressbase = reviews["X0599"][run.CASES[2]]["scenarios"]["lag1_cost0.001"]["baseline"]
lines.append(
    f"|固定75%对照|{pct(mainbase['cagr'])}|{pct(-mainbase['max_drawdown'])}|{pct(base['cagr'])}|{pct(-base['max_drawdown'])}|{pct(stressbase['cagr'])}|{pct(base['turnover'])}|对照|不适用|"
)
lines += [
    "",
    "约束通过只指完整主样本已完成的历史检查。33月/21月原生样本尚不能取得完整长期资格；已可计算的经济压力检查没有已知失败。5个代表的共同经济排序见ranking.json，不能称31个候选全部完成复核。",
    "",
    "有两个初筛配方达到重点经济比较目标但被质量门槛淘汰：SR007严格原生年化6.11%、回撤9.38%、延迟高成本4.99%，但主样本≤1分比例仅92.03%、最大跳变2.79分；SR010对应6.54%／8.60%／4.74%，主样本≤1分仅84.56%、最大5.05分。未进入完整复核，也不以放松标准将其列为合格候选。",
    "",
    "## 结构及删项",
    "",
    "SR008：保持七系数，每一项技术/快变因子的中心贡献q先变成2.5×tanh(q/2.5)，再相加；绝对股债利差保持原贡献，最终5+5×tanh(总中心贡献/7.5)。区别于SQ060先相加再限幅，避免同组一个强信号压倒其余信号，但也削弱部分防守响应。没有新增信息因子。",
    "",
    "SR024：技术组用连续的方向一致性×均方根强度融合：T=技术加权贡献和，RMS=三项贡献的均方根；先得3×tanh(T/5)×RMS，再按5×tanh(·/5)限幅。快变组及最终输出沿用SQ060。方向项连续，未用不连续sign函数。固定叶子系数未调。",
    "",
    "单项删除7叶子；技术/快变组分别与联合删除；结构与输出分别与联合移除；三样本六场景全部留证。删除后没有重新归一化剩余权重。下表仅显示严格原生段的操作删项，其余见完整评估。",
    "",
    "|策略/删项|年化|回撤|延迟高成本年化|分数质量|",
    "|---|---:|---:|---:|---|",
]
for mid in ("SR008", "SR024"):
    for name in (
        "remove_structure",
        "remove_output",
        "remove_both",
        "drop_technical",
        "drop_fast",
        "drop_technical_and_fast",
    ):
        a = reviews[mid][run.CASES[2]]["ablations"][name]
        q = audit_drop[mid][run.CASES[2]][name]
        m = a["lag0_cost0"]["metrics"]
        lines.append(
            f"|{mid}/{name}|{pct(m['cagr'])}|{pct(-m['max_drawdown'])}|{pct(a['lag1_cost0.001']['metrics']['cagr'])}|{q['status']}|"
        )
lines += [
    "",
    "删项没有证明任何新结构具有全面增量：SR008结构本身改善压力收益却损失原始收益与防守；SR024结构小幅改善原始表现却伤害压力收益。去掉最终软映射可抬高收益，但必须接受分数质量审计，不能把删除后的高收益当成合格替代方案。",
    "",
    "## 每周执行对照",
    "",
    "固定上述候选；每周最后一个本地交易日决策、下一个交易日复权开盘执行；共同首次建仓日保持一致，其后按周。全部同频固定75%基线、同成本，另保留一个月日历延迟和一周延迟。月/周“一月滞后”的取样日不同：月频取前一月末，周频取决策日减一个月之前最后可见分数；不将周频1周延迟与月频1月延迟混比。24/36月、阶段与年度检查使用原始日历月网格。这里只是执行诊断，无周频邻域或正式晋升，不改变经济合同。",
    "",
    "|策略|频率|严格原生年化|回撤|一月延迟＋0.10%成本年化|年化换手|实际调仓次数|20交易日反向配对率|",
    "|---|---|---:|---:|---:|---:|---:|---:|",
]
for mid in ids:
    for freq in ("月", "周"):
        if freq == "月":
            r = reviews[mid][run.CASES[2]]
            m = r["metrics"]
            st = r["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"]
            t = r["trade"]
        else:
            r = weekly[mid][run.CASES[2]]["scenarios"]
            m = r["none_cost0"]["metrics"]
            st = r["calendar_month_cost0.001"]["metrics"]["cagr"]
            t = r["none_cost0"]["trade"]
        lines.append(
            f"|{mid}|{freq}|{pct(m['cagr'])}|{pct(-m['max_drawdown'])}|{pct(st)}|{pct(m['turnover'])}|{t['actual_trade_count_ex_entry']}|{pct(t['opposite_matched_20session_fraction'])}|"
        )
lines += [
    "",
    "周频不改变每日分数，五个代表在严格原生段均增加换手、降低原始收益并加深回撤。没有证据支持把周频当平滑修复。周频重新寻优有可能选到别的结构，但那是新的共同执行版本研究，不能由本对照断言不可能或已经验证。",
    "",
    "## 量化标准结论",
    "",
    "保留分数质量v2；交易质量报告实际年化单边换手、成交次数、最大成交比例、20交易日相反方向成交配对率和成本侵蚀。不给换手新增事后通过线。风险/收益/成本与平滑度均量化，但阈值表达事前偏好，不存在已证明的行业最优数字。详见structure-v3/quantitative-standard-review.md。",
    "",
    "## 当前严格原生分数（2025-01-02—2026-10-16，431日）",
    "",
    "|策略|日变化≤1分|最大日变化|近端点占比|中央90%跨度|质量|",
    "|---|---:|---:|---:|---:|---|",
]
for mid in ids:
    q = audits[mid]
    a = q["full"]
    lines.append(
        f"|{mid}|{pct(a['fraction_le1_lower_bound'])}|{a['max_move']:.3f}|{pct(a['near_endpoint_fraction'])}|{a['central_range']:.3f}|{q['status']}|"
    )
lines += [
    "",
    "![当前严格原生曲线](../../../data/local-artifacts/score-research/563020/structure-v19/score-comparison.png)",
    "",
    "## 验证与证据",
    "",
    "31配方×3样本×6场景=558组，独立批量/逐日逐格复核；5代表×3样本×9周频场景=135组；720组删除场景独立复核。5个针对测试覆盖因果前缀、周末节假日、次日执行、月延迟区别、实际换手口径。没有改业务源码，没有运行业务全套测试。完整输入/代码/经济合同/质量合同/候选池哈希在preregistration.json，保护证明在preservation-and-ablation-verification.json。",
    "",
    "证据目录：data/local-artifacts/score-research/563020/structure-v19。完整指标（收益、回撤、波动、夏普、换手、仓位、成本、阶段/年度/滚动窗口、全部删项和压力场景）见同名full-evaluation附件和JSON。",
]
report = R / "research/score-framework/reports/563020-structure-v19.md"
report.write_text("\n".join(lines) + "\n")
full = ["# 563020结构研究v19完整评估", "", "所有百分比按完整精度数据四舍五入；未知原样保留。证据JSON为权威。", ""]
for mid in ids:
    full += [f"## {mid}", ""]
    for case, r in reviews[mid].items():
        full += [
            f"### {case}",
            "",
            "|场景|年化|总收益|回撤|波动|夏普|年化换手|平均仓位|累计费用/初始资金|检查|",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for name, sc in r["scenarios"].items():
            m = sc["metrics"]
            full.append(
                f"|{name}|{pct(m['cagr'])}|{pct(m['total_return'])}|{pct(-m['max_drawdown'])}|{pct(m['volatility'])}|{m['sharpe']:.4f}|{pct(m['turnover'])}|{pct(m['average_weight'])}|{pct(m['cost_paid'])}|{json.dumps(sc['checks'], ensure_ascii=False)}|"
            )
        for name in ("neighbors", "quality", "trade", "quantitative_constraints", "score_meaning", "diagnostics"):
            full += ["", f"#### {name}", "", "```json", json.dumps(r[name], ensure_ascii=False, indent=2), "```"]
        full += [
            "",
            "#### 全部单项/联合删除",
            "",
            "|删除|场景|年化|回撤|换手|分数质量|",
            "|---|---|---:|---:|---:|---|",
        ]
        for name, scenes in r["ablations"].items():
            for scene, sc in scenes.items():
                m = sc["metrics"]
                q = audit_drop[mid][case][name]["status"]
                full.append(f"|{name}|{scene}|{pct(m['cagr'])}|{pct(-m['max_drawdown'])}|{pct(m['turnover'])}|{q}|")
full += [
    "",
    "## 周频完整诊断（不属于月频资格）",
    "",
    "```json",
    json.dumps(weekly, ensure_ascii=False, indent=2),
    "```",
]
(R / "research/score-framework/reports/563020-structure-v19-full-evaluation.md").write_text("\n".join(full) + "\n")
run.dump(
    B / "report-summary.json",
    {
        "selected": ids,
        "quality_pass": sel["quality_pass"],
        "comparisons": comparisons,
        "reports": {
            str(p.relative_to(R)): run.sha(p)
            for p in (report, R / "research/score-framework/reports/563020-structure-v19-full-evaluation.md")
        },
    },
)
print("reports generated; selected=", ids)

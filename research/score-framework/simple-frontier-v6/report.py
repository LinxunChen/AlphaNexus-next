"""Render existing frozen evidence; no search or simulation."""

import gzip
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-frontier-v22"


def load(path):
    return json.loads(path.read_text())


def percent(value):
    return f"{value * 100:.2f}%"


def quality(row):
    flags = [c["quality"]["status"] for c in row.values()]
    return "通过" if all(v == "passed" for v in flags) else "失败" if "failed" in flags else "未验证"


def economic_flags(row):
    if "checks" not in row:
        return "未完成邻域资格"
    flags = list(row["checks"].values())
    return (
        "失败" if any(v is False for v in flags) else "已知通过/长期未知" if any(v is None for v in flags) else "通过"
    )


def main():
    cases = ["capped_proxy_39m", "native_returns_33m", "strict_native_21m"]
    selection = load(OUT / "selection.json")
    pool = {m["id"]: m for m in load(OUT / "candidate-pool.json")}
    extras = json.load(gzip.open(OUT / "extra-information-ablations.json.gz", "rt"))
    extra_diag = load(OUT / "extra-information-diagnostics.json")
    qualified = json.load(gzip.open(OUT / "qualified-reviews.json.gz", "rt"))
    rows = {mid: load(OUT / f"{mid}-review.json") for mid in selection["selected"]}
    for mid, cs in extras.items():
        for case, row in cs.items():
            row["metrics"] = row["scenarios"]["lag0_cost0"]["metrics"]
            row["diagnostics"] = extra_diag[mid][case]
            if mid in qualified:
                row["checks"] = qualified[mid][case]["checks"]
                row["neighbors"] = qualified[mid][case]["neighbors"]
        rows[mid] = cs
    labels = {
        "F055": "年线1＋股息0.5",
        "F067": "年线1＋股息0.5＋利差0.5",
        "SF008": "年线1＋股息0.75",
        "SF013": "年线1.25＋股息0.5＋利差0.5",
        "SF036": "年线1＋股息0.5＋期限利差变化反向0.5",
        "SF062": "F067＋股息/利差交互",
        "SF022": "120日收益反向＋股息/利差",
    }
    summary = [
        "# 563020 简单结构探索 v22",
        "",
        "结论：没有找到同时达到F067严格原生收益/压力收益、F055回撤且质量合格的全面升级。SF013仅把F067年线系数1提高到1.25，联合改善三项但幅度有限；SF008保持两项，是F055的温和改善；新增期限利差变化的SF036对F055有严格原生三项增量，但损失主样本收益。没有盲目继续堆因子，也没有改线上。",
        "",
        "## 冻结方案、边界与验收",
        "",
        "事前固定68配方（2父模型＋66候选）：16局部线性对照、12价格替换、8单项新信息、12限制价格贡献、8双价格/单估值、4价格估值交互、2估值交互、4单次总分软映射。所有候选最多3个基础表达，无EMA、动态状态机或拟合分位阈值。新增信息8项子研究在筛选后以固定全体补充完整删项及诊断，不改变事前主选择名单，也不新增候选；补充源码另行登记。",
        "经济仍为共同v1（月末决策、次日开盘、50%—100%映射、固定75%对照），质量仍为共同v2：至少95%日变≤1、最大≤2、端点≤5%、近端≤20%、连续近端≤20交易日、全期P95−P05≥4，另审完整年度。邻域仍为共同5%总系数转移、≥80%通过，沿用96表达输入并额外扰动映射参数±20%。失败、缺失留存，不缩小邻域。",
        "输入复用已冻结v17，经济截至2026-09-30，不重新下载或延长回测。主39个月2023-07—2026-09、原生收益33个月2024-01—2026-09、严格原生21个月2025-01—2026-09。中证红利含全部预热最多18个月，严格原生不使用代理；早期69个月旁证未使用。原生36月、严格24/36月、完整年度等不足保留未知；PIT与独立样本资格不因这轮改善而完成。",
        f"68×3×6=1224个经济初筛场景，40个三样本质量通过，36个同时通过六场景收益/回撤初筛；事前规则复核父模型与4代表：{selection['selected']}。联合改善F067严格收益/回撤/压力者仅{selection['joint_improve_F067']}；同时达到F055防守者{selection['also_defend_F055']}。其余结构尝试完整保留，没有只报赢家。SF036在固定全部8个新增信息子研究中完整复核，不冒充主名单事前选中。",
        "",
        "## 经济结果",
        "",
        "回撤为正数损失；压力=额外延迟一个月＋单边成本0.1%，不是延迟一天。主经济约束是共同6项；原生长期不足写明未知。",
        "",
        "| 策略 | 简单结构 | 主年化 | 主回撤 | 严格年化 | 严格回撤 | 严格压力年化 | 主约束 | 三样本质量 |",
        "|---|---|---:|---:|---:|---:|---:|---|---|",
    ]
    baseline = rows["F055"]
    bm = baseline[cases[0]]["scenarios"]["lag0_cost0"]["baseline"]
    bn = baseline[cases[2]]["scenarios"]["lag0_cost0"]["baseline"]
    bs = baseline[cases[2]]["scenarios"]["lag1_cost0.001"]["baseline"]
    summary.append(
        f"| 固定75% | 基准 | {percent(bm['cagr'])} | {percent(-bm['max_drawdown'])} | {percent(bn['cagr'])} | {percent(-bn['max_drawdown'])} | {percent(bs['cagr'])} | 基准 | 不适用 |"
    )
    for mid in ("F055", "F067", "SF008", "SF013", "SF036", "SF062", "SF022"):
        cs = rows[mid]
        a, b = cs[cases[0]], cs[cases[2]]
        summary.append(
            f"| {mid} | {labels[mid]} | {percent(a['metrics']['cagr'])} | {percent(-a['metrics']['max_drawdown'])} | {percent(b['metrics']['cagr'])} | {percent(-b['metrics']['max_drawdown'])} | {percent(b['scenarios']['lag1_cost0.001']['metrics']['cagr'])} | {economic_flags(a)} | {quality(cs)} |"
        )
    summary += [
        "",
        "这7个展示模型三样本已知约束及六压力场景未出现失败，主39月共同约束完整通过；33/21月均有长期None，不写成无条件全部通过。SF013较F067主年化+0.276个百分点、严格年化+0.265、严格回撤改善0.065、严格压力仅+0.014，压力增量很小，不包装成突破。SF008较F055严格年化+0.042、回撤改善0.319、压力+0.097。",
        "",
        "## 分数与交易质量",
        "",
        "严格原生注册信号区间含2024-12-31至2026-09-30；当前431日曲线至2026-10-16另存，10月不进入收益评估。换手为实际成交额的年化单边值，反向配对为20交易日内FIFO匹配反向金额比例。",
        "",
        "| 策略 | ≤1分比例 | 最大单日 | 端点占比 | 近端点占比 | 中央90%跨度 | 年化换手 | 反向配对比例 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mid in ("F055", "F067", "SF008", "SF013", "SF036"):
        row = rows[mid][cases[2]]
        q, t = row["quality"]["full"], row["trade"]
        summary.append(
            f"| {mid} | {percent(q['fraction_le1_lower_bound'])} | {q['max_move']:.3f} | {percent(q['endpoint_fraction'])} | {percent(q['near_endpoint_fraction'])} | {q['central_range']:.3f} | {percent(t['annual_one_way_turnover'])} | {percent(t['opposite_matched_20session_fraction'])} |"
        )
    summary += [
        "",
        "没有通过压成常数或长期贴边换取平滑。SF013最大1.924分距2分门槛较近，换手也比F067高11.63个百分点；三样本质量实测均通过，但不是更平滑。SF036最大跳变较小、中央范围更大，≤1分比例略降仍通过；反向金额比例下降但总换手较F055高6.62个百分点。固定月频多数仍20次调仓，不能把更平滑解释为不再调仓。",
        "",
        "## 因子算法与新增信息的真实增量",
        "",
        "令a=A−5、d=D−5、e=E−5。A=5−5tanh((价格/MA250−1)/0.15)，D=5+5tanh((指数股息率−5%)/2%)，E=5+5tanh((指数股息率−10年国债收益率−2%)/2%)。每个公式最后裁剪0—10；各系数是相对5分的贡献倍数，非归一化仓位权重。",
        "- F055=5+a+0.5d；F067=5+a+0.5d+0.5e。",
        "- SF008=5+a+0.75d，仍只有两项。",
        "- SF013=5+1.25a+0.5d+0.5e，仍三项，无额外运算结构；这是局部系数改善，不当成新因子发现。",
        "- SF036=5+a+0.5d+0.5t。t为期限利差60日变化反向子分减5；原始期限利差=10年−1年国债收益率，子分=5−5tanh(其60交易日变化/1%)。沿用原已登记两交易日对齐，不用未来数据。期限利差收窄加分、扩大减分，是待验证的历史关系，不是无条件金融规律。",
        "- SF062=F067裁剪前总分+0.5×(0.5d)×(0.5e)/5。估值交互使压力略增但严格收益略降，且多一运算；不优先保留。",
        "SF036新增项与绝对股息率/年线不同，但也可能与其他利率因子共享信息。本轮只按实际删项证据评价，不能把有宏观解释等同于有增量。",
        "",
        "全部8个新增信息单项对照，增量为完整模型减去新增项后的F055；回撤改善为基准损失减模型损失，正数更好。",
        "",
        "| 配方 | 新增信息/系数 | 严格年化增量pp | 回撤改善pp | 压力增量pp | 三样本质量 | 严格三目标均增量 |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    increments = {}
    for mid, cs in extras.items():
        row = cs[cases[2]]
        model = pool[mid]
        deleted = row["ablations"]["delete:" + model["added"]]
        a = row["scenarios"]["lag0_cost0"]["metrics"]
        b = deleted["scenarios"]["lag0_cost0"]["metrics"]
        delta = [
            a["cagr"] - b["cagr"],
            a["max_drawdown"] - b["max_drawdown"],
            row["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"]
            - deleted["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"],
        ]
        good = all(v >= -1e-12 for v in delta) and any(v > 1e-12 for v in delta)
        increments[mid] = {
            "strict_cagr_drawdown_stress_delta": delta,
            "known_joint_increment": good,
            "quality": quality(cs),
        }
        summary.append(
            f"| {mid} | {model['added']} / {model['coefficients'][model['added']]} | {delta[0] * 100:+.3f} | {delta[1] * 100:+.3f} | {delta[2] * 100:+.3f} | {quality(cs)} | {'是' if good else '否'} |"
        )
    summary += [
        "",
        "新增短期正向动量退步，波动率反向增加收益但回撤更深，国债收益率变化改善部分防守却损失压力收益。只有期限利差变化的两个系数对F055有严格三目标同时增量；对应主年化分别下降0.092/0.184个百分点，不能声称全样本无代价增强。",
        "",
        "SF036单项与联合删除，固定其他系数不重拟合：",
        "",
        "| 删除项 | 严格年化 | 严格回撤 | 严格压力年化 | 严格质量 |",
        "|---|---:|---:|---:|---|",
    ]
    sf = extras["SF036"][cases[2]]
    for label, row in [("完整SF036", sf), *sf["ablations"].items()]:
        a = row["scenarios"]["lag0_cost0"]["metrics"]
        q = {"passed": "通过", "failed": "失败", "unverified": "未验证"}[row["quality"]["status"]]
        summary.append(
            f"| {label} | {percent(a['cagr'])} | {percent(-a['max_drawdown'])} | {percent(row['scenarios']['lag1_cost0.001']['metrics']['cagr'])} | {q} |"
        )
    summary += [
        "",
        "删除期限利差项回到F055，严格收益/回撤/压力分别退步0.136/0.213/0.368个百分点；删除股息率、删除年线也都令三项退步。联合删除股息率和利差项回到单独年线，区分度不足。删除结果支持该组合在这段历史中有增量，并不证明因果独立或未来稳定，贡献不能相加当成收益归因。",
        "",
        "## 建议与限制",
        "",
        "保留两个方向：SF013是维持F067三项结构的收益侧小幅改进，SF036是相对F055有删项支持的严格原生平衡改进；SF008继续作为只要两项的防守对照。不建议为了SF062轻微压力收益增加保留额外交互，也不继续把更强宏观/技术项叠到SF036上。所有候选仍是同历史探索，不自动替换线上或获得正式独立验证资格。",
        "",
        "## 验证",
        "",
        "1224初筛经济场景，6主代表＋8固定新增信息子研究；108主参考场景＋630主删项＋1152新增信息/删项=1890场景批量/逐日参考对账，最大误差1.45e-15。F055/F067旧指标及6条完整净值复现。14个模型均做不同起点、同平均仓位、月度3/30、现金、压力、分数含义、换手/反向、单项/联合删除。针对缺因子、联合中性删除、无未来前缀影响的3项测试通过。共同源码、旧报告、业务原始记录另有保护核验；没有服务重启或业务全套测试。",
        "",
        "完整指标附件：`563020-simple-frontier-v22-full-evaluation.md`。原始输入、脚本绑定、全失败池、删项、质量逐年、完整每日净值及保护核验在v22证据目录。",
    ]
    (ROOT / "research/score-framework/reports/563020-simple-frontier-v22.md").write_text(
        "\n\n".join(summary[:0]) + "\n".join(summary) + "\n"
    )
    (OUT / "increment-summary.json").write_text(json.dumps(increments, ensure_ascii=False, indent=2) + "\n")
    full = [
        "# v22 完整三样本六场景指标与约束",
        "",
        "成本为单边，lag1为额外一个月。原生长期不足保留None；回撤用正数。",
        "",
    ]
    for mid, cs in rows.items():
        full += [
            f"## {mid}",
            "",
            json.dumps(pool[mid], ensure_ascii=False),
            "",
            "| 样本/场景 | 年化 | 总收益 | 最大回撤 | 波动率 | Sharpe | 换手 | 平均仓位 | 场景检查 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for case, row in cs.items():
            for scene, value in row["scenarios"].items():
                m = value["metrics"]
                status = (
                    "失败"
                    if any(v is False for v in value["checks"].values())
                    else "已知通过/有未知"
                    if any(v is None for v in value["checks"].values())
                    else "通过"
                )
                full.append(
                    f"| {case}/{scene} | {percent(m['cagr'])} | {percent(m['total_return'])} | {percent(-m['max_drawdown'])} | {percent(m['volatility'])} | {m['sharpe']:.3f} | {percent(m['turnover'])} | {percent(m['average_weight'])} | {status} |"
                )
            full += [
                "",
                f"{case}: 共同约束 `{row.get('checks', '未进入邻域资格')}`；邻域 `{row.get('neighbors', '未进入邻域资格')}`；新质量 `{row['quality']['status']}`。",
                "",
            ]
    (ROOT / "research/score-framework/reports/563020-simple-frontier-v22-full-evaluation.md").write_text(
        "\n".join(full) + "\n"
    )
    print("reports saved", len(rows))


if __name__ == "__main__":
    main()

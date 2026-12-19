"""Render every objective, constraint and shared diagnostic from frozen evidence."""

from __future__ import annotations

import json
from pathlib import Path

from .native_score_research import sha
from .score_evaluation import ROOT

CASE_LABELS = {"capped_proxy_39m": "含封顶代理39月", "native_returns_33m": "原生收益33月（借代理预热）", "strict_native_21m": "严格原生21月"}


def percentage(value, digits=2) -> str:
    return "未验证" if value is None else f"{value * 100:.{digits}f}%"


def points(value) -> str:
    return "未验证" if value is None else f"{value * 100:+.3f}个百分点"


def verdict(value) -> str:
    return "通过" if value is True else "失败" if value is False else "未验证"


def table(headers, rows) -> list[str]:
    return ["|" + "|".join(map(str, headers)) + "|", "|" + "|".join("---" for _ in headers) + "|",
            *["|" + "|".join(map(str, row)) + "|" for row in rows], ""]


def formula(row) -> str:
    return "clip(5 + " + " + ".join(f"{v:g}×({k}−5)" for k, v in row["coefficients"].items()) + ", 0, 10)"


def full_candidate(candidate_id: str, cases: dict) -> list[str]:
    first = next(iter(cases.values()))
    text = [f"## {candidate_id}", "", f"公式：`{formula(first)}`。", "",
            "优化目标：相对固定75%标的＋25%现金提高年化收益，同时满足严格回撤及其他共同约束。年化0.1个百分点分档，档内比较较差持有期超额、回撤、换手、表达项数。", ""]
    for case, row in cases.items():
        m, b = row["metrics"], row["baseline"]
        constraints = row["quantitative_constraints"]
        text.extend([f"### {CASE_LABELS[case]}", "", "目标指标与辅助指标（回撤为正的损失幅度；换手为每年名义成交量/净值）：", ""])
        text.extend(table(["指标", "候选", "同期间固定75%对照", "要求/含义"], [
            ["年化收益", percentage(m["cagr"]), percentage(b["cagr"]), f"严格更高；差{points(m['cagr']-b['cagr'])}"],
            ["累计收益", percentage(row["total_return"]), percentage(row["baseline_total_return"]), "完整区间净值减1"],
            ["最大回撤", percentage(-m["max_drawdown"]), percentage(-b["max_drawdown"]), "严格更浅"],
            ["波动率", percentage(m["volatility"]), percentage(b["volatility"]), "辅助展示，不据此另设排序"],
            ["夏普", f"{m['sharpe']:.4f}" if m["sharpe"] is not None else "未验证", f"{b['sharpe']:.4f}" if b["sharpe"] is not None else "未验证", "相对同币种现金；共同252日约定"],
            ["年化换手", f"{m['turnover']:.4f}倍", f"{b['turnover']:.4f}倍", "合成资产月度调仓；物理转换另计固定费用"],
            ["平均实际仓位", percentage(m["average_weight"]), percentage(b["average_weight"]), "非总资产配置建议"],
            ["较差持有期超额", points(m["worst_rolling_excess"]), "—", "24/36月最差25%窗口均值中的较差值"],
            ["表达项数", row["active_expression_count"], "0", "档内最后比较之一"]]))
        n = row["neighbors"]
        cost = row["cost_pressure"][1]
        annual = constraints["annual"]
        text.extend(["硬约束：", ""])
        text.extend(table(["项目", "要求", "实际值", "判定"], [
            ["收益目标", "年化严格高于对照", points(m["cagr"] - b["cagr"]), verdict(row["checks"]["return"])],
            ["全期回撤", "最大回撤严格更浅", points(m["max_drawdown"] - b["max_drawdown"]), verdict(row["checks"]["full_drawdown"])],
            ["滚动与阶段风险", "完整24/36月及登记阶段额外回撤≤2个百分点", points(row["window_guard"]["worst_extra_drawdown"]), verdict(row["checks"]["rolling_stage"])],
            ["连续年度", "不得连续两个完整年度各落后>2个百分点", "完整年度：" + ",".join(str(r["year"]) for r in annual), verdict(row["checks"]["consecutive_years"])],
            ["0.05%成本", "收益/回撤仍双改善", f"年化{percentage(cost['candidate']['cagr'])}/{percentage(cost['baseline']['cagr'])}；回撤{percentage(-cost['candidate']['max_drawdown'])}/{percentage(-cost['baseline']['max_drawdown'])}", verdict(row["checks"]["friction_0005"])],
            ["合法邻域", "≥80%保留全期双改善，未知留分母", f"{n['passed']}/{n['count']}；未知{n['unknown']}；下界{percentage(n['fraction'])}，上界{percentage(n['fraction_upper_bound'])}", verdict(row["checks"]["neighbors"])]]))
        text.extend(["24/36月窗口实际值：", ""])
        text.extend(table(["窗口", "完整数量", "最差额外回撤（≤2个百分点）", "最差25%平均超额年化"],
                          [[f"{h}月", v["count"], points(v["worst_extra_drawdown"]), points(v["bottom_quarter_mean_excess"])] for h, v in constraints["rolling"].items()]))
        text.extend(["登记阶段：", ""])
        text.extend(table(["阶段", "候选回撤", "对照回撤", "额外回撤（≤2个百分点）"],
                          [[r["start"] + "—" + r["end"], percentage(-r["candidate_drawdown"]), percentage(-r["baseline_drawdown"]), points(r["extra_drawdown"])] for r in constraints["stages"]]))
        text.extend(["完整年度实际收益：", ""])
        text.extend(table(["完整年", "候选", "对照", "超额", "是否落后>2个百分点"],
                          [[r["year"], percentage(r["candidate_return"]), percentage(r["baseline_return"]), points(r["excess"]), "是" if r["excess"] < -0.02 - 1e-12 else "否"] for r in annual]))
        smooth = row["smoothness"]
        text.extend(["平稳度要求：连续映射、全期及每完整年≥90%相邻日变化≤2分；缺分相邻对保留分母。", ""])
        text.extend(table(["区间", "合格/应有相邻对", "未知", "保守通过比例"],
                          [[label, f"{value['good']}/{value['expected']}", value["unknown"], percentage(value["fraction_lower_bound"])] for label, value in [("全期", smooth["full"]), *smooth["annual"].items()]]))
        text.extend([f"完整平稳度：{smooth['status']}；最大跳动{smooth['largest_move']:.4f}分，>1分{smooth['over1']}次、>2分{smooth['over2']}次。", ""])
        text.extend(["成本压力与诊断：", ""])
        scenarios = [["主实验/月度成本" + percentage(c["friction"], 2), percentage(c["candidate"]["cagr"]), percentage(c["baseline"]["cagr"]), percentage(-c["candidate"]["max_drawdown"]), percentage(-c["baseline"]["max_drawdown"]), verdict(c["passes"])] for c in row["cost_pressure"]]
        diagnostics = row["diagnostics"]
        for key in ("monthly_3_30", "zero_cash_interest", "extra_month_lag"):
            c, base = diagnostics[key]["candidate"], diagnostics[key]["baseline"]
            scenarios.append([key, percentage(c["cagr"]), percentage(base["cagr"]), percentage(-c["max_drawdown"]), percentage(-base["max_drawdown"]), verdict(c["cagr"] > base["cagr"] and c["max_drawdown"] > base["max_drawdown"])])
        c, base = m, diagnostics["same_average_weight"]["metrics"]
        scenarios.append(["同平均仓位事后对照", percentage(c["cagr"]), percentage(base["cagr"]), percentage(-c["max_drawdown"]), percentage(-base["max_drawdown"]), verdict(c["cagr"] > base["cagr"] and c["max_drawdown"] > base["max_drawdown"])])
        text.extend(table(["场景", "候选年化", "对照年化", "候选回撤", "对照回撤", "双改善"], scenarios))
        text.extend(["逐项中性化删因子（不重新分配系数）：", ""])
        text.extend(table(["删除表达", "剩余模型年化", "剩余模型回撤", "相对原模型年化差"],
                          [[k, percentage(v["cagr"]), percentage(-v["max_drawdown"]), points(v["delta_cagr"])] for k, v in diagnostics["neutralize_each_leaf"].items()]))
        text.extend(["全部月度起点：满一年按年化差，不足一年按累计差，不能混合解读。", ""])
        text.extend(table(["起始月份序号（0起）", "口径", "相对同起点基线收益差", "额外回撤"],
                          [[r["month"], "年化" if r["annualized"] else "累计", points(r["excess_return"]), points(r["extra_drawdown"])] for r in diagnostics["all_reentries"]]))
        text.extend(["代理、转换与原生阶段（承接仓位；回撤在各段重新测量，不重置真实完整账户）：", ""])
        text.extend(table(["段", "候选收益", "对照收益", "候选回撤", "对照回撤"],
                          [[key, percentage(v["candidate"]["total_return"]), percentage(v["baseline"]["total_return"]), percentage(-v["candidate"]["max_drawdown"]), percentage(-v["baseline"]["max_drawdown"])]
                           for key, v in row["segments"].items() if v["candidate"].get("status") != "outside_case"]))
        sd = row["score_distribution"]
        text.extend([f"月末分数：最小{sd['minimum']:.4f}，均值{sd['mean']:.4f}，最大{sd['maximum']:.4f}；0分{sd['zero_months']}/{sd['months']}，10分{sd['ten_months']}/{sd['months']}。", "",
                     "分档后续收益/风险：仅完整前瞻窗口，重叠不独立，不设额外晋升门槛。", ""])
        text.extend(table(["前瞻月数", "分档", "窗口数", "平均年化", "超现金年化", "亏损比例", "平均持有回撤", "信号年分布"],
                          [[r["horizon_months"], str(r["bin"]), r["count"], percentage(r["mean_annualized_return"]), percentage(r["mean_excess_to_cash"]), percentage(r["loss_fraction"]), percentage(-r["mean_holding_drawdown"]) if r["mean_holding_drawdown"] is not None else "未验证", str(r["signal_year_counts"])] for r in row["score_meaning"]["groups"]]))
        text.extend(["历史知识版本：未验证；独立样本：未验证；正式晋升：否。完整排名资格不由短样本或平稳度数值下界替代。", ""])
    return text


def render_full(source: Path, destination: Path) -> dict:
    manifest = json.loads((source / "evidence-manifest.json").read_text())
    for name, digest in manifest["files"].items():
        path = (source / name).resolve()
        if not path.is_relative_to(source.resolve()) or sha(path) != digest:
            raise ValueError("optimization evidence fingerprint mismatch")
    report = json.loads((source / "report.json").read_text())
    rows = ["# 563020组合寻优：完整目标、约束与稳健性评估｜2026-10-17", "",
            f"实验：`{report['experiment_id']}`。粗搜索{report['coarse_count']}、局部细化{report['fine_count']}、附加因子{report['additional_count']}，共{report['unique_candidates']}个唯一搜索公式；每个公式在三个样本上用同一标准评价。", "",
            "本附件逐个展示全部深入复核候选和冻结参考的完整指标。全部搜索候选含失败/未知的机器台账位于同实验report.json及分阶段压缩文件。所有收益为历史研究结果，含代理组不替代原生长期资格。", ""]
    for candidate_id in report["reviewed_candidates"]:
        cases = json.loads((source / f"{candidate_id}-review.json").read_text())
        rows.extend(full_candidate(candidate_id, cases))
    with destination.open("x") as stream:
        stream.write("\n".join(rows) + "\n")
    return {"experiment_id": report["experiment_id"], "reviewed_candidates": len(report["reviewed_candidates"]), "sha256": sha(destination), "path": str(destination.relative_to(ROOT))}

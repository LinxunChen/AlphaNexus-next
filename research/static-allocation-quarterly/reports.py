"""Quarterly reports draw from a single verified study and the frozen forward ledger."""

import delivery
import policy as p
from engine import allocation_from_cells
from tables import ASSETS, pct, points, table, weights


def summary(row):
    s = row["summary"]
    return [
        pct(s["annualized_return"]),
        pct(s["max_drawdown"]),
        f"{s['sharpe_ratio']:.3f}",
        pct(s["annualized_turnover_subsequent"]),
    ]


def track_table(book):
    results = []
    for t in book["tracks"].values():
        s = t["state"]
        r = t["result"]
        cumulative = (
            [
                pct(s["nav"] / s["start_nav"] - 1),
                pct(s["dd"]),
                points(s["nav"] / s["start_nav"] - book["active"]["nav"] / t["prior_active_nav"]),
            ]
            if s
            else ["待验证"] * 3
        )
        results.append(
            [
                p.exp_name(t["origin"]),
                t["frozen"][:10],
                s and s["first_open"] or "待执行",
                r.get("completed", 0),
                *cumulative,
                r.get("streak", 0),
            ]
        )
    return table(
        [
            "跟踪中的 exp",
            "冻结日",
            "首次执行",
            "完整季度",
            "累计收益",
            "最大回撤",
            "相对 opt 的收益差（百分点）",
            "连续达标",
        ],
        results,
    )


def axis_lines(out):
    panel = p.read(out / "contrasts.json")
    fresh = p.read(out / "paths.json")["rows"]
    sections = []
    for name, title in [("us", "美股占股票"), ("low", "红利低波占红利部分"), ("broad", "A500 占 A 股")]:
        group = panel["axes"][name]
        rows = []
        for target, v in group["table"].items():

            def average(col, ids=v["ids"]):
                return sum(fresh[k]["native_restart"][col] for k in ids) / len(ids)

            rows.append([target + "%", v["anchor"][0], v["anchor"][1], average("net"), average("dd")])
        ref = next(r for r in rows if r[0] == str(group["reference"]) + "%")
        best = max(rows, key=lambda row: row[1])
        safe = max(rows, key=lambda row: row[2])
        robust = [
            r[0]
            for r in rows
            if r != ref
            and all(a >= b - 1e-12 for a, b in zip(r[1:], ref[1:], strict=True))
            and any(a > b + 1e-12 for a, b in zip(r[1:], ref[1:], strict=True))
        ]
        note = (
            "可重点跟踪 " + "、".join(robust) + "，这几档在上述两段的收益与回撤都没有落后。"
            if robust
            else "两段行情没有共同支持的单项改善。"
        )
        sections.extend(
            [
                f"### {title}",
                table(
                    ["占比", "全期年化", "全期回撤", "真实期累计", "真实期回撤"],
                    [[r[0], *map(pct, r[1:])] for r in rows],
                ),
                f"全期年化最高的是 {best[0]}，回撤最浅的是 {safe[0]}。{note}当前比例为 {ref[0]}。单项对照不直接改变配置。",
            ]
        )
    return sections


def render(folder):
    book = p.read(folder / "book.json")
    q = book["period"]
    out = folder / "study"
    audit = p.read(out / "audit.json")
    result = p.read(out / "result.json")
    s = result["selection"]
    rows = p.read(out / "representatives.json")
    historical = p.read(folder / "reviewed.json")
    names = result["names"]
    main = [(p.BASE, names["base"]), (p.ACTIVE, names["adopted"])]
    if book["previous"]:
        prior = (
            book["history"][-2]["period"] if len(book["history"]) > 1 else book["tracks"][book["previous"]]["origin"]
        )
        main.append((p.exp_name(prior), book["previous"]))
    if book["latest"]:
        main.append((p.exp_name(q), book["latest"]))
    allrows = {**historical, **rows}
    current = allrows[names["adopted"]]
    winner = rows[book["latest"]] if book["latest"] else None
    decision = book["decision"]
    perf = book["metrics"]
    evidence = p.read(folder / "inputs.json")
    changes = evidence["revisions"]
    moves = sum(t.get("revised", 0) + t.get("additional", 0) for t in changes)
    origin = book["source"]
    dates = f"中美市场分别截至 {origin['cutoffs']['CN']} 和 {origin['cutoffs']['US']}，统一估值截至 {origin['end']}。"
    timeline = [(p.BASE, "baseline"), (p.ACTIVE, "active")] + [
        (p.exp_name(t["origin"]), k) for k, t in book["tracks"].items() if k in perf
    ]
    forward = []
    for label, key in timeline:
        a = perf[key]
        r = book["tracks"][key]["result"] if key in book["tracks"] else {}
        delta = r.get("delta")
        forward.append(
            [
                label,
                a["n"],
                pct(a["net"]),
                pct(a["dd"]),
                f"{a['fees']:.2f}",
                a["rebalances"],
                points(delta["net"]) if delta else "—",
                points(delta["dd"]) if delta else "—",
                r.get("status", "参照"),
            ]
        )
    contrast = "本季度没有选出合格的六维均衡exp方案。"
    risk = "没有满足条件的 exp，未计算首位稳定性。"
    if winner:
        a, b = winner["summary"], current["summary"]
        contrast = f"相对 opt，{p.exp_name(q)}的全期年化收益差为 {points(a['annualized_return'] - b['annualized_return'])} 个百分点，回撤改善为 {points(a['max_drawdown'] - b['max_drawdown'])} 个百分点。切换目标需要重新分配核心仓的 {pct(audit['checks'][book['latest']]['shift'])}。"
        risk = f"27 组尺度共选出 {len(s['wins'])} 套不同的首位方案。本期 exp 在其中 {s['wins'].get(book['latest'], 0)} 组排第一。"
    hold = p.read(out / "holdout.json")["folds"]
    passed = [v for v in hold if v["passed"]]
    decisions = "。".join(decision["reasons"]) + "。"
    history = [
        [
            p.exp_name(v["period"]) if v["selected"] else v["period"] + " 无合格 exp",
            *(
                [
                    *weights(v["selected"])[0].split("/"),
                    round(v["selected"]["C50"] * 100),
                    round(v["selected"]["O10"] * 100),
                ]
                if v["selected"]
                else ["—"] * 5
            ),
            v["decision"],
        ]
        for v in book["history"]
    ]
    ratio = weights(book["adopted"])
    opt_origin = (
        f"目标比例与{delivery.initial_opt_source()}一致。"
        if book["adopted"] == p.read(p.HOME / "initial/book.json")["adopted"]
        else ""
    )
    parts = [
        q + "　·　" + dates + "\n\n@@RELATED@@",
        "## 1　本季度结论　" + decision["level"],
        decisions + " " + contrast,
        f"{p.BASE} 用于检验收益和风险。{p.ACTIVE}是你目前采用的配置。{opt_origin}各期实验配置用 exp 标记，按研究期区分。是否改动 opt 由你决定。",
        "## 2　上季度决策复盘",
        table(["方案", "估值日", "累计收益", "最大回撤", "费用元", "调回次数", "收益差", "回撤改善", "验证"], forward),
        "差值以同一起点的 opt 为参照，单位为百分点，正数表示改善。只累计冻结后的行情，按人民币计价，含切换和再平衡的模拟费用。调回次数按触发日统计。中途开始的观察不计连续达标。",
        f"历史对照发现 {moves} 项补录或数值变化。连续验证保留原有持仓市值和现金，只应用接续日之后的收益。供应商复权基准变化单列在附件。",
        "## 3　配置对照",
        table(
            ["方案", "股／现金／金", "美／中", "人民币／美元", "美股内部", "A 股内部"],
            [[n, *weights(allrows[k]["parameters"])] for n, k in main],
        ),
        "表内均为百分比，依次以核心仓、股票、现金、美股、A 股为分母。美股依次为 VOO、QQQ、伯克希尔。A 股依次为红利低波、红利质量、A500。缺少合格方案时不列该行。",
        "## 4　收益与风险",
        table(["方案", "全期年化", "最大回撤", "夏普", "年化换手"], [[n, *summary(allrows[k])] for n, k in main]),
        f"自 {origin['start']} 起共 {origin['n']} 个估值日。全部历史权重均按本期快照重新回放。",
    ]
    if winner:
        parts.extend([delivery.chart(out, q), "图中附加三种偏好只解释目标差异。过往冻结方案的验证成绩见第 2 节。"])
    parts.extend(
        [
            "## 5　股票、现金和黄金",
            f"核心占全部可投资产 80%。opt 的股票／现金／黄金比例为 {ratio[0]}，只模拟核心仓。卫星黄金假定为零。",
            table(
                ["受控比较", "年化", "最大回撤", "夏普", "年化换手"],
                [
                    [n, *summary(allrows[audit["names"][k]])]
                    for n, k in (
                        (p.BASE, "base"),
                        ("只调大类", "classes_only"),
                        ("只调内部", "internal_only"),
                        (p.exp_name(q), "balanced"),
                    )
                    if k in audit["names"]
                ],
            ),
            "## 6　内部配置",
            table(
                ["占核心仓", *[n for n, k in main]],
                [
                    [label, *[pct(allocation_from_cells(allrows[k]["parameters"])[sym]) for n, k in main]]
                    for sym, label in ASSETS.items()
                ],
            ),
            "## 7　三个专项问题",
            "其余比例沿用 opt。真实期从所有 ETF 具备实际行情之日重新建仓，累计收益不能直接与全期年化比较。等距整数分配取两组回测结果的均值。",
            *axis_lines(out),
            "## 8　稳定性与局限",
            risk
            + f"历史分段检验中，{len(passed)} 段选出合格配置，其中 {sum(v['chosen_path']['net'] > v['base']['net'] for v in passed)} 段在后续样本跑赢 base。另有 {len(hold) - len(passed)} 段没有合格配置。",
            "早期两只红利基金共用 515180，A500 早期由 510300 代理。汇率与利率按发布日延迟使用，未完整还原首次披露版本。区块重抽样、成本与汇率压力检验见附件。回测最大回撤不能作为未来损失上限。",
            "## 9　历次研究趋势",
            table(["实验方案", "股%", "现金%", "金%", "美股占股票%", "A500占A股%", "判断"], history),
            track_table(book),
            "## 10　最终建议",
            decision["level"]
            + "。"
            + decisions
            + f" opt 的股／现金／金比例仍为 {ratio[0]}。按月检查绝对偏离 3 个百分点或相对偏离 30%。所有变更由你决定，研究不改变账户。",
        ]
    )
    tech = [
        q + "　·　@@RELATED@@",
        dates,
        f"研究编号 {folder.parent.name}/{folder.name}。本期从头生成 {p.read(out / 'search.json')['unique']:,} 套不同配置。数据指纹 `{origin['economic']}`。",
        "## 决策复核",
        f"{p.BASE} 用于准入检验。{p.ACTIVE}是切换比较的起点。{opt_origin}exp 表示实验配置，未注明其他研究期时指本期结果。",
        f"完整风险检查中，允许的最坏额外回撤为 2 个百分点，主选收紧到 1.5 个百分点。近邻通过率分别至少 70% 和 80%。opt 最坏额外回撤 {pct(max(0, -current['drawdown_safety']['worst_drawdown_delta']))}，邻近通过率 {pct(current['neighbour_rate'])}。",
        table(
            ["方案", "基本风险", "主选", "平均收益门槛等均衡条件", "全期年化", "回撤", "夏普", "年化换手"],
            [
                [
                    n,
                    *[
                        "通过" if r[f] else "未通过"
                        for f in ["hard_robustness_passed", "strong_recommendation_passed", "eligible"]
                    ],
                    *summary(r),
                ]
                for n, r in [(p.ACTIVE, current)]
                + [(p.exp_name(book["tracks"][k]["origin"]), v) for k, v in historical.items()]
            ],
        ),
        "## 历史数据修订",
        table(
            ["标的", "列", "等比调整", "其他修订", "补录", "首日"],
            [
                [
                    z["series"],
                    z.get("field", "—"),
                    round(z.get("scale", 1), 7),
                    z.get("revised", 0),
                    z.get("additional", 0),
                    z.get("first") or "—",
                ]
                for z in changes
            ],
        )
        if changes
        else "未发现历史行情数值变更。",
    ]
    if winner:
        detail = delivery.rename((out / "参数与检验.md").read_text())
        detail = detail.replace("后六行", "后续各行").replace("只带入指定的权重", "只带入此前冻结的权重")
        tech.append("\n".join(line for line in detail.splitlines()[1:] if not line.startswith(("![", "["))))
    else:
        tech += axis_lines(out)
        tech.append("本季度无合格 exp。完整风险检查和三组历史分段结果保存在本轮本地证据中。")
    delivery.outbox(folder, q, "\n\n".join(parts), "\n\n".join(tech))

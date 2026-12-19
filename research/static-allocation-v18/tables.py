"""One set of names across evidence, charts and tables."""

import argparse

import numpy as np
from figures import LABEL, figures
from source import ROOT, directory, read, save, sha  # isort: split

from investment_assistant.artifact_jobs import job

ASSETS = {
    "VOO": "标普 500 · VOO",
    "QQQ": "纳指 100 · QQQ",
    "BRK-B": "伯克希尔 · BRK-B",
    "563020": "红利低波 · 563020",
    "159209": "红利质量 · 159209",
    "159361": "A500 · 159361",
    "518880": "黄金 · 518880",
    "cash_cny": "人民币现金",
    "cash_usd": "美元现金",
}


def pct(v):
    return f"{v:.3%}"


def points(v):
    return f"{v * 100:+.3f}"


def table(header, rows):
    data = [header, ["---"] * len(header), *rows]
    if any(len(r) != len(header) for r in data):
        raise ValueError("broken table")
    return "\n".join("| " + " | ".join(map(str, r)) + " |" for r in data)


def weights(c):
    return [
        "/".join(str(round(c[k] * 100)) for k in group)
        for group in (("B50", "B52", "B54"), ("C50", "D50"), ("C52", "D52"), ("O2", "O4", "O6"), ("O8", "O9", "O10"))
    ]


def generate(out):
    audit = read(out / "audit.json")
    if any(sha(out / k) != v for k, v in audit["hashes"].items()):
        raise ValueError("changed evidence")
    names = audit["names"]
    rows = read(out / "representatives.json")
    checks = audit["checks"]
    result = read(out / "result.json")
    q = result["selection"]
    plan = read(out / "plan.json")
    search = read(out / "search.json")
    controls = read(out / "contrasts.json")
    hold = read(out / "holdout.json")
    timing = read(out / "timing.json")
    native = read(out / "paths.json")
    sensitivity = read(out / "sensitivity.json")
    verification = read(out / "control-checks.json")
    if sensitivity["audit"] != sha(out / "audit.json") or verification["sensitivity"] != sha(out / "sensitivity.json"):
        raise ValueError("control evidence changed")
    labels_by_role = dict(LABEL)
    for key, k in names.items():
        if key.startswith("broad10_"):
            labels_by_role[key] = "保留宽基 · A 股 " + weights(rows[k]["parameters"])[-1]
    listed = [(labels_by_role[n], names[n]) for n in labels_by_role if n in names]
    main = [(LABEL[n], names[n]) for n in list(LABEL)[:6] if n in names]
    header = ["方案", "股 / 现金 / 金", "美 / 中", "人民币 / 美元", "美股内部", "A 股内部"]
    perf = []
    risk = []
    costs = []
    for label, k in listed:
        r = rows[k]
        s = r["summary"]
        v = checks[k]
        perf.append(
            [
                label,
                pct(s["annualized_return"]),
                pct(s["max_drawdown"]),
                f"{s['sharpe_ratio']:.3f}",
                pct(s["annualized_turnover_subsequent"]),
                pct(v["shift"]),
            ]
        )
        risk.append(
            [
                label,
                pct(v["severe"]),
                f"{v['capture']:.1f}%",
                pct(max(0.0, -r["drawdown_safety"]["worst_drawdown_delta"])),
                f"{r['neighbour_rate']:.1%}",
                r["neighbours"],
                "参照" if k == names["base"] else "通过" if r["strong_recommendation_passed"] else "未通过",
            ]
        )
        costs.append(
            [
                label,
                pct(r["usd_asset_weight"]),
                f"{s['total_transaction_cost']:.1f}",
                *[
                    pct(v["stress"][item]["annualized_return"])
                    for item in ("zero_cost", "double_cost", "appreciate_6", "depreciate_4", "joint")
                ],
            ]
        )
    lines = [
        "# 核心仓配置与检验明细",
        f"{out.name}　·　{plan['source']['start']} 至 {plan['source']['end']}　·　人民币　·　{plan['source']['n']:,} 个估值日",
        "## 1　同一轮结果",
        "正式基准用于风险门槛。已采纳方案用于回答换仓值不值。六维均衡方案是本轮唯一主排序选出的组合。其余是偏好或单项变动对照。",
        table(header, [[label, *weights(rows[k]["parameters"])] for label, k in listed]),
        "每格合计 100%，依次以核心仓、股票、现金、美股和 A 股为分母。美股按 VOO、QQQ、伯克希尔排列，A 股按红利低波、红利质量、A500 排列。只调大类和只调内部均以正式基准为起点。保留宽基把 A500 设为 A 股的 10%，红利部分按均衡方案比例取最近整数，等距时两种取整均列出。",
        table(["方案", "年化收益", "最大回撤", "夏普", "年化换手", "与采纳方案相差"], perf),
        "最后一列等于各项目标权重差绝对值之和的一半，表示需重新分配的核心仓比例。未读取实际账户。",
        "![核心仓净值](equity.svg)",
        "[同源 ECharts 数据](equity.echarts.json)",
    ]
    for fraction, title in ((1, "核心仓内比例"), (0.8, "折算到全部可投资产")):
        lines.extend(
            [
                "### " + title,
                table(
                    ["标的", *[n for n, _ in main]],
                    [
                        [label, *[pct(fraction * checks[k]["allocation"][sym]) for _, k in main]]
                        for sym, label in ASSETS.items()
                    ]
                    + [["合计", *[pct(fraction)] * len(main)]],
                ),
            ]
        )
    lines += [
        "仅计算核心仓，卫星仓未模拟。比例按显示精度四舍五入。",
        "## 2　回撤、成本与压力检验",
        table(
            ["方案", "最深 5% 回撤均值", "下跌捕获率", "最坏额外回撤", "邻近通过率", "合规邻居", "主选风险门槛"], risk
        ),
        "下跌捕获率按基准下跌月计算。最坏额外回撤比较全期、各阶段、全部完整 24 和 36 个月窗口的最大回撤与正式基准的差距。主选上限 1.5 个百分点。合规邻居需通过至少 80%。",
        table(["方案", "美元暴露", "显性成本元", "零成本", "双倍压力", "升值 6%", "贬值 4%", "联合压力"], costs),
        "本金 100 万元，成本列为全期模拟费用，其余场景给年化收益。联合压力叠加人民币年升值 4%、两币种利率各降 1 个百分点和双倍交易摩擦。额外场景只作诊断。原有硬门槛还包括两档交易摩擦、分币种及同时降息、人民币年升值 2% 和 4%。",
        "## 3　一次只改一个因素",
        "全期指标基于已采纳方案单独改变该项。真实期从全部 ETF 可用时重新建仓，展示累计收益和最大回撤。若两个整数分配同样接近目标，主表取两种结果的平均，机器记录保留两者。",
    ]
    for axis, title in (("us", "股票中美股比例"), ("low", "红利部分中低波比例"), ("broad", "A 股中 A500 比例")):
        group = controls["axes"][axis]
        block = []
        pairs = []
        for target, t in group["table"].items():
            z = t["anchor"]
            ids = t["ids"]
            restarts = [native["rows"][k]["native_restart"] for k in ids]
            acts = [timing["rows"][k] for k in ids]
            passed = sum(rows[k]["strong_recommendation_passed"] for k in ids)
            block.append(
                [
                    target + "%",
                    pct(z[0]),
                    pct(z[1]),
                    f"{z[2]:.3f}",
                    pct(np.mean([i["net"] for i in restarts])),
                    pct(np.mean([i["dd"] for i in restarts])),
                    pct(np.mean([i["no_check"]["annualized_return"] for i in acts])),
                    f"{passed}/{len(ids)}",
                ]
            )
            if int(target) != group["reference"]:
                pairs.append(
                    [
                        target + "%",
                        t["n"],
                        points(t["delta"][0]),
                        points(t["delta"][1]),
                        f"{t['positive'][0]:.1%}",
                        f"{t['positive'][1]:.1%}",
                        points(t["delta"][3]),
                        points(t["delta"][4]),
                    ]
                )
        lines += [
            "### " + title,
            table(
                ["占比", "年化", "最大回撤", "夏普", "真实期累计", "真实期回撤", "跳过一次检查后年化", "风险通过"],
                block,
            ),
            f"所有配对以 {group['reference']}% 为参照。差值取中位数，单位为百分点，回撤正值表示减轻。真实期配对延续原有仓位，用于和上面的重新建仓交叉检查。",
            table(
                ["占比", "对数", "年化差", "回撤差", "收益更高占比", "回撤更小占比", "真实期累计差", "真实期回撤差"],
                pairs,
            ),
        ]
    lines += [
        f"跳过一次检查仅影响 {timing['when']}，属于事后敏感性检验。不同配置共享同一段行情，配对数量不能解释为独立样本量。",
        "## 4　六维均衡与尺度检验",
        "分别比较全期和不利窗口的收益、回撤、夏普。滚动指标先按各期限取最差四分之一的均值，再选两期限中较差者。收益和回撤以百分点表示，夏普以原数表示。以下六列各自减去正式基准，越高越好。",
        table(
            ["方案", "全期收益", "不利收益", "全期回撤", "不利回撤", "全期夏普", "不利夏普"],
            [
                [n, *[points(v) for v in rows[k]["metrics"][:4]], *[f"{v:+.4f}" for v in rows[k]["metrics"][4:]]]
                for n, k in listed
            ],
        ),
        "中央尺度为年化收益 0.5 个百分点、回撤 1 个百分点、夏普 0.03。用全部准入者每项最佳值减去该项表现后除以相应尺度，最大差距最小者优先。并列时比较平均差距、换手、美元现金占比及配置标识。",
    ]
    options = sorted(q["top3"], key=q["central"].index)
    labels = {k: f"第{q['central'].index(k) + 1}名" for k in options}
    lines.extend(
        [
            table(
                [*header, "第一次数", "前三次数"],
                [[labels[k], *weights(rows[k]["parameters"]), q["wins"].get(k, 0), q["top3"][k]] for k in options],
            ),
            table(
                ["收益尺度", "回撤尺度", "夏普尺度", "该组前三名对应的中央名次"],
                [
                    [
                        pct(r["scales"]["return"]),
                        pct(r["scales"]["drawdown"]),
                        r["scales"]["sharpe"],
                        "、".join(labels[k] for k in r["top3"]),
                    ]
                    for r in q["scenarios"]
                ],
            ),
        ]
    )
    extra = sensitivity["rows"]
    groups = sensitivity["groups"]
    fresh = verification["fresh"]
    lines += [
        "### 同轮复算指定权重",
        "前三行依次为正式基准、已采纳方案、本轮六维均衡方案。后六行只带入指定的权重，统一重建净值。真实期从全部 ETF 均有行情时新建仓。六项改善指相对已采纳方案六项均不落后且至少一项更好。不会将这些对照的名次并入主排名。",
        table(
            [*header[1:], "年化", "最大回撤", "夏普", "真实期累计", "真实期回撤", "六项改善"],
            [
                [
                    *weights(extra[k]["parameters"]),
                    pct(extra[k]["summary"]["annualized_return"]),
                    pct(extra[k]["summary"]["max_drawdown"]),
                    f"{extra[k]['summary']['sharpe_ratio']:.3f}",
                    pct(fresh[k]["net"]),
                    pct(fresh[k]["dd"]),
                    "是" if extra[k]["dominates_adopted"] else "否",
                ]
                for k in groups["anchors"] + groups["specified_parameters"]
            ],
        ),
        "### 只改变均衡方案里的 A500 比例",
        "其余权重保持不变。距离按本轮合格组合的六项最佳值和默认尺度计算，越小越均衡。每个分项取全期与不利窗口中距离较大的一项。首位次数只在下表内部比较。",
        table(
            [
                "A 股内部",
                "年化",
                "最大回撤",
                "夏普",
                "收益距离",
                "回撤距离",
                "夏普距离",
                "最大距离",
                "平均距离",
                "27 次中居首",
                "均衡准入",
            ],
            [
                [
                    weights(extra[k]["parameters"])[-1],
                    pct(extra[k]["summary"]["annualized_return"]),
                    pct(extra[k]["summary"]["max_drawdown"]),
                    f"{extra[k]['summary']['sharpe_ratio']:.3f}",
                    *[f"{v:.3f}" for v in extra[k]["distance"]["parts"]],
                    f"{extra[k]['distance']['maximum']:.3f}",
                    f"{extra[k]['distance']['mean']:.3f}",
                    sum(s["manual_order"][:1] == [k] for s in sensitivity["scenarios"]),
                    "通过" if extra[k]["eligible"] else "未通过",
                ]
                for name, ids in groups.items()
                if name.startswith("broad_")
                for k in ids
            ],
        ),
        "[全部权重、六项差值与 27 组排序](sensitivity.json) · [按指定权重复核净值和搜索覆盖](control-checks.json)",
        "## 5　搜索覆盖与复核",
        table(
            ["环节", "生成记录", "新增唯一配置"],
            [
                [n, v["generated"], v["unique"]]
                for n, v in zip(
                    ["预抽样", "粗网格", "分层抽样", "三项配对", "联合细查一", "联合细查二"],
                    search["stages"].values(),
                    strict=True,
                )
            ],
        ),
        f"最终共 {search['unique']:,} 组。触及计划预算后停止，未证明全空间收敛。初筛通过 {q['reviewed']:,} 组，完整均衡准入 {q['eligible']:,} 组，未受支配 {q['frontier']:,} 组。始终使用同一个正式基准，同一组可行最优值。其他偏好沿独立队列逐项复核，无法通过的配置不得拿来做主选。",
    ]
    lines += [
        "## 6　择优偏差与不确定性",
        table(
            ["截至", "检验至", "通过", "选出方案收益", "基准收益", "选出方案回撤", "基准回撤"],
            [
                [
                    r["cut"],
                    r["until"],
                    r["passed"],
                    pct(r["chosen_path"]["net"]),
                    pct(r["base"]["net"]),
                    pct(r["chosen_path"]["dd"]),
                    pct(r["base"]["dd"]),
                ]
                for r in hold["folds"]
                if r["passed"]
            ],
        ),
        f"每段从相同本金分别新建仓。16,384 组预抽样配置的 12 个时段共 924 种划分中，按平均对数收益选出的样本内第一在另一半落到中位数及以下的比例为 {hold['pbo']['pbo']:.2%}。此诊断只检验单项收益择优，不能作为六维方法未来失败概率。",
        "配对重抽样按相同市场时间段比较各方案相对已采纳方案的年化收益差。下表为各区块长度分别重抽 5,000 次所得中间 95% 范围，单位为百分点，未校正试验次数。",
    ]

    def interval(k, block):
        a, b = audit["paired"]["blocks"][str(block)]["annual_return_delta_interval_95"][audit["paired_order"].index(k)]
        return points(a) + " 至 " + points(b)

    lines.extend(
        [
            table(
                ["方案", "20 日", "60 日", "120 日"],
                [[n, *[interval(k, v) for v in (20, 60, 120)]] for n, k in listed if k != names["adopted"]],
            ),
            "## 7　数据与复算",
            f"输入版本 `{plan['source']['revision']}`。两份快照的研究期经济内容一致，主校验覆盖 {len(checks)} 套权重的逐日净值、滚动指标和参数守恒。并未逐笔恢复真实历史汇兑价格或证明未来表现。研究校验完成，未作正式发布认证。",
            "[计划](plan.json) · [数据时点](calendar.json.gz) · [分片记录](progress.json) · [搜索](search.json) · [统一排名](result.json) · [完整复核](reviews.json.gz) · [三项对照](contrasts.json) · [交易日影响](timing.json) · [滚动检验](holdout.json) · [逐笔校验](audit.json)",
        ]
    )
    figures(out, names)
    (out / "参数与检验.md").write_text("\n\n".join(lines) + "\n")
    save(
        out / "reader.json",
        dict(
            names=names,
            labels=labels_by_role,
            controls=sha(out / "control-checks.json"),
            source=sha(out / "audit.json"),
            files={n: sha(out / n) for n in ("参数与检验.md", "equity.svg", "equity.echarts.json")},
        ),
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    folder = directory(ap.parse_args().name)
    if (folder / "reader.json").exists():
        raise ValueError("reader already exists")
    with job(ROOT / "data/artifact-store", "core-tables", 16 * 1024**2):
        generate(folder)

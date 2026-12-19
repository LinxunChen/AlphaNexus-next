"""Render comparison tables from validated local results. Never infer adoption from a rank."""

import argparse
import math
from pathlib import Path

from context import LOCAL, ROOT, read, save, sha  # isort: split

from alphanexus.backtest.static_allocation_parameters import allocation_from_cells

from investment_assistant.artifact_jobs import job

LABEL = {
    "base": "正式基准",
    "adopted": "上次采纳",
    "old": "上次量化第一",
    "latest": "最近 V16 第一",
    "field": "V17 原池第一",
    "local": "V17 局部第一",
    "combined": "合并池第一",
    "a500_10": "固定 A500 组第一",
    "field_variant_0": "原池校正一",
    "field_variant_1": "原池校正二",
    "local_variant_0": "局部校正一",
    "local_variant_1": "局部校正二",
}
SCOPES = {
    "field": "原池",
    "supplement": "原池加对照",
    "local": "局部",
    "combined": "合并池",
    "a500_10": "原池加对照中 A500 占 A 股 10%",
}
ASSETS = {
    "VOO": "标普 500",
    "QQQ": "纳指 100",
    "BRK-B": "伯克希尔",
    "563020": "红利低波",
    "159209": "红利质量",
    "159361": "A500",
    "518880": "黄金",
    "cash_cny": "人民币现金",
    "cash_usd": "美元现金",
}


def pct(x):
    return f"{x:.3%}"


def weights(row):
    p = row["parameters"]
    return [
        " / ".join(str(round(100 * p[k])) for k in keys)
        for keys in (("B50", "B52", "B54"), ("C50", "D50"), ("C52", "D52"), ("O2", "O4", "O6"), ("O8", "O9", "O10"))
    ]


def table(head, body):
    rows = [head, ["---"] * len(head), *body]
    if any(len(r) != len(head) for r in rows):
        raise ValueError("table width")
    return "\n".join("| " + " | ".join(str(v) for v in r) + " |" for r in rows)


def chart(out, curves):
    dates = curves["dates"]
    idx = [0, *[i for i in range(1, len(dates) - 1) if dates[i][:7] != dates[i + 1][:7]], len(dates) - 1]
    ids = [k for k in ("base", "adopted", "latest", "field") if k in curves["nav"]]
    series = {k: [100 * curves["nav"][k][i] / curves["nav"][k][0] for i in idx] for k in ids}
    values = sum(series.values(), [])
    lo, hi = math.floor(min(values) / 10) * 10, math.ceil(max(values) / 10) * 10

    def x(i):
        return 62 + 884 * i / (len(idx) - 1)

    def y(v):
        return 380 - 290 * (v - lo) / (hi - lo)

    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 980 432" font-family="sans-serif" font-size="14" fill="#24364a">',
        '<rect width="980" height="432" fill="#fafbfd"/>',
        '<text x="28" y="34" font-size="20" font-weight="bold">核心仓人民币净值 · 起点 100</text>',
    ]
    for v in range(lo, hi + 1, 10):
        lines.append(
            f'<path d="M62 {y(v)}H946" stroke="#dce4ea"/><text x="48" y="{y(v) + 5}" text-anchor="end">{v}</text>'
        )
    for j, k in enumerate(ids):
        color = ("#8390a0", "#007763", "#ad5a16", "#2a50b3")[j]
        points = " ".join(f"{x(i):.2f},{y(v):.2f}" for i, v in enumerate(series[k]))
        lines += [
            f'<polyline fill="none" stroke="{color}" stroke-width="2.1" points="{points}"/>',
            f'<text x="{62 + 220 * j}" y="65" font-weight="bold" fill="{color}">{LABEL[k]}　{series[k][-1]:.1f}</text>',
        ]
    for i in [*range(0, len(idx) - 5, 12), len(idx) - 1]:
        lines.append(f'<text x="{x(i)}" y="408" text-anchor="middle">{dates[idx[i]][:7]}</text>')
    (out / "净值.svg").write_text("\n".join([*lines, "</svg>"]))
    save(out / "chart.json", dict(dates=[dates[i] for i in idx], series=series))


def render(out):
    p = out / "review"
    s = read(p / "selection.json")
    a = read(p / "validation.json")
    d = read(p / "diagnostics.json")
    rows = read(p / "reviews.json.gz")
    plan = read(out / "plan.json")
    data = read(out / "screen.json")
    files = {
        p / "selection.json": a["selection"],
        p / "curves.json.gz": a["curves"],
        p / "validation.json": d["source"],
        p / "reviews.json.gz": s["reviews_sha256"],
        out / "plan.json": data["plan_sha256"],
        p / "inputs.json": s["input_sha256"],
        out / "screen.json": read(p / "inputs.json")["screen"],
    }
    if any(sha(k) != h for k, h in files.items()):
        raise ValueError("evidence changed")
    names = {k: d["comparisons"][k]["id"] for k in LABEL if k in d["comparisons"]}
    ranks = {**s["ranks"]}
    if "combined" in d:
        ranks["combined"] = d["combined"]
    start, end, n = plan["sample"]
    lines = [
        "# V17 核心仓配置对照",
        f"{out.name}　·　{start} 至 {end}　·　{n:,} 个估值日　·　人民币计价　·　历史复核，未认证",
        "## 每套方案投了什么",
        "每列是一个独立的 100%。第一列比例以核心仓为分母，其余列以对应的股票、现金或地区为分母。美股依次是 VOO、QQQ、BRK-B，A 股依次是红利低波、红利质量、A500。所有比例均为百分数。",
        table(
            ["方案", "股票 / 现金 / 黄金", "美股 / A 股", "人民币 / 美元", "美股内部", "A 股内部"],
            [[LABEL[k], *weights(rows[i])] for k, i in names.items()],
        ),
        "校正方案把 A500 固定为 A 股的 10%，其余两只按原比例分配并取最近整数。等距的两种取整分开展示。校正结果不改变原池排名。",
        "## 同一窗口下的收益和风险",
    ]
    metrics = []
    for k, i in names.items():
        r = rows[i]
        v = r["summary"]
        metrics.append(
            [
                LABEL[k],
                pct(v["annualized_return"]),
                pct(v["max_drawdown"]),
                f"{v['sharpe_ratio']:.3f}",
                pct(v["annualized_turnover_subsequent"]),
                pct(max(0.0, -r["drawdown_safety"]["worst_drawdown_delta"])),
                "参照" if k == "base" else "通过" if r["eligible"] else "未通过",
            ]
        )
    lines += [
        table(["方案", "年化收益", "最大回撤", "夏普", "年化换手", "最坏额外回撤", "主选门槛"], metrics),
        "最坏额外回撤比较全期、结构阶段和每个完整滚动窗口内相对正式基准多跌多少。它与组合自身的最大回撤是两个指标。",
        "![核心仓净值](净值.svg)",
        "月末取样并保留首尾。最大回撤按每日净值计算。",
    ]
    focus = [k for k in ("adopted", "old", "latest", "field", "local", "combined") if k in names]
    for scale, title in ((1, "核心仓内权重"), (0.8, "折算到全部可投资产的权重")):
        alloc = {k: allocation_from_cells(rows[names[k]]["parameters"]) for k in focus}
        if any(abs(sum(v.values()) - 1) > 1e-10 for v in alloc.values()):
            raise ValueError("allocation sum")
        lines += [
            "## " + title,
            table(
                ["标的", *[LABEL[k] for k in focus]],
                [
                    [
                        label + (" " + asset if not asset.startswith("cash") else ""),
                        *[pct(scale * alloc[k][asset]) for k in focus],
                    ]
                    for asset, label in ASSETS.items()
                ]
                + [["合计", *[pct(scale) for k in focus]]],
            ),
        ]
    lines += ["按核心仓占 80% 折算，卫星仓未回测。分项有显示舍入。"]
    if ranks:
        groups = []
        for key, scope in SCOPES.items():
            if key not in ranks:
                continue
            r = ranks[key]
            if not r["central"]:
                groups.append([scope, 0, 0, "无", "—", "—", "—"])
                continue
            i = r["central"][0]
            pos = (
                r["central"].index(names["adopted"]) + 1
                if names["adopted"] in r["central"]
                else "未入前沿"
                if key != "field" or data["field"]["matched"]["adopted"]
                else "未抽到"
            )
            groups.append([scope, r["eligible"], r["frontier"], str(i[:8]), r["wins"][i], r["top3"][i], pos])
        lines += [
            "## 六维均衡排名",
            table(["候选集合", "通过", "未受支配", "第一名编号", "第一次数", "前三次数", "采纳方案名次"], groups),
            "各集合单独计算六项指标的最好值，再比较每个候选最大的标准化差距。名次仅限同一集合内未受其他配置支配的方案。第一次数和前三次数均以 27 组尺度为分母。合并池属于事后检验。",
        ]
    lines += ["## 成本、回撤和集中度"]
    detail = []
    for k, i in names.items():
        z = d["comparisons"][k]
        b = z["summary"]
        r = rows[i]
        detail.append(
            [
                LABEL[k],
                pct(z["severe"]),
                f"{z['capture']:.1f}%",
                f"{(b['zero']['annualized_return'] - b['normal']['annualized_return']) * 10000:.2f}",
                pct(r["usd_asset_weight"]),
                pct(r["neighbour_rate"]),
                pct(z["shift"]),
            ]
        )
    lines += [
        table(
            ["方案", "最深 5% 回撤均值", "下跌捕获率", "年化显性成本 bp", "美元暴露", "相邻通过率", "需挪动核心仓"],
            detail,
        ),
        "换仓幅度按与采纳方案的目标权重绝对差之和除以二计算，未读取实际持仓。显性成本按零费率与原模型年化差计算，1 bp 为 0.01 个百分点。美元暴露包括美股和美元现金。下跌捕获率在基准下跌月计算，超过 100% 表示同期跌幅更大。",
        "## 证据",
        "[研究计划](plan.json) · [时点记录](availability.json.gz) · [筛选结果](screen.json) · [完整复核](review/reviews.json.gz) · [27 组排名](review/selection.json) · [校验与重抽样](review/validation.json) · [补充对照](review/diagnostics.json)",
    ]
    if (p / "frontier.json").exists():
        f = read(p / "frontier.json")
        if f["source"] != sha(p / "diagnostics.json"):
            raise ValueError("frontier source changed")
        alternatives = []
        parameters = []
        for key in f["better"]:
            item = f["details"][key]
            pos = f["paired_order"].index(key)
            low, high = f["paired"]["blocks"]["60"]["annual_return_delta_interval_95"][pos]
            alternatives.append(
                [
                    key[:8],
                    pct(item["shift"]),
                    f"{item['changes'][0] * 100:+.4f}",
                    f"{item['changes'][2] * 100:+.4f}",
                    f"{low * 100:+.3f} 至 {high * 100:+.3f}",
                ]
            )
            parameters.append([key[:8], *weights(rows[key])])
        lines += [
            "## 哪些配置六项表现都不差，且至少一项更好",
            "与采纳方案相比，年化收益和回撤改善用百分点。区间是配对重抽样的年化收益差中间 95%，区块长度 60 个估值日，包含零表示方向不确定。未校正择优偏差。",
            table(["编号", "需挪动核心仓", "年化变化", "回撤改善", "年化差区间"], alternatives),
            table(["编号", "股票 / 现金 / 黄金", "美股 / A 股", "人民币 / 美元", "美股内部", "A 股内部"], parameters),
            "[六维差值及三组重抽样](review/frontier.json)",
        ]
    chart(out, read(p / "curves.json.gz"))
    (out / "配置对照.md").write_text("\n\n".join(lines) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    path = parser.parse_args().directory.resolve()
    if (
        path.parent != LOCAL / "static-allocation-full"
        or not path.name.startswith("v17-")
        or any((path / n).exists() for n in ("净值.svg", "配置对照.md", "chart.json"))
    ):
        raise ValueError("fresh V17 report required")
    with job(ROOT / "data/artifact-store", "static-v17-reader", 8 * 1024**2):
        render(path)

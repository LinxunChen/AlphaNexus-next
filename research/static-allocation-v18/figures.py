"""Offline chart and ECharts specification share identical local monthly observations."""

import math
from xml.etree import ElementTree as ET

from source import read, save

LABEL = {
    "base": "正式基准",
    "adopted": "已采纳方案",
    "balanced": "六维均衡方案",
    "close": "贴近正式基准",
    "defensive": "优先控制深跌",
    "growth": "优先提高收益",
    "classes_only": "只调大类",
    "internal_only": "只调内部",
}
COLORS = ["#6b7884", "#00745a", "#254dac", "#876131", "#9655aa", "#c05231"]


def figures(out, names):
    src = read(out / "curves.json.gz")
    dates = src["dates"]
    idx = [0, *[i for i in range(1, len(dates) - 1) if dates[i][:7] != dates[i + 1][:7]], len(dates) - 1]
    axis = [dates[i] for i in idx]
    series = []
    for k in list(LABEL)[:6]:
        if k in names:
            nav = src["nav"][names[k]]
            series.append(dict(name=LABEL[k], type="line", showSymbol=False, data=[100 * nav[i] / nav[0] for i in idx]))
    options = dict(
        color=COLORS[: len(series)],
        legend=dict(data=[r["name"] for r in series]),
        xAxis=dict(type="category", data=axis),
        yAxis=dict(type="value", scale=True),
        tooltip=dict(trigger="axis"),
        series=series,
    )
    save(out / "equity.echarts.json", options)
    lo = 10 * math.floor(min(min(s["data"]) for s in series) / 10)
    hi = 10 * math.ceil(max(max(s["data"]) for s in series) / 10)

    def x(i):
        return 84 + 960 * i / (len(idx) - 1)

    def y(v):
        return 505 - (v - lo) * 350 / (hi - lo)

    def label(x, y, s, size=15, color="#34485a", anchor="start", weight=400):
        return f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" font-weight="{weight}" text-anchor="{anchor}">{s}</text>'

    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1140" height="602" viewBox="0 0 1140 602" font-family="PingFang SC,Hiragino Sans GB,sans-serif">',
        '<rect width="1140" height="602" fill="#f9fbfc"/>',
        label(42, 48, "核心仓净值走势", 26, weight=650),
        label(1090, 46, axis[0] + " 至 " + axis[-1], 16, anchor="end"),
    ]
    for val in range(lo, hi + 1, 10):
        svg += [f'<path d="M84 {y(val)}H1044" stroke="#dce5eb"/>', label(68, y(val) + 5, val, anchor="end")]
    for i in [*range(0, len(idx) - 6, 12), len(idx) - 1]:
        svg.append(label(x(i), 532, axis[i][:7], anchor="middle"))
    for i in list(range(3, len(series))) + [0, 1, 2]:
        s = series[i]
        cx = 60 + (i % 3) * 360
        cy = 88 + 32 * (i // 3)
        points = " ".join(f"{x(k):.2f},{y(v):.2f}" for k, v in enumerate(s["data"]))
        dash = ' stroke-dasharray="6 4"' if i >= 3 else ""
        svg += [
            f'<path stroke="{COLORS[i]}" stroke-width="3" d="M{cx} {cy - 5}h28"{dash}/>',
            label(cx + 40, cy, s["name"] + f"　{s['data'][-1]:.1f}", 17, COLORS[i], weight=600),
            f'<polyline fill="none" stroke="{COLORS[i]}" stroke-width="{2.8 if i in (1, 2) else 1.6}" points="{points}"{dash}/>',
        ]
    svg += [label(42, 576, "人民币计价，起点 100。图例数值为期末净值。月末采样，回撤按每日净值计算。", 15), " </svg>"]
    path = out / "equity.svg"
    path.write_text("\n".join(svg))
    if len(ET.parse(path).findall("{http://www.w3.org/2000/svg}polyline")) != len(series):
        raise ValueError("chart validation")

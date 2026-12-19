"""Read finalized evidence only; render with an already installed plotting runtime."""

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
from datetime import date

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties

ROOT = Path(__file__).resolve().parents[3]
B = ROOT / "data/local-artifacts/score-research/563020/smoothing-v18-final"
c = json.loads((B / "native-current-curves.json").read_text())
a = json.loads((B / "native-current-audits.json").read_text())
font = FontProperties(fname="/System/Library/Fonts/STHeiti Light.ttc")
plt.rcParams.update({"axes.unicode_minus": False, "font.size": 10})
fig, axes = plt.subplots(3, 1, figsize=(15, 10.5), sharex=True, constrained_layout=True)
labels = {
    "SQ005": "仅加5日EMA：跳变减少，接近0/10的时间仍很多",
    "SQ050": "软映射＋每日最多移动1分：更顺，但引入历史状态",
    "SQ060": "技术／快变组分别压缩＋软映射：即时计算，减少重叠放大",
}
for ax, (mid, color) in zip(axes, [("SQ005", "#8a648d"), ("SQ050", "#2a857b"), ("SQ060", "#456f9e")], strict=True):
    dates = [date.fromisoformat(d) for d in c["X0599"]]
    ax.plot(dates, list(c["X0599"].values()), color="#adb5bc", linewidth=1.3, linestyle="--", label="原X0599")
    ax.plot(dates, list(c[mid].values()), color=color, linewidth=1.7, label=mid)
    q = a[mid]["full"]
    ax.set_title(
        f"{mid}  {labels[mid]}\n日变化≤1分 {q['fraction_le1_lower_bound'] * 100:.2f}%  ·  最大 {q['max_move']:.2f}分  ·  接近两端 {q['near_endpoint_fraction'] * 100:.2f}%",
        fontproperties=font,
        fontsize=12,
        loc="left",
        pad=10,
    )
    ax.axhspan(0, 0.5, color="#eef0f2")
    ax.axhspan(9.5, 10, color="#eef0f2")
    ax.set_ylim(-0.1, 10.2)
    ax.set_yticks([0, 2, 4, 6, 8, 10])
    ax.grid(alpha=0.2)
    ax.set_ylabel("价值分", fontproperties=font)
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)
    ax.legend(prop=font, loc="upper right", framealpha=0.9)
axes[-1].xaxis.set_major_locator(mdates.MonthLocator(interval=3))
axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
fig.suptitle(
    "X0599平滑与区分度对照｜严格原生431日，不含代理\n灰色虚线为线上原模型；彩色仅研究重建，未上线。更顺不代表收益、回撤更好。",
    fontproperties=font,
    fontsize=15,
)
fig.savefig(B / "score-comparison.png", dpi=150, bbox_inches="tight")
fig.savefig(B / "score-comparison.svg", bbox_inches="tight")
print("plot saved")

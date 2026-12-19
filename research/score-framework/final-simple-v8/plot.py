# ruff: noqa: E402
"""Show the negligible changes from the final structural alternatives."""

import json
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/final-simple-v24"
curves = json.loads((OUT / "native-current-curves.json").read_text())
font = FontProperties(fname="/System/Library/Fonts/STHeiti Light.ttc")
plt.rcParams.update({"axes.unicode_minus": False, "font.size": 11})
fig, axes = plt.subplots(2, 1, figsize=(14, 8), sharex=True, constrained_layout=True)
for ax, parent, mid, description, color in zip(
    axes,
    ["SG043", "SG010"],
    ["SH049", "SH057"],
    ["根式替代旧非对称映射：曲线近乎重叠", "对称asinh价格映射：压力微升，收益反而下降"],
    ["#257f87", "#b17d3d"],
    strict=True,
):
    dates = [date.fromisoformat(d) for d in curves[mid]]
    ax.plot(dates, list(curves[parent].values()), color="#a7afb8", ls="--", lw=2.7, label=parent + "（既有候选）")
    ax.plot(dates, list(curves[mid].values()), color=color, lw=1.4, label=mid + "（本轮试验）")
    ax.set_title(mid + "｜" + description, fontproperties=font, fontsize=12, loc="left", pad=10)
    ax.axhspan(0, 0.5, color="#eef0f3")
    ax.axhspan(9.5, 10, color="#eef0f3")
    ax.set_ylim(-0.1, 10.2)
    ax.set_yticks([0, 2, 4, 6, 8, 10])
    ax.set_ylabel("价值分", fontproperties=font)
    ax.grid(alpha=0.2)
    ax.legend(prop=font, loc="upper right")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
axes[-1].xaxis.set_major_locator(mdates.MonthLocator(interval=3))
axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
fig.suptitle(
    "最后一轮：不同平滑机制没有带来值得换模型的提升\n严格原生431日，2025-01-02—2026-10-16；收益回测仍截至9月30日，线上未改",
    fontproperties=font,
    fontsize=15,
)
fig.savefig(OUT / "final-map-comparison.png", dpi=150, bbox_inches="tight")
fig.savefig(OUT / "final-map-comparison.svg", bbox_inches="tight")
print("plot saved")

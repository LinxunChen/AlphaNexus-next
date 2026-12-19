"""Render frozen research curves only, no model or input mutations."""

import json
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties

R = Path(__file__).resolve().parents[3]
B = R / "data/local-artifacts/score-research/563020/fusion-v20"
c = json.loads((B / "current-curves.json").read_text())
a = json.loads((B / "current-quality.json").read_text())
font = FontProperties(fname="/System/Library/Fonts/STHeiti Light.ttc")
plt.rcParams.update({"axes.unicode_minus": False, "font.size": 10})
fig, axes = plt.subplots(3, 1, figsize=(15, 10.5), sharex=True, constrained_layout=True)
titles = {
    "T0619": "四因子原模型：大跳分减少一些，长期贴边仍明显",
    "HY016": "父结构动态融合：质量通过，收益与防守仍有取舍",
    "MP012": "仅映射原始总分：此原生段通过，主样本最大跳分3.02仍失败",
}
dates = [date.fromisoformat(d) for d in c["X0599"]]
for ax, (mid, color) in zip(axes, [("T0619", "#b38139"), ("HY016", "#267a76"), ("MP012", "#526cab")], strict=True):
    refs = ["SR008", "SR024"] if mid == "HY016" else ["X0599"]
    for ref in refs:
        ax.plot(
            dates, list(c[ref].values()), color="#b7a18e" if ref == "SR008" else "#adb5bc", lw=1.2, ls="--", label=ref
        )
    ax.plot(dates, list(c[mid].values()), color=color, lw=1.7, label=mid)
    q = a[mid]["full"]
    ax.set_title(
        f"{mid}  {titles[mid]}\n日变化≤1分 {q['fraction_le1_lower_bound'] * 100:.2f}%  ·  最大 {q['max_move']:.2f}分  ·  近端点 {q['near_endpoint_fraction'] * 100:.2f}%",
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
    "融合、总分映射与T0619复审｜严格原生431日，不含代理\n彩线为研究重建，未上线；曲线区间与经济回测区间分开。",
    fontproperties=font,
    fontsize=15,
)
fig.savefig(B / "score-comparison.png", dpi=150, bbox_inches="tight")
fig.savefig(B / "score-comparison.svg", bbox_inches="tight")
print("plot saved")

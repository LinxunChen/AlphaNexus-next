# ruff: noqa: E402
"""Render current native score curves from completed frozen evidence."""

import json
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-frontier-v22"
curves = json.loads((OUT / "native-current-curves.json").read_text())
curves.update(json.loads((OUT / "extra-native-current-curves.json").read_text()))
audits = json.loads((OUT / "native-current-audits.json").read_text())
audits.update(json.loads((OUT / "extra-native-current-audits.json").read_text()))
font = FontProperties(fname="/System/Library/Fonts/STHeiti Light.ttc")
plt.rcParams.update({"axes.unicode_minus": False, "font.size": 11})
fig, axes = plt.subplots(2, 1, figsize=(14, 8), sharex=True, constrained_layout=True)
for ax, parent, mid, label, color in zip(
    axes,
    ["F067", "F055"],
    ["SF013", "SF036"],
    ["三因子不变，只提高年线系数", "新增一项期限利差变化，仍只有三因子"],
    ["#247d86", "#b67b35"],
    strict=True,
):
    dates = [date.fromisoformat(d) for d in curves[mid]]
    ax.plot(dates, list(curves[parent].values()), color="#8f99a3", lw=1.4, ls="--", label=parent + "（原基准）")
    ax.plot(dates, list(curves[mid].values()), color=color, lw=1.9, label=mid + "（仅研究）")
    q = audits[mid]["full"]
    ax.set_title(
        f"{mid}｜{label}\n日变化≤1分 {q['fraction_le1_lower_bound'] * 100:.2f}% · 最大 {q['max_move']:.2f}分 · 中央90%跨度 {q['central_range']:.2f}分",
        fontproperties=font,
        fontsize=12,
        loc="left",
        pad=10,
    )
    ax.axhspan(0, 0.5, color="#eef0f3")
    ax.axhspan(9.5, 10, color="#eef0f3")
    ax.set_ylim(-0.1, 10.2)
    ax.set_yticks([0, 2, 4, 6, 8, 10])
    ax.set_ylabel("价值分", fontproperties=font)
    ax.grid(alpha=0.2)
    ax.legend(prop=font, loc="upper right")
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
axes[-1].xaxis.set_major_locator(mdates.MonthLocator(interval=3))
axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
fig.suptitle(
    "F055/F067简单结构的两条改进方向\n563020严格原生431日，2025-01-02—2026-10-16；收益评估仍截至9月30日，线上未改",
    fontproperties=font,
    fontsize=15,
)
fig.savefig(OUT / "simple-frontier-scores.png", dpi=150, bbox_inches="tight")
fig.savefig(OUT / "simple-frontier-scores.svg", bbox_inches="tight")
print("saved plot")

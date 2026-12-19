# ruff: noqa: E402
"""Plot frozen current native curves without modifying economic evidence."""

import json
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-integration-v23"
curves = json.loads((OUT / "native-current-curves.json").read_text())
curves.update(json.loads((OUT / "two-factor-current-curves.json").read_text()))
audits = json.loads((OUT / "native-current-audits.json").read_text())
audits.update(json.loads((OUT / "two-factor-current-audits.json").read_text()))
font = FontProperties(fname="/System/Library/Fonts/STHeiti Light.ttc")
plt.rcParams.update({"axes.unicode_minus": False, "font.size": 11})
fig, axes = plt.subplots(3, 1, figsize=(14, 10.5), sharex=True, constrained_layout=True)
for ax, parent, mid, label, color in zip(
    axes,
    ["SF036", "SF008", "SF013"],
    ["SG010", "SG041", "SG043"],
    ["三项线性：年线＋股息率＋期限利差变化", "两项输入：年线非对称映射＋股息率", "三项：两项模型再加期限利差变化"],
    ["#247d86", "#b67b35", "#6071a1"],
    strict=True,
):
    dates = [date.fromisoformat(d) for d in curves[mid]]
    ax.plot(dates, list(curves[parent].values()), color="#969fa7", lw=1.3, ls="--", label=parent + "（父模型）")
    ax.plot(dates, list(curves[mid].values()), color=color, lw=1.8, label=mid + "（仅研究）")
    q = audits[mid]["full"]
    ax.set_title(
        f"{mid}｜{label}\n日变化≤1分 {q['fraction_le1_lower_bound'] * 100:.2f}% · 最大 {q['max_move']:.2f}分 · 中央90%跨度 {q['central_range']:.2f}分",
        fontproperties=font,
        fontsize=12,
        loc="left",
        pad=8,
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
    "三因子内整合：收益、防守与简单结构的取舍\n严格原生431日，2025-01-02—2026-10-16；经济评估仍截至9月30日，线上未改",
    fontproperties=font,
    fontsize=15,
)
fig.savefig(OUT / "integration-score-comparison.png", dpi=150, bbox_inches="tight")
fig.savefig(OUT / "integration-score-comparison.svg", bbox_inches="tight")
print("plot saved")

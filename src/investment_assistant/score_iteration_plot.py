"""Portable research plot; a new candidate always shows scores and outcomes."""

import math
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image, ImageDraw, ImageFont


def render(path, daily, baseline, outcomes, *, title, status):
    font = "/System/Library/Fonts/Hiragino Sans GB.ttc"
    if not Path(font).exists():
        font = "DejaVuSans.ttf"
    fonts = {k: ImageFont.truetype(font, s) for k, s in [("title", 28), ("body", 20), ("small", 17)]}
    im = Image.new("RGB", (1600, 1150), "white")
    d = ImageDraw.Draw(im)
    ink, blue, gray = "#263d47", "#157d8b", "#9aa6ac"

    def text(x, y, s, size="body", color=ink):
        d.text((x, y), s, font=fonts[size], fill=color)

    text(45, 20, title, "title")
    text(45, 65, "Status: " + status + " | native dates retained; historical development only")
    dates = list(daily.date)
    first, last = [pd.Timestamp(x).toordinal() for x in [dates[0], dates[-1]]]

    def panel(box, low, high, label):
        left, t, r, b = box

        def xy(day, value):
            return left + (pd.Timestamp(str(day)).toordinal() - first) / max(1, last - first) * (r - left), b - (
                value - low
            ) / max(1e-12, high - low) * (b - t)

        text(left, t - 32, label)
        for v in np.linspace(low, high, 6):
            y = xy(dates[0], v)[1]
            d.line((left, y, r, y), fill="#e0e8eb")
            text(left - 60, y - 10, f"{v:.1f}", "small", gray)
        return xy

    def series(xy, days, values, color):
        previous = None
        for day, value in zip(days, values, strict=True):
            if pd.isna(value):
                previous = None
                continue
            point = xy(day, float(value))
            if previous is None:
                d.point(point, fill=color)
            else:
                d.line([previous, point], fill=color, width=2)
            previous = point

    xy = panel((100, 150, 1530, 410), 0, 10, "Daily score: gray=before, blue=candidate")
    for frame, color in [(baseline, gray), (daily, blue)]:
        series(xy, frame.date, frame.score, color)
    text(100, 425, dates[0] + " — " + dates[-1], "small")
    counts = np.histogram(daily.score, bins=np.arange(0, 11, 2))[0] / len(daily)
    text(100, 485, "Five fixed score bands: share of all native days")
    for i, v in enumerate(counts):
        x = 110 + i * 280
        d.rectangle((x, 735 - float(v) * 200, x + 180, 735), fill=blue)
        text(x, 740, f"{2 * i}–{2 * i + 2}: {v * 100:.1f}%")
    if len(outcomes) and outcomes.simple_excess.notna().any():
        f = outcomes.dropna(subset=["simple_excess"])
        vals = f.simple_excess.to_numpy() * 100
        if len(vals):
            lo, hi = math.floor(vals.min() / 10) * 10, math.ceil(vals.max() / 10) * 10
            xy = panel((100, 855, 1530, 1055), lo, hi, "Subsequent one-year cash-excess return (%); NOT strategy NAV")
            series(xy, outcomes.signal_date, outcomes.simple_excess * 100, blue)
    else:
        text(100, 880, "No complete mature native one-year outcomes; not an observed zero return.")
    text(
        100,
        1100,
        "Strict order/G, ordinary bands, distribution, strategy and independence are separate checks.",
        "small",
    )
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    im.save(path)

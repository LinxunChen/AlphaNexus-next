"""Small, structured score-input disclosure; audit details stay in the dialog."""

from datetime import date, timedelta
from html import escape

import pandas as pd
from pandas.tseries.holiday import USFederalHolidayCalendar

from .market_clock import sessions
from .score_usage import input_usage
from .time_presentation import date_html


def holiday_carry(row: dict, model_version: str | None) -> bool:
    """Recognize a verified Fed holiday gap, without changing model eligibility."""
    if model_version != "QQQM-R006-v1" or row.get("series_id") not in {"T10YIE", "DGS1MO", "DGS2", "DGS5"}:
        return False
    adopted, observed, lag = row.get("adopted_session"), row.get("observation_date"), row.get("lag_sessions")
    if not adopted or not observed or lag not in {1, 2}:
        return False
    start = (date.fromisoformat(adopted) - timedelta(days=31)).isoformat()
    days = sessions(start, adopted)
    if len(days) <= lag:
        return False
    # A raw observation must precede the (lag-th) session counted back from adoption.
    exclusive = pd.Timestamp(days[-lag])
    end = exclusive - pd.Timedelta(days=1)
    holidays = USFederalHolidayCalendar().holidays(start, end)
    latest_exchange_day = pd.Timestamp(days[-lag - 1])
    valid = pd.bdate_range(start, end).difference(holidays)
    return latest_exchange_day in holidays and len(valid) > 0 and observed == valid[-1].date().isoformat()


def usage_details(score: dict) -> str:
    usage = input_usage(score)
    # Scheduled non-publication and old comparison endpoints are not current
    # freshness problems. Keep their actual ages in the original-input dialog.
    current = [row for row in usage["carried"]
               if not row["historical"] and not row.get("on_schedule") and not holiday_carry(row, score.get("model_version"))]
    if not current and not usage["unknown"]:
        return ""
    # One source can feed several factors. Show it once, with all affected factors.
    items: dict[tuple, dict] = {}
    for row in current:
        key = tuple(row.get(k) for k in ("series_id", "observation_date", "adopted_session", "carry_sessions", "limit", "historical"))
        if key not in items:
            items[key] = {**row, "factors": []}
        if row["factor"] not in items[key]["factors"]:
            items[key]["factors"].append(row["factor"])
    title = f'{len(items)}项输入待更新' if items else "输入更新待核验"
    cards = []
    for row in items.values():
        if row["remaining"] is None:
            quota = "延用上限待核验"
        elif row["remaining"]:
            quota = f'当次剩余 {row["remaining"]} 期'
        else:
            quota = "已到延用上限"
        limit = str(row["limit"]) if row["limit"] is not None else "待核验"
        cards.append(f'''<article class="input-usage-item"><header><strong>{escape(row["label"])}</strong><span>按规则沿用</span></header>
<dl><div><dt>数据日期</dt><dd>{date_html(row.get("observation_date"), score.get("date"))}</dd></div>
<div><dt>模型采用日</dt><dd>{date_html(row.get("adopted_session"), score.get("date"))}</dd></div></dl>
<p class="input-usage-factor">影响因子 · {escape("、".join(row["factors"]))}</p>
<div class="input-usage-quota"><span>额外沿用 <strong>{row["carry_sessions"]}/{limit}</strong> 期</span><strong>{quota}</strong></div></article>''')
    note = '<p class="input-usage-footnote">余量按本次模型采用日计算，1期为1个交易日。</p>' if items else ""
    unknown = '<p class="input-usage-unknown">部分输入缺少采用记录，不能确认延用情况。</p>' if usage["unknown"] else ""
    return (f'<details class="score-input-usage"><summary>{title}<span aria-hidden="true">⌄</span></summary>'
            f'<div class="input-usage-content">{"".join(cards)}{note}{unknown}</div></details>')

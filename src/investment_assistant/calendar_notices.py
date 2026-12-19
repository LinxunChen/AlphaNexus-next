"""Parse public annual schedules as data. No script or links from the sites are executed."""

import json
import re
from collections import defaultdict
from datetime import date, timedelta

from bs4 import BeautifulSoup

MONTHS = "January February March April May June July August September October November December".split()
WEEK = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def html(raw):
    return BeautifulSoup(raw.decode("utf-8-sig"), "html.parser")


def chinese(raw):
    return re.sub(r"\s+", "", html(raw).get_text()).replace("(", "（").replace(")", "）").replace(":", "：")


def mainland(raw, year):
    text = chinese(raw)
    title = re.search(rf"{year}年(?:部分节假日)?休市安排", text)
    require(title, "缺少年度休市公告")
    text = text[title.end() :]
    day = r"(\d{1,2})月(\d{1,2})日（星期([一二三四五六日天])）"
    holidays = set()
    labels = set()
    pattern = r"(元旦|春节|清明节?|劳动节|端午节?|中秋节?(?:、国庆节)?|国庆节(?:、中秋节)?)：" + day
    pattern += r"(?:至" + day + r")?休市[，,]" + day + r"起照常开市"

    def checked(m, d, w):
        value = date(int(year), int(m), int(d))
        require("一二三四五六日"[value.weekday()] == w.replace("天", "日"), "公告星期不符")
        return value

    for item in re.findall(pattern, text):
        labels.update(k.removesuffix("节") if k != "春节" else k for k in item[0].split("、"))
        start = checked(*item[1:4])
        end = checked(*item[4:7]) if item[4] else start
        resume = checked(*item[7:10])
        require(
            0 <= (end - start).days <= 15 and 1 <= (resume - end).days <= 3 and resume.weekday() < 5, "假期范围不符"
        )
        while start < resume:
            if start.weekday() < 5:
                require(start <= end and start not in holidays, "休市日期冲突")
                holidays.add(start)
            start += timedelta(days=1)
    require(
        labels == set("元旦 春节 清明 劳动 端午 中秋 国庆".split()) and 10 <= len(holidays) <= 30, "沪深休市安排不完整"
    )
    return sorted(d.isoformat() for d in holidays)


def nbs(raw):
    text = chinese(raw)
    year = int(re.search(r"(\d{4})年国家统计局主要统计信息发布日程表", text)[1])
    part = text.split("工业生产者价格指数月度报告", 1)[1]
    dates = re.match(r"(?:\d{1,2}/[一二三四五六日]){12}(?:9：30){12}", part)
    require(dates, "PPI 发布表缺期或发布时间变动")
    out = {}
    for month, (d, w) in enumerate(re.findall(r"(\d{1,2})/([一二三四五六日])", dates[0]), 1):
        day = date(year, month, int(d))
        require("一二三四五六日"[day.weekday()] == w, "PPI 发布星期不符")
        reference = day.replace(day=1) - timedelta(days=1)
        out[reference.strftime("%Y-%m")] = day.isoformat()
    return {str(year): out}


def english_day(year, month, number):
    return date(int(year), MONTHS.index(month) + 1, int(number))


def cboe(raw):
    out = {}
    for table in html(raw).find_all("table"):
        title = table.find_previous(["h2", "h3", "h4"])
        label = title and re.fullmatch(r"(\d{4}) Options Holiday Schedule", title.get_text(" ", strip=True))
        if not label:
            continue
        year = label[1]
        rows = table.select("tr")
        require("Regular Trading Hours" in rows[0].text, "缺少常规交易时段")
        days = []
        for row in rows[1:]:
            _, day, regular, _ = [c.get_text(" ", strip=True) for c in row.select("td,th")]
            if regular == "None":
                days.append(english_day(year, *day.split()).isoformat())
            else:
                require("Early Close" in row.text and "09:30" in regular, "未知期权时段")
        require(len(days) == len(set(days)) and 9 <= len(days) <= 11 and year not in out, "期权休市表不完整")
        out[year] = sorted(days)
    require(out, "没有期权休市表")
    return out


def nyse(raw):
    doc = html(raw)
    rows = doc.find("table").select("tr")
    years = [c.get_text(strip=True) for c in rows[0].select("th,td")][1:]
    require(all(re.fullmatch(r"20\d\d", y) for y in years) and len(rows) == 11, "NYSE 年表不完整")
    out = {year: dict(closed=[], early=[]) for year in years}
    for row in rows[1:]:
        for year, cell in zip(years, row.select("td"), strict=True):
            text = cell.get_text(" ", strip=True)
            if text.startswith("—"):
                continue
            match = re.match(r"(\w+), (\w+) (\d{1,2})\b", text)
            day = english_day(year, match[2], match[3])
            require(WEEK[day.weekday()] == match[1], "NYSE 星期不符")
            out[year]["closed"].append(day.isoformat())
    for p in doc.select("p"):
        if "close early at" not in p.text:
            continue
        require("1:00 p.m." in p.text, "NYSE 提前收盘时间变化")
        for m, d, year in re.findall(r"([A-Z][a-z]+) (\d+), (20\d\d)", p.text):
            if year in out:
                day = english_day(year, m, d).isoformat()
                if day not in out[year]["early"]:
                    out[year]["early"].append(day)
    for row in out.values():
        row["early"].sort()
        require(len(set(row["closed"])) >= 9 and row["early"], "NYSE 休市或半日市缺失")
    return out


def _us_section(doc):
    # SIFMA renders inactive year tabs as JSON records. Resolve only the US section.
    prefix = "self.__next_f.push("
    chunks = [
        json.loads(s[len(prefix) : s.rindex(")")])[1]
        for script in doc.find_all("script")
        if (s := script.string or "").startswith(prefix + "[1,")
    ]
    records = {}
    for line in "".join(chunks).splitlines():
        key, _, body = line.partition(":")
        if body.startswith("["):
            try:
                records[key] = json.loads(body)
            except json.JSONDecodeError:
                continue

    def strings(node, depth=0):
        require(depth < 56, "债市年表嵌套异常")
        if isinstance(node, dict):
            yield from strings(node.get("children"), depth + 1)
        elif isinstance(node, list):
            for item in node[3:] if node and node[0] == "$" else node:
                yield from strings(item, depth + 1)
        elif isinstance(node, str):
            if node.startswith("$L"):
                yield from strings(records[node[2:]], depth + 1)
            elif node and not node.startswith("$"):
                yield node.strip()

    for row in records.values():
        if '"id": "us"' in json.dumps(row):
            labels = list(strings(row))
            if labels and labels[0] == "U.S. Holiday Recommendations":
                return labels
    raise ValueError("未找到美国债市独立年表")


def sifma(raw, *, archive=False):
    doc = html(raw)
    labels = list(doc.stripped_strings) if archive else _us_section(doc)
    if archive:
        require("U.S. Holiday Archive" in doc.title.text, "美国债市归档身份不符")
    days = defaultdict(lambda: {"closed": set(), "early": set()})
    for label in labels:
        match = re.fullmatch(r"(Early Close \(.+?\): )?(\w+), (\w+) (\d+), (20\d\d)", label.strip())
        if not match:
            continue
        day = english_day(match[5], match[3], match[4])
        require(WEEK[day.weekday()] == match[2], "美国债市星期不符")
        if day.weekday() < 5:
            days[match[5]]["early" if match[1] else "closed"].add(day.isoformat())
    out = {}
    for year, values in days.items():
        closed, early = values["closed"], values["early"]
        if (archive and year < "2028") or len(closed) < 9:
            continue  # the adjacent year can contain just New Year's Day
        require(
            not closed & early
            and 10 <= len(closed) <= 13
            and len(early) >= 3
            and {1, 2, 5, 6, 7, 9, 10, 11, 12} <= {int(d[5:7]) for d in closed | early},
            "美国债市年表不完整",
        )
        out[year] = dict(closed=sorted(closed), early=sorted(early))
    require(out, "美国债市无完整年度")
    return out

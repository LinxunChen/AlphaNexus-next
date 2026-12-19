"""Verified public extensions for independent installations. Never extrapolate CN closures."""

import fcntl
import hashlib
import json
import os
import re
import threading
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from exchange_calendars.exchange_calendar_xnys import XNYSExchangeCalendar

from . import calendar_notices as parse
from .calendar_notices import require

ROOT = Path(__file__).resolve().parents[2]
# Managed releases link the primary ledger, but each release has its own code tree.
DATA = (ROOT / "data/runtime.sqlite").resolve().parent if (ROOT / "release-id.json").is_file() else ROOT / "data"
STORE = DATA / "local-artifacts/market-calendars"
LOCAL = ZoneInfo("Asia/Shanghai")
SSE = "https://www.sse.com.cn"
SH_LIST = SSE + "/disclosure/dealinstruc/closed/list/"
SZ_LIST = "https://www.szse.cn/disclosure/notice/general/"
SOURCES = {
    "CN": SSE + "/disclosure/dealinstruc/closed/",
    "US": "https://www.nyse.com/trade/hours-calendars",
    "bonds": "https://www.sifma.org/resources/guides-playbooks/holiday-schedule",
    "archive": "https://www.sifma.org/resources/guides-playbooks/us-holiday-archive",
    "options": "https://www.cboe.com/about/hours/us-options/",
    "ppi": "https://www.stats.gov.cn/sj/fbrc/bnxxfb/",
}
PARSERS = {
    "US": parse.nyse,
    "bonds": parse.sifma,
    "options": parse.cboe,
    "ppi": parse.nbs,
    "archive": lambda raw: parse.sifma(raw, archive=True),
}


def _now():
    return datetime.now(UTC)


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _bytes(value):
    return json.dumps(value, sort_keys=True, allow_nan=False).encode()


def _put(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(raw)
        tmp.flush()
        os.fsync(tmp.fileno())
        if path.suffix == ".sha256" or path.name == "status.json":
            # Use a separate link so NamedTemporaryFile can clean up its own name.
            link = Path(tmp.name + ".new")
            os.link(tmp.name, link)
            os.replace(link, path)
        elif path.exists():
            require(path.read_bytes() == raw, "日历原件已变化")
        else:
            os.link(tmp.name, path)


def _download(url):
    with requests.Session() as client:
        client.trust_env = False
        with client.get(url, stream=True, allow_redirects=False, timeout=(5, 12)) as response:
            require(response.status_code == 200, f"公开日历 HTTP {response.status_code}")
            raw = response.raw.read(4_000_001, decode_content=True)
            require(0 < len(raw) <= 4_000_000, "日历正文为空或过大")
            return raw


def _sh(year, get):
    path = re.compile(r"/disclosure/announcement/general/c/c_\d{8}_\d+\.shtml")
    pages = re.search(rb"createPageHTML\(\s*'paging',\s*(\d+)", get(SH_LIST))
    for page in range(int(pages[1]) if pages else 1):
        doc = parse.html(get(SH_LIST + (f"s_list_{page + 1}.shtml" if page else "")))
        for link in doc.select("a[href]"):
            if path.fullmatch(link["href"]) and re.fullmatch(
                rf"关于(?:上海证券交易所)?{year}年部分节假日休市安排的通知", link.get_text(strip=True)
            ):
                return SSE + link["href"]
    raise ValueError("上交所年度公告尚未查到")


def _sz(year, get):
    # The SZSE index contains local article paths in JavaScript string literals.
    pattern = r"var curHref\s*=\s*'\./(t\d{8}_\d+\.html)';.{0,800}?var curTitle\s*=\s*'([^']+)'"
    pages = re.search(rb"pageCount\s*:\s*(\d+)", get(SZ_LIST + "index.html"))
    for page in range(int(pages[1]) if pages else 1):
        name = "index.html" if not page else f"index_{page}.html"
        pairs = re.findall(pattern, get(SZ_LIST + name).decode("utf-8"), re.S)
        for path, title in pairs:
            if re.fullmatch(rf"关于(?:深圳证券交易所)?{year}年部分节假日休市安排的通知", title):
                return SZ_LIST + path
        if not pairs or max(int(path[1:5]) for path, _ in pairs) < int(year) - 1:
            break
    raise ValueError("深交所年度公告尚未查到")


def _parse(feed, year, bodies):
    if feed == "CN":
        left, right = bodies
        sh = parse.mainland(left, year)
        require(sh == parse.mainland(right, year), "沪深交易所公告冲突")
        return sh
    return PARSERS[feed](bodies[0])[year]


def _check(feed, year, value):
    if feed in {"US", "options", "bonds", "archive"}:
        start, end = year + "-01-01", year + "-12-31"
        cal = XNYSExchangeCalendar(start=start, end=end)
        closed = pd.bdate_range(start, end).difference(cal.sessions).strftime("%Y-%m-%d")
    # A truncated table can still pass a row count. Cross-check common holidays
    # without using the equity schedule to fill in a missing notice.
    if feed == "options":
        require(sorted(closed) == value, "期权常规休市日与美股日历不一致")
    if feed in {"bonds", "archive"}:
        dates = set(value["closed"]) | set(value["early"])
        require(set(closed) <= dates, "债市公告缺少共同假日")
        require(any(d.startswith(year + "-10-") for d in value["closed"]), "债市公告缺少十月假日")
        if datetime(int(year), 11, 11).weekday() != 5:
            require(sum(d.startswith(year + "-11-") for d in value["closed"]) >= 2, "债市公告缺少十一月假日")
    if feed == "US":
        require(
            sorted(closed) == value["closed"]
            and sorted(cal.early_closes.strftime("%Y-%m-%d")) == value["early"],
            "NYSE 与交易规则不一致，需核对交易时段",
        )
    if feed == "CN" and year <= "2027":
        from .cn_exchange_calendar import MainlandCalendar2027

        original = MainlandCalendar2027.precomputed_holidays()
        require(
            sorted(original[(original.year == int(year)) & (original.weekday < 5)].strftime("%Y-%m-%d")) == value,
            "沪深年度安排与随附版本不符，保留旧版待核对",
        )
    if feed == "bonds" and year in ("2026", "2027"):
        from .gold_treasury import _baseline

        for key in ("closed", "early"):
            require(value[key] == sorted(d for d in _baseline()[key] if d.startswith(year)), "债市公告与已核验版本冲突")
    if feed == "options" and year in ("2026", "2027"):
        from .source_calendars import CBOE_RTH_CLOSED

        require(value == sorted(d for d in CBOE_RTH_CLOSED if d.startswith(year)), "期权公告冲突")
    if feed == "ppi" and year == "2026":
        events = json.loads((ROOT / "config/methods/index-calendar.json").read_bytes())["release_events"]
        require(
            value == {e["reference_month"]: e["scheduled_ppi"] for e in events if e["scheduled_ppi"].startswith(year)},
            "PPI 发布安排与历史不一致",
        )


def _blob(store, key):
    require(re.fullmatch("[a-f0-9]{64}", key), "日历摘要格式无效")
    raw = (store / "objects" / key).read_bytes()
    require(_hash(raw) == key, "日历原件指纹不符")
    return raw


@lru_cache(maxsize=8)
def _load(store, key):
    if not key:
        return {}
    entries = json.loads(_blob(store, key))
    for year, entry in entries.items():
        sources = entry["sources"]
        raw = [_blob(store, item["sha256"]) for item in sources]
        require(entry["value"] == _parse(entry["feed"], year, raw), "日历与公告不一致")
        _check(entry["feed"], year, entry["value"])
    return entries


@lru_cache(maxsize=32)
def _pointer(path, modified, inode):
    return path.read_text().strip()


def _id(feed):
    path = STORE / (feed + ".sha256")
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ""
    return _pointer(path, stat.st_mtime_ns, stat.st_ino)


def entries(feed):
    return _load(STORE, _id(feed))


def _add(feed, values, sources, now):
    name = "bonds" if feed == "archive" else feed
    previous = entries(name)
    records = dict(previous)
    for year, value in values.items():
        if year < "2026":
            continue
        if year in previous:
            require(previous[year]["value"] == value, "公告与已保存版本冲突，未覆盖")
            continue
        _check(feed, year, value)
        documents = []
        for url, raw in sources:
            sha = _hash(raw)
            _put(STORE / "objects" / sha, raw)
            documents.append(dict(url=url, sha256=sha))
        records[year] = dict(value=value, feed=feed, received_at=now.isoformat(), sources=documents)
    if records != previous:
        raw = _bytes(records)
        key = _hash(raw)
        _put(STORE / "objects" / key, raw)
        _load(STORE, key)
        _put(STORE / (name + ".sha256"), key.encode())


def _extend_cn(get, now):
    latest = get(SOURCES["CN"])
    year = int(re.search(r"(20\d\d)年休市安排", parse.chinese(latest))[1])
    require(year >= 2026, "沪市年度安排已过期")
    # Exchanges can publish next year's notice before the annual landing page rolls over.
    newest = year
    local = now().astimezone(LOCAL)
    if year <= local.year and (year < local.year or local.month == 12):
        listing = parse.html(get(SH_LIST))
        for link in listing.select("a[href]"):
            match = re.fullmatch(r"关于(?:上海证券交易所)?(20\d\d)年部分节假日休市安排的通知", link.get_text(strip=True))
            if match:
                newest = max(newest, int(match[1]))
    require(newest <= max(year, local.year + 1), "上交所公告年度超界")
    for y in range(2027, newest + 1):
        if y != year and str(y) in entries("CN"):
            continue
        sh = SOURCES["CN"] if year == y else _sh(y, get)
        sz = _sz(y, get)
        docs = [(sh, get(sh)), (sz, get(sz))]
        value = _parse("CN", str(y), [raw for _, raw in docs])
        _add("CN", {str(y): value}, docs, now())
    if year == 2026:
        _check("CN", "2026", parse.mainland(latest, 2026))


def _extend(feed, get, now):
    if feed == "CN":
        _extend_cn(get, now)
        return
    url = SOURCES[feed]
    raw = get(url)
    values = PARSERS[feed](raw)
    if feed == "bonds" and any(str(y) not in entries(feed) for y in range(2028, int(min(values)))):
        _extend("archive", get, now)
    _add(feed, values, [(url, raw)], now())


def _status():
    file = STORE / "status.json"
    return json.loads(file.read_bytes()) if file.is_file() else {}


def refresh(*, force=False, fetch=None, clock=None):
    fetch = fetch or _download
    clock = clock or _now
    require(STORE.resolve() == STORE, "日历目录不允许链接")
    STORE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STORE / "refresh.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "updating"}
        last = _status()
        if not force and last.get("retry_at") and clock() < datetime.fromisoformat(last["retry_at"]):
            return last
        errors = {}
        get = lru_cache(maxsize=64)(fetch)
        for name in ("CN", "bonds", "US", "options", "ppi"):
            try:
                _extend(name, get, clock)
            except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError, RuntimeError) as exc:
                # Do not log provider payloads, user paths, or transport details.
                errors[name] = (
                    type(exc).__name__
                    if not str(exc).startswith(
                        ("公开日历 HTTP", "沪深", "深交所", "上交所", "债市", "期权", "NYSE", "PPI", "公告与")
                    )
                    else str(exc)[:80]
                )
        end = clock()
        state = dict(
            checked_at=end.isoformat(), errors=errors, retry_at=(end + timedelta(hours=6 if errors else 24)).isoformat()
        )
        _put(STORE / "status.json", _bytes(state))
        return state


def _extensions(name):
    rows = entries(name)
    year = 2028
    while str(year) in rows:
        yield rows[str(year)]["value"]
        year += 1


def mainland_days():
    return tuple(d for year in _extensions("CN") for d in year)


def bonds(base):
    extended = {**base, "closed": list(base["closed"]), "early": list(base["early"])}
    for n, row in enumerate(_extensions("bonds"), 2028):
        for key in ("closed", "early"):
            extended[key].extend(row[key])
        extended["last"] = f"{n}-12-31"
    return extended


def option_days():
    return frozenset(d for row in entries("options").values() for d in row["value"])


def ppi_schedule():
    return {
        m: {"scheduled_ppi": d}
        for year, row in entries("ppi").items()
        if year > "2026"
        for m, d in row["value"].items()
    }


def status():
    from .gold_treasury import _baseline

    year = _now().astimezone(LOCAL).year
    through = {
        "CN": 2027 + len(list(_extensions("CN"))),
        "bonds": int(bonds(_baseline())["last"][:4]),
        "US": int(max(entries("US"), default="0")),
        "options": int(max(entries("options"), default="2027")),
        "ppi": int(max(entries("ppi"), default="2026")),
    }
    return dict(
        _status(),
        through=through,
        cn_2027_provisional="2027" not in entries("CN"),
        review=[name for name, last in through.items() if last <= year],
        editions={k: _id(k) for k in through},
    )


_thread = None


def schedule():
    """No network on the worker's scoring thread. Readers pick up new versions automatically."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    last = _status()
    if last.get("retry_at") and _now() < datetime.fromisoformat(last["retry_at"]):
        return
    _thread = threading.Thread(target=refresh, name="annual-calendar", daemon=True)
    _thread.start()

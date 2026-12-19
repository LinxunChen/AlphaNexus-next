"""BRK-B own Yahoo bars and versioned original issuer/SEC quarterly evidence."""

import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pandas as pd
from bs4 import BeautifulSoup

from . import brkb_x_model as model
from .dashboard_sources import DashboardSources, _http_bytes, _http_json, berkshire_filing
from .pipeline import digest
from .source_inputs import capture_fred_evidenced, collect_fred_capture

SOURCE_VERSION = "berkshire-original-quarter-v1"


def release_urls(menu, menu_url):
    """Issuer menus may link dates rather than titles; inspect each item, not the page."""
    result = []
    for link in BeautifulSoup(menu, 'html.parser').find_all('a', href=True):
        context = link.find_parent('tr') or link.find_parent('li') or link.parent
        if context is None:
            continue
        title = context.get_text(' ', strip=True)
        if len(title) > 1600 or not re.search(r'earnings|results', title, re.I):
            continue
        if re.search(r'information regarding|release information|will be (posted|released)', title, re.I):
            continue
        url = urljoin(menu_url, link['href'])
        parsed = urlparse(url)
        if (parsed.scheme == 'https' and parsed.hostname == 'www.berkshirehathaway.com'
                and not parsed.username and not parsed.password and not parsed.query
                and parsed.path.lower().endswith('.pdf') and url not in result):
            result.append(url)
    return result[:8]


def canonical_filing_sha(raw):
    # SEC appends a request-specific empty external security script. Financial
    # content must otherwise be byte-identical; keep both original raw hashes.
    cleaned = re.sub(rb"<script\b(?=[^>]*\bsrc=)[^>]*>\s*</script>", b"", raw, flags=re.I)
    return hashlib.sha256(cleaned).hexdigest()


def parse_release(text, year, quarter):
    flat = " ".join(text.split())
    if not re.search(r"earnings are stated on an after\s*[- ]\s*tax basis", flat, re.I) or not re.search(r"dollar amounts are in millions", flat, re.I):
        raise ValueError("发行人公告税后口径或百万美元单位未认证")
    match = re.search(r"FOR IMMEDIATE RELEASE\s+([A-Z][a-z]+)\s*(\d{1,2}),\s*(20\d\d)", flat)
    if not match:
        raise ValueError("发行人公告缺原始发布日期")
    released = datetime.strptime(f"{match[1]} {match[2]}, {match[3]}", "%B %d, %Y").date().isoformat()
    parts = re.split(r"An analysis of Berkshire[’']s operating earn\s*ings", text, flags=re.I)
    if len(parts) != 2:
        raise ValueError("发行人经营盈利桥接表缺失/不唯一")
    quarter_words = {1: r"first quarter", 2: r"second quarter", 3: r"third quarter", 4: r"fourth quarter|full year"}
    if not re.search(quarter_words[quarter], flat, re.I) or str(year) not in parts[0]:
        raise ValueError("公告季度/年份与SEC不符")

    def row(lines, pattern):
        found = []
        for line in lines:
            m = re.search(pattern, line, re.I)
            if not m:
                continue
            tail = re.sub(r"^\s*\(\d\)\s*\.{2,}", "", line[m.end() :]).lstrip(" .…*$")
            if re.search("[A-Za-z]", tail):
                continue
            tokens = re.findall(r"\(\s*\d[\d,]*(?:\.\d+)?\s*\)|\d[\d,]*(?:\.\d+)?|[—–]", tail)
            vals = [
                0.0 if v in ["—", "–"] else (-1 if "(" in v else 1) * float(re.sub(r"[,()\s]", "", v)) for v in tokens
            ]
            if len(vals) == (2 if quarter == 1 else 4):
                found.append(vals)
        if not found or any(r != found[0] for r in found[1:]):
            raise ValueError("发行人利润表行缺失或冲突：" + pattern)
        return found[0]

    top = row(parts[0].splitlines(), r"^\s*Operating earnings")
    op = row(parts[1].splitlines(), r"^\s*Operating earnings")
    inv = row(parts[1].splitlines(), r"^\s*Insurance\s*[-–—]\s*investment income")
    if top != op:
        raise ValueError("发行人经营盈利总表/分部表不一致")
    col = 0 if quarter == 1 else 2
    return dict(
        release_date=released, reported_operating_ytd_million=op[col], investment_income_aftertax_ytd_million=inv[col]
    )


def sec_insurance_income(raw, quarter):
    soup = BeautifulSoup(raw, "html.parser")
    found = []
    col = 0 if quarter in [1, 4] else 2
    for table in soup.find_all("table"):
        text = table.get_text(" ", strip=True)
        if len(text) > 9000 or not all(w in text.lower() for w in ["underwriting", "insurance", "net earnings"]):
            continue
        for tr in table.find_all("tr"):
            cells = [t.get_text("", strip=True) for t in tr.find_all(["td", "th"], recursive=False)]
            idx = next((i for i, s in enumerate(cells) if re.search("[a-zA-Z]", s)), None)
            if idx is None or not re.match(r"Insurance\s*[-–—]\s*investment income", cells[idx], re.I):
                continue
            nums = re.findall(r"\(\s*\d[\d,]*\s*\)|-?\d[\d,]*|[—–]", " ".join(cells[idx + 1 :]).replace("$", ""))
            vals = [
                0.0 if s in ["—", "–"] else (-1 if "(" in s else 1) * float(re.sub(r"[,()\s]", "", s)) for s in nums
            ]
            if len(vals) > col:
                found.append(vals[col])
    if not found or len(set(found)) != 1:
        raise ValueError("SEC保险投资收益原始当年列不唯一")
    return found[0]


def review_amendment(raw, filing, original, original_raw, *, allow_revision=False):
    """A full amendment still has to reconcile with the issuer's after-tax release."""
    soup = BeautifulSoup(raw, 'html.parser')
    text = ' '.join(soup.stripped_strings)
    if not re.search(r'Berkshire\s+Hathaway', text, re.I):
        raise ValueError('SEC修订正文没有伯克希尔主体')
    if (filing['report_date'] != original['report_date']
            or filing['form'] != original['form'] + '/A' or filing['filed'] < original['filed']):
        raise ValueError('SEC修订申报的期间或原申报类型不符')
    period = date.fromisoformat(filing['report_date'])
    period_labels = (period.isoformat(), period.strftime('%B %d, %Y'), period.strftime('%B %d, %Y').replace(' 0',' '))
    dei = {str(tag.get('name','')).lower():tag.get_text(' ',strip=True) for tag in soup.select('[name]')
           if str(tag.get('name','')).lower().startswith('dei:')}
    reported = dei.get('dei:documentperiodenddate')
    cik = dei.get('dei:entitycentralindexkey')
    if (cik and cik.lstrip('0') != '1067983' or reported and reported not in period_labels
            or not any(label.lower() in text.lower() for label in period_labels)
            or filing['form'] not in text.upper() and dei.get('dei:amendmentflag','').lower() != 'true'):
        raise ValueError('SEC修订正文的报告期、主体或申报类型无法与提交记录对应')
    # Part III and exhibit-only amendments can explicitly leave every financial statement unchanged.
    note = re.search(r'explanatory note\b(.{1,5000})', text, re.I)
    statement = note.group(1) if note else ''
    purpose = re.search(r'(sole purpose|solely|only purpose).{0,240}(part iii|exhibit|certification|signature)', statement, re.I)
    unchanged = re.search(r'(does not|did not|has not|do not) (?:amend|modify|change|revise|restate)'
                          r'[^.;]{0,85}financial statements', statement, re.I)
    if re.search(r'\b(except|other than|restates?|restatements?|recalculat\w*)\b', statement, re.I):
        unchanged = None
    tags = soup.find_all(lambda tag: tag.name.split(':')[-1] == 'nonfraction' and
                         tag.get('name', '').startswith(('us-gaap:', 'brka:', 'brk:')))
    if purpose and unchanged and not tags:
        return '修订说明明确只补充非财务事项，财务报表未更改'
    try:
        amended = berkshire_filing(raw, filing)
        if allow_revision:
            sec_insurance_income(raw, pd.Period(filing['report_date'], freq='Q').quarter)
            return '完整财务修订，与同季度发行人原件核对后采用'
        previous = berkshire_filing(original_raw, original)
        quarter = pd.Period(filing['report_date'], freq='Q').quarter
        insurance = sec_insurance_income(raw, quarter)
        if (amended['equivalent_b_shares'] != previous['equivalent_b_shares']
                or insurance != sec_insurance_income(original_raw, quarter)):
            raise ValueError('期末等价B股数或保险投资收益发生变化')
        # Operating earnings is an issuer-defined non-GAAP field. Treat identical financial
        # tables as evidence only with an explicit statement covering the original results.
        if unchanged and purpose:
            return '修订说明确认报表不变，已逐项核对股数及保险投资收益'
        def tables(document):
            parsed = BeautifulSoup(document, 'html.parser')
            results = []
            for table in parsed.find_all('table'):
                contents = ' '.join(table.stripped_strings)
                if (str(period.year) in contents and re.search(r'in millions', contents, re.I)
                        and re.search(r'operating earnings\s+[$(\d]', contents, re.I)):
                    results.append(contents)
            return results
        baseline = tables(original_raw)
        if baseline and baseline == tables(raw):
            return '等价B股数、保险投资收益及经营盈利表与原版一致'
        raise ValueError('修订正文未证实经营盈利口径及金额保持一致')
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"SEC {filing['form']} {filing['report_date']} 修订影响待确认：{exc}") from exc


class BRKBInputs:
    history_purpose: str
    def __init__(self, cache, *, bundle=None, secrets_file=None, primary=None):
        self.primary = primary
        self.cache = Path(cache)
        self.bundle = Path(bundle or model.BUNDLE)
        self.secrets_file = secrets_file
        self.snapshot = None
        self._share_history = False

    def _archive(self):
        p = self.bundle / "financial-history.json"
        manifest = json.loads((self.bundle / "financial-history-manifest.json").read_text())
        if hashlib.sha256(p.read_bytes()).hexdigest() != manifest["sha256"]:
            raise ValueError("季度历史包指纹变化")
        return json.loads(p.read_text())

    def _submission_history(self, filings, start, target):
        """Read only SEC pages overlapping the period after the frozen baseline."""
        columns = ("form", "filingDate", "accessionNumber", "reportDate", "primaryDocument")
        pages = []
        merged = {}

        def include(table):
            for row in zip(*(table[k] for k in columns), strict=True):
                kind, day, key, _, document = row
                if kind not in ("10-Q", "10-K", "10-Q/A", "10-K/A") or day > target:
                    continue
                if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", key) or not re.fullmatch(r"[\w.\-]+", document):
                    raise ValueError("SEC 披露文件身份不符")
                if key in merged and merged[key] != row:
                    raise ValueError("SEC 分页披露记录冲突")
                merged[key] = row

        include(filings["recent"])
        for item in filings.get("files", []):
            first, last = item["filingFrom"], item["filingTo"]
            if date.fromisoformat(first) > date.fromisoformat(last):
                raise ValueError("SEC 分页时间区间倒置")
            if last <= start or first > target:
                continue
            name = item["name"]
            if not re.fullmatch(r"CIK0001067983-submissions-\d+\.json", name):
                raise ValueError("SEC 历史申报目录身份不符")
            table = _http_json("https://data.sec.gov/submissions/" + name)
            if not table["filingDate"] or not all(first <= d <= last for d in table["filingDate"]):
                raise ValueError("SEC 分页时间与目录不一致")
            include(table)
            path = self._save(json.dumps(table).encode(), ".json")
            pages.append(dict(name=name, sha256=path.stem, first=first, last=last))
        return {k: [r[i] for r in merged.values()] for i, k in enumerate(columns)}, pages

    def _financials(self, target):
        base = self._archive()
        self.cache.mkdir(parents=True, exist_ok=True)
        submissions = _http_json("https://data.sec.gov/submissions/CIK0001067983.json")
        if str(submissions.get("cik")).lstrip("0") != "1067983" or "BRK-B" not in submissions.get("tickers", []):
            raise ValueError("SEC主体不符")
        recent, pages = self._submission_history(submissions["filings"], base[-1]["filed"], target)
        eligible = []
        for i, form in enumerate(recent["form"]):
            if form in ["10-Q", "10-K", "10-Q/A", "10-K/A"] and recent["filingDate"][i] <= target:
                a = recent["accessionNumber"][i]
                eligible.append(
                    dict(
                        accession=a,
                        filed=recent["filingDate"][i],
                        form=form,
                        report_date=recent["reportDate"][i],
                        url="https://www.sec.gov/Archives/edgar/data/1067983/"
                        + a.replace("-", "")
                        + "/"
                        + recent["primaryDocument"][i],
                    )
                )
        if not eligible:
            raise ValueError("当前季度披露缺失")
        amendments = [r for r in eligible if r['form'].endswith('/A') and r['filed'] < target]
        eligible = [r for r in eligible if not r['form'].endswith('/A')]
        for amendment in amendments:
            if not any(r['report_date'] == amendment['report_date'] for r in eligible):
                eligible.extend(r for r in base if r['report_date'] == amendment['report_date']
                                and r.get('form', '') + '/A' == amendment['form'] and r.get('url'))
        if not eligible:
            raise ValueError('SEC 修订缺少对应季度原申报')
        latest = max(eligible, key=lambda r: (r["report_date"], r["filed"], r["accession"]))
        quarter = pd.Period(latest['report_date'], freq='Q')
        amendment_receipts = []
        updated = {}
        for filing in sorted(amendments, key=lambda r: (r['filed'], r['accession'])):
            if pd.Period(filing['report_date'], freq='Q') < quarter - 12:
                continue
            originals = [r for r in eligible if r['report_date'] == filing['report_date']
                         and r['form'] + '/A' == filing['form'] and r['filed'] <= filing['filed']]
            raw = _http_bytes(filing['url'], max_bytes=32 * 1024 * 1024)
            saved = self._save(raw, '.html')
            if len(originals) != 1:
                raise ValueError('修订财报无法唯一对应原季度文件，原件 ' + saved.stem)
            original = originals[0]
            original_raw = _http_bytes(original['url'], max_bytes=32 * 1024 * 1024)
            original_path = self._save(original_raw, '.html')
            try:
                conclusion = review_amendment(raw, filing, original, original_raw, allow_revision=target >= '2026-12-14')
                if conclusion.startswith('完整财务修订'):
                    period = filing['report_date']
                    if period in updated and updated[period]['filed'] == filing['filed']:
                        raise ValueError('同一天存在无法排序的财务修订')
                    updated[period] = filing
            except ValueError as exc:
                raise ValueError(str(exc) + '；SEC修订原件 ' + saved.stem) from exc
            amendment_receipts.append(dict(**filing, original_accession=original['accession'],
                amendment_sha256=saved.stem, original_sha256=original_path.stem, conclusion=conclusion))
        # All post-bootstrap periods must be present; no hidden gap after an outage.
        newer = [r for r in eligible if r["report_date"] > base[-1]["report_date"]]
        expected = pd.period_range(
            pd.Period(base[-1]["report_date"], freq="Q") + 1, pd.Period(latest["report_date"], freq="Q"), freq="Q"
        )
        if any(not any(pd.Period(r["report_date"], freq="Q") == p for r in newer) for p in expected):
            raise ValueError("季度增量缺失；须恢复完整当期原始披露")
        additions = []
        verification = []
        selected = {r['report_date']: r for r in newer + [latest]}
        selected.update(updated)
        for filing in sorted(selected.values(), key=lambda r: r["report_date"]):
            raw = _http_bytes(filing["url"], max_bytes=32 * 1024 * 1024)
            eq = berkshire_filing(raw, filing)
            q = pd.Period(filing["report_date"], freq="Q")
            known = next((r for r in base if r["report_date"] == filing["report_date"]), None)
            urls = [known["release_source"]["url"]] if known and known.get("release_source") else []
            if not urls:
                menu_url = f"https://www.berkshirehathaway.com/news/{q.year if q.quarter < 4 else q.year + 1}news.html"
                menu = _http_bytes(menu_url)
                self._save(menu, ".html")
                urls = release_urls(menu, menu_url)
            parsed = []
            parse_failures = []
            for url in urls:
                pdf = _http_bytes(url)
                p = self._save(pdf, ".pdf")
                process = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "from pypdf import PdfReader;import sys;print('\\n'.join(p.extract_text() for p in PdfReader(sys.argv[1]).pages))",
                        str(p),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                text = process.stdout
                self._save(text.encode(), ".txt")
                try:
                    v = parse_release(text, q.year, q.quarter)
                except ValueError:
                    if known:
                        raise
                    parse_failures.append({'candidate_sha256': hashlib.sha256(pdf).hexdigest(),
                                           'stage': 'release_parse', 'status': 'not_matching'})
                    continue
                filed = next(r['filed'] for r in eligible if r['report_date'] == filing['report_date'])
                if min(abs((date.fromisoformat(d) - date.fromisoformat(v["release_date"])).days)
                       for d in (filed, filing["filed"])) > 10:
                    continue
                parsed.append((v, url, hashlib.sha256(pdf).hexdigest()))
            if len(parsed) != 1:
                from .source_errors import SourceReadError
                receipt = {'kind': 'issuer_discovery_v1', 'target': target,
                           'report_date': filing['report_date'], 'candidates': urls,
                           'matched_count': len(parsed), 'parse_failures': parse_failures}
                capture = self._save(json.dumps(receipt, ensure_ascii=False).encode(), '.json')
                raise SourceReadError({'source': 'berkshire', 'api': 'issuer-news', 'symbol': model.SYMBOL,
                    'target': target, 'stage': 'discovery', 'classification': 'issuer_release_not_unique',
                    'retryable': False, 'candidate_count': len(urls), 'matched_count': len(parsed),
                    'capture': {'kind': 'issuer_discovery_v1', 'path': str(capture.resolve()),
                                'sha256': hashlib.sha256(capture.read_bytes()).hexdigest()}},
                    message='最新季度发行人原公告未唯一匹配；已保留候选与解析证据，暂停并保留旧记录')
            values, url, pdf_sha = parsed[0]
            if sec_insurance_income(raw, q.quarter) != values["investment_income_aftertax_ytd_million"]:
                raise ValueError("原SEC与发行人保险投资收益不一致")
            item = {
                **eq,
                **values,
                "effective_date": max(
                    eq["effective_date"], (date.fromisoformat(values["release_date"]) + timedelta(days=1)).isoformat()
                ),
                "release_source": dict(url=url, pdf_sha256=pdf_sha),
            }
            if known and target >= '2026-12-14':
                # Keep the report's original position in the trailing-quarter window.
                # New snapshots may use the amended values only after disclosure.
                if filing['report_date'] in updated:
                    item['revision_effective_date'] = item['effective_date']
                    if item['revision_effective_date'] > target:
                        raise ValueError('财报修订尚未到生效日')
                item['effective_date'] = known['effective_date']
                base = [item if r['report_date'] == item['report_date'] else r for r in base]
            elif known:
                manifest = json.loads((self.bundle / "financial-history-manifest.json").read_text())
                if canonical_filing_sha(raw) != manifest["canonical_filing_sha256"][known["accession"]]:
                    raise ValueError("财报正文变化超过空外链脚本，须重新审核")
                for key in [
                    "parent_equity_usd",
                    "equivalent_b_shares",
                    "reported_operating_ytd_million",
                    "investment_income_aftertax_ytd_million",
                    "effective_date",
                ]:
                    if item[key] != known[key]:
                        raise ValueError("原财报版本或经济口径变化：" + key)
            else:
                additions.append(item)
            self._save(raw, ".html")
            verification.append(
                dict(
                    accession=filing["accession"],
                    sec_sha256=eq["raw_sha256"],
                    issuer_pdf_sha256=pdf_sha,
                    release_url=url,
                )
            )
        reports = sorted(base + additions, key=lambda r: r["report_date"])
        receipt = dict(
            status="passed",
            checked_at=datetime.now(UTC).isoformat(),
            latest_report_date=latest["report_date"],
            latest_accession=reports[-1]["accession"],
            originals=verification,
            submissions_sha256=digest(submissions),
        )
        if pages:
            receipt["submission_pages"] = pages
        if amendment_receipts:
            receipt["amendments"] = amendment_receipts
        self._save(json.dumps(submissions).encode(), ".json")
        return dict(
            object="BRK-B_original_issuer_operating",
            unit="USD_million_current_B_shares",
            source="berkshire_issuer+sec_edgar",
            source_version=SOURCE_VERSION,
            collected_at=receipt["checked_at"],
            reports=reports,
            verification=receipt,
        )

    def _save(self, raw, suffix):
        self.cache.mkdir(parents=True, exist_ok=True)
        p = self.cache / (hashlib.sha256(raw).hexdigest() + suffix)
        if not p.exists():
            p.write_bytes(raw)
        return p

    def market_capture(self, target):
        price = DashboardSources(self.cache / "prices")
        start = model.HISTORY_START
        if getattr(self, '_share_history', False):
            from .dashboard_sources import ASSET_BY_SYMBOL
            from .dashboard_store import pending_berkshire_history
            price = price.for_shared_history()
            price.history_purpose = getattr(self, 'history_purpose', 'daily')
            try:
                dashboard_due = self.primary is not None and pending_berkshire_history(self.primary, target, datetime.now(UTC))
            except (OSError, ValueError, sqlite3.Error):
                dashboard_due = False
                from .yahoo_evidence import record_event
                record_event(price.yahoo_cooldown.directory, "BRK-B", target, "range_plan_unavailable")
            if dashboard_due:
                price.combined_start = ASSET_BY_SYMBOL['BRK-B']['history_start']
        frame, meta = price._yahoo("BRK-B", start, target)
        if meta.get("currency") != "USD":
            raise ValueError("BRK-B价格币种错误")
        import math
        rows, bad = [], []
        fields = {'open': 'Open', 'close': 'Close', 'adj_close': 'Adj Close',
                  'dividend': 'Dividends', 'split': 'Stock Splits'}
        for t, values in frame.iterrows():
            row = {'date': str(t.date())}  # type: dict
            invalid = []
            for field, column in fields.items():
                value = values.get(column, 0 if field in {'dividend', 'split'} else None)
                try:
                    value = float(value)
                except (TypeError, ValueError, OverflowError):
                    value = float('nan')
                row[field] = value
                if not math.isfinite(value) or (value < 0 if field in {'dividend', 'split'} else value <= 0):
                    invalid.append(field)
            if not invalid:
                row['adj_open'] = row['open'] * row['adj_close'] / row['close']
                if not math.isfinite(row['adj_open']) or row['adj_open'] <= 0:
                    invalid.append('adj_open')
            if invalid:
                bad.append({'date': row['date'], 'fields': invalid})
            else:
                rows.append(row)
        if bad:
            from .source_errors import SourceReadError
            raise SourceReadError({'source': 'yahoo', 'stage': 'values', 'classification': 'incomplete_bar',
                'symbol': 'BRK-B', 'missing_values': bad[:20], 'affected_rows': len(bad),
                'capture_receipts': meta.get('capture_receipts', []), 'retryable': True,
                **({'price_acquisition': meta['acquisition'], 'network_attempted': meta['acquisition'] == 'fetch'}
                   if meta.get('acquisition') in {'fetch', 'reused'} else {})})
        raw, receipt = capture_fred_evidenced("DFF", self.cache / "fred-failures", collector=collect_fred_capture)
        self._save(raw, ".csv")
        stamp = datetime.now(UTC).isoformat()
        return dict(
            kind="current_capture",
            requested_target=target,
            symbol="BRK-B",
            market="US",
            currency="USD",
            source="yfinance",
            source_version="brkb-yahoo-original-adjusted-open-close-v1",
            collected_at=stamp,
            prices=rows,
            price_receipts=meta.get("capture_receipts", []),
            price_acquisition=meta.get("acquisition"),
            series=dict(
                cash=dict(
                    object="DFF",
                    unit="percent",
                    source="fred",
                    source_version=receipt["receipt_version"],
                    collected_at=receipt["fetched_at"],
                    receipt=receipt,
                    observations=[
                        dict(date=r["observation_date"], value=r["value"])
                        for r in receipt["observations"]
                        if "2003-12-01" <= r["observation_date"] <= target
                    ],
                )
            ),
        )

    def fetch_shared(self, target):
        from copy import copy
        source = copy(self)
        source._share_history = True
        self.snapshot = source.fetch(target)
        return self.snapshot

    def fetch(self, target):
        snap = self.market_capture(target)
        snap["series"]["financials"] = self._financials(target)
        snap["collected_at"] = datetime.now(UTC).isoformat()
        raw = dict(snapshot=snap)
        path = self._save(json.dumps(raw, ensure_ascii=False, allow_nan=False).encode(), ".json")
        snap["capture_path"] = str(path)
        self.snapshot = snap
        return snap

    def tracking(self, start, end):
        from .market_clock import timing

        closed = timing(datetime.now(UTC), "US")["expected_session"]
        target = min(end, closed)
        snap = self.snapshot
        reused_model = True
        if not snap or snap["prices"][-1]["date"] < target:
            reused_model = False
            from copy import copy
            source = copy(self)
            source._share_history = True
            source.history_purpose = "account"
            snap = source.market_capture(target)
        # Existing US opening contract accepts actual Yahoo open, never imputes it.
        if end > closed:
            price = DashboardSources(self.cache / "opening")
            frame, meta = price._yahoo("BRK-B", end, end)
            if len(frame) != 1 or str(frame.index[0].date()) != end:
                raise ValueError("真实开盘价尚不可用")
            r = frame.iloc[0]
            snap = dict(
                snap,
                prices=list(snap["prices"])
                + [
                    dict(
                        date=end,
                        open=float(r.Open),
                        adj_open=float(r.Open * r["Adj Close"] / r.Close),
                        close=None,
                        adj_close=None,
                    )
                ],
            )
        return dict(
            symbol="BRK-B",
            market="US",
            source=snap["source"],
            source_version=snap["source_version"],
            collected_at=datetime.now(UTC).isoformat(),
            rows=snap["prices"],
            price_receipt={'acquisition': 'reused' if reused_model else snap.get('price_acquisition'),
                           'chart_captures': snap.get('price_receipts', []), 'target': target},
            **({'opening_price_receipt': {'acquisition': meta.get('acquisition'),
                                          'chart_captures': meta.get('capture_receipts', []), 'target': end}}
               if end > closed else {}),
            dff=snap["series"]["cash"],
        )

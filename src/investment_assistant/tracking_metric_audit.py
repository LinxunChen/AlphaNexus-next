"""Reconcile the user-visible tracking cards against the original account ledger."""
import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from statistics import mean, stdev
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from .asset_catalog import ASSETS
from .market_clock import sessions
from .storage import connection
from .tracking import FRICTIONS, STRATEGIES
from .x0599_runtime import model_path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / 'config/account-later-valuations.json'
METRICS = ('return', 'nav', 'max-drawdown', 'sharpe', 'calmar')
WINDOWS = ('all', 'year')


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


class Cards(HTMLParser):
    labels = {'累计净值': 'nav', '区间净值': 'nav', '区间最大回撤': 'max-drawdown',
              '区间夏普率': 'sharpe', '区间卡玛比率': 'calmar'}

    def __init__(self, page):
        super().__init__()
        self.cards, self.current, self.field, self.label = {}, None, None, None
        for article in re.findall(r'<article\b[^>]*\bdata-result-strategy=[^>]*>.*?</article>', page, re.S):
            self.feed(article)
        charts = re.findall(r'<script\b[^>]*\bid="tracking-data"[^>]*>(.*?)</script>', page, re.S)
        self.chart = json.loads(charts[0]) if len(charts) == 1 else {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'article':
            key = attrs['data-result-strategy']
            if key in self.cards:
                raise ValueError('duplicate tracking result: ' + key)
            self.current = self.cards[key] = (attrs, {})
        elif tag == 'dt':
            self.field = 'label'
        elif tag == 'dd':
            self.field = self.labels.get(self.label or '')
        elif tag == 'strong' and 'result-return' in attrs.get('class', '').split():
            self.field = 'return'

    def handle_data(self, data):
        if self.field == 'label':
            self.label = data.strip()
        elif self.current and self.field:
            values = self.current[1]
            values[self.field] = values.get(self.field, '') + data.strip()

    def handle_endtag(self, tag):
        if tag in ('dt', 'dd', 'strong'):
            self.field = None
        if tag == 'article':
            self.current = None


def load_ledger(path, account, when, approvals):
    tid = account['tracking_id']
    series, approved = defaultdict(list), {}
    with connection(path, readonly=True) as db:
        meta = json.loads(db.execute('SELECT payload FROM tracking_versions WHERE id=?', (tid,)).fetchone()[0])
        marks = {}
        for report in approvals:
            if (report['tracking_id'] != tid or report['model_version'] != meta['model_version']
                    or datetime.fromisoformat(report['observed_at']) > when or report['kind'] != 'later_valuation'):
                continue
            pub = db.execute('SELECT payload FROM publications WHERE revision=? AND run_id=?',
                             (report['price_revision'], report['price_run_id'])).fetchone()
            anchor = meta['price_anchor']
            if not pub or anchor != report['price_anchor']:
                raise ValueError('approved valuation price evidence missing or changed')
            publication = json.loads(pub[0])
            if publication['symbol'] != account['symbol']:
                raise ValueError('approved valuation asset differs')
            prices = {p['date']: p['adj_close'] for p in publication['rows']}
            for mark in report['rows']:
                key = (mark['friction'], mark['strategy'], mark['date'])
                price = prices[mark['date']] * anchor['adj_close'] / prices[anchor['date']]
                if key in marks or not math.isclose(price, report['anchored_close'], rel_tol=1e-12):
                    raise ValueError('ambiguous approved valuation or price differs')
                marks[key] = (mark, price)
        for fee, strategy, day, raw in db.execute(
                'SELECT friction,strategy,date,payload FROM tracking_accounts WHERE version=? ORDER BY date', (tid,)):
            p = json.loads(raw)
            if datetime.fromisoformat(p['observed_at']) > when:
                continue
            key = (fee, strategy, day)
            if key in marks:
                mark, price = marks.pop(key)
                value = p['cash'] + p['shares'] * price
                if (hashlib.sha256(raw.encode()).hexdigest() != mark['original_payload_sha256']
                        or p['nav'] is not None or p.get('cash_valid') is not True
                        or p.get('gap') != 'closing price missing' or not finite(value)
                        or value < 0 or value != mark['valuation']):
                    raise ValueError('approved valuation original account or arithmetic differs')
                approved[key] = p['nav'] = value
            series[fee, strategy].append(p)
        if marks:
            raise ValueError('approved valuation has no matching account')
    return series, approved, meta


@lru_cache(maxsize=128)
def _sessions(start, end, market):
    return sessions(start, end, market)


def recompute(points, cash, capital, market):
    """Independent cash-flow and NAV calculation in original account units."""
    dates = [p['date'] for p in points]
    if not dates or dates != [p['date'] for p in cash] or dates != sorted(set(dates)):
        raise ValueError('missing or unaligned account dates')
    nav = [p['nav'] for p in points]
    base = capital if capital is not None else nav[0]
    valid_base = finite(base) and base > 0
    result = dict.fromkeys(METRICS)
    if finite(nav[-1]) and valid_base:
        result.update(nav=nav[-1] if capital is not None else nav[-1] / base * 100)
        result['return'] = nav[-1] / base - 1
    if valid_base and all(finite(v) and v >= 0 for v in nav):
        peak, dd = base, 0.
        for v in nav:
            peak = max(peak, v)
            dd = max(dd, 1 - v / peak)
        result['max-drawdown'] = -dd
    offset = int(capital is None)
    reasons = {'sharpe': 'missing', 'calmar': 'missing'}
    if len(nav) - offset < 20:
        return result, dict.fromkeys(reasons, 'insufficient')
    if dates != _sessions(dates[0], dates[-1], market) or any(p.get('cash_valid') is False for p in points):
        return result, reasons
    drawdown = result['max-drawdown']
    if drawdown is not None:
        years = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days / 365
        if abs(drawdown) <= 1e-12:
            reasons['calmar'] = 'zero_drawdown'
        elif years > 0:
            result['calmar'] = ((nav[-1] / base) ** (1 / years) - 1) / abs(drawdown)
    if not valid_base or any(not finite(v) or v <= 0 for v in nav):
        return result, reasons
    previous_nav, previous_cash = base, cash[0]['cash'] if offset else capital
    excess = []
    for point, reference in zip(points[offset:], cash[offset:], strict=True):
        balance, trades = reference.get('cash'), reference.get('trades')
        if (not finite(previous_cash) or previous_cash <= 0 or not finite(balance) or balance < 0
                or reference.get('cash_valid') is False or not isinstance(trades, list)):
            return result, reasons
        flow = 0.
        for t in trades:
            if t.get('status') == 'skipped':
                continue
            if (not all(finite(t.get(k)) for k in ('price', 'cost', 'change')) or t['price'] <= 0 or t['cost'] < 0
                    or t.get('execution_date', t.get('date')) != point['date']):
                return result, reasons
            flow += t['price'] * t['change'] + t['cost']
        if balance + flow <= 0:
            return result, reasons
        excess.append(point['nav'] / previous_nav - (balance + flow) / previous_cash)
        previous_cash, previous_nav = balance, point['nav']
    vol = stdev(excess)
    if vol > 1e-12:
        result['sharpe'] = mean(excess) * math.sqrt(252) / vol
    else:
        reasons['sharpe'] = 'zero_volatility'
    return result, reasons


def display(key, value, reason):
    if value is None:
        return {'insufficient': '样本不足', 'zero_drawdown': '不适用', 'zero_volatility': '不适用'}.get(
            reason, '缺失' if key in ('return', 'nav') else '待核验')
    if key == 'max-drawdown':
        return f'{abs(value) * 100:.2f}%'
    if key == 'return':
        return f'{value * 100:+.2f}%'
    return f'{0. if round(value, 2) == 0 else value:.2f}'


def served_pages(url):
    opener = build_opener(ProxyHandler({}))

    def fetch(asset, window, fee):
        query = urlencode(dict(asset=asset['symbol'], tracking_view=asset['symbol'], range=window, friction=f'{fee:g}'))
        with opener.open(url.rstrip('/') + '/?' + query, timeout=45) as response:
            return response.read().decode()
    return fetch


def rendered(asset, window, fee):
    from .presentation import render_product
    return render_product({'assets': [asset], 'read_at': asset['market_timing']['read_at']}, symbol=asset['symbol'],
                          tracking_view=asset['symbol'], window=window, friction=str(fee))


def inspect_asset(asset, path, when, approvals, previous, page, *, release):
    symbol, tracking = asset['symbol'], asset['tracking']
    tid = tracking['tracking_id']
    old = set(previous.get('numeric', [])) if previous.get('tracking_id') == tid else set()
    issues: dict[str, dict]
    numeric, issues, total, pages = set(), {}, 0, 0
    digest, model = hashlib.sha256(), {}

    def issue(cause, cell, reasons):
        entry = issues.setdefault(cause, {'cells': [], 'reasons': set()})
        entry['cells'].append(cell)
        entry['reasons'].update(reasons)

    series, marks, meta = load_ledger(path, tracking, when, approvals)
    for fee in FRICTIONS:
        ref = series[fee, 'fixed75']
        if not ref:
            raise ValueError(f'{symbol}: missing fixed75 cash ledger at {fee:g}')
        cutoff = (date.fromisoformat(ref[-1]['date']) - timedelta(days=365)).isoformat()
        for window in WINDOWS:
            parsed = Cards(page(asset, window, fee))
            pages += 1
            chart = parsed.chart
            chart_rows = {r['date']: r['values'] for r in chart.get('rows', [])}
            start = next(i for i, p in enumerate(ref) if window == 'all' or p['date'] >= cutoff)
            selected = ref[start:]
            if not chart and not parsed.cards:
                for strategy in STRATEGIES:
                    for key in METRICS:
                        cell = f'{window}/{fee:g}/{strategy}/{key}'
                        flags = ['tracking_page_missing']
                        if cell in old:
                            numeric.add(cell)
                            flags.append('previously_numeric_now_empty')
                        issue('page/results', cell, flags)
                        total += 1
                continue
            if (chart.get('symbol') != symbol or chart.get('friction') != fee
                    or list(chart_rows) != [p['date'] for p in selected] or set(parsed.cards) - set(STRATEGIES)):
                raise ValueError(f'{symbol}: wrong or incomplete page for {window}/{fee:g}')
            for strategy in STRATEGIES:
                points = series[fee, strategy][start:]
                # The immutable first ledger entry tells whether this version
                # opened with cash or took over an existing portfolio. Each
                # inherited balance has its own NAV, including its fee history.
                first = series[fee, strategy][0]
                handoff = first.get('record_kind') == 'account_handoff'
                expects_handoff = bool(meta.get('parent_tracking_id') and meta.get('history_source') != 'tiingo')
                if handoff != expects_handoff or (handoff and first['date'] != meta['start']):
                    raise ValueError(f'{symbol}: ledger starting balance differs from recorded version origin')
                capital = meta['initial_capital'] if window == 'all' and not handoff else None
                expected, reasons = recompute(points, selected, capital, meta.get('market', asset['market']))
                attrs, texts = parsed.cards.get(strategy, ({}, {}))
                prefix = f'{window}/{fee:g}/{strategy}/'
                in_range_marks = []
                broken_marks = []
                for (cost, name, day), value in marks.items():
                    if (cost, name) != (fee, strategy) or day not in chart_rows:
                        continue
                    in_range_marks.append(day)
                    if capital is None:
                        base = points[0]['nav']
                        if not finite(base) or base <= 0:
                            continue
                        value = value / base * 100
                    visible = chart_rows[day].get(name)
                    if not finite(visible) or not math.isclose(value, visible, rel_tol=1e-10, abs_tol=1e-10):
                        broken_marks.append(day)
                        issue('valuation/' + day, prefix + 'chart/' + day, ['approved_valuation_not_displayed'])
                for key, value in expected.items():
                    total += 1
                    cell = prefix + key
                    raw = attrs.get('data-' + key)
                    try:
                        actual = float(raw)
                    except (ValueError, TypeError):
                        actual = None
                    text = texts.get(key)
                    available = finite(actual) and bool(re.fullmatch(r'[+-]?\d+(?:\.\d+)?%?', text or ''))
                    legitimate = (value is None and reasons.get(key) in ('insufficient', 'zero_drawdown', 'zero_volatility')
                                  and attrs.get('data-' + key + '-status') == reasons[key]
                                  and text == display(key, None, reasons[key]))
                    if release:
                        evidence = [cell, points[0]['date'], points[-1]['date'], value, raw, text]
                        digest.update(json.dumps(evidence, allow_nan=False).encode() + b'\n')
                        if window == 'all' and fee == 0 and strategy == 'model':
                            model[key] = value
                    if available or (cell in old and not legitimate):
                        numeric.add(cell)
                    flags = []
                    if not available and cell in old and not legitimate:
                        flags.append('previously_numeric_now_empty')
                    related = broken_marks or (in_range_marks if value is not None and not available else [])
                    affected_marks = related if key not in ('return', 'nav') else [
                        d for d in related if d == points[-1]['date'] or (window == 'year' and d == points[0]['date'])]
                    if value is not None and not available and affected_marks:
                        flags.append('approved_valuation_not_displayed')
                    exact = ((actual is None and raw == '' and value is None) or
                             (actual is not None and finite(actual) and finite(value) and math.isclose(actual, value, rel_tol=1e-9, abs_tol=1e-10)))
                    status_ok = key not in reasons or attrs.get('data-' + key + '-status') == (
                        'available' if value is not None else reasons[key])
                    if release and (not (exact and status_ok and text == display(key, value, reasons.get(key)))
                                    or (value is None and not legitimate)):
                        flags.append('ledger_page_mismatch')
                    if flags:
                        if strategy not in parsed.cards:
                            causes = ['page/results']
                        elif affected_marks:
                            causes = ['valuation/' + d for d in affected_marks]
                        else:
                            dates = {p['date'] for p in points if p['nav'] is None or p.get('cash_valid') is False}
                            if key == 'sharpe':
                                dates.update(p['date'] for p in selected if p.get('cash_valid') is False)
                            causes = ['account/' + d for d in sorted(dates)] or ['metric/' + key]
                        for cause in causes:
                            issue(cause, cell, flags)
    for entry in issues.values():
        entry['reasons'] = sorted(entry['reasons'])
    result = dict(tracking_id=tid, numeric=sorted(numeric), checked=total, pages=pages, issues=issues)
    if release:
        result.update(values_sha256=digest.hexdigest(), all_zero_cost_model=model)
    return result


def inspect(product, primary, *, previous=None, page=rendered, release=False, overrides=None, require_active=False):
    previous = previous or {}
    approvals = json.loads(REGISTRY.read_text())
    when = datetime.fromisoformat(product['read_at'])
    assets = {a['symbol']: a for a in product['assets']}
    result = {}
    for identity in ASSETS:
        symbol = identity['symbol']
        asset = assets.get(symbol)
        before = previous.get(symbol, {})
        if not asset or asset['tracking'].get('status') != 'active':
            if release or require_active or before.get('numeric'):
                result[symbol] = {**before, 'tracking_id': before.get('tracking_id', 'unavailable'), 'checked': 0, 'pages': 0, 'issues': {
                    'account-unavailable': {'cells': before.get('numeric', []), 'reasons': ['tracking_unavailable']}}}
            continue
        db = (overrides or {}).get(symbol, primary)
        try:
            if symbol != 'QQQM':
                db = model_path(db, symbol)
            result[symbol] = inspect_asset(asset, db, when, approvals if isinstance(approvals, list) else [approvals],
                                           before, page, release=release)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, ArithmeticError) as exc:
            if release:
                raise
            result[symbol] = {**before, 'tracking_id': before.get('tracking_id', asset['tracking']['tracking_id']),
                              'checked': 0, 'pages': 0, 'issues': before.get('issues', {}),
                              'error': f'{type(exc).__name__}: {exc}'}
    return result


def require_pass(result):
    required = len(WINDOWS) * len(FRICTIONS) * len(STRATEGIES) * len(METRICS)
    failed = {s: {c: len(i['cells']) for c, i in asset['issues'].items()}
              for s, asset in result.items() if asset['issues'] or asset['checked'] != required}
    if failed or set(result) != {a['symbol'] for a in ASSETS}:
        raise ValueError(f'six-asset tracking acceptance failed: {failed}')
    return {s: {k: asset[k] for k in ('tracking_id', 'pages', 'checked', 'values_sha256', 'all_zero_cost_model')} for s, asset in result.items()}


def release_acceptance(primary, when, *, candidate=None, isolated=None, page=rendered):
    from .product import read_product
    from .web_read_cache import projected_reads
    with projected_reads(primary):
        product = read_product(primary, when, include_overview=False, include_evidence=False)
    overrides = {}
    if candidate is not None:
        asset, = candidate['assets']
        symbol = asset['symbol']
        product['assets'] = [asset if a['symbol'] == symbol else a for a in product['assets']]
        overrides[symbol] = isolated
    return require_pass(inspect(product, primary, release=True, overrides=overrides, page=page))


def monitor_checks(audit, state, previous):
    for symbol, result in state.items():
        dataset = 'tracking-metrics:' + symbol
        before = previous.get(symbol, {})
        audit.add(dataset, 'coverage', 'evaluation', 'unknown' if result.get('error') else 'pass',
                  result.get('error') or {'pages': result['pages'], 'metrics': result['checked']},
                  '完整读取两种区间、三档费用和三种策略', assets=[symbol], source='策略跟踪页面核验',
                  period='tracking-page-read')
        if result.get('error'):
            continue
        current = {(result['tracking_id'], cause): details for cause, details in result['issues'].items()}
        old = {(before.get('tracking_id'), cause) for cause in before.get('issues', {})}
        for tid, cause in sorted(current.keys() | old):
            details = current.get((tid, cause))
            kind, _, detail = cause.partition('/')
            label = {'valuation': '已核准补估', 'account': '账户净值缺口', 'metric': '区间指标',
                     'page': '结果卡片缺失', 'account-unavailable': '账户不可读'}.get(kind, kind)
            source = f'{symbol} 策略跟踪 · {label} {detail}'.rstrip()
            audit.add(dataset, f'{tid}/{cause}', 'tracking_availability', 'action' if details else 'pass',
                      details or {'cells': []}, '原有指标持续可读，已核准补估体现在曲线及可计算指标中',
                      assets=[symbol], source=source, period=tid, impact='策略跟踪看板')

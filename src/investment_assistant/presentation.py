"""Server-rendered product, using the integration branch's card/navigation language."""

import json
from datetime import datetime
from hashlib import sha256
from html import escape
from math import isfinite
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .score_numbers import change_number, score_number
from .ai_observation_view import BANDS as AI_BANDS
from .ai_observation_view import INPUT_STATES as AI_INPUT_STATES
from .ai_observation_view import render_ai_dashboard_heading
from .ai_observation_view import update_label as ai_update_label
from .collection_presentation import render_collection_record
from .daily_presentation import render_daily
from .dashboard_presentation import (
    asset_label,
    metric_disclosure,
    model_eligibility,
    render_dashboard_groups,
    render_dashboard_sources,
    render_metric_overview,
    render_metric_value,
    source_link,
    status_label,
)
from .market_clock import session_close_at
from .quality_presentation import render_quality
from .refresh_presentation import refresh_control
from .score_effects_presentation import render_effect_tracking
from .score_presentation import render_score, usage_details
from .time_presentation import beijing_time, date_html, date_label, group_date, shared_metric_state, update_label

TABS = {"assistant": "核心仓位助理", "data": "数据情况总览", "lab": "策略研究实验室"}
SHORT_TABS = {"assistant": "核心仓位助理", "data": "数据总览", "lab": "研究实验室"}


def e(value: Any) -> str:
    return escape(str(value))


def percent(value: float | None) -> str:
    if value is None:
        return "暂不可用"
    rounded = round(value, 2)
    return f"{0.0 if rounded == 0 else rounded:+.2f}%"


def _valid_close(value) -> bool:
    return type(value) in (int, float) and isfinite(value) and value > 0


def render_quote_time(asset: dict[str, Any]) -> str:
    quote = asset.get("quote") or {}
    day = quote.get("date")
    clock = asset.get("market_timing") or {}
    expected = clock.get("expected_session")
    reference = clock.get("read_at") or expected or day
    unknown_calendar = clock.get("status") == "unavailable" or asset.get("data_status") == "calendar_unavailable"
    if not day:
        if unknown_calendar:
            text = '暂无收盘价 · 交易日待核验'
        elif expected and (asset.get("collection_status") or asset.get("data_status") != "not_connected"):
            text = f'{date_html(expected, reference)} 收盘价尚未取得，暂无可显示的行情'
        else:
            text = '尚无收盘行情'
        return f'<p class="muted quote-time">{text}</p>'
    traded = date_html(day, reference)
    close = session_close_at(day, asset["market"])
    if close is None:
        text = f'行情日期 {traded} · 收盘时刻待核验'
    elif asset["market"] == "US":
        local = close.astimezone(ZoneInfo("Asia/Shanghai"))
        close_label = f'{date_label(local.date().isoformat(), reference)} {local:%H:%M}'
        text = f'美股交易日{traded} · 北京时间<time datetime="{close.isoformat()}">{close_label}</time>收盘'
    else:
        text = f'A股交易日{traded} · 收盘'
    invalid_price = "close" in quote and not _valid_close(quote["close"])
    if unknown_calendar or not expected:
        text += ' · 交易日更新状态待核验'
    elif day < expected:
        control = refresh_control(["price:" + asset["symbol"]], "本标的行情")
        shown = '最近行情为' if invalid_price else '当前显示'
        text = (f'<span class="update-state">{date_html(expected, reference)} 收盘价尚未取得</span>'
                f'，{shown}{text}{control}')
    elif update_label(day, asset) == "待更新":
        text += f' · {date_html(clock["closed_session"], reference)} 尚未到更新时间'
    if quote.get("source") == "futu":
        text += ' · 富途'
    if invalid_price:
        text += ' · <span class="update-state">收盘价待核验</span>'
    return f'<p class="muted quote-time">{text}</p>'



def _resource_url(name):
    content = (Path(__file__).parent / 'static' / name).read_bytes()
    return '/static/' + name + '?v=' + sha256(content).hexdigest()[:16]


def _asset_tab_measure(kind, label, reading, band, caption, date_note):
    # A missing number uses a single status, so it still fits in half a mobile card.
    number = f'<strong>{e(reading)}</strong>' if reading is not None else ''
    return (f'<span class="asset-tab-measure" data-kind="{kind}"><span class="asset-tab-label">{label}</span>'
            f'<span class="asset-tab-reading">{number}<span class="asset-tab-band {band}">{e(caption)}</span></span>'
            f'{date_note}</span>')


def render_asset_navigation(items, selected):
    """Show two independent readings; the entire card opens the asset detail."""
    bounds = json.loads((Path(__file__).resolve().parents[2] /
                         'research/contracts/score-meaning-v6.json').read_text())['neutral_bounds']
    links = []
    for item in items:
        score = item.get('score') or {}
        value = score.get('value')
        valid = value is not None and type(value) in (int, float) and isfinite(value) and 0 <= value <= 10
        qualification = score.get('qualification')
        status = score.get('status')
        if valid:
            band = 'low' if value < bounds[0] else 'high' if value > bounds[1] else 'middle'
            label = {'low': '偏低', 'middle': '普通', 'high': '偏高'}[band]
            reading = score_number(value)
        else:
            band = 'unavailable'
            label = '摘要不可用' if status == 'unavailable' else '暂无评分' if qualification else '模型待研究'
            reading = None
        change = score.get('change') or {}
        delta = change.get('score')
        comparable = (valid and change.get('status') == 'available' and delta is not None and type(delta) in (int, float)
                      and isfinite(delta))
        delta_text = (f'量化评分较{"前日" if change.get("sessions") == 1 else "上次"} {change_number(delta)}'
                      if comparable else '量化评分暂无可比前值')
        research_day = score.get('date')
        state = '参考快照' if qualification == 'research_reference' else '上次评分' if status == 'stale' else ''

        ai = item.get('ai_observation') or {}
        target = ai.get('target') or (item.get('market_timing') or {}).get('expected_session')
        record = ai.get('record') or {}
        same_day = bool(target and target == record.get('session') and ai.get('status') == 'saved')
        ai_value = record.get('score') if same_day else None
        if type(ai_value) is int and ai_value in AI_BANDS:
            ai_band, ai_label = {3: 'low', 5: 'middle', 7: 'high'}[ai_value], AI_BANDS[ai_value]
        else:
            ai_band = 'unavailable'
            ai_label = (AI_INPUT_STATES.get(record.get('input_status') or '', '数据不足') if same_day
                        else ai_update_label(ai))
            ai_value = None

        # A shared date belongs to both columns only when their trading sessions coincide.
        different_days = bool(target and research_day != target)
        research_note = ai_note = ''
        if different_days or state:
            research_parts = [date_html(research_day, target or research_day)] if research_day else []
            if state:
                research_parts.append(state)
            if research_parts:
                research_note = f'<span class="asset-tab-asof">{" · ".join(research_parts)}</span>'
            if target:
                ai_note = f'<span class="asset-tab-asof">{date_html(target, target)}</span>'
            footer_date = ''
        else:
            footer_date = date_html(research_day or target, target or research_day) if research_day or target else '日期待更新'

        title = '；'.join(x for x in (f'{item["name"]}（{item["symbol"]}）',
                          '量化评分分档：低于4分 / 4至6分 / 高于6分', f'量化评分交易日 {research_day}' if research_day else '',
                          score.get('reason'), f'AI评分交易日 {target}' if target else '',
                          record.get('reason') if same_day else ai_label) if x)
        tab_name = item['name']
        for manager in ('易方达', '招商', '华夏'):
            if tab_name.startswith(manager) and 'ETF' in tab_name:
                tab_name = tab_name.removeprefix(manager)
                break
        research_html = _asset_tab_measure('research', '量化评分', reading, band, label, research_note)
        ai_html = _asset_tab_measure('ai', 'AI评分', ai_value, ai_band, ai_label, ai_note)
        links.append(
            f'<a href="/?asset={e(item["symbol"])}" aria-current="{"true" if item["symbol"] == selected else "false"}" '
            f'title="{e(title)}"><span class="asset-tab-identity"><span class="asset-tab-name">{e(tab_name)}</span>'
            f'<span class="asset-tab-code">{e(item["symbol"])}</span></span><span class="asset-tab-scores">'
            f'{research_html}{ai_html}</span><span class="asset-tab-meta"><span>{e(delta_text)}</span>'
            f'{footer_date}</span></a>'
        )
    return '<nav class="asset-nav score-asset-nav dual-score-nav" aria-label="核心标的">' + ''.join(links) + '</nav>'


def render_product(product: dict[str, Any], tab: str = "assistant", symbol: str = "QQQM", *, tracking_view="QQQM", window="all", friction="0") -> str:
    tab = tab if tab in TABS else "assistant"
    asset = next((item for item in product["assets"] if item["symbol"] == symbol), product["assets"][0])
    navigation = "".join(
        f'<a href="/?tab={key}&amp;asset={e(asset["symbol"])}" aria-label="{label}" aria-current="{"page" if key == tab else "false"}"><span class="tab-full">{label}</span><span class="tab-short">{SHORT_TABS[key]}</span></a>'
        for key, label in TABS.items()
    )
    if tab == "assistant":
        body = render_asset_navigation(product.get('navigation_assets', product['assets']), asset['symbol']) + render_asset(asset, tracking_view=tracking_view, window=window, friction=friction)
    elif tab == "data":
        body = render_data(product)
        if not product.get('data_overview', {}).get('selected_report'):
            body += ('<section id="factor-library" aria-labelledby="factor-library-title" class="asset factor-catalog-preview">'
                     '<header><h2 id="factor-library-title">因子库</h2>'
                     '<a href="/factor-review">周二巡检</a><a href="/factor-library">查看完整目录 →</a></header>'
                     '<div data-factor-preview aria-live="polite"></div></section>')
    else:
        body = '<section class="asset"><h2>策略研究实验室</h2><p>首期保留入口，研究操作界面尚未建设。</p></section>'
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AlphaNexus 投资助手</title>
<link rel="stylesheet" href="{_resource_url("product.css")}"><link rel="stylesheet" href="{_resource_url("refined.css")}"><script src="{_resource_url("product.js")}" defer></script></head>
<body><main class="page" id="product"><header class="page-header"><div><div class="brand"><span class="brand-mark" aria-hidden="true">◆</span> ALPHANEXUS</div>
<h1>投资全能助手</h1><p>从数据到理解，持续观察六个核心标的。</p></div>
<div class="refresh"><button id="refresh" type="button">↻ 刷新页面</button><details class="read-time"><summary>页面读取时间</summary><p>{beijing_time(product["read_at"])}</p><p>各模块按所示交易日或来源观察日；页面刷新不代表数据已更新。</p></details>
<p id="refresh-status" role="status"></p></div></header><nav class="product-nav" aria-label="产品导航">{navigation}</nav>
{body}<footer>AlphaNexus · 数据研究与持续观察</footer></main></body></html>"""


def render_asset(asset: dict[str, Any], *, tracking_view="QQQM", window="all", friction="0") -> str:
    quote = asset["quote"]
    digits = 3 if asset["market"] == "CN" else 2
    has_price = bool(quote) and _valid_close(quote.get("close"))
    price = f"{quote['close']:,.{digits}f}" if has_price else "—"
    quote_unit = "股" if asset["symbol"] == "BRK-B" else "份"
    daily_change = quote.get("change_percent") if has_price else None
    change_label = "单日 · 缺上一交易日行情" if has_price and daily_change is None else "单日"
    if quote and quote.get("source") == "futu":
        if quote.get("previous_change_percent") is not None:
            daily_change = quote["previous_change_percent"]
            change_label = date_html(quote["previous_change_date"], quote["date"]) + " 单日"
        else:
            change_label = "单日 · 缺同源复权行情"
    change = percent(daily_change) if daily_change is not None else "—"
    change_class = " down" if daily_change is not None and daily_change < 0 else ""
    warning = ""
    technical_date = group_date(asset["technical"], asset)
    technical_state = shared_metric_state(asset["technical"], asset) is not None
    metrics = "".join(render_metric(item, asset, shared_date=bool(technical_date),
                                  shared_state=technical_state)
                      for item in asset["technical"])
    if asset.get("source", "").startswith("controlled"):
        warning += '<p class="notice">受控验证数据，仅用于边界及视觉验收。</p>'
    technical = (
        f'<section class="group technical"><h3 class="group-heading"><span class="group-title"><span class="icon">∿</span> 技术面</span>{technical_date}</h3><div class="metrics">{metrics}</div></section>'
        if metrics
        else '<section class="group"><h3>投资仪表盘</h3><p>本标的数据尚未接入。</p></section>'
    )
    dashboard = render_dashboard_groups(asset)
    heading = render_ai_dashboard_heading(asset, tracking_view=tracking_view, window=window, friction=friction)
    title = e(asset_label(asset)) if asset["market"] == "CN" else f'{e(asset["symbol"])} <span>{e(asset["name"])}</span>'
    return f"""<section class="asset"><header class="asset-header"><div><p class="eyebrow">{"美股" if asset["market"] == "US" else "A股"} · {"股票" if asset["symbol"] == "BRK-B" else "ETF"} · {asset["currency"]}</p><h2>{title}</h2>{render_quote_time(asset)}</div><div class="quote"><strong>{price}</strong> <span>{asset["currency"]}/{quote_unit}</span><p class="change{change_class}">{change} <span>{change_label}</span></p><p>未复权收盘价</p></div></header>{warning}
<div class="primary-grid">{render_score(asset)}
{render_effect_tracking(asset, view=tracking_view, window=window, friction=friction)}</div></section>
<div class="investment-dashboard">{heading}{technical}{dashboard}{render_provenance(asset)}</div>"""


def render_metric(item: dict[str, Any], asset: dict[str, Any], *, shared_date=False, shared_state=False) -> str:
    is_rsi = item["key"] == "rsi14"
    value = f'{item["value"]:.2f}' if is_rsi and item["value"] is not None else percent(item["value"])
    if item["value"] is None:
        value = {"insufficient_history": "历史不足", "no_completed_cycle": "暂无"}.get(item["status"], "暂不可用")
    reason = item["reason"]
    extra = ""
    basis = "同来源自身前复权收盘价；包含当日。"
    if item["key"] in {"ma60", "ma250"}:
        window = {"ma60": 60, "ma250": 250}[item["key"]]
        reason = reason or f"相对{window}日均线"
        basis += f"当前价格÷最近{window}个交易日收盘价均值−1；窗口内缺日不计算。"
    elif is_rsi:
        reason = reason or "14期Wilder平滑的近期涨跌动能"
        basis += "前15个收盘价形成14次涨跌，以初始平均上涨/下跌幅度起算；之后每日按（原平均×13＋当日幅度）÷14递推。RSI＝100×平均上涨幅度÷（平均上涨幅度＋平均下跌幅度），范围0—100；全程无涨跌时取中性50。"
        extra = "<p>50表示平滑后的上涨与下跌幅度相当；高于70、低于30通常称为超买、超卖，强趋势中可能持续，不能直接当作买卖指令。数值不是收益率、胜率或量化评分。</p>"
    elif item["key"] == "drawdown_history":
        reason = reason or f"距自身历史前高 · {item['high_date']}"
        basis += "当前价格÷自身历史最高价−1；并列高点取最近交易日。"
    elif item["key"] == "drawdown_previous":
        reason = reason or "最近已完成周期 · 最大跌幅≥5%"
        if item["value"] is not None:
            extra = f"<p>前高 {e(item['peak_date'])} → 恢复 {e(item['recovery_date'])}</p><p>谷底 {e(item['trough_date'])}</p>"
        basis += "回到或超过前高才算完成；跳过跌幅不足5%的周期，不含当前未恢复周期。并列前高取最近日，谷底取首次日。"
    if item.get("coverage_start"):
        basis += f"自身历史自 {item['coverage_start']}；不含代理。"
    subject = asset_label(asset) if item["subject"] == asset["symbol"] else item["subject"]
    notes = f'<p>{e(subject)}</p><p>{e(reason)}</p>{extra}<p>{e(basis)}</p><p>状态：{e(status_label(item["status"]))}；修订：{e(asset["revision"] or "尚无修订记录")}</p>'
    readings = f'<div class="metric-readings">{render_metric_value(value, "" if is_rsi else "%")}</div>'
    return f'<article class="metric" data-metric="{e(item["key"])}">{metric_disclosure(item, notes, readings=readings, reference=(asset.get("quote") or {}).get("date"), shared_date=shared_date, shared_state=shared_state, asset=asset)}</article>'


def render_provenance(asset: dict[str, Any]) -> str:
    if not asset["quote"]:
        content = "<p>尚无行情来源记录。</p>"
    else:
        cov = asset.get("coverage")
        history = '历史覆盖待核验'
        if cov and cov.get("missing_sessions") is not None:
            history = (f'{e(cov.get("start"))} — {e(cov.get("end"))} · {e(cov.get("rows"))} 条；'
                       f'缺失 {len(cov["missing_sessions"])} 个交易日')
        provenance = asset.get("price_provenance") or {}
        price_basis = e(provenance.get("adjustment") or "自身同源前复权收盘价")
        if provenance.get("adjustment_base_date"):
            price_basis += f"；基准日 {e(provenance['adjustment_base_date'])}，原始因子 {e(provenance['adjustment_base_factor'])}"
        identity_links = " · ".join(source_link(url, "资产身份依据") for url in provenance.get("identity_sources") or [])
        quote_note = (f'富途未复权收盘价，采集于{beijing_time(asset["quote"]["collected_at"])}。'
                      '当日复权涨幅待更新。已显示的前次涨幅及技术指标沿用下列历史行情和原观察日期。'
                      if asset["quote"].get("source") == "futu" else
                      '报价保留未复权收盘价；单日收益按同来源前复权收盘价较上一交易日计算；缺前日时不计算变化。')
        content = f"""<dl class="provenance"><dt>对象及来源</dt><dd>{e(asset_label(asset))} · {e(asset["source"])} · {e(asset["source_version"])}</dd>
<dt>来源依据</dt><dd>{source_link(provenance.get("source_url"), "行情来源")} {identity_links}</dd>
<dt>复权口径</dt><dd>{price_basis}</dd>
<dt>历史覆盖</dt><dd>{history}</dd>
<dt>报价及变化</dt><dd>{quote_note}</dd>
<dt>技术计算</dt><dd>MA60 / MA250 乖离 = P/最近60 / 250交易日均值−1；当前回撤 = P/自身可验证历史最高值−1；参考上轮回撤 = 最近已恢复且最大跌幅≥5%的周期谷底价/该轮前高−1。使用自身复权收盘价，包含当日；小幅周期及未恢复周期不替代上轮参考。</dd>
<dt>短期动能</dt><dd>RSI14使用自身前复权收盘价与Wilder平滑：前14次涨跌的平均幅度起算，后续按13/14旧值＋1/14当日幅度递推；至少15个收盘价，全递推历史缺日时暂停。范围0—100，无单位、无涨跌时取50，仅用于独立观察。</dd>
<dt>来源可用时间</dt><dd>{e(asset["quote"]["source_available_at"] or "未知；不以采集时间替代")}</dd>
<dt>收盘时间口径</dt><dd>按行情原交易日及对应交易所日历换算为北京时间，包含夏令时和半日市；不是盘中报价时间、采集时间或来源实际发布时间。原交易日 {e(asset["quote"]["date"])}。</dd>
<dt>采集时间</dt><dd>{beijing_time(asset["collected_at"])}</dd><dt>全历史对账</dt><dd>{beijing_time(asset["reconciled_at"])}</dd>
<dt>数据修订</dt><dd>{e(asset["revision"])}</dd><dt>研究资格</dt><dd>未验证；展示可用不代表研究或出分准入。历史 PIT 未知。</dd></dl>
<a href="/api/records">查看公开原始记录、修订及运行证据</a>"""
    return f'<details class="details group"><summary>数据口径与来源 <span>对象、日期、历史覆盖与计算说明</span></summary><p class="muted dashboard-model-note">AI评分读取当时可见的仪表盘。量化评分采用的因子见评分拆解，仪表盘上的历史分位不一定参与计算。</p>{render_collection_record(asset)}{content}{render_dashboard_sources(asset)}</details>'


def render_data(product: dict[str, Any]) -> str:
    data = product["data_overview"]
    if data.get('summary'):
        from urllib.parse import urlencode
        report = data['quality'].get('latest') or {}
        query = urlencode({'run_id': report.get('run_id', ''), 'snapshot': report.get('snapshot_sha256', '')})
        daily = render_daily(data['daily_health'], recent=data['recent_source_issues'], report=report,
                             now=datetime.fromisoformat(product['read_at']), model_monitors=data.get('model_monitors', []))
        archive = lazy_details('/data-details?' + query, '核验档案与来源', '历史限制仅归档，不是待办清单', 'daily-details evidence-disclosure')
        return f'<section class="asset data-shell daily-shell">{daily}{archive}</section>'
    quality = render_quality(data.get('quality', {}), data.get('runtime', {}))
    historical = data.get('selected_report', False)
    report = data.get('quality', {}).get('latest') or {}
    shown_at = report['finished_at'] if historical else product['read_at']
    daily = render_daily(data.get('daily_health', {}), historical=historical, recent=data.get('recent_source_issues', []), report=report, now=datetime.fromisoformat(shown_at), model_monitors=data.get('model_monitors', []))
    if historical:
        return f'<section class="asset data-shell daily-shell">{daily}<details class="daily-details evidence-disclosure" open><summary><span class="disclosure-title">本次检查原始报告</span></summary><div class="daily-audit-body">{quality}</div></details></section>'
    return f'<section class="asset data-shell daily-shell">{daily}<details class="daily-details evidence-disclosure"><summary><span class="disclosure-title">核验档案与来源</span><span class="disclosure-hint">历史限制仅归档，不是待办清单</span></summary><div class="daily-audit-body"><button type="button" class="subtle-button" data-quality-action="deep">深度巡检</button>{quality}{render_data_sources(data)}</div></details></section>'


def render_data_sources(data):
    issues = "".join(f'<p class="notice">{e(item["impact"])}：{e(item["reason"])}</p>' for item in data["issues"])
    if not issues:
        issues = '<p>当前未记录影响使用的数据缺口；历史覆盖和模型资格仍以逐项证据为准。</p>'
    last = data["last_run"]
    run_note = (
        "尚无运行记录"
        if last is None
        else f"{'成功' if last['status'] == 'complete' else '待处理'} · 目标交易日 {last['target']} · 尝试 {last['attempts']} 次"
    )

    blocks = "".join(
        f'''<article class="group data-asset"><details><summary><strong>{e(asset_label(asset))}{f' · {e(asset["name"])}' if asset["market"] == "US" else ''}</strong><span>{e((asset.get("quote") or {}).get("date") or "暂无日期")} · 行情{e(status_label(asset["data_status"]))}</span></summary><header><h3>{e(asset_label(asset))}</h3><a href="/?asset={e(asset["symbol"])}">查看仪表盘 →</a></header>
{render_quote_time(asset)}<div class="eligibility-grid"><section><h4>仪表盘显示资格</h4><p>{e(status_label(asset.get("dashboard_status", asset["data_status"])))}</p><p class="muted">行情与技术：{e(status_label(asset["data_status"]))}；历史比较逐项核验。</p></section>
<section><h4>模型输入资格</h4><p>{e(model_eligibility(asset))}</p>{usage_details(asset["score"]) if (asset.get("score") or {}).get("value") is not None else ""}</section></div>
{render_metric_overview(asset)}{render_provenance(asset)}</details></article>'''
        for asset in data["assets"]
    )
    return f'<details class="quality-section"><summary><span>仪表盘与模型资格</span><small>当前显示资格与原始数据更新分别判断</small></summary>{issues}<p class="muted">QQQM行情最近采集：{e(run_note)}；其他来源的采集记录见各项来源详情。</p></details><section class="data-source-list"><div class="section-heading"><h3>六资产当前数据档案</h3><p>行情、指标口径与来源 · 当前读取，不替代所选历史快照</p></div>{blocks}</section>'



def lazy_details(url, title, hint, classes):
    return f'''<details class="{classes}" data-lazy-url="{e(url)}"><summary><span class="disclosure-title">{e(title)}</span><span class="disclosure-hint">{e(hint)}</span></summary>
<div class="daily-audit-body" data-lazy-body><p role="status">展开后读取对应证据。</p></div>
<button type="button" class="subtle-button" data-lazy-retry hidden>重试读取</button><noscript><a href="/?tab=data&amp;details=1">打开完整核验档案 →</a></noscript></details>'''


def render_audit_details(quality, runtime):
    return '<button type="button" class="subtle-button" data-quality-action="deep">深度巡检</button>' + render_quality(quality, runtime) + lazy_details('/asset-details', '六资产数据档案', '行情、指标口径与来源 · 按需读取', 'quality-section evidence-disclosure')

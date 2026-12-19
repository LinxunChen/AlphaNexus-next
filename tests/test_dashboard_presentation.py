"""Dashboard observations through the accepted public page rendering seam."""

from investment_assistant.presentation import render_product


def page_input():
    # Controlled public response input isolates presentation from real ingestion.
    assets = [
        {"symbol": symbol, "name": name, "market": market, "currency": "USD" if market == "US" else "CNY",
         "quote": None, "technical": [], "coverage": None, "revision": None, "data_status": "not_connected",
         "score": {"value": None, "qualification": None}, "tracking": {"status": "not_started"}}
        for symbol, name, market in [
            ("QQQM", "纳斯达克100 ETF", "US"), ("BRK-B", "伯克希尔 B 股", "US"),
            ("563020", "红利低波ETF", "CN"), ("159209", "红利质量ETF", "CN"),
            ("159361", "中证A500ETF", "CN"), ("518850", "黄金ETF", "CN"),
        ]
    ]
    return {"read_at": "2026-10-15T02:00:00+00:00", "assets": assets,
            "data_overview": {"issues": [], "assets": assets, "last_run": None}}


def observation(**changes):
    return {
        "key": "index_pb", "group": "valuation", "label": "PB", "value": 1.25,
        "unit": "倍", "subject": "已核验对应指数", "date": "2026-10-13", "status": "current",
        "reason": None, "source": "controlled-source", "source_version": "v1",
        "source_url": "https://example.com/source", "definition_url": "https://example.com/definition",
        "terms": "受控页面输入；不代表真实接入", "collected_at": "2026-10-14T01:00:00+00:00",
        "source_available_at": None, "revision": "controlled-revision",
        "coverage": {"start": "2016-10-13", "end": "2026-10-13", "rows": 2400, "missing_dates": []},
        "method": "同对象同口径", "percentiles": {
            "5": {"value": 60.0, "status": "available", "method": "local_empirical",
                  "start": "2021-10-13", "end": "2026-10-13", "samples": 1200,
                  "missing_dates": [], "reason": None},
            "10": {"value": None, "status": "insufficient_history", "method": "local_empirical",
                   "start": "2016-10-13", "end": "2026-10-13", "samples": 2400,
                   "missing_dates": [], "reason": "完整十年起点待核验"},
        }, "change": None, "trend": [], **changes,
    }


def test_a_share_dashboard_shows_verified_name_values_and_independent_model_state():
    product = page_input()
    asset = next(row for row in product["assets"] if row["symbol"] == "563020")
    asset["display_name"] = "易方达红利低波ETF（563020）"
    asset["dashboard"] = [
        observation(key="index_dividend", label="指数股息率", value=4.8, unit="%"),
        observation(),
    ]
    html = render_product(product, symbol="563020")
    assert "易方达红利低波ETF（563020）" in html
    assert "指数股息率" in html and "4.80%" in html and "1.25 倍" in html
    assert "近5年历史分位" in html and "60.0%" in html
    assert "已核验对应指数" in html and "2026-10-13" in html
    assert "模型待研究" in html
    assert "情绪面" not in html and "宏观环境" not in html


def test_macro_page_keeps_current_point_when_twenty_period_change_is_unavailable():
    product = page_input()
    product["assets"][0]["dashboard"] = [observation(
        key="oas", group="macro", label="高收益债信用利差", value=320.0, unit="bp",
        subject="美国高收益债OAS", percentiles={},
        change={"value": None, "unit": "bp", "periods": 20, "start_date": None,
                "end_date": "2026-10-13", "status": "incomplete_history", "reason": "来源观察缺口"},
        trend=[{"date": "2026-10-12", "value": 302.0}, {"date": "2026-10-13", "value": 320.0}],
    )]
    html = render_product(product)
    assert "320 bp" in html
    assert "日变化：暂不可用" in html and "近20期" in html and "来源观察缺口" in html
    assert "5年分位" not in html
    assert "美国高收益债OAS" in html and "近期观察趋势" in html
    assert "https://example.com/source" in html
    assert "来源可用时间" in html and "未知；不以采集时间替代" in html
    assert "controlled-revision" in html


def test_source_details_distinguish_full_five_year_percentile_from_short_ten_year_history():
    product = page_input()
    product["assets"][0]["dashboard"] = [observation()]
    html = render_product(product)
    assert "近5年历史分位" in html
    assert "本地经验分位" in html
    assert "2021-10-13 — 2026-10-13" in html
    assert "1200 个有效样本" in html
    assert "10年分位：历史不足" in html
    assert "完整十年起点待核验" in html
    assert "受控页面输入；不代表真实接入" in html


def test_data_overview_puts_business_impact_before_sources_and_separates_model_eligibility():
    product = page_input()
    product["data_overview"]["issues"] = [{"impact": "VXN历史比较受限", "reason": "五年覆盖尚不完整"}]
    asset = product["assets"][0]
    asset["dashboard_status"] = "degraded"
    asset["model_input_qualification"] = {"status": "current", "date": "2026-10-14", "reason": None}
    asset["dashboard"] = [observation()]
    html = render_product(product, tab="data")
    assert html.index("VXN历史比较受限") < html.index("controlled-source")
    assert "仪表盘显示资格" in html and "模型输入资格" in html
    assert "部分指标受限" in html
    assert "当期输入可用" in html and "2026-10-14" in html
    assert "模型待研究" in html
    assert "已核验对应指数" in html and "2026-10-13" in html


def test_short_history_percentile_is_explicitly_partial_and_unknown_window_is_not_five_year():
    product = page_input()
    metric = observation()
    metric["percentiles"]["5"].update(status="insufficient_history", actual_start="2023-10-13", reason="仅取得三年有效观察")
    product["assets"][0]["dashboard"] = [metric]
    html = render_product(product)
    assert "非完整5年分位" in html and "60.0%" in html
    assert "实际覆盖 2023-10-13 — 2026-10-13" in html
    assert "近5年历史分位" not in html
    metric["percentiles"]["5"].update(status="unknown_window", method="provider_precomputed", reason="供应商未声明窗口")
    html = render_product(product)
    assert "供应商预计算" in html and "窗口待核验" in html
    assert "近5年历史分位" not in html


def test_failed_source_shows_last_check_without_changing_observation_date():
    product = page_input()
    product["assets"][0]["dashboard"] = [observation(
        status="stale", reason="最近采集失败，保留原值",
        collection_status={"status": "failed", "finished_at": "2026-10-15T00:10:00+00:00",
                           "started_at": "2026-10-15T00:00:00+00:00", "target": "2026-10-14", "attempts": 3},
    )]
    html = render_product(product)
    assert "上次有效结果" in html and "2026-10-13" in html
    assert "最后检查" in html and "2026-10-15T00:10:00+00:00" in html
    assert "3 次" in html


def test_unverified_provider_percentile_is_only_in_source_details_and_keeps_its_own_window():
    product = page_input()
    product["assets"][0]["dashboard"] = [observation(provider_percentiles={
        "5": {"value": 77.0, "method": "provider_precomputed", "status": "unknown_window",
              "window": None, "source": "供应商原始统计", "reason": "窗口及覆盖尚未独立核验"},
    })]
    html = render_product(product)
    before_sources = html.split("<summary>数据口径与来源")[0]
    assert "60.0%" in before_sources and "77.00%" not in before_sources
    assert "供应商预计算分位" in html and "77.00%" in html
    assert "供应商原始统计" in html and "窗口待核验" in html
    assert "不替代本地经验分位" in html


def test_compact_cards_keep_qualification_notes_closed_and_reading_direction_visible():
    from bs4 import BeautifulSoup

    product = page_input()
    metric = observation(status="stale", reason="来源日期落后一期", percentile_years=10,
                         collection_status={"finished_at": "2026-10-15T00:10:00+00:00"})
    metric["percentiles"]["10"].update(value=42.0, actual_start="2024-07-08", reason="历史覆盖不足完整10年")
    product["assets"][0]["dashboard"] = [metric]
    html = render_product(product)
    card = BeautifulSoup(html, "html.parser").select_one('[data-dashboard-metric="index_pb"]')
    assert card is not None
    assert "历史覆盖不足完整10年" in card.get_text()
    notes = card.select_one("details")
    assert notes is not None and not notes.has_attr("open")
    detail_title = notes.select_one("summary")["title"]
    assert "2026-10-13" in detail_title and "更新延迟" in detail_title
    assert "实际覆盖 2024-07-08" in notes.get_text()
    assert "最后检查" in notes.get_text()
    for child in list(notes.children):
        if getattr(child, "name", None) != "summary":
            child.extract()
    visible = card.get_text(" ", strip=True)
    assert "越低越便宜" in visible and "现有历史分位" in visible
    assert "42.0%" in visible and "旧值" not in visible
    group = BeautifulSoup(html, "html.parser").select_one(".valuation")
    assert "更新延迟" in group.select_one(".group-date").get_text()
    assert not card.select(".metric-flag")  # State is already shared by the group.
    assert "2026-10-13" in str(BeautifulSoup(html, "html.parser").select_one(".group-date"))
    assert "历史覆盖不足" not in visible and "最后检查" not in visible and "实际覆盖" not in visible


def test_reading_hints_distinguish_dividend_valuation_and_macro_without_good_bad_scores():
    from bs4 import BeautifulSoup

    product = page_input()
    product["assets"][0]["dashboard"] = [
        observation(key="h30269_dy", label="指数股息率 · 总市值加权"),
        observation(key="ndx_pe", label="PE · TTM"),
        observation(key="VXNCLS", group="sentiment", label="VXN"),
        observation(key="DFII10", group="macro", label="10年期实际利率", percentiles={}),
        observation(key="DX-Y.NYB", group="macro", label="ICE美元指数", percentiles={}),
        observation(key="DEXCHUS", group="macro", label="USD/CNY", percentiles={}),
    ]
    soup = BeautifulSoup(render_product(product), "html.parser")
    expectations = {"h30269_dy": "越高股息越厚", "ndx_pe": "越低越便宜", "VXNCLS": "越高波动越大",
                    "DFII10": "走高通常压制估值", "DX-Y.NYB": "越高美元越强", "DEXCHUS": "越高人民币越弱"}
    for key, hint in expectations.items():
        card = soup.select_one(f'[data-dashboard-metric="{key}"]')
        assert card is not None
        assert hint in card.select_one(".metric-heading").get_text()
        assert "越高越好" not in card.get_text() and "越低越好" not in card.get_text()


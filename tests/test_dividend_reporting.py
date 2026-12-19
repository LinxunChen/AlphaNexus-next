"""Reporting contract: zero, unknown, all objectives and all constraints survive."""

import numpy as np
import pandas as pd

from investment_assistant.bounded_dividend_research import make_inputs
from investment_assistant.dividend_optimization import review_candidate
from investment_assistant.dividend_reporting import full_candidate, percentage, points, verdict
from investment_assistant.market_clock import sessions


def test_zero_and_unknown_are_distinct_and_points_are_not_ratios():
    assert percentage(0) == "0.00%"
    assert percentage(None) == "未验证"
    assert points(0.02) == "+2.000个百分点"
    assert verdict(True) == "通过"
    assert verdict(False) == "失败"
    assert verdict(None) == "未验证"


def test_review_report_includes_full_shared_objectives_constraints_and_diagnostics(tmp_path):
    days = pd.DatetimeIndex(sessions("2023-06-01", "2026-09-30", "CN"))
    prices = np.exp(np.arange(len(days)) * 0.0002 + 0.05 * np.sin(np.arange(len(days)) / 20))
    inputs = make_inputs(pd.DataFrame({"adj_open": prices, "adj_close": prices, "cash_percent": 2.0}, index=days), "2023-07-01", "2026-09-30")
    daily = pd.DataFrame({"factor::high": 5 + 2 * np.sin(np.arange(len(days)) / 30)}, index=days)
    evidence = review_candidate({"candidate_id": "test", "coefficients": {"factor::high": 1.0}}, {"capped_proxy_39m": (inputs, daily)}, "test", tmp_path)
    rendered = "\n".join(full_candidate("test", evidence))
    for required in ["年化收益", "累计收益", "最大回撤", "波动率", "夏普", "年化换手", "平均实际仓位", "较差持有期超额", "表达项数",
                     "24月", "36月", "连续年度", "0.05%成本", "合法邻域", "保守通过比例", "完整年度实际收益", "逐项中性化", "全部月度起点",
                     "monthly_3_30", "zero_cash_interest", "extra_month_lag", "同平均仓位", "分档后续收益", "历史知识版本"]:
        assert required in rendered, required
    assert percentage(evidence["capped_proxy_39m"]["metrics"]["cagr"]) in rendered
    assert "正式晋升：否" in rendered

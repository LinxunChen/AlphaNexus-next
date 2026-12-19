"""Verify native adjusted prices through the acquisition boundary."""

import pytest

from investment_assistant.cn_prices import fetch_cn_prices

ASSET = {"symbol": "563020", "history_start": "2026-10-09"}


def response(api, params, fields):
    rows = [[params["ts_code"], "20261012", 1.2], [params["ts_code"], "20261009", 1.0 if api == "fund_adj" else 1.1]]
    return {"code": 0, "data": {"fields": fields.split(","), "items": rows}}


def test_native_factors_adjust_close_without_replacing_quote():
    result = fetch_cn_prices(ASSET, "2026-10-12", response)
    assert result["rows"][0]["close"] == 1.1
    assert result["rows"][0]["adj_close"] == pytest.approx(1.1 / 1.2)
    assert result["rows"][-1]["adj_close"] == 1.2
    assert result["adjustment_base_date"] == "2026-10-12"


@pytest.mark.parametrize("problem", ["identity", "missing_factor", "zero_factor", "duplicate", "missing_close"])
def test_native_price_contract_rejects_invalid_response(problem):
    def invalid(api, params, fields):
        payload = response(api, params, fields)
        rows = payload["data"]["items"]
        if problem == "identity":
            rows[0][0] = "QQQM"
        elif problem == "missing_factor" and api == "fund_adj":
            rows.pop()
        elif problem == "zero_factor" and api == "fund_adj":
            rows[0][2] = 0
        elif problem == "duplicate":
            rows.append(rows[0])
        elif problem == "missing_close" and api == "fund_daily":
            rows.pop()
        return payload
    with pytest.raises(ValueError):
        fetch_cn_prices(ASSET, "2026-10-12", invalid)

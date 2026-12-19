"""Independent arithmetic against saved public HTTP responses for all six assets."""

import argparse
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from urllib.request import urlopen


def technical_reference(rows):
    prices = [Decimal(str(row["adj_close"])) for row in rows]
    current = prices[-1]
    averages = {f"ma{window}": {"value": (current / (sum(prices[-window:]) / window) - 1) * 100}
                if len(prices) >= window else {"value": None, "status": "insufficient_history"}
                for window in (60, 250)}
    rsi = {"value": None, "status": "insufficient_history"}
    if len(prices) >= 15:
        deltas = [later - earlier for earlier, later in zip(prices[:-1], prices[1:], strict=True)]
        gain = sum(max(delta, Decimal(0)) for delta in deltas[:14]) / 14
        loss = sum(max(-delta, Decimal(0)) for delta in deltas[:14]) / 14
        for delta in deltas[14:]:
            gain = (gain * 13 + max(delta, Decimal(0))) / 14
            loss = (loss * 13 + max(-delta, Decimal(0))) / 14
        rsi = {"value": gain / (gain + loss) * 100 if gain + loss else Decimal(50)}
    peak = max(prices)
    high = max(row["date"] for row, price in zip(rows, prices, strict=True) if price == peak)
    # Independently partition recovered cycles at running records; small and
    # unfinished cycles cannot become the previous completed >=5% cycle.
    cycles, high_index, low_index = [], 0, 0
    for index, price in enumerate(prices[1:], start=1):
        if price >= prices[high_index]:
            loss = (prices[low_index] / prices[high_index] - 1) * 100
            if loss <= -5:
                cycles.append({"value": loss, "peak_date": rows[high_index]["date"],
                               "trough_date": rows[low_index]["date"], "recovery_date": rows[index]["date"]})
            high_index = low_index = index
        elif price < prices[low_index]:
            low_index = index
    return {**averages, "rsi14": rsi, "drawdown_history": {"value": (current / peak - 1) * 100, "high_date": high},
            "drawdown_previous": cycles[-1] if cycles else {"value": None}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8767")
    parser.add_argument("--output", type=Path, required=True, help="internal evidence directory; raw licensed histories must stay local")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    data = {}
    for route in ("product", "health", "data", "records"):
        with urlopen(args.url + "/api/" + route, timeout=30) as response:
            data[route] = json.load(response)
        (args.output / f"{route}.json").write_text(json.dumps(data[route], ensure_ascii=False, indent=2) + "\n")
    # Sequential HTTP reads have distinct read clocks; every business field must agree.
    def comparable_assets(assets):
        return [{**asset, "market_timing": {k: v for k, v in asset["market_timing"].items() if k != "read_at"}}
                for asset in assets]
    assert comparable_assets(data["data"]["assets"]) == comparable_assets(data["product"]["assets"])
    records = data["records"]
    publications = records["dashboard"]["publications"]
    summary = {"read_at": data["product"]["read_at"], "validation": "real saved public reads + independent Decimal arithmetic", "assets": []}
    for asset in data["product"]["assets"]:
        symbol = asset["symbol"]
        publication = records["publication"] if symbol == "QQQM" else publications["price:" + symbol]
        assert asset["coverage"]["complete"] is True
        rows = [row for row in publication["rows"] if row["date"] <= asset["quote"]["date"]]
        assert publication["revision"] == asset["revision"]
        assert asset["quote"]["close"] == rows[-1]["close"]
        expected_return = (Decimal(str(rows[-1]["adj_close"])) / Decimal(str(rows[-2]["adj_close"])) - 1) * 100
        assert abs(asset["quote"]["change_percent"] - float(expected_return)) < 1e-9
        refs = technical_reference(rows)
        for metric in asset["technical"]:
            reference = refs[metric["key"]]
            if reference["value"] is None:
                assert metric["value"] is None
                assert metric["status"] == reference.get("status", "no_completed_cycle")
            else:
                assert abs(metric["value"] - float(reference["value"])) < 1e-9, (symbol, metric, reference)
            for key in ("high_date", "peak_date", "trough_date", "recovery_date"):
                if key in reference:
                    assert metric[key] == reference[key]
        series_summary = []
        for metric in asset["dashboard"]:
            assert metric["value"] is not None, (symbol, metric["key"], metric["reason"])
            saved = publications[metric["key"]]
            valid = [row for row in saved["observations"] if row["value"] is not None and row["date"] <= metric["date"]]
            for percentile in metric["percentiles"].values():
                window = [row for row in valid if percentile["start"] <= row["date"] <= percentile["end"]]
                expected = sum(row["value"] <= valid[-1]["value"] for row in window) / len(window) * 100
                assert abs(percentile["value"] - expected) < 1e-10
                assert percentile["samples"] == len(window)
            for years, selected in metric.get("display_percentiles", {}).items():
                local = metric["percentiles"][years]
                if selected["method"] == "provider_precomputed":
                    original = saved["provider_percentiles"][years]
                    assert selected["samples"] is None
                    assert local["status"] == "available" or (years == "10" and local["status"] == "incomplete_history" and len(local["missing_dates"]) / local["expected_samples"] <= .005)
                    assert selected["status"] == local["status"]
                    assert original["subject"] == saved["subject"] and original["date"] == metric["date"]
                    assert original["current_value"] == valid[-1]["value"]
                    if saved["source"] == "futu":
                        assert metric["key"] == "brkb_pb" and years == "10" and original["raw_unit"] == "percent"
                        assert selected["value"] == original["raw_value"]
                        window = [row for row in valid if local["start"] <= row["date"] <= local["end"]]
                        point = Decimal(str(valid[-1]["value"]))
                        lower = Decimal(sum(Decimal(str(row["value"])) < point for row in window)) / len(window) * 100
                        upper = Decimal(sum(Decimal(str(row["value"])) <= point for row in window)) / len(window) * 100
                        assert lower <= Decimal(str(selected["value"])) <= upper
                    else:
                        assert abs(selected["value"] - float(Decimal(str(original["raw_value"])) * 100)) < 1e-10
                        window = [row for row in valid if local["start"] < row["date"] < local["end"]]
                        expected = sum(Decimal(str(row["value"])) <= Decimal(str(valid[-1]["value"])) for row in window) / len(window) * 100
                        assert abs(selected["value"] - expected) < 1e-8
                    assert selected["verification"]["reference_samples"] == len(window)
                else:
                    assert selected["value"] == local["value"] and selected["status"] == local["status"]
            changes = metric.get("changes") or {"20": metric.get("change")}
            for change in changes.values():
                if not change or change["status"] != "available":
                    continue
                window = valid[-change["periods"] - 1:]
                multiplier = 100 if saved["unit"] == "percent" else 1
                expected = (Decimal(str(window[-1]["value"])) - Decimal(str(window[0]["value"]))) * multiplier
                assert abs(change["value"] - float(expected)) < 1e-9
                assert (change["start_date"], change["end_date"]) == (window[0]["date"], window[-1]["date"])
            series_summary.append({key: metric[key] for key in ("key", "subject", "value", "unit", "date", "status", "source", "source_version", "coverage", "percentiles", "display_percentiles", "provider_percentiles", "change")} | {"changes": metric.get("changes")})
        summary["assets"].append({"symbol": symbol, "name": asset["name"], "quote": asset["quote"], "coverage": asset["coverage"],
                                  "revision": asset["revision"], "technical_reference": refs, "series": series_summary})
    summary["limits"] = ["current-vintage is not historical PIT proof", "single collection does not prove future unattended daily operation"]
    (args.output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str) + "\n")
    hashes = {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in args.output.glob("*.json") if file.name != "json-sha256.json"}
    (args.output / "json-sha256.json").write_text(json.dumps(hashes, indent=2) + "\n")
    print(json.dumps({"verified_assets": [asset["symbol"] for asset in summary["assets"]], "output": str(args.output)}, ensure_ascii=False))


if __name__ == "__main__":
    main()

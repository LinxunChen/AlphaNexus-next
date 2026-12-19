"""Live EOD consumers. Frozen Yahoo captures retain their original adapters and labels."""
import json
from datetime import UTC, datetime

from .brkb_calibrated_model import HISTORY_START
from .brkb_x_sources import BRKBInputs
from .dashboard_sources import ASSET_BY_SYMBOL, DashboardSources
from .market_clock import timing
from .source_inputs import capture_fred_evidenced, collect_fred_capture
from .tiingo_prices import BASE, VERSION, TiingoPrices
from .tracking_sources import TrackingInputs


class TiingoDashboard(DashboardSources):
    _us_close: tuple[list, dict]

    def fetch(self, key, target):
        saved = super().fetch(key, target)
        if key == 'brkb_pb' and self.price_db is not None and saved.get('transport') == 'opend':
            from .brk_close_evidence import collect_close_evidence
            return collect_close_evidence(self.price_db, saved, target)
        return saved

    def _prices(self, key, target):
        if key != "price:BRK-B":
            return super()._prices(key, target)
        symbol = "BRK-B"
        asset = ASSET_BY_SYMBOL[symbol]
        provider = TiingoPrices(symbol=symbol)
        retained = getattr(self, "_us_close", None)
        if retained is None:
            rows = provider.fetch(asset["history_start"], target)
        else:
            rows, receipt = retained
            if receipt["symbol"] != symbol or receipt["target"] != target:
                raise ValueError("retained Tiingo close identity mismatch")
            provider.source_receipt = receipt
        result = self._metadata(key, source=provider.name, version=provider.version, url=BASE + symbol + "/prices",
                                definition=asset["identity_sources"][0], terms="Tiingo EOD，个人账户内部研究",
                                start=asset["history_start"], calendar="US")
        result.update(symbol=symbol, currency="USD", rows=rows, identity_sources=asset["identity_sources"],
                      identity=dict(symbol=symbol, currency="USD", exchangeName="NYSE", instrumentType="EQUITY"),
                      adjustment="拆股统一到当前股数；报价使用收盘价，技术指标使用含分红及拆股调整的收盘价。",
                      source_receipt=provider.source_receipt)
        return result

    def for_confirmed_close(self, target, now):
        from copy import copy

        from .market_clock import session_close_at
        from .tiingo_prices import HistoryUnavailable
        provider = TiingoPrices(symbol="BRK-B")
        try:
            rows = provider.read_history(ASSET_BY_SYMBOL["BRK-B"]["history_start"], target)
        except HistoryUnavailable:
            return None
        receipt = provider.source_receipt
        close = session_close_at(target, "US")
        if (receipt is None or not rows or rows[-1]["date"] != target or close is None
                or receipt.get("history_through", target) != target
                or not close <= datetime.fromisoformat(receipt["prices"]["received_at"]) <= now
                or datetime.fromisoformat(receipt["identity"]["received_at"]) > now):
            return None
        source = copy(self)
        source._us_close = (rows, receipt)
        return source

    def confirm_retained_price(self):
        if getattr(self, "_us_close", None) is None:
            return super().confirm_retained_price()
        # The writer replays both immutable raw responses through source_admission
        # in the same transaction immediately before and after insertion.

    def for_retained_price(self, key, target, now):
        if key == "price:BRK-B":
            return None
        return super().for_retained_price(key, target, now)

    def check_shared_ready(self, key, target):
        if key != "price:BRK-B":
            super().check_shared_ready(key, target)

    def check_ready(self, key):
        if key != "price:BRK-B":
            super().check_ready(key)


def capture_cash(cache, day=None, *, retained=False):
    if retained and day and (cache / "DFF.receipt.json").is_file():
        from .market_clock import calendar
        from .tracking import cash_factor
        saved = cash_input(json.loads((cache / "DFF.receipt.json").read_bytes()), day)
        previous = calendar("US").previous_session(day).date().isoformat()
        factor, _ = cash_factor(saved, previous, day)
        if factor is not None:
            return saved
    raw, receipt = capture_fred_evidenced("DFF", cache / "failures", collector=collect_fred_capture)
    cache.mkdir(parents=True, exist_ok=True)
    from .tiingo_prices import persist
    persist(cache / "DFF.csv", raw)
    persist(cache / "DFF.receipt.json", json.dumps(receipt).encode())
    return cash_input(receipt, day)


def cash_input(receipt, day=None):
    return dict(object="DFF", unit="percent", source="fred", source_version=receipt["receipt_version"],
                collected_at=receipt["fetched_at"], receipt=receipt,
                observations=[dict(date=r["observation_date"], value=r["value"]) for r in receipt["observations"]
                              if day is None or "2003-12-01" <= r["observation_date"] <= day])


class TiingoTracking(TrackingInputs):
    def fetch(self, start, end):
        closed = min(end, timing(datetime.now(UTC))["closed_session"])
        provider = TiingoPrices(include_open=True)
        rows = provider.fetch(start, closed, retained=True)
        errors = []
        opening = {}
        if end > closed:
            bar, evidence = provider.opening(end)
            if bar:
                rows.append(bar)
            opening = {"opening_price_receipt": evidence}
        try:
            cash = capture_cash(self.cache, closed, retained=True)
        except (OSError, ValueError, RuntimeError) as exc:
            # Use the same qualified, timestamped DFF fallback as the existing account.
            saved = self.cache / "DFF.receipt.json"
            if not saved.is_file():
                raise
            cash = cash_input(json.loads(saved.read_bytes()))
            errors.append("DFF: " + type(exc).__name__)
        return dict(symbol="QQQM", source=provider.name, source_version=VERSION, rows=rows, dff=cash,
                    collected_at=datetime.now(UTC).isoformat(), source_available_at=None, source_errors=errors,
                    price_receipt=provider.source_receipt, **opening)


class TiingoBerkshire(BRKBInputs):
    def market_capture(self, target, *, retained=False):
        price = TiingoPrices(symbol="BRK-B", include_open=True)
        bars = price.fetch(HISTORY_START, target, retained=retained)
        return dict(kind="current_capture", requested_target=target, symbol="BRK-B", market="US", currency="USD",
                    source=price.name, source_version=VERSION, collected_at=datetime.now(UTC).isoformat(),
                    prices=bars, price_receipt=price.source_receipt, series={"cash": capture_cash(self.cache,target, retained=retained)})

    def tracking(self, start, end):
        target = min(end, timing(datetime.now(UTC))["closed_session"])
        snap = self.snapshot
        if (not snap or snap["source"] != "tiingo" or snap["prices"][-1]["date"] != target):
            snap = self.market_capture(target, retained=True)
        rows = list(snap["prices"])
        opening = {}
        if end > target:
            bar, evidence = TiingoPrices(symbol="BRK-B").opening(end)
            if bar:
                rows.append(bar)
            opening = {"opening_price_receipt": evidence}
        return dict(symbol="BRK-B", market="US", source=snap["source"], source_version=VERSION, rows=rows,
                    price_receipt=snap["price_receipt"], dff=snap["series"]["cash"],
                    collected_at=datetime.now(UTC).isoformat(), **opening)

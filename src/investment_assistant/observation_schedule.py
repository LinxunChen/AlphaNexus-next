"""Dispatch score refreshes separately from account work when the input window closes."""

from . import observation_models as models
from . import x0599_runtime as runtime
from .market_clock import timing
from .market_notifications import score_deadline
from .storage import connection


def closed_session(primary, symbol, now):
    """Return the expired target only for routes requiring same-session receipts."""
    if symbol not in (models.dividend_latest_model.SYMBOL, models.gold_treasury_model.SYMBOL):
        return None
    target = timing(now, "CN")["expected_session"]
    # Before today's score is due, expected_session still denotes the previous
    # trading day. Do not reopen it at midnight, on weekends or at market open.
    if now < score_deadline("CN", target):
        return None
    model = models.model_for_path(runtime.model_path(primary, symbol), symbol=symbol)
    if model in (models.dividend_latest_model, models.gold_treasury_model):
        return target
    return None


def run_observation(primary, source, now, *, scheduled=True, symbol="563020"):
    target = closed_session(primary, symbol, now)
    pending = False
    if target is None and scheduled and symbol == "159209":
        from .dividend_brief_schedule import BEIJING, RESERVE_CLOSE_START, waiting_for_index
        day = now.astimezone(BEIJING).date().isoformat()
        pending = day >= RESERVE_CLOSE_START and waiting_for_index(primary, day, now)
    if target is None and not pending:
        return runtime.run_observation(primary, source, now, scheduled=scheduled, symbol=symbol)

    # A late full capture would write a new failed admission against the frozen
    # session. Never issue a replacement pass either. Existing blocks stand.
    path = runtime.model_path(primary, symbol)
    with connection(path, readonly=True) as conn:
        active = runtime.activation_valid(conn)
        runtime.verify_retained(conn)
    model = models.model_for_version(active["model_version"])
    if model.SYMBOL != symbol or not pending and model not in (models.dividend_latest_model, models.gold_treasury_model):
        raise ValueError("评分窗口检查期间模型路由已改变")
    account = runtime._advance_observation_accounts(path, source, model, now, scheduled)
    if pending:
        return dict(status="missing", target=day, reason="等待独立定时任务核对全收益指数", tracking=account)
    return dict(status="already_attempted", target=target, window_closed=True, tracking=account)

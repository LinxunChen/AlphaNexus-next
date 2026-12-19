from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError

import pytest

from investment_assistant.provider import YahooPrices
from investment_assistant.yahoo_cooldown import YahooCooldown, YahooDeferred


def rejected(gate, scope, *, core=False):
    with pytest.raises(YahooDeferred) as result, gate.request(scope=scope, core=core):
        raise HTTPError('offline', 429, 'Too Many Requests', {}, None)
    assert result.value.network_attempted
    return datetime.fromisoformat(result.value.retry_at)


def test_old_session_429_then_current_score_preflight_before_account(tmp_path, monkeypatch):
    # Beijing 07:19:54: the prior BRK dashboard reconciliation enters the third backoff tier.
    clock = [datetime(2026, 11, 24, 23, 19, 54, tzinfo=UTC)]
    monkeypatch.setattr('investment_assistant.yahoo_cooldown.utc_now', lambda: clock[0])
    gate = YahooCooldown(tmp_path)
    gate._write({'failures': 2, 'retry_at': (clock[0] - timedelta(hours=12)).isoformat()})
    eligible = rejected(gate, 'history:BRK-B')
    source = YahooPrices(tmp_path / 'score', yahoo_state_dir=tmp_path)
    clock[0] = eligible - timedelta(minutes=4)
    with pytest.raises(YahooDeferred) as preflight:
        source.check_history_ready('2026-11-10', '2026-11-24')
    assert not preflight.value.network_attempted
    # Restart between preflight and expiry. Also exercise a normal several-minute worker tick.
    gate = YahooCooldown(tmp_path)
    for lag in (24, 360):
        clock[0] = eligible + timedelta(seconds=lag)
        with pytest.raises(YahooDeferred) as account, gate.request(scope='history:QQQM'):
            pytest.fail('account obtained the pending score slot')
        assert not account.value.network_attempted
    with gate.request(scope='history:QQQM', core=True):
        pass
    with gate.request(scope='history:QQQM'):
        pass


def test_second_eligible_score_gets_a_turn_after_first_was_rejected(tmp_path, monkeypatch):
    clock = [datetime(2026, 11, 25, 1, 26, 31, tzinfo=UTC)]
    monkeypatch.setattr('investment_assistant.yahoo_cooldown.utc_now', lambda: clock[0])
    gate = YahooCooldown(tmp_path)
    eligible = rejected(gate, 'history:QQQM', core=True)
    for symbol in ('QQQM', 'BRK-B'):
        with pytest.raises(YahooDeferred), gate.request(scope='history:' + symbol, core=True):
            pytest.fail('left cooldown early')
    clock[0] = eligible + timedelta(seconds=1)
    with pytest.raises(YahooDeferred) as wait, gate.request(scope='history:QQQM', core=True):
        pytest.fail('the previously rejected score took both slots')
    assert not wait.value.network_attempted
    with gate.request(scope='history:BRK-B', core=True):
        pass
    with gate.request(scope='history:QQQM', core=True):
        pass


def test_abandoned_waiter_expires_and_low_priority_never_reserves(tmp_path, monkeypatch):
    clock = [datetime(2026, 11, 25, 1, tzinfo=UTC)]
    monkeypatch.setattr('investment_assistant.yahoo_cooldown.utc_now', lambda: clock[0])
    gate = YahooCooldown(tmp_path)
    eligible = rejected(gate, 'history:BRK-B')
    with pytest.raises(YahooDeferred), gate.request(scope='history:QQQM'):
        pytest.fail('left cooldown early')
    clock[0] = eligible
    # An old request alone cannot reserve the transport.
    eligible = rejected(gate, 'history:BRK-B')
    with pytest.raises(YahooDeferred), gate.request(scope='history:QQQM', core=True):
        pytest.fail('left cooldown early')
    clock[0] = eligible + timedelta(minutes=10)
    with gate.request(scope='history:BRK-B'):
        pass

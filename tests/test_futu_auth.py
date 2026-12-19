"""OAuth renewal, restart behavior and quote-only transport boundary."""
import json
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.dashboard_sources import DashboardSources
from investment_assistant.dashboard_store import update_dashboard
from investment_assistant.futu_client import FutuClient, request_json, validate_token
from investment_assistant.product import read_records
from investment_assistant.storage import initialize


class Store:
    def __init__(self):
        self.grant = {'client_id': 'controlled-client', 'refresh_token': 'dummy00'}
    def load(self):
        return dict(self.grant)
    def save(self, value):
        self.grant = dict(value)


def test_renewal_rotation_and_new_process_instance_use_persisted_grant(monkeypatch):
    store = Store()
    calls = []
    def response(path, params, **kwargs):
        calls.append((path, params.copy()))
        return {'access_token': 'dummy01', 'refresh_token': 'dummy02', 'token_type': 'Bearer',
                'scope': 'quote:read accid:123456', 'expires_in': 7200}
    monkeypatch.setattr('investment_assistant.futu_client.request_json', response)
    source = FutuClient(store)
    assert source._access() == 'dummy01'
    assert store.grant['refresh_token'] == 'dummy02'
    assert source._access() == 'dummy01' and len(calls) == 1
    source._expires = datetime.now(UTC)-timedelta(seconds=1)
    source._access()
    FutuClient(store)._access()
    assert len(calls) == 3
    assert calls[-1][1]['refresh_token'] == 'dummy02'
    assert 'access_token' not in json.dumps(store.grant)


@pytest.mark.parametrize('scope', ['trade:read', 'quote:read trade:write', 'quote:read quote:write', None, ['quote:read']])
def test_extra_or_malformed_permissions_are_rejected(scope):
    with pytest.raises(RuntimeError):
        validate_token({'access_token': 'dummy03', 'token_type': 'Bearer', 'scope': scope})


def test_unknown_paths_or_objects_are_rejected_before_any_network_call():
    for path, params in [('/api/v1.0/trade/positions', {}),
                         ('/api/v1.0/quote/snapshot', {'code_list': ['US.AAPL']}),
                         ('/api/v1.0/quote/US.BRK.B/valuation/detail', {'valuation_type': 1, 'interval_type': 7})]:
        with pytest.raises(RuntimeError):
            request_json(path, params, token='dummy03')


def test_network_exception_cannot_expose_authorization(monkeypatch):
    class Failed:
        def open(self, *args, **kwargs):
            raise OSError('dummy03 credential in provider exception')
    monkeypatch.setattr('investment_assistant.futu_client.build_opener', lambda *args: Failed())
    with pytest.raises(RuntimeError) as error:
        request_json('/api/v1.0/quote/snapshot', {'code_list': ['US.BRK.B']}, token='dummy03')
    assert 'dummy03' not in str(error.value)


def test_expiry_overflow_fails_the_dataset_without_leaving_running_writer(tmp_path, monkeypatch):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    def response(*args, **kwargs):
        return {'access_token': 'dummy03', 'token_type': 'Bearer', 'scope': 'quote:read', 'expires_in': 10**20}
    monkeypatch.setattr('investment_assistant.futu_client.request_json', response)
    source = DashboardSources(tmp_path, futu_client=FutuClient(Store()))
    result = update_dashboard(db, source, datetime.now(UTC), keys=['brkb_pb'], pause=lambda _: None)
    assert result['status'] == 'failed' and result['results']['brkb_pb']['attempts'] == 3
    saved = read_records(db)
    assert all(row['status'] == 'failed' for row in saved['dashboard']['runs'])
    assert 'dummy03' not in json.dumps(saved)

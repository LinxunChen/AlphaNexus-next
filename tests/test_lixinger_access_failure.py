import gzip
import io
import json
from urllib.error import HTTPError

import pytest

from investment_assistant.dashboard_sources import DashboardSources
from investment_assistant.source_errors import failure_detail


@pytest.mark.parametrize('body, encoding, reason', [
    (json.dumps({'code': 0, 'message': '服务已到期 dummy00'}).encode(), '', 'expired'),
    (gzip.compress(json.dumps({'code': 0, 'message': '账号无权限 dummy00'}).encode()), 'gzip', 'entitlement'),
    (b'private non-JSON response', '', None),
])
def test_lixinger_access_refusal_is_safe_and_has_no_transport_retry(tmp_path, monkeypatch, body, encoding, reason):
    def denied(req, **kwargs):
        raise HTTPError(req.full_url, 403, 'dummy00', {'Content-Encoding': encoding}, io.BytesIO(body))

    monkeypatch.setattr('investment_assistant.dashboard_sources.urlopen', denied)
    with pytest.raises(RuntimeError) as exc:
        DashboardSources(tmp_path, token='dummy00')._lixinger('us/index/fundamental', {'stockCodes': ['.NDX']})
    detail = failure_detail(exc.value)
    assert (detail['source'], detail['http_status'], detail['classification'], detail['retryable']) == (
        'lixinger', 403, 'permission', False)
    assert detail.get('provider_reason') == reason
    assert 'dummy00' not in str(exc.value) + str(detail)

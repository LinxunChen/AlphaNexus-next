import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError

import pytest

from investment_assistant.futu_us_prices import capture_actions, capture_daily, capture_identity
from investment_assistant.source_errors import SourceReadError


class Response(io.BytesIO):
    status = 200


def encoded(data):
    return json.dumps({'ret_code': 0, 'data': data}).encode()


def test_regular_close_has_immutable_evidence_and_no_synthetic_publication_time(tmp_path):
    bar = {'date': 20261120, 'time_key': int(datetime(2026, 11, 20, 5, tzinfo=UTC).timestamp()*1000),
           'open': 250.8, 'close': 251.23, 'name': 'Invesco NASDAQ 100 ETF'}
    raw = encoded({'kline_list': [bar], 'volume_precision': 0})

    def read(request, *, timeout):
        assert '/US.QQQM/history-kline?' in request.full_url
        assert 'ktype=2&autype=0&extended_time=0' in request.full_url
        return Response(raw)

    result = capture_daily('QQQM', '2026-11-20', '2026-11-20', client=read, evidence_dir=tmp_path)
    assert result['rows'] == [{'date': '2026-11-20', 'open': 250.8, 'close': 251.23}]
    assert result['source_available_at'] is None
    assert Path(result['raw_path']).read_bytes() == raw
    assert result['raw_sha256'] == hashlib.sha256(raw).hexdigest()
    assert result['currency_basis'] and result['identity_basis']


def test_missing_session_and_unsafe_archive_fail(tmp_path):
    raw = encoded({'kline_list': []})
    with pytest.raises(ValueError, match='no valid US equity bars'):
        capture_daily('BRK-B', '2026-11-20', '2026-11-20', client=lambda *a, **kw: Response(raw))
    private = b'{"ret_code":0,"data":{},"pagination":{"next_page_token":"dummy00"}}'
    with pytest.raises(ValueError, match='private field'):
        capture_actions('QQQM', client=lambda *a, **kw: Response(private), evidence_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_gateway_permission_format_is_redacted():
    def denied(*a, **kw):
        raise HTTPError('test', 403, 'test', {}, io.BytesIO(b'{"code":-12006,"trace_id":"private"}'))
    with pytest.raises(SourceReadError) as error:
        capture_identity('BRK-B', client=denied)
    assert error.value.evidence['provider_code'] == -12006
    assert error.value.evidence['http_status'] == 403
    assert 'private' not in str(error.value.evidence)


def test_partial_or_wrong_security_does_not_pass():
    bar={'date': 20261120, 'time_key': 1795150800000, 'open': 250, 'close': 251, 'name': 'QQQM', 'code': 'US.QQQ'}
    with pytest.raises(ValueError, match='identity'):
        capture_daily('QQQM', '2026-11-20', '2026-11-20', client=lambda *a, **k: Response(encoded({'kline_list':[bar]})))
    with pytest.raises(ValueError):
        capture_daily('QQQM', '2026-11-19', '2026-11-20',
                      client=lambda *a, **k: Response(encoded({'kline_list':[{k:v for k,v in bar.items() if k!='code'}]})))


def test_wrong_name_or_registered_security_id_fails_even_with_matching_route():
    bar = {'date': 20261120, 'time_key': 1795150800000, 'open': 250, 'close': 251, 'name': 'Another ETF'}
    with pytest.raises(ValueError, match='registered identity'):
        capture_daily('QQQM', '2026-11-20', '2026-11-20',
                      client=lambda *a, **k: Response(encoded({'kline_list': [bar]})))
    identity = {'code': 'US.QQQM', 'name': 'Invesco NASDAQ 100 ETF', 'stock_type': 'ETF', 'stock_id': 9}
    with pytest.raises(ValueError, match='identity mismatch'):
        capture_identity('QQQM', client=lambda *a, **k: Response(encoded({'basic_list': [identity]})))

"""Interface failures may fall back; invalid data and unqualified series may not."""

import copy
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from investment_assistant import fred_api as api
from investment_assistant import source_admission as gate
from investment_assistant import source_inputs as source

NOW = datetime(2026, 10, 21, 3, tzinfo=UTC)
ROOT = Path(source.__file__).resolve().parents[2]
EVIDENCE = None
KEY = "test-key-do-not-persist-123456789"


@pytest.fixture(autouse=True)
def qualified_fixture(tmp_path, monkeypatch):
    """Portable small synthetic captures; real histories are replayed separately."""
    global EVIDENCE
    EVIDENCE = tmp_path / "evidence"
    EVIDENCE.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    policy = json.loads(api.POLICY_PATH.read_bytes())
    report = {"series": {}}
    for key in policy["series"]:
        params = api.parameters(key, "2026-10-20")
        payload = {k: v for k, v in params.items() if k not in {"series_id", "limit", "offset", "output_type"}}
        payload.update(
            limit=api.API_LIMIT,
            offset=0,
            output_type=1,
            count=3,
            order_by="observation_date",
            observations=[
                {"date": day, "value": value, "realtime_start": "2026-10-20", "realtime_end": "2026-10-20"}
                for day, value in [("2026-10-15", "2.00"), ("2026-10-16", "."), ("2026-10-19", "2.01")]
            ],
        )
        raw = json.dumps(payload).encode()
        (EVIDENCE / (key + "-api-0.json")).write_bytes(raw)
        (EVIDENCE / (key + ".csv")).write_bytes(api.normalize(raw, key, params))
        report["series"][key] = {"status": "equal_current_capture", "pagination_complete": True}
    (EVIDENCE / "results.json").write_text(json.dumps(report))
    policy["comparison_report"] = "evidence/results.json"
    for key, entry in policy["series"].items():
        entry["evidence"] = {
            str(Path("evidence") / name): hashlib.sha256((EVIDENCE / name).read_bytes()).hexdigest()
            for name in [key + ".csv", key + "-api-0.json", "results.json"]
        }
    path = config / "fred-interface-fallback.json"
    path.write_text(json.dumps(policy))
    monkeypatch.setattr(api, "POLICY_PATH", path)


def body(series="DFF"):
    return (EVIDENCE / (series + "-api-0.json")).read_bytes()


class Response:
    def __init__(self, raw, url):
        self.raw, self.url = raw, url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def geturl(self):
        return self.url

    def read(self, limit):
        return self.raw[:limit]


def capture(series="DFF"):
    return api.api_receipt(body(series), series, started=NOW, finished=NOW, primary_error={"type": "TimeoutError"})


@pytest.mark.parametrize(
    "series", ["DGS1MO", "DGS2", "DGS5", "T10YIE", "DFII10", "BAMLH0A0HYM2", "VXNCLS", "DEXCHUS", "DFF"]
)
def test_paired_fixture_exact_after_normalization_and_receipt_roundtrip(series):
    raw, receipt = capture(series)
    expected = source.parse_fred_capture(
        (EVIDENCE / (series + ".csv")).read_bytes(), series, completed_at=NOW, request_started_at=NOW
    )
    assert receipt["observations"] == expected["observations"]
    assert receipt["missing_dates"] == expected["missing_dates"]
    assert receipt["transport"]["raw_response"].encode() == body(series)
    assert receipt["url"].startswith(api.API_URL)
    assert source.validate_source_capture(raw, receipt, expected_sha=receipt["receipt_sha256"]) == receipt
    assert api.qualification(series)


@pytest.mark.parametrize(
    "error,allowed",
    [
        (TimeoutError("contains private URL"), True),
        (ConnectionResetError(), True),
        (URLError(TimeoutError()), True),
        (URLError(OSError()), True),
        (URLError("unsupported proxy scheme"), False),
        *[
            (HTTPError("private", n, "private", {}, None), n in {408, 429, 500, 502, 503, 504})
            for n in [301, 400, 401, 403, 404, 408, 429, 500, 502, 503, 504]
        ],
    ],
)
def test_network_failure_classification(error, allowed):
    assert api.network_failure(error) is allowed


def test_primary_success_is_byte_identical_and_does_not_resolve_api_credentials(monkeypatch):
    raw = (EVIDENCE / "DFF.csv").read_bytes()
    monkeypatch.setattr(api, "_api_key", lambda: pytest.fail("primary path must not read credentials"))
    result = source.collect_fred_capture("DFF", opener=lambda url, **kw: Response(raw, url), clock=lambda: NOW)
    assert result == (raw, source.parse_fred_capture(raw, "DFF", completed_at=NOW, request_started_at=NOW))


@pytest.mark.parametrize(
    "bad",
    [
        b"observation_date,WRONG\n2026-10-19,1\n",
        b"observation_date,DFF\n2026-10-19,NaN\n",
        b"observation_date,DFF\n2026-10-19,1\n2026-10-19,2\n",
        b"",
    ],
)
def test_invalid_primary_content_never_triggers_backup(monkeypatch, bad):
    monkeypatch.setattr(api, "collect_api", lambda *a, **kw: pytest.fail("bad data is not an interface failure"))
    with pytest.raises(ValueError):
        source.collect_fred_capture("DFF", opener=lambda url, **kw: Response(bad, url), clock=lambda: NOW)


def test_timeout_triggers_exactly_one_api_attempt_with_safe_error_identity(monkeypatch):
    calls = []

    def failed(url, **kwargs):
        calls.append("csv")
        raise TimeoutError("private credentials in underlying error")

    def backup(series, **kwargs):
        calls.append("api")
        assert kwargs["primary_error"] == {"type": "TimeoutError"}
        return capture(series)

    monkeypatch.setattr(api, "collect_api", backup)
    assert source.collect_fred_capture("DFF", opener=failed, clock=lambda: NOW) == capture()
    assert calls == ["csv", "api"]


@pytest.mark.parametrize(
    "fault",
    [
        "units",
        "offset",
        "limit",
        "count",
        "missing_page",
        "output_type",
        "vintage",
        "duplicate_day",
        "future_day",
        "null_number",
        "bool_number",
        "nan",
        "wrong_type",
        "row_vintage",
        "file_type",
    ],
)
def test_api_partial_or_wrong_method_is_rejected(fault):
    data = json.loads(body())
    if fault == "missing_page":
        data["observations"].pop()
    elif fault == "vintage":
        data["realtime_end"] = "2026-10-19"
    elif fault == "duplicate_day":
        data["observations"][1]["date"] = data["observations"][0]["date"]
    elif fault == "future_day":
        data["observations"][-1]["date"] = "2026-10-22"
    elif fault == "row_vintage":
        data["observations"][0]["realtime_start"] = "2026-10-19"
    elif fault in {"null_number", "bool_number", "nan", "wrong_type"}:
        data["observations"][0]["value"] = {"null_number": None, "bool_number": True, "nan": "NaN", "wrong_type": 1.0}[
            fault
        ]
    else:
        data[fault] = {"units": "pc1", "offset": 1, "limit": 1, "count": True, "output_type": 2, "file_type": "xml"}[
            fault
        ]
    with pytest.raises((ValueError, TypeError)):
        api.api_receipt(json.dumps(data).encode(), "DFF", started=NOW, finished=NOW, primary_error={})


@pytest.mark.parametrize("fault", ["raw", "response", "url", "interface", "values"])
def test_api_receipt_tampering_cannot_be_hidden_by_rehashing(fault):
    raw, receipt = capture()
    if fault == "raw":
        raw += b"\n"
    elif fault == "response":
        receipt["transport"]["raw_response"] += " "
    elif fault == "url":
        receipt["url"] = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DFF"
    elif fault == "interface":
        receipt["transport"]["interface"] = "csv"
    else:
        receipt["observations"][0]["value"] += 1
    receipt["receipt_sha256"] = hashlib.sha256(
        source.canonical_json({k: v for k, v in receipt.items() if k != "receipt_sha256"})
    ).hexdigest()
    with pytest.raises(ValueError):
        source.validate_source_capture(raw, receipt, expected_sha=receipt["receipt_sha256"])


@pytest.mark.parametrize("fault", ["missing", "revoked", "evidence", "method", "module", "unqualified_series"])
def test_no_fallback_without_current_local_qualification(tmp_path, monkeypatch, fault):
    p = tmp_path / "policy.json"
    policy = json.loads(api.POLICY_PATH.read_bytes())
    p = api.POLICY_PATH.parent / ("test-" + fault + ".json")
    if fault == "revoked":
        policy["series"]["DFF"]["status"] = "revoked"
    elif fault == "evidence":
        policy["series"]["DFF"]["evidence"]["evidence/DFF.csv"] = "0" * 64
    elif fault == "method":
        policy["implementation"]["fred_api.py:normalize"] = "0" * 64
    elif fault == "module":
        policy["module_sha256"]["fred_api.py"] = "0" * 64
    if fault != "missing":
        p.write_text(json.dumps(policy))
    monkeypatch.setattr(api, "POLICY_PATH", p)
    try:
        with pytest.raises(ValueError, match="not qualified"):
            api.qualification("SOFR" if fault == "unqualified_series" else "DFF")
    finally:
        p.unlink(missing_ok=True)


def test_api_network_error_and_redirect_never_expose_key_or_response(monkeypatch):
    def failed(url, **kwargs):
        raise HTTPError(url, 401, "secret " + KEY, {}, None)

    with pytest.raises(RuntimeError) as e:
        api.collect_api("DFF", opener=failed, clock=lambda: NOW, api_key=KEY, primary_error={})
    assert KEY not in str(e.value) and "401" not in str(e.value)
    assert api.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.test") is None

    def redirect(url, **kwargs):
        return Response(body(), "https://other.test/?api_key=" + KEY)

    with pytest.raises(RuntimeError, match="ValueError"):
        api.collect_api("DFF", opener=redirect, clock=lambda: NOW, api_key=KEY, primary_error={})


def test_success_api_has_no_credential_and_original_bytes_roundtrip():
    seen = []

    def request(url, **kwargs):
        seen.append(url)
        return Response(body(), url)

    raw, receipt = api.collect_api(
        "DFF", opener=request, clock=lambda: NOW, api_key=KEY, primary_error={"type": "TimeoutError"}
    )
    assert len(seen) == 1 and KEY in seen[0] and KEY not in json.dumps(receipt)
    assert source.validate_source_capture(raw, receipt, expected_sha=receipt["receipt_sha256"]) == receipt


def test_api_key_echo_is_rejected():
    def request(url, **kwargs):
        return Response(body() + KEY.encode(), url)

    with pytest.raises(RuntimeError, match="ValueError"):
        api.collect_api("DFF", opener=request, clock=lambda: NOW, api_key=KEY, primary_error={})


def test_unqualified_or_revoked_after_capture_rolls_back_consumer_proof(monkeypatch):
    _, receipt = capture()
    payload = copy.deepcopy(gate.load_contract()[0]["bindings"]["cash/DFF"]["expected"])
    payload["receipt"] = receipt
    proof = gate.admit("cash/DFF", payload)
    assert proof["interface_qualification_sha256"]
    monkeypatch.setattr(api, "qualification", lambda series: (_ for _ in ()).throw(ValueError("revoked")))
    with pytest.raises(gate.SourceAdmissionError):
        gate.recheck(proof, payload)


def test_bad_tls_certificate_is_not_treated_as_an_availability_failure():
    import ssl

    assert not api.network_failure(URLError(ssl.SSLCertVerificationError("certificate failed")))


def test_api_capture_crossing_new_york_midnight_is_rejected():
    with pytest.raises(ValueError, match="vintage boundary"):
        api.api_receipt(
            body(),
            "DFF",
            started=datetime(2026, 10, 21, 3, 59, tzinfo=UTC),
            finished=datetime(2026, 10, 21, 4, 1, tzinfo=UTC),
            primary_error={},
        )


def test_api_dashboard_publication_and_cash_consumer_keep_actual_interface(tmp_path, monkeypatch):
    from investment_assistant.dashboard_sources import DashboardSources
    from investment_assistant.dashboard_store import update_dashboard
    from investment_assistant.storage import connection, initialize

    raw, receipt = capture("DFII10")
    monkeypatch.setattr("investment_assistant.dashboard_sources.collect_fred_capture", lambda key: (raw, receipt))
    monkeypatch.setattr("investment_assistant.dashboard_sources.collect_fred_release", lambda key: {})
    source_provider = DashboardSources(tmp_path / "cache")
    def treasury_timeout(*args):
        raise TimeoutError()
    monkeypatch.setattr("investment_assistant.treasury_real_yield.read_official", treasury_timeout)
    data = source_provider.fetch("DFII10", "2026-10-19")
    assert data["source_receipt"]["transport"]["raw_response"].encode() == body("DFII10")
    assert gate.admit("dashboard/DFII10", data)["interface_qualification_sha256"]
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    result = update_dashboard(db, source_provider, datetime(2026, 10, 20, 12, tzinfo=UTC), keys=["DFII10"], scheduled=False)
    assert result["status"] == "complete"
    with connection(db, readonly=True) as conn:
        publication = conn.execute("SELECT payload FROM dashboard_publications").fetchone()[0]
        assert "fred-observations-api" in publication

    _, cash_receipt = capture("DFF")
    cash = {**gate.load_contract()[0]["bindings"]["cash/DFF"]["expected"], "receipt": cash_receipt}
    gate.admit("cash/DFF", cash)
    cash["receipt"] = receipt  # A genuine different-series receipt still must be rejected.
    with pytest.raises(gate.SourceAdmissionError):
        gate.admit("cash/DFF", cash)


def test_qqqm_all_four_macro_inputs_identical_through_consumer(tmp_path, monkeypatch):
    from investment_assistant.qqqm_synthesis_sources import SERIES
    from investment_assistant.qqqm_synthesis_sources import capture as synthesis_capture

    bundle = tmp_path / "bundle"
    (bundle / "prefixes").mkdir(parents=True)
    pairs = {}
    for key in SERIES:
        csv_raw = (EVIDENCE / (key + ".csv")).read_bytes()
        csv_receipt = source.parse_fred_capture(csv_raw, key, completed_at=NOW, request_started_at=NOW)
        (bundle / "prefixes" / (key + ".receipt.json")).write_text(json.dumps(csv_receipt))
        pairs[key] = (csv_raw, csv_receipt)
    monkeypatch.setattr("investment_assistant.qqqm_synthesis_sources.collect_fred_release", lambda key: {})
    baseline = synthesis_capture(bundle, tmp_path / "csv", "2026-10-20", collector=lambda key: pairs[key])
    fallback = synthesis_capture(bundle, tmp_path / "api", "2026-10-20", collector=lambda key: capture(key))
    for key in SERIES:
        assert fallback["series"][key]["observations"] == baseline["series"][key]["observations"]
        assert "source_capture" not in baseline["series"][key]
        assert gate.admit("model/QQQM/" + key, fallback["series"][key])["interface_qualification_sha256"]


def test_tracking_cash_reads_api_receipt_without_changing_cash_values(tmp_path, monkeypatch):
    from investment_assistant.source_errors import SourceReadError
    from investment_assistant.tracking_sources import TrackingInputs

    raw, receipt = capture("DFF")
    monkeypatch.setattr("investment_assistant.tracking_sources.collect_fred_capture", lambda key: (raw, receipt))

    prices = [{"date": "2026-10-19", "open": 100.0, "close": 101.0, "adj_open": 100.0, "adj_close": 101.0}]

    class Prices:
        def __init__(self, *a, **kw):
            pass

        def fetch(self, *a):
            return prices

    monkeypatch.setattr("investment_assistant.tracking_sources.YahooPrices", Prices)
    inputs = TrackingInputs(tmp_path / "cash")
    with pytest.raises(SourceReadError) as failure:
        inputs.fetch("2026-10-19", "2026-10-20")
    assert failure.value.evidence["missing_dates"] == ["2026-10-20"]
    prices.append({"date": "2026-10-20", "open": 101.0, "close": 102.0, "adj_open": 101.0, "adj_close": 102.0})
    result = inputs.fetch("2026-10-19", "2026-10-20")
    assert result["dff"]["observations"] == [
        {"date": r["observation_date"], "value": r["value"]} for r in receipt["observations"]
    ]
    assert len(gate.admit_tracking(result)) == 2
    assert (tmp_path / "cash/DFF.csv").read_bytes() == raw
    assert json.loads((tmp_path / "cash/DFF.receipt.json").read_text()) == receipt

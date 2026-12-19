"""Personal service identity, opt-in and local-only gateway checks."""

import json
from datetime import UTC, datetime

import pytest

from investment_assistant import personal_research as research
from investment_assistant import personal_services as services
from investment_assistant import personal_standby as pool
from investment_assistant import tushare_gateway as gateway
from investment_assistant import weekly_project, weekly_research, worker_liveness


@pytest.fixture
def personal(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    local = root / "data/personal"
    db = local.parent / "runtime.sqlite"
    local.mkdir(parents=True)
    db.touch()
    (local / "installed.json").write_text(json.dumps(dict(primary=str(db))))
    for key, value in dict(ROOT=root, PRIMARY=db, LOCAL=local).items():
        monkeypatch.setattr(services, key, value)
    monkeypatch.setattr(gateway, "ROOT", root)
    monkeypatch.setattr(gateway, "SETTINGS", root / "data/private/tushare.json")
    monkeypatch.setattr(research, "PRIMARY", db)
    monkeypatch.setattr(services, "identity", lambda: "same")
    return db


def test_gateway_requires_selection_and_is_write_once(personal):
    assert gateway.configured(services.ROOT) == ""
    gateway.select("https://DATA.example.org")
    gateway.select("https://data.example.org/")
    assert gateway.configured(services.ROOT) == "https://data.example.org/"
    with pytest.raises(ValueError):
        gateway.select("https://other.example.org")
    assert gateway.SETTINGS.stat().st_mode & 0o077 == 0
    gateway.SETTINGS.unlink()
    gateway.SETTINGS.symlink_to(personal)
    with pytest.raises(ValueError):
        gateway.select("https://example.org")
    assert not personal.read_bytes()


def test_managed_gateway_is_preserved(tmp_path):
    (tmp_path / "data").mkdir()
    assert gateway.configured(tmp_path) == ""
    (tmp_path / "data/runtime.sqlite").touch()
    assert gateway.configured(tmp_path) == gateway.LEGACY


@pytest.mark.parametrize(
    "value",
    [
        "",
        "http://example.org",
        "https://example.org:443",
        "https://example.org/?q=1",
        "https://user@example.org",
        "https://example.org/#fragment",
        "https://example.org/abc",
        "https://example.org\n",
        "https://example..org",
        "https://127.0.0.1",
        "https://localhost",
    ],
)
def test_no_tokens_or_plaintext_in_gateway(value):
    with pytest.raises(ValueError):
        gateway.normalize(value)


def test_only_two_live_sessions_with_fresh_heartbeat_can_register(personal, monkeypatch):
    now = datetime(2026, 12, 29, 4, tzinfo=UTC)
    home = personal.parent / "local-artifacts/research-cycle"
    assert not weekly_project.required(personal, "2028-01-01")
    with services.announce(personal, "web", port=8901):
        with pytest.raises(ValueError, match="worker"):
            research.enable(home, "task", now)
        with pytest.raises(ValueError, match="运行中"):
            gateway.select("https://data.example.org")
        with services.announce(personal, "worker"):
            with pytest.raises(ValueError, match="心跳"):
                services.binding(personal)
            monkeypatch.setattr(worker_liveness, "independent_heartbeat", lambda *a: True)
            assert services.binding(personal)["port"] == 8901
            entry = research.enable(home, "task", now)
            assert entry["first_review"] == "2027-01-05" and entry["first"] == "2027-01-06"
            assert not weekly_project.required(personal, "2026-12-29")
            assert weekly_project.required(personal, "2027-01-05")
            assert research.enable(home, "task", now) == entry
            with pytest.raises(ValueError, match="调度"):
                research.enable(home, "other", now)
            monkeypatch.setattr(services, "identity", lambda: "changed")
            with pytest.raises(ValueError, match="重启"):
                services.binding(personal)
        assert services.session("worker") is None
    assert services.session("web") is None
    (home / "schedule.json").write_text("{}")
    with pytest.raises(ValueError, match="调度"):
        services.activation(personal)


def test_hardlink_cannot_truncate_a_database(personal):
    personal.write_bytes(b"keep")
    services.lock_path("web").hardlink_to(personal)
    with pytest.raises(ValueError):
        services.announce(personal, "web", port=8888)
    assert personal.read_bytes() == b"keep"


def test_inventory_distinguishes_no_archive_from_broken_archive(personal):
    root = services.ROOT
    assert "missing/archive_catalog" not in weekly_research.inventory(root)
    path = root / "data/artifact-store/catalog.sqlite"
    path.parent.mkdir()
    path.write_bytes(b"invalid sqlite")
    assert "missing/archive_catalog" in weekly_research.inventory(root)
    (services.LOCAL / "installed.json").write_text("{}")
    with pytest.raises(ValueError):
        weekly_research.inventory(root)


def test_local_standby_rejects_modified_packet_and_changed_scope(tmp_path):
    packet = tmp_path / "packet.json"
    packet.write_text("{}")
    with pytest.raises(ValueError):
        pool.part(tmp_path, dict(path=packet.name, sha256="wrong"))
    with pytest.raises(ValueError):
        pool.check_package(tmp_path, {"files": {"origins": {}}}, [], {"files": {}})


def test_auxiliary_index_starts_empty_and_is_not_replaced(personal):
    import runpy
    from pathlib import Path

    entry = Path(__file__).resolve().parents[2] / "scripts/setup_local.py"
    initialize = runpy.run_path(str(entry))["initialize_auxiliary"]
    initialize.__globals__["ROOT"] = services.ROOT
    directory = services.ROOT / "research/assets/INDEX"
    directory.mkdir(parents=True)
    (directory / "profile.json").write_text('{"asset":"INDEX"}')
    current = directory / "current.json"
    row = dict(
        research_asset="INDEX",
        profile="research/assets/INDEX/profile.json",
        current="research/assets/INDEX/current.json",
    )
    (directory.parent / "index.json").write_text(json.dumps(dict(assets=[], auxiliary=[row])))
    initialize()
    assert json.loads(current.read_bytes()) == dict(
        asset="INDEX", research_status="configuration_required", live_model=None
    )
    assert weekly_research.inspect(services.ROOT, current, "research_current")["asset"] == "INDEX"
    record = '{"asset":"INDEX","experiment":2}'
    current.write_text(record)
    initialize()
    assert current.read_text() == record


def test_standby_packet_is_separate_from_live_catalog(tmp_path, monkeypatch):
    import hashlib

    def put(name, value):
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(value))
        return dict(path=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    catalog = {"levels": {"L3": []}}
    monkeypatch.setattr(pool.cat, "_part", lambda _, key: catalog if key == "catalog" else [])
    proof = dict(registration="a", use="备用")
    ref = put("witness-a", proof)
    record = dict(
        registrations=["a"],
        use="备用",
        role="备用",
        dependency_type="standby",
        evidence_sha256=ref["sha256"],
        valid_from="2027-01-01",
    )
    version = dict(
        effective_from="2027-01-01",
        files={"catalog": put("catalog", catalog), "qualifications": put("qualifications", [record]), "witness-a": ref},
    )
    assert pool.check_package(tmp_path, version, ["a"], {"files": {}}) == {"a": proof}
    version["files"]["qualifications"] = put("qualifications", [dict(record, use="量化评分")])
    with pytest.raises(ValueError):
        pool.check_package(tmp_path, version, ["a"], {"files": {}})

import json
from contextlib import nullcontext
from datetime import datetime, timedelta

import pytest

from investment_assistant import factor_model_registry as registry
from investment_assistant import factor_production as audit
from investment_assistant import score_release_gate as gate
from investment_assistant.factor_catalog import load_catalog
from investment_assistant.storage import connection, initialize

AT = datetime.fromisoformat("2026-12-07T19:00:00+08:00")


def contract(asset, version, names):
    fields = [
        dict(field=name, source="source", source_version="revision", qualification_id=name, role=role)
        for name, role in names
    ]
    return dict(
        asset=asset,
        model_version=version,
        model_definition_id="d-" + version,
        target="2026-12-07",
        original_sha256="original",
        snapshot_sha256="snapshot",
        preflight_sha256="preflight",
        promotion_report_id="report-" + version,
        factor_inputs=dict(asset=asset, use="量化评分", version="catalog", fields=fields),
    )


def prepare(path, checked):
    initialize(path, symbol=checked["asset"])
    with connection(path) as c:
        c.execute("CREATE TABLE model_activation(activated_at,payload)")
        c.execute(
            "INSERT INTO model_activation VALUES(?,?)",
            (
                (AT - timedelta(days=1)).isoformat(),
                json.dumps(
                    dict(
                        symbol=checked["asset"],
                        model_version=checked["model_version"],
                        model_definition_id=checked["model_definition_id"],
                    )
                ),
            ),
        )
        c.execute("CREATE TABLE score_attempts(id,payload)")
        c.execute(
            "INSERT INTO score_attempts VALUES(1,?)", (json.dumps(dict(status="complete", target=checked["target"])),)
        )
        c.execute("CREATE TABLE score_records(payload)")
        c.execute("INSERT INTO score_records VALUES(?)", (json.dumps({"model_version": checked["model_version"]}),))
        c.execute("CREATE TABLE score_history_archives(id)")
        c.execute("INSERT INTO score_history_archives VALUES(1)")


@pytest.mark.parametrize("asset", ["QQQM", "159361"])
def test_switch_and_factor_registration_commit_together(tmp_path, monkeypatch, asset):
    from investment_assistant import (
        daily_scoring,
        observation_models,
        score_admission,
        score_promotion_report,
        x0599_runtime,
    )

    primary = tmp_path / "primary.sqlite"
    initialize(primary)
    old = contract(asset, "old", [("old-only", "required"), ("shared", "required")])
    new = contract(asset, "new", [("shared", "required"), ("new-only", "optional")])
    checks = [old, new]
    paths = [tmp_path / "old.sqlite", tmp_path / "new.sqlite"]
    for path, checked in zip(paths, checks, strict=True):
        prepare(path, checked)
    with connection(primary) as c:
        c.execute("CREATE TABLE tracking_versions(id,payload,created_at)")
        for checked in checks:
            meta = dict(
                symbol=asset, model_definition_id=checked["model_definition_id"], model_version=checked["model_version"]
            )
            c.execute(
                "INSERT INTO tracking_versions VALUES(?,?,?)",
                (checked["model_version"], json.dumps(meta), AT.isoformat()),
            )
    monkeypatch.setattr(score_promotion_report, "hold_approved_decision", lambda *a: nullcontext())
    monkeypatch.setattr(gate, "_apply_preflight", lambda *a, **kw: checked)
    monkeypatch.setattr(daily_scoring, "load_admission", lambda *a: checked)
    monkeypatch.setattr(
        x0599_runtime,
        "activation_valid",
        lambda c: json.loads(c.execute("SELECT payload FROM model_activation").fetchone()[0]),
    )
    monkeypatch.setattr(x0599_runtime, "verify_retained", lambda *a: None)
    monkeypatch.setattr(observation_models, "model_for_path", lambda *a, **kw: None)
    monkeypatch.setattr(score_admission, "score_eligible", lambda *a, **kw: True)

    for i, checked in enumerate(checks):
        when = AT + timedelta(days=i)

        def apply(checked=checked, when=when, path=paths[i]):
            if asset == "QQQM":
                return gate.route_qqqm(
                    primary, checked["model_version"], tmp_path, tmp_path, now=when, reason="演练", readiness=tmp_path
                )
            return gate.route_observation(primary, path, tmp_path, now=when, readiness=tmp_path)

        if i:
            with monkeypatch.context() as patch:

                def reject(*args):
                    raise ValueError("模拟登记写入失败")

                patch.setattr(registry, "register", reject)
                with pytest.raises(ValueError, match="登记写入失败"):
                    apply()
            assert audit._active_route(primary, asset, when)["model_version"] == "old"
            assert len(registry.registrations(primary, when)) == 1
        applied = apply()
        (row,) = registry.registrations(primary, when, symbol=asset)
        assert registry.fingerprint(row) == applied["factor_registration_sha256"]
        assert row["promotion_report_id"] == checked["promotion_report_id"]
        assert row["factor_inputs"]["fields"] == checked["factor_inputs"]["fields"]
        registry.verify_switch(primary, applied, checked["factor_inputs"])
        with pytest.raises(ValueError, match="登记与批准报告"):
            registry.verify_switch(
                primary, {**applied, "factor_registration_sha256": "another"}, checked["factor_inputs"]
            )
    cutoff = when - timedelta(seconds=1)
    assert audit._active_route(primary, asset, cutoff)["model_version"] == "old"
    assert audit._active_route(primary, asset, when)["model_version"] == "new"
    assert registry.registrations(primary, AT - timedelta(seconds=1)) == []
    end = AT + timedelta(days=2)
    manifest = audit.freeze_production(primary, end, load_catalog(end), start=AT - timedelta(days=1))
    daily = {
        i["model_version"]: i
        for i in manifest["expected"]
        if i["symbol"] == asset and i["consumer"] == audit.QUANT and i["purpose"] == "daily" and i["route"]
    }
    assert daily["old"]["expected_fields"] == old["factor_inputs"]["fields"]
    assert daily["new"]["expected_fields"] == new["factor_inputs"]["fields"]
    release = [i for i in manifest["expected"] if i["symbol"] == asset and i["purpose"] == "release_acceptance"]
    assert any(i["release"]["registration"]["promotion_report_id"] == new["promotion_report_id"] for i in release)


def test_weekly_compares_sources_and_roles_even_when_both_sources_have_l2():
    def field(source, role):
        return dict(field="yield", source=source, source_version="v1", qualification_id=source, role=role)

    required, optional = field("A", "required"), field("B", "optional")
    third = field("C", "optional")
    rules = [dict(r, record_id="l2") for r in (required, optional, third)]
    item = dict(
        expected_fields=[required, optional], qualifications=rules, catalog_version="v", field_rules_effective=True
    )
    for actual, should_fail in ((required, False), (optional, True), (third, True)):
        evidence, errors = {}, []
        audit._field_checks(item, [dict(actual, kind="raw", value=1)], evidence, errors, [])
        assert bool(errors) == should_fail
        assert not evidence["unqualified"]
        if actual == required:
            assert evidence["registered_source_differences"]["missing_optional"] == [("yield", "B", "v1")]


def test_release_checks_the_actual_switch_database_before_registering(tmp_path, monkeypatch):
    from investment_assistant import factor_candidate, score_release_workflow

    checked = contract("159361", "new", [("factor", "required")])
    identity = {**checked, "stage": "qualified-score"}
    receipt = dict(identity=identity, promotion={"report_id": "signed"}, factor_inputs=checked["factor_inputs"])
    monkeypatch.setattr(score_release_workflow, "verify_ready", lambda *args, **kwargs: receipt)
    primary, destination, package = (tmp_path / name for name in ("primary", "companion", "candidate.json"))
    package.write_text("{}")

    def reject(identity, package, isolated, as_of, *, database):
        assert database == destination and isolated == primary
        raise ValueError("冻结原分实取字段与登记的 L2 清单不符")

    monkeypatch.setattr(factor_candidate, "release_evidence", reject)
    with pytest.raises(ValueError, match="实取字段"):
        gate._apply_preflight(primary, package, tmp_path, AT, prepared=destination)
    assert not primary.exists()


def test_l2_grant_must_be_visible_in_same_catalogue(monkeypatch):
    from investment_assistant import factor_candidate
    from investment_assistant.factor_catalog import eligible_fields

    grant = next(iter(eligible_fields(AT, "BRK-B", "量化评分")))
    field = {k: grant[k] for k in ("field", "source", "source_version")}
    field.update(qualification_id=grant["key"], role="optional")
    monkeypatch.setattr(factor_candidate, "load_catalog", lambda at: {"version": "v", "levels": {"L2": []}})
    with pytest.raises(ValueError, match="目录漏登"):
        factor_candidate.check_fields("BRK-B", "量化评分", [field], AT)

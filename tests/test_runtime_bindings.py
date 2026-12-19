import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from investment_assistant import x0599_model, x0599_runtime
from investment_assistant.pipeline import digest
from investment_assistant.storage import initialize


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(x0599_model.__file__).resolve().parents[2] / "scripts"))
    import check_runtime_bindings
    db = tmp_path / "primary.sqlite"
    initialize(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE observation_models(symbol TEXT PRIMARY KEY, path TEXT)")
    return check_runtime_bindings, db


def write(conn, sql, fields=()):
    conn.execute(sql, fields)
    conn.commit()


def test_inactive_and_active_observation_implementation_review(gate, tmp_path, monkeypatch):
    api, primary = gate
    assert api.check(primary, root=tmp_path)["models"] == {}
    db = tmp_path / "observation.sqlite"
    with closing(sqlite3.connect(primary)) as conn:
        write(conn, "INSERT INTO observation_models VALUES (?,?)", (x0599_model.SYMBOL, str(db)))
    with pytest.raises(ValueError, match="563020"):
        api.check(primary, root=tmp_path)
    assert not db.exists()
    monkeypatch.setattr(x0599_runtime, "ROOT", tmp_path)
    path = Path("src/investment_assistant/factor_catalog.py")
    implementation = tmp_path / path
    implementation.parent.mkdir(parents=True)
    implementation.write_text("reviewed implementation")
    parity = tmp_path / "parity.json"
    parity.write_text('{"status":"passed"}')
    admission = dict(symbol=x0599_model.SYMBOL, model_version=x0599_model.VERSION,
                     model_definition_id=digest(x0599_model.definition()), parity_path=str(parity),
                     parity_sha256=hashlib.sha256(parity.read_bytes()).hexdigest(), code_sha256={})
    review = dict(admission, activation_id=digest(admission),
                  code_sha256={path.name: hashlib.sha256(implementation.read_bytes()).hexdigest()})
    initialize(db, symbol=x0599_model.SYMBOL)
    with closing(sqlite3.connect(db)) as conn:
        for table, item in (("model_activation", admission), ("model_implementation_reviews", review)):
            conn.execute(f"CREATE TABLE {table}(payload TEXT)")
            write(conn, f"INSERT INTO {table} VALUES (?)", (json.dumps(item),))
    assert api.check(primary, [str(path)], root=tmp_path)["bound_paths"] == {str(path): [x0599_model.SYMBOL]}
    implementation.write_text("unreviewed implementation")
    with pytest.raises(ValueError, match=r"563020.*factor_catalog\.py"):
        api.check(primary, root=tmp_path)


def test_qqqm_legacy_bundle_and_active_route_check(gate, tmp_path, monkeypatch):
    api, primary = gate
    with closing(sqlite3.connect(primary)) as conn:
        write(conn, "CREATE TABLE score_records(id INTEGER)")
        write(conn, "INSERT INTO score_records VALUES (1)")
    legacy = tmp_path / "research/qqq-r006-v1"
    legacy.mkdir(parents=True)
    (legacy / "manifest.json").write_text("{}")
    requested = []
    def load(path):
        requested.append(path)
        return {"symbol": "QQQM"}
    monkeypatch.setattr(api, "load_admission", load)
    assert api.check(primary, root=tmp_path)["models"] == {"QQQM": "QQQM-R006-v1"}
    assert requested == [legacy / "admission.json"]
    active = {"activated_at": "2026-12-01", "model_version": "QQQM-RD-CAL-v2", "bundle": str(tmp_path/"new")}
    with closing(sqlite3.connect(primary)) as conn:
        write(conn, "CREATE TABLE qqqm_model_activation(payload TEXT)")
        write(conn, "INSERT INTO qqqm_model_activation VALUES (?)", (json.dumps(active),))
    with pytest.raises(ValueError, match="运行配置"):
        api.check(primary, root=tmp_path)
    settings = tmp_path / "data/runtime-settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"qqqm_observation_bundle": "new"}))
    with pytest.raises(ValueError, match="生效版本"):
        api.check(primary, root=tmp_path)


def test_source_method_drift_blocks_the_affected_release(gate, monkeypatch):
    api, db = gate
    ref = 'a500_pb_cycle_sources.py:A500PBInputs.fetch'
    rule = {'implementation': {ref: '0' * 64}, 'status': 'existing_primary'}
    monkeypatch.setattr(api.source_admission, 'load_contract', lambda: ({'bindings': {'model-price/159361': rule}}, ''))
    for paths, full in ((['src/investment_assistant/a500_pb_cycle_sources.py'], False),
                        (['config/source-admission.json'], False), ([], True)):
        with pytest.raises(ValueError, match='model-price/159361'):
            api.check(db, paths, all_source_methods=full)
    api.check(db, ['src/investment_assistant/daily_health.py'])


@pytest.mark.parametrize("command", ["collect", "score", "worker", "track"])
def test_qqqm_commands_use_configured_bundle(tmp_path, monkeypatch, command):
    import sys

    from investment_assistant import __main__ as cli
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_qqqm

    (tmp_path / "data").mkdir()
    (tmp_path / "data/runtime-settings.json").write_text('{"qqqm_observation_bundle":"data/bundle-v2"}')
    monkeypatch.setattr(run_qqqm, "__file__", str(tmp_path / "scripts/run_qqqm.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_qqqm.py", command])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    seen = []
    monkeypatch.setattr(cli, "main", lambda: seen.append(cli.build_parser().parse_args().bundle))
    run_qqqm.main()
    assert Path(seen[0]) == tmp_path / "data/bundle-v2"


def test_replaced_input_keeps_both_original_and_successor_verifiable(tmp_path, monkeypatch):
    from investment_assistant import factor_catalog as cat

    monkeypatch.setattr(cat, "ROOT", tmp_path)
    old = hashlib.sha256(b"original").hexdigest()
    new = hashlib.sha256(b"successor").hexdigest()
    name = "research/current.json"
    live = tmp_path / name
    live.parent.mkdir()
    live.write_bytes(b"original")
    origin = dict(input_files=[name], input_fingerprints={name: old})
    assert cat._changed_inputs(origin) == {}
    live.write_bytes(b"successor")
    assert name in cat._changed_inputs(origin)
    archive = tmp_path / "config/factor-library/originals" / (old + ".txt")
    proof = str(archive.relative_to(tmp_path))
    origin["input_files"].append(proof)
    origin["input_fingerprints"].update({proof: old, name: new})
    assert proof in cat._changed_inputs(origin)
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"original")
    assert cat._changed_inputs(origin) == {}
    archive.write_bytes(b"successor")
    assert proof in cat._changed_inputs(origin)
    archive.write_bytes(b"original")
    live.write_bytes(b"original")
    assert name in cat._changed_inputs(origin)
    live.unlink()
    assert name in cat._changed_inputs(origin)


def test_full_release_checks_catalog_against_actual_sources_and_files(gate, monkeypatch):
    from copy import deepcopy
    from investment_assistant import factor_catalog as cat

    api, db = gate
    origins = dict(bindings={"model/a": "one", "dashboard/b/alt": "two"}, profiles={}, navigators={},
                   input_files=["proof"], input_fingerprints={"proof": "hash"},
                   registrations={"r": [None, None, None, None, ["proof"]]})
    live = deepcopy(origins) | {"errors": {}}
    changes = {}
    monkeypatch.setattr(api, "check_source_methods", lambda *a, **kw: None)
    monkeypatch.setattr(api, "check_frozen_ai_catalogs", lambda db: None)
    monkeypatch.setattr(cat, "_part", lambda v, name: origins)
    monkeypatch.setattr(cat, "_live_declarations", lambda o: live)
    monkeypatch.setattr(cat, "_changed_inputs", lambda o: changes)

    def check():
        api.check(db, all_source_methods=True)

    check()
    for delta in ({"model/a": "new"}, {"new/key": "three"}, {"dashboard/b/alt": "new"}):
        live["bindings"] = origins["bindings"] | delta
        with pytest.raises(ValueError, match="因子库"):
            check()
    live["bindings"] = {"model/a": "one"}
    with pytest.raises(ValueError, match="因子库"):
        check()
    live["bindings"] = origins["bindings"]
    changes["proof"] = "指纹已变"
    with pytest.raises(ValueError, match="proof"):
        check()
    changes.clear()
    archive = "config/factor-library/originals/original.txt"
    origins["input_files"].append(archive)
    origins["registrations"]["r"][4].append(archive)
    origins["input_fingerprints"][archive] = "original"
    check()
    origins["input_fingerprints"][archive] = "replacement"
    with pytest.raises(ValueError, match="original.txt"):
        check()
    origins["input_fingerprints"][archive] = "original"
    origins["input_files"] = []
    with pytest.raises(ValueError, match="因子库"):
        check()

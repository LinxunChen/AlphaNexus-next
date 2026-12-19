"""Rehearse an authorized model handoff on a fresh WAL-consistent local copy."""
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.daily_scoring import load_admission, score_day
from investment_assistant.pipeline import digest
from investment_assistant.product import read_product
from investment_assistant.qqqm_synthesis_model import VERSION, algorithm_definition
from investment_assistant.quality import protection, run_quality
from investment_assistant.score_history import initialize_history
from investment_assistant.storage import connection, latest
from investment_assistant.artifact_snapshots import snapshot
from investment_assistant.tracking import advance_tracking, initialize_tracking

OUT = ROOT / "data/local-artifacts/qqqm-synthesis-launch-v1"
BUNDLE = OUT / "bundle-canonical-prices-v2"


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)+"\n")


def activate(path, model_version, tracking_id, bundle, *, reason):
    value = {"id": str(uuid.uuid4()), "activated_at": datetime.now(UTC).isoformat(),
             "model_version": model_version, "tracking_id": tracking_id,
             "bundle": str(bundle), "reason": reason}
    with connection(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS qqqm_model_activation(id TEXT PRIMARY KEY,activated_at TEXT NOT NULL,payload TEXT NOT NULL)")
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            raise ValueError("writer must be quiescent before activation")
        meta = conn.execute("SELECT payload FROM tracking_versions WHERE id=?", (tracking_id,)).fetchone()
        if not meta or read_json(meta[0])["model_version"] != model_version:
            raise ValueError("score/account activation identity mismatch")
        conn.execute("INSERT INTO qqqm_model_activation VALUES (?,?,?)",
                     (value["id"], value["activated_at"], json.dumps(value, ensure_ascii=False)))
    return value


def read_json(value):
    return json.loads(value)


class CapturedModel:
    def fetch(self, target):
        value = read(OUT/"current-model.json")
        assert value["requested_target"] == target
        return value


class CapturedTracking:
    def fetch(self, start, end):
        value = read(OUT/"current-tracking.json")
        assert value["rows"][-1]["date"] == end
        return value


def asset(path):
    return read_product(path, datetime.now(UTC), include_evidence=False, include_overview=False, asset_symbol="QQQM")["assets"][0]


def verify_current(path, tracking_id):
    value = asset(path)
    score, tracking = value["score"], value["tracking"]
    assert score["model_version"] == VERSION and score["status"] == "current", score
    assert score["admission"]["status"] == "passed" and not score["input_usage"]["unknown"]
    assert tracking["tracking_id"] == tracking_id and tracking["model_version"] == VERSION
    assert len(tracking["scenarios"]) == 9
    assert all(s["points"][-1]["date"] == score["date"] for s in tracking["scenarios"])
    assert abs(score["value"]-read(OUT/"preparation-summary.json")["score"]) < 1e-10
    assert len(score["explanation"]["factors"]) == 4
    assert len(score["explanation"]["factors"][-1]["components"]) == 4
    assert value["score_history"]["diagnostics"]["quality_v2"]["status"] == "passed"
    return value


def preserved(before, after):
    differences = {table: [key for key, value in rows.items() if after.get(table, {}).get(key) != value]
                   for table, rows in before.items()}
    assert not any(differences.values()), differences
    return {"status": "passed", "tables": len(before), "retained_rows": sum(map(len, before.values()))}


def main():
    directory = OUT/("rehearsal-"+datetime.now(UTC).strftime("%Y%m%dT%H%M%S"))
    directory.mkdir()
    db = directory/"runtime.sqlite"
    snapshot(ROOT/"data/runtime.sqlite", db)
    with connection(db) as conn:
        before = protection(conn)
        conn.execute("UPDATE runs SET status='interrupted',reason='isolated rehearsal copy; real writer not interrupted' WHERE status='running'")
        publication = latest(conn)
    old = asset(db)
    old_version, old_id = old["score"]["model_version"], old["tracking"]["tracking_id"]
    activate(db, old_version, old_id, "research/qqq-r006-v1", reason="rehearsal baseline")
    now = datetime.now(UTC)
    result = initialize_tracking(db, read(BUNDLE/"tracking-seed.json"), now, tracking_version=VERSION)
    assert result["status"] == "initialized", result
    history = initialize_history(db, datetime.now(UTC))
    assert history["status"] == "initialized", history
    scored = score_day(db, publication, CapturedModel(), now, load_admission(BUNDLE/"admission.json"))
    write(directory/"score-result.json", scored)
    assert scored["status"] == "complete", scored
    hidden = asset(db)
    assert hidden["score"]["model_version"] == old_version and hidden["tracking"]["tracking_id"] == old_id
    new_id = result["tracking_id"]
    activate(db, VERSION, new_id, BUNDLE, reason="rehearsal new model")
    current = verify_current(db, new_id)
    write(directory/"product-new.json", current)
    quality = run_quality(db, datetime.now(UTC), mode="light")
    write(directory/"quality.json", quality)
    checks = [c for c in quality["checks"] if c["dataset"] == "model"
              and c["rule"] in {"input_contract", "publication_admission", "contribution", "contribution_sum", "raw_component", "snapshot_recompute", "lag_carry"}]
    assert len(checks) == 24, (len(checks), [(c["field"], c["rule"]) for c in checks])
    assert all(c["status"] == "pass" for c in checks), [(c["field"], c["rule"], c["status"]) for c in checks]
    advanced = advance_tracking(db, CapturedTracking(), datetime.now(UTC), model_version=VERSION,
                                model_definition_id=digest(algorithm_definition()))
    assert advanced["status"] == "already_recorded", advanced
    verify_current(db, new_id)
    activate(db, old_version, old_id, "research/qqq-r006-v1", reason="rehearsal rollback")
    rolled_back = asset(db)
    assert rolled_back["score"]["model_version"] == old_version and rolled_back["tracking"]["tracking_id"] == old_id
    activate(db, VERSION, new_id, BUNDLE, reason="rehearsal restore")
    verify_current(db, new_id)
    with connection(db, readonly=True) as conn:
        retained = preserved(before, protection(conn))
        silent = json.loads(conn.execute("SELECT payload FROM score_records WHERE model_version=?", (VERSION,)).fetchone()[0])["notification_baseline"]
    assert silent
    receipt = {"status": "passed", "path": str(db), "old_version": old_version,
               "old_tracking_id": old_id, "new_version": VERSION, "new_tracking_id": new_id,
               "protected": retained, "score": scored["score"], "model_checks": len(checks),
               "rollback": "passed", "staged_new_rows_hidden_before_activation": True,
               "initial_notification_baseline": silent, "quality_conclusion": quality["conclusion"]}
    write(directory/"receipt.json", receipt)
    write(OUT/"rehearsal-passed.json", receipt)
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    main()

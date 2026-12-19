"""Authorized, quiescent-worker observation cutover; retain every business row."""
import json
import os
import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime

from check_qqqm_synthesis_launch import (
    BUNDLE, OUT, ROOT, VERSION, CapturedModel, activate, asset, connection,
    initialize_history, initialize_tracking, load_admission, preserved, protection,
    read, score_day, verify_current, write,
)
from investment_assistant.quality import run_quality
from investment_assistant.storage import latest


def save_settings(path, settings):
    temporary = path.with_name(path.name+".qqqm-cutover.tmp")
    with temporary.open("x") as stream:
        json.dump(settings, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, path.stat().st_mode & 0o777)
    temporary.replace(path)


def main():
    if read(OUT/"rehearsal-passed.json")["status"] != "passed":
        raise ValueError("successful isolated rehearsal required")
    processes = subprocess.run(["ps", "-axo", "pid=,command="], check=True, capture_output=True, text=True).stdout
    if any(str(ROOT/"scripts/run_qqqm.py")+" worker" in line for line in processes.splitlines()):
        raise ValueError("stop the existing worker before this explicit cutover")
    db = ROOT/"data/runtime.sqlite"
    final = ROOT/"data/model-bundles/qqqm-ewprice-macro4-v1"
    if final.exists():
        raise ValueError("release bundle already exists; inspect prior receipt, do not replay")
    directory = OUT/("live-"+datetime.now(UTC).strftime("%Y%m%dT%H%M%S"))
    directory.mkdir()
    with connection(db, readonly=True) as origin, sqlite3.connect(directory/"before.sqlite") as destination:
        origin.backup(destination)
        before = protection(origin)
        publication = latest(origin)
        if origin.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            raise ValueError("unresolved writer run; verify its process before changing metadata")
    write(directory/"protected-before.json", before)
    settings_path = ROOT/"data/runtime-settings.json"
    settings = read(settings_path)
    shutil.copy2(settings_path, directory/"runtime-settings-before.json")
    old = asset(db)
    old_version, old_id = old["score"]["model_version"], old["tracking"]["tracking_id"]
    old_bundle = settings.get("qqqm_observation_bundle", "research/qqq-r006-v1")
    activate(db, old_version, old_id, old_bundle, reason="authorized observation release; prior model baseline")
    final.parent.mkdir(exist_ok=True)
    shutil.copytree(BUNDLE, final)
    admission = load_admission(final/"admission.json")
    try:
        initialized = initialize_tracking(db, read(final/"tracking-seed.json"), datetime.now(UTC), tracking_version=VERSION)
        assert initialized["status"] == "initialized", initialized
        history = initialize_history(db, datetime.now(UTC))
        assert history["status"] == "initialized", history
        scored = score_day(db, publication, CapturedModel(), datetime.now(UTC), admission)
        write(directory/"score-result.json", scored)
        assert scored["status"] == "complete", scored
        hidden = asset(db)
        assert hidden["score"]["model_version"] == old_version and hidden["tracking"]["tracking_id"] == old_id
        activation = activate(db, VERSION, initialized["tracking_id"], final,
                              reason="user-authorized EWPRICE_MACRO4 observation launch; independent future unverified")
        save_settings(settings_path, {**settings, "qqqm_observation_bundle": str(final.relative_to(ROOT))})
        current = verify_current(db, initialized["tracking_id"])
        write(directory/"product-new.json", current)
        quality = run_quality(db, datetime.now(UTC), mode="light")
        write(directory/"quality.json", quality)
        checks = [c for c in quality["checks"] if c["dataset"] == "model" and c["rule"] in {
            "input_contract", "publication_admission", "contribution", "contribution_sum", "raw_component", "snapshot_recompute", "lag_carry"}]
        assert len(checks) == 24 and all(c["status"] == "pass" for c in checks)
        verify_current(db, initialized["tracking_id"])
        with connection(db, readonly=True) as conn:
            retained = preserved(before, protection(conn))
        receipt = {"status": "activated", "activated_at": activation["activated_at"], "activation": activation,
                   "old_version": old_version, "old_tracking_id": old_id, "old_bundle": old_bundle,
                   "model_version": VERSION, "tracking_id": initialized["tracking_id"],
                   "score": scored["score"], "score_date": scored["target"], "record_id": scored["record_id"],
                   "history": history, "current_model_checks": len(checks), "quality_run": quality["run_id"],
                   "protected": retained, "backup": str(directory/"before.sqlite"),
                   "runtime_process_acceptance": "pending", "page_acceptance": "pending"}
        write(directory/"activation-receipt.json", receipt)
        write(OUT/"activation-receipt.json", receipt)
        print(json.dumps(receipt, ensure_ascii=False))
    except Exception:
        activate(db, old_version, old_id, old_bundle, reason="cutover failure; restore prior version routing; appended rows retained")
        if read(settings_path) != settings:
            save_settings(settings_path, settings)
        write(directory/"failure.json", {"status": "rolled_back", "at": datetime.now(UTC).isoformat(),
                                         "old_version": old_version, "old_tracking_id": old_id})
        raise


if __name__ == "__main__":
    main()

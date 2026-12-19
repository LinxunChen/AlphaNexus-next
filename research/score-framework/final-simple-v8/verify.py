# ruff: noqa: E402
"""Verify the finite close-out, frozen provenance, numerical parity and preservation."""

import gzip
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/final-simple-v24"
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.storage import connection


def load(path):
    return json.loads(path.read_text())


def main():
    registration = load(OUT / "preregistration.json")
    before = load(OUT / "online-before.json")
    for path, expected in {
        **registration["files"],
        **registration["input_files"],
        **before["src"],
        **before["reports"],
    }.items():
        assert sha(ROOT / path) == expected, path
    old_manifest = load(OUT.parent / "simple-integration-v23/evidence-manifest.json")
    for path, expected in old_manifest.items():
        assert sha(ROOT / path) == expected, path
    protected = {}
    for database, old in before["business"].items():
        with connection(ROOT / "data" / database, readonly=True) as conn:
            new = protection(conn)
        assert all(
            new.get(table, {}).get(key) == value for table, records in old.items() for key, value in records.items()
        )
        protected[database] = {"old_rows_retained": sum(map(len, old.values())), "old_rows_changed": 0}
    pool = load(OUT / "candidate-pool.json")
    assert len(pool) == 75
    assert all(len(m["coefficients"]) <= 3 for m in pool)
    screen = json.load(gzip.open(OUT / "screen.json.gz", "rt"))
    assert sum(len(r["scenarios"]) for cs in screen.values() for r in cs.values()) == 1350
    assert sum(all(r["quality"]["status"] == "passed" for r in cs.values()) for cs in screen.values()) == 49
    selection = load(OUT / "selection.json")
    assert selection["meet_three_parent_targets"] == []
    assert selection["also_preserve_SG041_main_return"] == []
    assert load(OUT / "dominance-audit.json") == {"SG010": [], "SG041": []}
    verification = load(OUT / "verification.json")
    assert verification["max_error"] < 1e-11
    assert verification["parent_metrics_and_twelve_daily_nav_paths_reproduced"] is True
    current = load(OUT / "native-current-curves.json")
    old_curves = load(OUT.parent / "simple-integration-v23/native-current-curves.json")
    old_curves.update(load(OUT.parent / "simple-integration-v23/two-factor-current-curves.json"))
    for mid in ("SG010", "SG041", "SF013", "SG043"):
        assert list(current[mid]) == list(old_curves[mid])
        np.testing.assert_allclose(list(current[mid].values()), list(old_curves[mid].values()), atol=1e-12, rtol=0)
    for mid in selection["selected"]:
        cs = load(OUT / f"{mid}-review.json")
        assert all(r["quality"]["status"] == "passed" for r in cs.values())
        assert all(v is True for v in cs["capped_proxy_39m"]["checks"].values())
        assert any(v is None for v in cs["strict_native_21m"]["checks"].values())
        assert not any(
            v is False for r in cs.values() for scene in r["scenarios"].values() for v in scene["checks"].values()
        )
    closeout = load(OUT / "closeout.json")
    assert closeout["search_closed"] is True and closeout["new_SH_promoted_to_shortlist"] == []
    assert len(closeout["recommended"]) <= 3 and closeout["live_model_changed"] is False
    result = {
        "status": "passed",
        "experiment_id": registration["experiment_id"],
        "models": 75,
        "screen_scenarios": 1350,
        "main_and_ablation_reference_scenarios": verification["main_reference_scenarios"]
        + verification["ablation_scenarios"],
        "maximum_reference_error": verification["max_error"],
        "parent_nav_paths_reproduced": 12,
        "parent_current_score_paths_reproduced": 4,
        "previous_v23_manifest_files_unchanged": len(old_manifest),
        "runtime_source_unchanged": True,
        "old_reports_preserved": len(before["reports"]),
        "business": protected,
        "research_only": True,
        "business_full_test_suite_run": False,
        "finite_search_closed_no_followup_extension": True,
    }
    (OUT / "preservation-verification.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    files = [p for p in OUT.rglob("*") if p.is_file() and p.name != "evidence-manifest.json"]
    files += list(Path(__file__).parent.glob("*.py"))
    files += list((ROOT / "research/score-framework/reports").glob("563020-final-simple-v24*.md"))
    manifest = {str(p.relative_to(ROOT)): sha(p) for p in files}
    (OUT / "evidence-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

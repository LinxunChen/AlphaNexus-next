# ruff: noqa: E402
"""Atomically append reviewed score display evidence; default checks and rolls back."""

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.fixed_score_meaning import review
from investment_assistant.observation_models import model_for_version, raw_scores
from investment_assistant.pipeline import digest
from investment_assistant.score_display_reviews import install_review
from investment_assistant.score_effects import clean, install_archive
from investment_assistant.storage import connection


def install(db, package_dir, now, *, apply=False):
    if not db.is_file():
        raise ValueError("existing observation database required")
    package = json.loads((package_dir / "package.json").read_text())
    contents = {}
    for name, sha in package["files"].items():
        file = (package_dir / name).resolve()
        if not file.is_relative_to(package_dir.resolve()) or hashlib.sha256(file.read_bytes()).hexdigest() != sha:
            raise ValueError("display package content or path differs")
        contents[name] = json.loads(file.read_text())
    with connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        latest = conn.execute("SELECT id,payload FROM tracking_versions ORDER BY rowid DESC LIMIT 1").fetchone()
        meta = json.loads(latest["payload"]) if latest else {}
        if (
            not latest
            or latest["id"] != package["tracking_id"]
            or any(meta.get(k) != package[k] for k in ["symbol", "model_version", "model_definition_id"])
        ):
            raise ValueError("package does not belong to the current tracking model")
        inputs = conn.execute(
            "SELECT payload FROM tracking_inputs WHERE id=?", (package["history_snapshot_id"],)
        ).fetchone()
        if (
            not inputs
            or meta.get("history_snapshot_id") != package["history_snapshot_id"]
            or digest(json.loads(inputs[0])) != package["history_snapshot_id"]
        ):
            raise ValueError("frozen historical source differs")
        model = model_for_version(meta["model_version"])
        if model.SYMBOL != package["symbol"] or digest(model.definition()) != meta["model_definition_id"]:
            raise ValueError("fixed formula implementation differs")
        expected = raw_scores(model, model.frames(json.loads(inputs[0]))).clip(0, 10)
        for row in contents["rows.json"]:
            if (
                row["score"] != row["prediction"]
                or row.get("training_applicable") is not False
                or row.get("training_n") != 0
            ):
                raise ValueError("fixed score must not invent return forecasts or training")
            if abs(float(expected.loc[pd.Timestamp(row["signal_date"])]) - row["score"]) > 1e-12:
                raise ValueError("effect score differs from the actual frozen model")
        reviewed = contents["display-review.json"]["meaning_review"]
        if clean(review(reviewed["definition"], contents["rows.json"])) != reviewed:
            raise ValueError("meaning review differs from the supplied holding outcomes")
        review_id = install_review(conn, contents["display-review.json"], now)
        archive = install_archive(
            conn,
            package["tracking_id"],
            contents["rows.json"],
            contents["standard.json"],
            contents["support.json"],
            now,
            package["source"],
        )
        if not apply:
            conn.rollback()
    return dict(applied=apply, display_review_id=review_id, **archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(install(args.db, args.package, datetime.now(UTC), apply=args.apply), ensure_ascii=False))


if __name__ == "__main__":
    main()

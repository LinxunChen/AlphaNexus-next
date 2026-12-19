"""Compare unified-entry outputs with frozen research; read-only except receipt."""

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.score_evaluation import rank_candidates  # noqa: E402
from investment_assistant.score_research_workflow import read, sha, verify_results, write  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--qqq", type=Path, required=True)
    parser.add_argument("--dividend", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    output = {"tolerance": 1e-12, "comparisons": [], "changes_live_state": False}

    def compare(label, actual, expected):
        np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-12, equal_nan=True, err_msg=label)
        a, e = np.asarray(actual, dtype=float), np.asarray(expected, dtype=float)
        finite = np.isfinite(a) & np.isfinite(e)
        maximum = float(np.max(abs(a[finite] - e[finite]))) if finite.any() else 0.0
        output["comparisons"].append({"label": label, "values": int(a.size), "max_error": maximum})

    references = ROOT / "data/local-artifacts/score-research/563020/final-simple-v24"
    for directory in (args.qqq, args.dividend):
        verify_results(directory)
        report = read(directory / "report.json")
        expected_rows = []
        for row in report["rows"]:
            mid, case = row["candidate_id"], row["case_id"]
            label = f"{report['asset']}/{mid}/{case}"
            actual_nav = pd.read_csv(directory / f"{mid}-{case}-nav.csv.gz", float_precision="round_trip").set_index(
                "date"
            )
            actual_score = (
                pd.read_csv(directory / f"{mid}-{case}-scores.csv.gz", float_precision="round_trip")
                .set_index("date")
                .score
            )
            if report["asset"] == "QQQ":
                frozen = ROOT / "research/qqq-r006-v1/frozen"
                old = read(ROOT / "research/score-framework/reports/qqq-r006-common-v1.json")
                with np.load(frozen / "reference-nav.npz", allow_pickle=False) as nav:
                    expected_nav = pd.DataFrame(
                        {
                            "date": nav["dates"],
                            "candidate_nav": nav["R006__monthly"],
                            "baseline_nav": nav["fixed75__monthly"],
                        }
                    ).set_index("date")
                atoms = pd.read_csv(frozen / "daily-atoms.csv.gz", index_col="date", float_precision="round_trip")
                coefficients = read(frozen / "reference-candidate.json")["coefficients"]
                expected_score = (5 + sum(v * (atoms[k] - 5) for k, v in coefficients.items())).clip(0, 10)
                compare(
                    label + "/frozen_definition_daily_path",
                    actual_score.to_numpy(),
                    expected_score.reindex(actual_score.index).to_numpy(),
                )
                output["qqq_daily_reference_scope"] = (
                    "reconstruction from frozen atoms/coefficients, not original observations"
                )
                assert row["quality"]["status"] == "failed"
            else:
                old = read(references / f"{mid}-review.json")[case]
                expected_nav = (
                    pd.read_csv(references / f"{mid}-{case}-daily.csv.gz", float_precision="round_trip")
                    .set_index("date")
                    .rename(columns={"nav": "candidate_nav"})
                )
                curves = read(references / "native-current-curves.json")
                frozen_curve = pd.Series(curves[mid], dtype=float)
                dates = actual_score.index.intersection(frozen_curve.index)
                compare(label + "/preserved_native_daily_scores", actual_score.loc[dates], frozen_curve.loc[dates])
                assert len(dates) > 400
                assert row["quality"] == old["quality"], label + "/quality"
                for scenario, value in row["scenarios"].items():
                    for key in ("cagr", "max_drawdown", "turnover"):
                        compare(
                            label + "/" + scenario + "/" + key,
                            value["candidate"][key],
                            old["scenarios"][scenario]["metrics"][key],
                        )
                for key, value in row["trade"].items():
                    compare(label + "/trade/" + key, value, old["trade"][key])
            for column in ("candidate_nav", "baseline_nav"):
                compare(label + "/" + column, actual_nav[column], expected_nav.reindex(actual_nav.index)[column])
            for key, value in row["metrics"].items():
                expected = old["metrics"][key]
                if value is None or expected is None:
                    assert value == expected, label + "/" + key
                else:
                    compare(label + "/metrics/" + key, value, expected)
            assert row["checks"] == old["checks"], label + "/checks"
            for key in ("passed", "count", "unknown"):
                assert row["neighbors"][key] == old["neighbors"].get(key, 0), label + "/neighbors"
            output["comparisons"].append({"label": label + "/checks_quality_neighbors", "matched": True})
            if case == report["main_case"]:
                expected_rows.append(
                    {
                        "candidate_id": mid,
                        "metrics": old["metrics"],
                        "checks": old["checks"],
                        "standard_id": row["standard_id"],
                        "standard_sha256": row["standard_sha256"],
                        "experiment_id": row["experiment_id"],
                        "active_expression_count": row["active_expression_count"],
                    }
                )
        expected_ranking = [r["candidate_id"] for r in rank_candidates(expected_rows)]
        assert expected_ranking == report["economic_ranking"]
        output["comparisons"].append(
            {
                "label": report["asset"] + "/frozen_metrics_current_same_pool_ranking",
                "ranking": expected_ranking,
                "matched": True,
            }
        )
    output["status"] = "passed"
    output["source_manifests"] = {str(p): sha(p / "evidence-manifest.json") for p in (args.qqq, args.dividend)}
    write(args.receipt, output, exclusive=True)
    print(
        json.dumps(
            {
                "status": "passed",
                "comparisons": len(output["comparisons"]),
                "maximum_error": max(r.get("max_error", 0) for r in output["comparisons"]),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

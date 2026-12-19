"""Verify the independent, test-only replay. No quarter markers or adoption records."""

import engine as e
import policy as p
import study

from investment_assistant.artifact_jobs import job


def check(folder):
    out = folder / "study"
    done = p.read(out / "search.json")
    expected = p.read(p.REFERENCE / "search.json")
    if done["unique"] != expected["unique"]:
        raise ValueError("unique configuration count changed")

    def previous_search():
        # Verify all saved weights and screening outputs on the independent replay.
        import numpy as np

        left = e.select_portfolio.load_field(out)
        right = e.select_portfolio.load_field(p.REFERENCE)
        np.testing.assert_array_equal(left[0], right[0])
        np.testing.assert_allclose(left[1], right[1], atol=1e-11, rtol=0)

    p.completed_step(
        folder,
        "search",
        ["study/" + k for k in ("plan.json", "calendar.json.gz", "progress.json", "search.json")],
        previous_search,
    )
    book = p.read(p.HOME / "initial/book.json")
    study.search_steps(folder, book)
    q = p.read(out / "result.json")["selection"]
    old = p.read(p.REFERENCE / "result.json")["selection"]
    if q["central"] != old["central"] or q["scenarios"] != old["scenarios"]:
        raise ValueError("ranking differs")
    p.save(
        folder / "replay-ok.json",
        dict(
            verified_at=p.now(),
            test_only=True,
            total=done["unique"],
            admitted=q["eligible"],
            frontier=q["frontier"],
            scenarios=len(q["scenarios"]),
            first=q["central"][0],
        ),
    )


if __name__ == "__main__":
    with job(p.ROOT / "data/artifact-store", "quarter-pipeline-test", 1024**3):
        check(p.HOME / "acceptance")

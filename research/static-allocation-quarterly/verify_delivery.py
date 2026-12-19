"""Verify quarterly report rendering against local rehearsal evidence without sending it."""

import policy as p
import reports
from delivery import initial_opt_source, readback

from investment_assistant.artifact_jobs import job


def simulate():
    folder = p.HOME / "acceptance"
    trial = folder / "report-test"
    trial.mkdir(exist_ok=True)
    if not (trial / "study").exists():
        (trial / "study").symlink_to(folder / "study", target_is_directory=True)
    src = p.read(p.HOME / "initial/book.json")
    ledger = p.read(folder / "ledger-test.json")["partial"]
    key = p.read(folder / "replay-ok.json")["first"]
    history = p.read(folder / "study/representatives.json")
    ledger.update(
        previous=key,
        latest=key,
        history=src["history"],
        decision=p.decide(
            history[p.read(folder / "study/result.json")["names"]["adopted"]], ledger["tracks"], {key: True}
        ),
        source=src["source"],
        period="演练 · 非正式季报",
        test_only=True,
    )
    p.save(trial / "reviewed.json", {key: history[key]})
    p.save(trial / "book.json", ledger)
    p.save(trial / "inputs.json", dict(revisions=[]))
    reports.render(trial)
    pub = trial / "publication"
    text = (pub / "report.md").read_text()
    assert (
        text.count("\n## ") == 10
        and "```echarts" in text
        and p.exp_name(p.SEED) in text
        and p.exp_name(ledger["period"]) in text
    )
    for role in ("report", "appendix"):
        body = (pub / (role + ".md")).read_text()
        assert all(v in body for v in (p.BASE, p.ACTIVE, "exp", initial_opt_source()))
        assert not any(v in body for v in ("@@RELATED@@", "正式基准", "已采纳方案", "六维均衡方案"))
        readback(body, body)
    print("offline quarterly report, ECharts, references and appendix passed")


if __name__ == "__main__":
    with job(p.ROOT / "data/artifact-store", "quarter-report-test", 16 * 1024**2):
        simulate()

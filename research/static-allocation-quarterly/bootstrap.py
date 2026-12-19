import policy as cfg
from delivery import initial_report
from engine import SET, design, screen
from forward import start

from investment_assistant.artifact_jobs import job


def prepare():
    here = cfg.HOME / "initial"
    v = cfg.read(here / "verified.json")
    result = cfg.read(cfg.REFERENCE / "result.json")
    choice = cfg.read(cfg.REFERENCE / "representatives.json")[v["first"]]["parameters"]
    plan = cfg.read(cfg.REFERENCE / "plan.json")
    if (
        SET["adopted"] != list(design.encode(plan["adopted"]))
        or SET["baseline"] != list(design.encode(plan["baseline"]))
        or screen.identity(choice) != result["names"]["balanced"]
    ):
        raise ValueError("decision mismatch")
    if not (here / "book.json").exists():
        book = start(plan["baseline"], plan["adopted"], choice, v["verified_at"], plan["source"]["end"])
        book.update(
            source=plan["source"],
            period=cfg.SEED,
            decision=dict(level=cfg.HOLD, reasons=["用户已明确采纳并决定维持"]),
            history=[dict(period=cfg.SEED, selected=choice, decision=cfg.HOLD, when=v["verified_at"])],
        )
        cfg.save(here / "book.json", book)
    initial_report(here)
    cfg.save(
        here / "seal.json", {n: cfg.sha(here / n) for n in ("book.json", "verified.json", "publication/manifest.json")}
    )


if __name__ == "__main__":
    with job(cfg.ROOT / "data/artifact-store", "quarter-initial", 16 * 1024**2):
        prepare()

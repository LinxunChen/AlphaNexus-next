"""One quarter per self-contained artifact directory, with resumable evidence stages."""

import re
import subprocess
import sys
from datetime import date

import engine as e  # isort: split

import check_controls
import forward
import policy as cfg
import requests
import sensitivity
import tables
from engine import src


def fetch_calendar(path, cut):
    reference = cfg.read(src.LIB / "h10.json")
    response = requests.get(reference["url"], timeout=35)
    if response.status_code != 200:
        raise ValueError(f"public H.10 calendar HTTP {response.status_code}, no credentials required")
    days = sorted(
        {
            v
            for year in response.json()
            for month in year["Months"]
            for v in month["Dates"]
            if re.fullmatch("[0-9]{8}", v) and v >= "20190101"
        }
    )
    if not days or not set(reference["release_dates"]).issubset(days):
        raise ValueError("H.10 publication history incomplete or revised")
    if date.fromisoformat(days[-1]) < cut:
        raise ValueError("H.10 has not yet released the last observation week")
    cfg.save(
        path, dict(url=reference["url"], release_dates=days, received_at=cfg.now(), fingerprint=cfg.fingerprint(days))
    )


def obtain(folder, q, prev):
    def step(name, files, fn):
        cfg.completed_step(folder, name, files, fn)

    cut = cfg.bounds(q)[1]
    e.market_end(cut)
    step("calendar", ["h10.json"], lambda: fetch_calendar(folder / "h10.json", cut))
    for label in ("primary", "independent"):
        home = folder / label

        def collect(target=home):
            subprocess.run(
                [
                    sys.executable,
                    str(cfg.ROOT / "scripts/run_static_research.py"),
                    "refresh",
                    "--as-of",
                    str(cut),
                    "--home",
                    str(target),
                ],
                cwd=cfg.ROOT,
                check=True,
            )

        step(label, [label + "/state.json"], collect)
    x, b, calendar, info, second = e.compare(folder / "primary", folder / "independent")
    if info["cutoffs"] != {m: str(end) for m, end in e.market_end(cut).items()}:
        raise ValueError("incomplete quarter")
    step(
        "acquisition",
        ["inputs.json"],
        lambda: cfg.save(
            folder / "inputs.json",
            dict(
                current=info,
                comparison=second,
                calendar=cfg.fingerprint(calendar),
                revisions=e.historical_changes(prev["source"], info) if prev else [],
            ),
        ),
    )
    record = cfg.read(folder / "inputs.json")
    if record["current"] != info or record["comparison"] != second or record["calendar"] != cfg.fingerprint(calendar):
        raise ValueError("input manifest changed")
    return x, b


def search_steps(folder, book, workers=6):
    out = folder / "study"

    def step(name, files, fn):
        cfg.completed_step(folder, name, ["study/" + n for n in files], fn)

    def generate():
        if (out / "search.json").exists():
            src.verify(out)
            e.select_portfolio.load_field(out)
            return
        e.search.generate(out, folder / "primary", out.exists(), workers)

    step("search", ["plan.json", "calendar.json.gz", "progress.json", "search.json"], generate)
    step("select", ["reviews.json.gz", "result.json"], lambda: e.select_portfolio.select(out, workers))
    step("walk", ["holdout.json"], lambda: e.holdouts(out))
    step("contrasts", ["contrasts.json"], lambda: e.contrasts.contrast(out))
    step("paths", ["paths.json"], lambda: e.paths.validate(out))
    x, b, plan = src.verify(out)
    check_date = max(
        d
        for d in x.ends["monthly"]
        if d < x.dates[-1]
        and all(any(d < day <= x.dates[-1] for day in dates) for dates in x.prepared["calendars_by_market"].values())
    )
    step("timing", ["timing.json"], lambda: e.timing.omit(out, check_date))
    result = cfg.read(out / "result.json")
    balanced = result["names"].get("balanced")
    if balanced:
        step(
            "audit",
            ["audit.json", "curves.json.gz", "representatives.json"],
            lambda: e.audit.audit(out, folder / "independent"),
        )
        sensitivity.CHECKS = [e.design.encode(t["cells"]) for t in book["tracks"].values()]
        step("sensitivity", ["sensitivity.json"], lambda: sensitivity.check(out))
        step("controls", ["control-checks.json"], lambda: check_controls.validate(out))
        step(
            "tables",
            ["参数与检验.md", "reader.json", "equity.echarts.json", "equity.svg"],
            lambda: tables.generate(out),
        )
    else:
        # Complete the verification of the controls even in the absence of a winner.
        def verify_controls():
            rows = src.read(out / "reviews.json.gz")
            if any(r["eligible"] for r in rows.values()):
                raise ValueError("missing winner")
            names = result["names"]
            ids = list(dict.fromkeys([*names.values(), *cfg.read(out / "contrasts.json")["targets"]]))
            checks, curves = e.audit.check_paths(x, b, rows, names, ids)
            src.save(out / "curves.json.gz", curves)
            src.save(out / "representatives.json", {k: rows[k] for k in ids})
            src.save(out / "audit.json", dict(**checks, names=names, status="no_eligible_portfolio"))

        step("audit", ["audit.json", "curves.json.gz", "representatives.json"], verify_controls)
    return out


def complete(folder, q, book, prior, workers=6):
    out = search_steps(folder, book, workers)
    result = cfg.read(out / "result.json")
    key = result["names"].get("balanced")
    reps = cfg.read(out / "representatives.json")
    choice = reps[key]["parameters"] if key else None
    adopted = reps[result["names"]["adopted"]]
    if adopted["parameters"] != book["adopted"]:
        raise ValueError("adopted configuration changed")

    def reviewed():
        x, b, _ = src.verify(out)
        requests = {k: t["cells"] for k, t in book["tracks"].items()}
        if any(e.screen.identity(v) != k for k, v in requests.items()):
            raise ValueError("track identity changed")
        rows = e.review.evaluate(x, b, requests, 2)[0] if requests else {}
        cfg.save(folder / "reviewed.json", rows)

    cfg.completed_step(folder, "review", ["reviewed.json"], reviewed)
    history = cfg.read(folder / "reviewed.json")
    decision = cfg.decide(adopted, book["tracks"], {k: r["eligible"] for k, r in history.items()})
    if not key and decision["level"] == cfg.HOLD:
        decision = dict(level=cfg.MONITOR, reasons=["本季度没有合格的六维均衡exp方案，当前线上opt方案仍通过风险检查"])

    def freeze():
        stamp = cfg.now()
        book.update(
            decision=decision, previous=prior["latest"], period=q, source=cfg.read(folder / "inputs.json")["current"]
        )
        book["history"].append(dict(period=q, selected=choice, decision=decision["level"], when=stamp))
        book["latest"] = forward.freeze(book["tracks"], q, stamp, choice)
        cfg.save(folder / "book.json", book)

    cfg.completed_step(folder, "decision", ["book.json"], freeze)
    if (cfg.ROOT / "data/personal/installed.json").is_file():
        from independent import render
    else:
        from reports import render

    cfg.completed_step(
        folder,
        "reports",
        ["publication/manifest.json", "publication/report.md", "publication/appendix.md"],
        lambda: render(folder),
    )
    seal = {
        str(p.relative_to(folder)): cfg.sha(p)
        for p in [
            folder / "book.json",
            folder / "publication/manifest.json",
            folder / "inputs.json",
            folder / "request.json",
            *sorted((folder / "steps").glob("*.json")),
        ]
    }
    cfg.save(folder / "seal.json", seal)


def run(folder, q, previous, workers):
    prior = cfg.read(previous / "book.json")
    if e.design.encode(prior["adopted"]) != e.ADOPTED or e.design.encode(prior["base"]) != e.BASELINE:
        raise ValueError("new decision requires a dated transition before computing subsequent returns")
    x, b = obtain(folder, q, prior)

    if prior.get("test_only"):
        raise ValueError("rehearsal cannot become a real observation")

    def follow():
        book, series = forward.advance(x, prior, q)
        src.save(folder / "daily.json.gz", series)
        cfg.save(folder / "performance.json", book)

    cfg.completed_step(folder, "forward", ["performance.json", "daily.json.gz"], follow)
    complete(folder, q, cfg.read(folder / "performance.json"), prior, workers)

"""Offline replay of the initial cutoff, kept outside the actual quarter ledger."""

import argparse
import shutil

import engine as e
import forward
import policy as p
from walk import prefix

from investment_assistant.artifact_jobs import job


def prepare():
    folder = p.HOME / "acceptance"
    folder.mkdir(parents=True, exist_ok=True)
    plan = p.read(p.REFERENCE / "plan.json")
    audit = p.read(p.REFERENCE / "audit.json")
    for name, info in [("primary", plan["source"]), ("independent", audit["comparison"])]:
        home = folder / name
        if not home.exists():
            home.symlink_to((p.ROOT / info["path"]).parents[2], target_is_directory=True)
        if p.read(home / "state.json")["run_id"] != info["run"]:
            raise ValueError("rehearsal needs the archived initial inputs")
    for f in (p.settings_path(), e.src.LIB / "h10.json"):
        if not (folder / f.name).exists():
            shutil.copyfile(f, folder / f.name)
    return folder


def run(folder):
    x, b, cal, info, second = e.compare(folder / "primary", folder / "independent")
    assert not e.historical_changes(info, second)
    audit = p.read(p.REFERENCE / "audit.json")
    winner = p.read(p.REFERENCE / "representatives.json")[audit["names"]["balanced"]]["parameters"]
    book = forward.start(b, e.design.decode(e.ADOPTED), winner, "2026-06-29T08:00:00+08:00", "2026-06-30")
    book["test_only"] = True
    d = prefix(x, e.date(2026, 9, 30))
    new, log = forward.advance(d, book, "2026Q3")
    partial, _ = forward.advance(x, new, "2026Q4")
    print(new["metrics"], partial["metrics"], flush=True)
    s = next(iter(new["tracks"].values()))
    assert s["state"]["first_open"] and s["state"]["cost"] > 0
    assert partial["active"]["start_nav"] == book["active"]["nav"]
    p.save(folder / "ledger-test.json", dict(test_only=True, q3=new, partial=partial))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay-search", action="store_true")
    args = parser.parse_args()
    with job(p.ROOT / "data/artifact-store", "quarter-rehearsal", 1024**3):
        folder = prepare()
        run(folder)
        out = folder / "study"
        if args.replay_search and not (out / "search.json").exists():
            e.search.generate(out, folder / "primary", out.exists(), 6)

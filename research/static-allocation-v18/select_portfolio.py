"""All proposals have exactly one eligibility and comparison universe."""

import argparse
import time

import numpy as np
from design import ADOPTED, decode, panel
from source import ROOT, directory, read, save, sha, verify  # isort: split

from review import evaluate, rank
from screen import identity
from search import BALANCED, ledger, queues
from validate import selector_check

from investment_assistant.artifact_jobs import job


def load_field(out):
    done = read(out / "search.json")
    if done["progress"] != sha(out / "progress.json") or done["plan"] != sha(out / "plan.json"):
        raise ValueError("inconsistent search")
    k, m = ledger(out, read(out / "progress.json"))
    if len(k) != done["unique"] or len(np.unique(k.view("V8"))) != len(k):
        raise ValueError("incomplete or duplicated field")
    return k, m, queues(m, done["baseline"])


def select(out, workers):
    clock = time.monotonic()
    x, b, _ = verify(out)
    keys, m, ordered = load_field(out)
    idx = np.flatnonzero(m[:, BALANCED])
    contenders = {identity(decode(keys[i])): int(i) for i in idx}
    if len(idx) != len(contenders):
        raise ValueError("duplicate economic exposure")
    controls = [decode(k) for _, k in panel()] + [b, decode(ADOPTED)]
    requested = {identity(c): c for c in controls}
    requested.update({k: decode(keys[i]) for k, i in contenders.items()})
    candidates = {label: [] for label in ordered}
    records = {}
    winners = {}
    cache = []
    print("pre-screen", len(keys), len(contenders), {k: len(v) for k, v in ordered.items()}, flush=True)
    stop = 512
    while True:
        for label, queue in ordered.items():
            if label in winners:
                continue
            row_ids = candidates[label]
            for i in queue[len(row_ids) : stop]:
                c = decode(keys[i])
                key = identity(c)
                row_ids.append(key)
                if key not in records:
                    requested[key] = c
        if requested:
            start = time.monotonic()
            reviewed, stats = evaluate(x, b, requested, workers)
            records.update(reviewed)
            cache.append(dict(n=len(reviewed), seconds=time.monotonic() - start, **stats))
            requested = {}
        exhausted = True
        for label, ids in candidates.items():
            ok = next((i for i, k in enumerate(ids) if records[k]["strong_recommendation_passed"]), None)
            if ok is not None:
                winners[label] = ids[ok]
            elif len(ids) < len(ordered[label]):
                exhausted = False
        if exhausted:
            break
        stop += 1024
        print("expanding independent style queues", stop, flush=True)
    if any(r["eligible"] and k not in contenders for k, r in records.items() if k != identity(b)):
        raise ValueError("a qualified balanced portfolio was not screened in")
    for k, i in contenders.items():
        if not np.allclose(records[k]["metrics"], m[i, 9:], atol=1e-10, rtol=0):
            raise ValueError("screen/review mismatch")
    save(out / "reviews.json.gz", records)
    print("complete review", len(records), flush=True)
    selection = rank(records, contenders)
    selector_check(records, contenders, selection)
    if selection["central"]:
        winners["balanced"] = selection["central"][0]
    if "growth" in winners:
        ceiling = records[winners["growth"]]["summary"]["annualized_return"]
        if any(
            r["strong_recommendation_passed"] and r["summary"]["annualized_return"] > ceiling + 1e-10
            for r in records.values()
        ):
            raise ValueError("overlooked growth winner")
    accepted = identity(decode(ADOPTED))
    eligible = [k for k in contenders if records[k]["eligible"]]

    def improvement(k):
        diff = np.subtract(records[k]["metrics"], records[accepted]["metrics"])
        return bool((diff >= -1e-12).all() and (diff > 1e-12).any())

    better = [k for k in eligible if improvement(k)]
    names = dict(base=identity(b), adopted=accepted, **winners)
    save(
        out / "result.json",
        dict(
            names=names,
            selection=selection,
            better=better,
            search=sha(out / "search.json"),
            reviews=sha(out / "reviews.json.gz"),
            cache=cache,
            queues=candidates,
            checked={k: (ids.index(winners[k]) + 1 if k in winners else len(ids)) for k, ids in candidates.items()},
            elapsed=time.monotonic() - clock,
            scope="historical_search_only",
            certified=False,
        ),
    )
    print("ranked", len(eligible), selection.get("frontier"), len(better), names, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=6)
    args = parser.parse_args()
    folder = directory(args.name)
    if (folder / "result.json").exists():
        raise ValueError("completed study")
    with job(ROOT / "data/artifact-store", "core-fresh-selection", 768 * 1024**2):
        select(folder, args.workers)

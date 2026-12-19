"""One-time import of local pre-automation evidence. Never execute an archived study."""

import csv
import json
from collections import Counter
from pathlib import Path

from .factor_catalog import fingerprint
from .research_ledger import event, items, latest
from .score_promotion_research import reference

BATCH = "score-validation-20261213"
GOLD = "gold-stress-20261213"
PREVIOUS = "six-score-study-20261213"
LINKS = {
    "QQQM_smooth": ["drawdown252", "two_year_yield_change63", "ema63"],
    "159361_earnings": ["market800"],
    "563020_spread": ["spread_absolute::high"],
}


def bootstrap(c, root, now):
    if receipt := latest(c, "import", BATCH):
        return receipt
    root = Path(root)
    local = root / "data/local-artifacts"
    study = local / BATCH
    evidence = {}

    def source(path):
        evidence[str(path.relative_to(root))] = reference(path)
        return path.read_text(encoding="utf-8-sig")

    def read(path):
        return json.loads(source(path))

    def save(category, key, obj):
        if latest(c, category, key) is not None:
            raise ValueError("初始数据与既有任务冲突 " + key)
        event(c, category, key, obj, now)

    prev = list(csv.DictReader(source(local / PREVIOUS / "trials.csv").splitlines()))
    corrected = {}
    for line in source(study / "CORRECTION.md").splitlines():
        if line.startswith("| ") and "-r" in line and len(line.split("|")) == 8:
            key, *verdict = [s.strip() for s in line.split("|")[1:-1]]
            corrected[key] = verdict
    for row in prev:
        if row["formula"] == "current":
            continue
        name = "-".join(row[k] for k in ("asset", "round", "formula"))
        save("history", name, dict(batch=PREVIOUS, asset=row["asset"], original=row, correction=corrected[name]))
    grants = read(study / "admissions/QQQM.json")["proposals"]
    blocked = read(study / "admissions/blocked.json")
    deps = {}
    for r in [dict(candidate=g) for g in grants] + blocked:
        pkg = r["candidate"]
        ident = pkg["identity"]
        key = "need-" + fingerprint(ident)
        deps[ident["asset"], ident["field"]] = key
        save(
            "task",
            key,
            dict(
                kind="factor",
                state="waiting_data",
                asset=ident["asset"],
                identity=ident,
                missing=pkg["missing"],
                support=r.get("support"),
                restart=r.get("restart", ident["definition"]),
            ),
        )
    changes = {
        case["id"]: case["change"]
        for i in (1, 2, 3)
        for cases in read(study / f"round{i}.json")["cases"].values()
        for case in cases
    }
    rows = list(csv.DictReader(source(study / "final/ledger.csv").splitlines()))
    for row in rows:
        name, asset = row["id"], row["asset"]
        links = [deps[asset, field] for field in LINKS.get(name, [])]
        if bool(links) != (row["status"] == "数据阻塞"):
            raise ValueError("历史阻塞依赖不一致")
        save("history", name, dict(batch=BATCH, asset=asset, change=changes[name], original=row, dependencies=links))
        if links or row["status"] == "证据不足":
            save(
                "task",
                "resume-" + name,
                dict(
                    asset=asset,
                    kind="experiment",
                    history=name,
                    dependencies=links,
                    state="waiting_data" if links else "waiting_sample",
                    restart=row["reason"],
                ),
            )
    gold = read(local / GOLD / "closeout.json")
    for name, result in gold["results"].items():
        save("history", "gold-" + name, dict(batch=GOLD, asset="518850", campaign=gold["asset"], original=result))
    for key, plan in read(root / "config/factor-library/candidates-20261213.json").items():
        save(
            "task",
            key,
            dict(
                kind="preregistered",
                asset=plan["rule"]["asset"],
                identity=plan["rule"],
                state="waiting_data",
                registration=fingerprint(plan),
                expires=plan["expires_at"],
            ),
        )
    for asset, day in {"563020": "2026-12-24", "159209": "2027-03-24", "518850": "2027-03-24"}.items():
        save(
            "task",
            "coverage-" + asset,
            dict(
                kind="coverage",
                state="waiting_sample",
                asset=asset,
                after=day,
                restart="按实际成交与到期行情复查原有历史覆盖，不授予独立资格",
            ),
        )
    outcome = Counter(r["status"] for r in rows)
    counts = Counter(h["batch"] for h in items(c, "history").values())
    if (
        outcome != {"无效": 43, "数据阻塞": 3, "证据不足": 2}
        or len(deps) != 9
        or counts != {BATCH: 48, PREVIOUS: 66, GOLD: 4}
        or len(corrected) != 66
    ):
        raise ValueError("历史批次缺项，拒绝部分初始化")
    for folder, prefix in ((local / PREVIOUS, "BRK-B"), (study, "panels/")):
        for name, digest in read(folder / "manifest.json").items():
            if name.startswith(prefix) and reference(folder / name)["sha256"] != digest:
                raise ValueError("历史冻结输入与清单不符 " + name)
    receipt = dict(
        counts=counts,
        results=outcome,
        inputs=evidence,
        panel=reference(study / "panels/inputs.json"),
        native_sources={
            "BRK-B": [
                reference(local / PREVIOUS / ("BRK-B" + s)) for s in (".csv.gz", "-features.csv.gz", "-evidence.json")
            ]
        },
    )
    event(c, "import", BATCH, receipt, now)
    return receipt

"""Build a personal native panel from independent, dated score and account receipts."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import research_ledger as ledger
from . import research_panels as panels
from . import score_validation_study as study
from .factor_catalog import fingerprint
from .personal_install import METHODS, PRIMARY, verified
from .pipeline import digest
from .score_promotion_research import reference
from .storage import connection
from .tracking import cash_factor

FEATURES = {
    "QQQM": (["RATE2_D63", "DD252"], "DD252"),
    "BRK-B": (["raw"], "raw"),
    "159209": (["ppi", "funding", "drawdown"], "drawdown"),
    "159361": (["pb"], "pb"),
    "563020": (["price", "dy_abs"], "price"),
    "518850": (["risk"], "risk"),
}


def refresh(c, home, db, now, asset, info):
    from .research_experiments import panel

    panels.require(Path(db).resolve() == PRIMARY.resolve(), "请指定本机数据库")
    state = panels.source(db, asset, info["identity"], now)
    code = reference(Path(__file__))
    proof = METHODS / ("admission.json" if asset == "QQQM" else asset + ".json")
    verified(asset)
    cols, core = FEATURES[asset]
    rows, receipts = [], []
    with connection(Path(state["path"]), readonly=True) as conn:
        points = conn.execute(
            """SELECT a.date,i.id,i.payload FROM tracking_accounts a
            JOIN tracking_versions v ON v.id=a.version
            JOIN tracking_inputs i ON i.id=json_extract(a.payload,'$.input_id')
            WHERE a.strategy='model' AND a.friction=.0005 AND a.date<=?
            AND json_extract(v.payload,'$.model_definition_id')=?
            AND julianday(i.observed_at)<=julianday(?) ORDER BY a.date""",
            (state["day"], info["identity"]["model_definition_id"], now.isoformat()),
        )
        for day, key, data in points:
            tape = json.loads(data)
            panels.require(digest(tape) == key and tape["symbol"] == asset, "账户输入不符")
            bars = {r["date"]: r for r in tape["rows"]}
            previous = max(d for d in bars if d < day)
            factor, _ = cash_factor(tape["dff"], previous, day, market=state["market"])
            first, current, decision = panels.scored_inputs(conn, asset, day, info["identity"], now)
            record, snap, _ = current
            frame = panels.model_frame(
                asset,
                dict(
                    state,
                    record=record,
                    snapshot=snap,
                    day=day,
                    tape=tape,
                    origins={k: v for k, v in state["origins"].items() if k <= day},
                ),
            )
            r = frame.loc[pd.Timestamp(day)]
            panels.require(
                np.isfinite(r[cols]).all() and np.isclose(r["score"], record["score"], rtol=0, atol=1e-10),
                "研究特征与原评分口径不一致",
            )
            rows.append(
                dict(
                    date=pd.Timestamp(day),
                    open=bars[day]["adj_open"],
                    close=bars[day]["adj_close"],
                    cash_factor=factor,
                    score=record["score"],
                    **r[cols].to_dict(),
                )
            )
            receipts.append(
                dict(
                    day=day,
                    tracking=key,
                    original=first[0]["record_id"],
                    decision=decision,
                    record=record["record_id"],
                    snapshot=digest(snap),
                )
            )
    panels.require(rows and rows[-1]["date"] == pd.Timestamp(state["day"]), "等待本机账户与评分记录")
    out = pd.DataFrame(rows).set_index("date")
    study.validate_panel(out, state["market"])
    prior = ledger.latest(c, "panels", asset)
    if prior:
        _, _, _ = panel(c, asset, prior, now)
        prior_spec = json.loads(Path(prior["path"]).read_bytes())[asset]
        previous = study.frame(Path(prior_spec["native"]["path"]))
        panels.require(out.iloc[: len(previous)].equals(previous), "历史发生变化，须另行复核")
    key = dict(rows=receipts, profile=info["profile"], method=reference(proof), code=code)
    folder = home / "panels" / asset / fingerprint(key)
    folder.mkdir(parents=True, exist_ok=True)
    data_path = folder / (asset + ".csv.gz")
    study.save(data_path, out)
    study.dump(folder / "receipts.json", key)
    book = dict(
        state["book"],
        sources=[reference(folder / "receipts.json"), code, key["method"]],
        through=state["day"],
        scope="personal native receipts only",
        research_features={},
    )
    lib = folder / (asset + "-library.json")
    if lib.exists():
        book["at"] = json.loads(lib.read_bytes())["at"]
    study.dump(lib, book)
    spec = {k: info[k] for k in ("identity", "profile", "minimum", "maximum", "rounds")}
    spec.update(
        subject=asset,
        native=reference(data_path),
        aux=None,
        cols=cols,
        core=core,
        library=reference(lib),
        research_columns=[],
    )
    dest = folder / "inputs.json"
    study.dump(dest, {asset: spec})
    ref = reference(dest)
    _, _, dates = panel(c, asset, ref, now)
    if not prior:
        ledger.event(c, "first_panel", asset, ref, now)
    if ref != prior:
        ledger.event(c, "panels", asset, ref, now)
    return dates, ref

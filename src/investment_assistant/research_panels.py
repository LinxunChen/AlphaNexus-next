"""Build immutable, model-specific research inputs from the actual scoring and tracking receipts."""

import gzip
import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from . import research_ledger as ledger
from . import score_validation_study as study
from .factor_catalog import eligible_fields, fingerprint
from .factor_production import _active_route
from .market_clock import timing
from .pipeline import digest
from .score_admission import read_admission, score_eligible
from .score_feature_review import inventory
from .score_promotion_research import checked, read, reference
from .scoring_input_guard import require_quant
from .storage import connection


def require(test, reason):
    if not test:
        raise ValueError(reason)


def scored_inputs(c, asset, day, identity, now):
    """Check the first decision on its own clock and the latest eligible revision at study freeze."""
    version = identity["model_version"]
    latest = read_admission(c, day, version, now=now)
    require(latest and latest["status"] == "passed" and latest.get("record_id"), f"{day} 尚无同版可用原分")
    rows = c.execute(
        """SELECT r.payload, s.payload, r.id, r.snapshot_id, r.record_kind FROM score_records r
        JOIN score_snapshots s ON s.id=r.snapshot_id
        WHERE r.symbol=? AND r.date=? AND r.model_version=? AND (r.record_kind='original' OR r.id=?)""",
        (asset, day, version, latest["record_id"]),
    ).fetchall()
    original = [row for row in rows if row[4] == "original"]
    active = [row for row in rows if row[2] == latest["record_id"]]
    require(len(original) == len(active) == 1, "缺少唯一原分或修订记录")
    selected = active[0]
    require(selected[4] in ("original", "recomputed"), "非正式记录不能作为研究输入")

    def verify(row, cutoff):
        record, snap = json.loads(row[0]), json.loads(row[1])
        require(
            digest(snap) == row[3] == record["input_snapshot_id"]
            and row[2] == record["record_id"]
            and record["model_definition_id"] == identity["model_definition_id"]
            and score_eligible(c, record, now=cutoff),
            "评分原件或准入回执不符",
        )
        proof = require_quant(record, snap, cutoff)
        require(proof and proof["status"] == "passed", "评分复算失败")
        return record, snap, proof

    current = verify(selected, datetime.fromisoformat(latest["checked_at"]))
    require(score_eligible(c, current[0], now=now), "最新研究输入已停用")
    if selected[4] == "original":
        return current, current, latest["id"]
    row = c.execute(
        """SELECT checked_at FROM score_admissions WHERE record_id=? AND snapshot_id=?
           AND target=? AND model_version=? AND json_extract(payload,'$.status')='passed'
           ORDER BY rowid LIMIT 1""",
        (original[0][2], original[0][3], day, version),
    ).fetchone()
    require(row and datetime.fromisoformat(row[0]) <= datetime.fromisoformat(latest["checked_at"]), "缺原分时点证据")
    first = verify(original[0], datetime.fromisoformat(row[0]))
    require(
        {(f["field"], f["source"], f["source_version"]) for f in first[2]["fields"]}
        == {(f["field"], f["source"], f["source_version"]) for f in current[2]["fields"]},
        "修订来源或字段口径改变",
    )
    return first, current, latest["id"]


def source(db, asset, identity, now):
    route = _active_route(db, asset, now)
    require(route and all(route[k] == v for k, v in identity.items()), "在用模型发生变化")
    market = "US" if asset in ("BRK-B", "QQQM") else "CN"
    day = timing(now, market)["expected_session"]
    version = identity["model_version"]
    with connection(Path(route["path"]), readonly=True) as c:
        first, current, decision = scored_inputs(c, asset, day, identity, now)
        record, snap, proof = current
        used = {(f["field"], f["source"], f["source_version"]) for f in proof["fields"]}
        grants = [
            q for q in eligible_fields(now, asset, "量化评分") if (q["field"], q["source"], q["source_version"]) in used
        ]
        require(len(grants) == len(used), "同用途资格不唯一")
        book = inventory(asset, now.isoformat(), identity, grants)
        rows = c.execute(
            """SELECT i.id,i.payload,a.version FROM tracking_accounts a
             JOIN tracking_versions v ON v.id=a.version JOIN tracking_inputs i ON i.id=json_extract(a.payload,'$.input_id')
             WHERE a.date=? AND a.strategy='model' AND a.friction=.0005 AND julianday(i.observed_at)<=julianday(?)
             AND json_extract(v.payload,'$.model_version')=? AND json_extract(v.payload,'$.model_definition_id')=?""",
            (day, now.isoformat(), version, identity["model_definition_id"]),
        ).fetchall()
        require(len(rows) == 1, f"{day} 同版账户行情未齐")
        key, raw, _ = rows[0]
        tape = json.loads(raw)
        require(digest(tape) == key and tape["symbol"] == asset and tape["rows"][-1]["date"] == day, "账户行情原件不符")
        origins = {}
        if asset in ("518850", "QQQM"):
            origins = {
                row[0]: row[1]
                for row in c.execute(
                    """SELECT date,snapshot_id FROM score_records
                WHERE symbol=? AND model_version=? AND record_kind='original' AND date<=?
                AND julianday(observed_at)<=julianday(?)""",
                    (asset, version, day, now.isoformat()),
                )
            }
    return dict(
        day=day,
        market=market,
        record=record,
        snapshot=snap,
        tape=tape,
        origins=origins,
        path=route["path"],
        book=book,
        original=first[0],
        original_snapshot=first[1],
        decision=decision,
    )


def model_frame(asset, state):
    from . import observation_models, qqqm_models
    from .dividend_quality_model import series

    record = state["record"]
    version = record["model_version"]
    day = state["day"]
    snap = state["snapshot"]
    if asset == "QQQM":
        model = qqqm_models.for_version(version, strict=True)
        px = pd.Series({pd.Timestamp(r["date"]): r["adj_close"] for r in snap["prices"]}, dtype=float)
        inputs = {"adj_close": px, "DGS2": series(snap["series"]["DGS2"])}
        if hasattr(model, "bind_capture"):
            model.bind_capture(inputs, snap, day)
        x = qqqm_models.map_inputs(model, inputs, px.index)
        return x[["RATE2_D63", "DD252", "score"]].copy()
    model = observation_models.model_for_version(version)
    require(model.SYMBOL == asset and digest(model.definition()) == record["model_definition_id"], "版本与计算程序不符")
    if asset == "159209":
        snap = dict(snap, prices=state["tape"]["rows"], input_scope="historical")
    frame = model.frames(snap)
    scores = model.raw_scores(frame).copy()
    if asset == "518850":
        from .gold_model import frames

        with connection(Path(state["path"]), readonly=True) as c:
            for d, key in sorted(state["origins"].items()):
                if pd.Timestamp(d) in scores.index:
                    continue
                old = json.loads(c.execute("SELECT payload FROM score_snapshots WHERE id=?", (key,)).fetchone()[0])
                require(digest(old) == key, "黄金前序原件变化")
                scores.loc[pd.Timestamp(d)] = model.estimate(old, d)[0]
        frame = frames(snap).rename(columns={"downrisk20::high": "risk"})
    if asset == "BRK-B":
        from .brkb_calibrated_model import aligned_financials

        aligned = aligned_financials(model.adopted(snap, day) if hasattr(model, "adopted") else snap)
        frame = aligned.yield_value.to_frame("raw")
        frame.index = pd.DatetimeIndex(frame.index)
    frame = frame.rename(columns={"ma250_deviation::low": "price", "dy_absolute::high": "dy_abs", "pb_cycle": "pb"})
    return frame.assign(score=scores)


def market_bridges(state, through, now):
    """Walk backwards through dated account receipts until the frozen panel overlaps."""
    tape = state["tape"]
    bridges = []
    while (day := tape["rows"][0]["date"]) > through:
        with connection(Path(state["path"]), readonly=True) as c:
            rows = c.execute(
                """SELECT DISTINCT i.id,i.payload,i.observed_at,a.version FROM tracking_accounts a
                   JOIN tracking_versions v ON v.id=a.version
                   JOIN tracking_inputs i ON i.id=json_extract(a.payload,'$.input_id')
                   WHERE a.date=? AND a.strategy='model' AND a.friction=.0005
                   AND json_extract(v.payload,'$.symbol')=? AND json_extract(v.payload,'$.market')=?
                   AND julianday(i.observed_at)<=julianday(?)""",
                (day, tape["symbol"], state["market"], now.isoformat()),
            ).fetchall()
        require(len(rows) == 1, f"{day} 缺少唯一衔接行情")
        key, raw, observed, version = rows[0]
        prior = json.loads(raw)
        require(
            digest(prior) == key
            and all(prior[k] and prior[k] == tape[k] for k in ("symbol", "source", "source_version"))
            and datetime.fromisoformat(prior["collected_at"]) <= datetime.fromisoformat(observed) <= now,
            "衔接行情原件或来源不符",
        )
        quotes = prior["rows"]
        require(
            quotes[0]["date"] < day
            and [r["date"] for r in quotes] == study.m.sessions(quotes[0]["date"], day, state["market"]),
            "衔接行情日期不完整",
        )
        for field in ("adj_open", "adj_close"):
            require(all(np.isfinite(r[field]) and r[field] > 0 for r in quotes), "衔接行情无效")
            require(quotes[-1][field] == tape["rows"][0][field], "两版复权行情不一致")
        bridges.append(dict(input_id=key, version=version, observed_at=observed, tape=prior))
        tape = prior
    return bridges[::-1]


def market_frame(state, frozen):
    """Same adjusted units for overlapping history and the new tail. Never fill a missing session."""
    tape = state["tape"]
    frame = pd.DataFrame(tape["rows"]).set_index("date")[["adj_open", "adj_close"]]
    frame.index = pd.DatetimeIndex(frame.index)
    frame.columns = ["open", "close"]
    require(frame.index.is_unique and frame.index.is_monotonic_increasing, "行情日期乱序或重复")
    overlap = frame.index.intersection(frozen.index)
    require(len(overlap) > 0, "新旧行情无共同锚点")
    if frame.index[0] > frozen.index[0]:
        scale = frame.at[overlap[0], "close"] / frozen.at[overlap[0], "close"]
        require(np.isfinite(scale) and scale > 0, "无效复权锚点")
        frame = pd.concat([frozen.loc[frozen.index < frame.index[0], ["open", "close"]] * scale, frame])
    frame = frame.loc[frozen.index[0] :].copy()
    frame["cash_factor"] = frozen.cash_factor
    from .tracking import cash_factor

    for day in frame.index[frame.index > frozen.index[-1]]:
        previous = frame.index[frame.index.get_loc(day) - 1]
        factor, _ = cash_factor(tape["dff"], str(previous.date()), str(day.date()), market=state["market"])
        require(factor is not None, "现金利率窗口不足")
        frame.at[day, "cash_factor"] = factor
    return frame


def extra_windows(asset, state, native, auxiliary, home, db, now):
    """Recreate declared research-only differences from the same unshifted input and model."""
    from . import observation_models
    from .research_workflow import snapshot

    if asset != "159361" or auxiliary is None:
        return {}, []
    model = observation_models.model_for_version(state["record"]["model_version"])
    folder = db.parent / "local-artifacts/score-research/159361/risk-v12/sources"
    if not (folder / "manifest.json").is_file() or not (folder / "000906-risk-old.json.gz").is_file():
        return {}, []
    refs = [snapshot(home, folder / n) for n in ("manifest.json", "000906-risk-old.json.gz")]
    calls = [r for r in read(checked(home, refs[0]))["calls"] if r["name"] == "000906-risk-old"]
    require(len(calls) == 1, "市净率历史前缀来源不唯一")
    call = calls[0]
    require(
        call["status"] == "ok"
        and call["endpoint"] == "cn/index/fundamental"
        and call["sha256"] == refs[1]["sha256"]
        and datetime.fromisoformat(call["captured_at"]) <= now,
        "市净率历史前缀未通过校验",
    )
    with gzip.open(checked(home, refs[1]), "rb") as f:
        history = json.load(f)
    require(
        history["parameters"] == call["parameters"]
        and call["parameters"]["stockCodes"] == ["000906"]
        and "pb.mcw" in call["parameters"]["metricsList"]
        and len(history["rows"]) == call["rows"]
        and all(r["stockCode"] == "000906" for r in history["rows"]),
        "市净率历史前缀标的或口径不符",
    )
    fresh = state["snapshot"]["series"]["market800_pb"]["observations"]
    past = sorted(
        [
            dict(date=r["date"][:10], value=r["pb.mcw"])
            for r in history["rows"]
            if "pb.mcw" in r and r["date"][:10] < fresh[0]["date"]
        ],
        key=lambda r: r["date"],
    )
    rows = past + fresh
    dates = [r["date"] for r in rows]
    require(
        dates[-1] == state["day"]
        and dates == study.m.sessions(dates[0], dates[-1], "CN")
        and all(np.isfinite(r["value"]) and r["value"] > 0 for r in rows),
        "市净率历史前缀缺期或数值无效",
    )
    panel = model.frames(dict(series={"market800_pb": dict(observations=rows)}, prices=rows))["pb_cycle"]
    mask = native.score.notna()
    require(
        np.allclose(native.loc[mask, "pb"], panel.reindex(native.index[mask]), rtol=0, atol=1e-10),
        "原生与扩展窗口的特征计算不一致",
    )
    values = panel.reindex(auxiliary.index)
    require(np.isfinite(values).all(), "辅助指数市净率窗口不足")
    auxiliary["pb"] = auxiliary["score"] = values
    definitions = {}
    for col, distance in (("fast", 21), ("slow", 126)):
        series = panel.diff(distance)
        if not all(np.isfinite(series.reindex(idx)).all() for idx in (native.index[mask], auxiliary.index)):
            continue
        native[col] = series
        auxiliary[col] = series
        definitions[col] = dict(input="pb_cycle", operation="difference", sessions=distance, lag=model.LAG)
    return definitions, refs


def refresh(c, home, db, now, asset, info):
    from . import research_experiments as ex
    from .weekly_runtime import ROOT

    baseline = ex.baseline(c)
    old = read(checked(home, baseline))[asset]
    deployment = Path(info["archive"]["path"]).with_name("deployment.json")
    receipt = read(deployment)
    require(all(receipt.get(k) == v for k, v in info["identity"].items()), "部署档案与在用模型不符")
    evidence = receipt["release_evidence"]
    rollout = checked(home, evidence) if isinstance(evidence, dict) else Path(evidence)
    require(rollout.is_file(), "缺失正式验收回执")
    previous = ledger.latest(c, "panels", asset) or baseline
    prior_ref = read(checked(home, previous))[asset]["native"]
    frozen = study.frame(checked(home, old["native"]))
    state = source(db, asset, info["identity"], now)
    x = model_frame(asset, state)
    original = state["original"]
    if original["record_id"] != state["record"]["record_id"]:
        first = model_frame(asset, dict(state, record=original, snapshot=state["original_snapshot"]))
        require(
            np.isclose(first.score.at[pd.Timestamp(state["day"])], original["score"], rtol=0, atol=1e-10),
            "原分与原始输入不一致",
        )
    # US price captures contain a trailing window. Use the preceding checked
    # market series only to bridge a missing prefix, never to fill score values.
    market = frozen
    if state["tape"]["rows"][0]["date"] > str(frozen.index[-1].date()):
        market = study.frame(checked(home, prior_ref))
    prefix = prior_ref if market is not frozen else old["native"]
    bridges = market_bridges(state, str(market.index[-1].date()), now)
    for bridge in bridges:
        # Keep the frozen prefix intact. Only the overlapping price and
        # subsequent market/cash observations may cross the version boundary.
        tape = bridge["tape"]
        tail = [r for r in tape["rows"] if r["date"] >= str(market.index[-1].date())]
        require(
            [tail[0]["adj_open"], tail[0]["adj_close"]] == market[["open", "close"]].iloc[-1].tolist(),
            "衔接行情与冻结行情不一致",
        )
        market = market_frame(dict(state, tape=dict(tape, rows=tail)), market)
    out = market_frame(state, market).join(x[old["cols"] + ["score"]], how="left")
    out.index.name = "date"
    study.validate_panel(out, state["market"])
    require(out.index[-1] == pd.Timestamp(state["day"]) and out.index[0] == frozen.index[0], "研究数据日期不符")
    require(np.isfinite(out.loc[out.score.notna(), old["cols"]].to_numpy()).all(), "特征窗口有缺项")
    require(not (frozen.score.notna() & out.score.reindex(frozen.index).isna()).any(), "历史有分日丢失")
    require(
        np.isclose(out.score.iloc[-1], state["record"]["score"], rtol=0, atol=1e-10), "最新日研究与实际采用版本不一致"
    )
    require(out.loc[out.index > frozen.index[-1], "score"].notna().all(), "新增日期缺分")
    auxiliary = study.frame(checked(home, old["aux"])) if old["aux"] else None
    definitions, extra_refs = extra_windows(asset, state, out, auxiliary, home, db, now)
    raw = state["snapshot"]
    book = state["book"]
    record = state["record"]
    manifest = ROOT / "release-files.json"
    code = reference(manifest) if manifest.exists() else reference(Path(__file__))
    key = dict(
        identity=info["identity"],
        record_id=record["record_id"],
        original_id=original["record_id"],
        decision=state["decision"],
        snapshot=digest(raw),
        tracking=digest(state["tape"]),
        rules=book["production"],
        code=code,
        baseline=baseline,
        profile=info["profile"],
        origins=state["origins"],
        extra_sources=extra_refs,
        research_features=definitions,
        deployment=reference(deployment),
        rollout=reference(rollout),
        prefix=prefix,
    )
    if bridges:
        key["bridges"] = [digest(b) for b in bridges]
    folder = home / "panels" / asset / fingerprint(key)
    folder.mkdir(parents=True, exist_ok=True)
    csv = folder / (asset + ".csv.gz")
    study.save(csv, out)
    sources = [code, baseline, key["prefix"], key["rollout"]]
    from .research_workflow import snapshot

    sources.append(snapshot(home, deployment))
    for name, value in [
        ("original", original),
        ("original-snapshot", state["original_snapshot"]),
        ("selected", record),
        ("snapshot", raw),
        ("tracking", state["tape"]),
        *((f"bridge-{i}", b) for i, b in enumerate(bridges)),
        ("basis", key),
    ]:
        path = folder / (name + ".json")
        study.dump(path, value)
        sources.append(reference(path))
    prior_book = Path(baseline["path"]).with_name(asset + "-library.json")
    sources.append(reference(prior_book))
    aux = old["aux"]
    if aux:
        sources.append(aux)
        if extra_refs:
            sources.extend(extra_refs)
            aux_path = folder / (asset + "-aux.csv.gz")
            study.save(aux_path, auxiliary[["open", "close", "cash_factor", "score", *old["cols"], *definitions]])
            aux = reference(aux_path)
    book.update(
        sources=sources,
        through=state["day"],
        scope="current approved scoring inputs; separate frozen auxiliary sample",
        research_features=definitions,
        original_score=original["score"],
        original_snapshot_id=original["input_snapshot_id"],
        selected_score=record["score"],
        selected_record=record["record_id"],
        admission_id=state["decision"],
        snapshot_id=digest(raw),
        code=code,
    )
    lib = folder / (asset + "-library.json")
    if lib.exists():
        book["at"] = read(lib)["at"]
    study.dump(lib, book)
    dest = folder / "inputs.json"
    spec = dict(
        old,
        identity=info["identity"],
        profile=info["profile"],
        native=reference(csv),
        maximum=info["maximum"],
        rounds=info["rounds"],
        library=reference(lib),
        aux=aux,
        research_columns=list(definitions),
        deployment=key["deployment"],
    )
    study.dump(dest, {asset: spec})
    ref = reference(dest)
    _, _, dates = ex.panel(c, asset, ref, now)
    if previous != ref:
        prior = study.frame(checked(home, read(checked(home, previous))[asset]["native"]))
        require(prior.index.difference(out.index).empty, "历史区间缩短")
        if len(study.m._outcomes(out)) > len(study.m._outcomes(prior)):
            for task, t in ledger.items(c, "task").items():
                if t["asset"] == asset and t["kind"] == "experiment" and t["state"] == "waiting_sample":
                    ledger.event(c, "task", task, dict(t, state="recheck", inputs=ref), now)
        ledger.event(c, "panels", asset, ref, now)
    return dates, ref

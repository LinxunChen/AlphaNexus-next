"""Use a filing-day historical estimate only when the original acceptance timestamp and issuer date support it."""

import hashlib
import json
from copy import deepcopy

import pandas as pd

from . import brkb_calibrated_model as brk
from .feature_timing import instant
from .market_notifications import score_deadline, session_brief_time
from .score_release_workflow import check_ref


def compare(snap, days, actual, clocks, exclusion):
    events = {r["accession"]: r for r in clocks["brk"]}
    early = {}
    for row in snap["series"]["financials"]["reports"]:
        entry = events.get(row["accession"])
        if not entry:
            continue
        raw = check_ref(entry["source_file"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry["source"]:
            raise ValueError("SEC 原件变更")
        packet = json.loads(raw)
        if int(packet["cik"]) != 1067983:
            raise ValueError("财报主体错配")
        recent = packet["filings"]["recent"]
        idx = recent["accessionNumber"].index(row["accession"])
        if any(
            recent[k][idx] != row[n]
            for k, n in [("reportDate", "report_date"), ("filingDate", "filed"), ("form", "form")]
        ):
            raise ValueError("SEC 季度日期不一致")
        published = instant(recent["acceptanceDateTime"][idx])
        d = row["filed"]
        if row.get("revision_effective_date") or published > session_brief_time("US", d):
            continue
        if row.get("release_date") and row["release_date"] >= d:
            continue
        if not row.get("release_date") and row.get("issuer_source_kind") != "original_SEC_management_bridge":
            continue
        if d in exclusion:
            attempts = json.loads(check_ref(exclusion[d]).read_bytes())
            if not attempts or any(
                x["target"] != d
                or (x["status"] == "complete" and instant(x["attempted_at"]) <= score_deadline("US", d))
                for x in attempts
            ):
                raise ValueError("截止前收件排除证据不符")
            continue
        if d in actual:
            packet = actual[d]["snapshot"]["series"]["financials"]
            if (
                instant(packet["collected_at"]) < published
                or packet["verification"]["status"] != "passed"
                or packet["reports"][-1]["accession"] != row["accession"]
            ):
                continue
        early[row["accession"]] = d
    revised = deepcopy(snap)
    for row in revised["series"]["financials"]["reports"]:
        row["effective_date"] = early.get(row["accession"], row["effective_date"])
    idx = pd.DatetimeIndex(days)
    before, after = [brk.raw_scores(brk.frames(data)).reindex(idx) for data in (snap, revised)]
    selected = brk.aligned_financials(revised).reindex(days)
    if selected.accession.isna().any() or selected.yield_value.isna().any():
        raise ValueError("季度窗口不完整")
    return (
        before,
        after,
        pd.DataFrame(
            dict(
                date=days,
                basis=["received" if d in actual else "inferred" for d in days],
                accession=selected.accession.to_list(),
                filing_day=[d in early.values() for d in days],
            ),
            index=idx,
        ),
    )

"""BRK-B v3. An issuer release and the SEC filing must both be in the frozen packet."""

import hashlib
import json
from pathlib import Path

from . import brkb_calibrated_model as prior
from .feature_timing import check_quant_timing, instant
from .timing_candidates import VERSIONS
from .timing_candidates import definition as candidate_definition

SYMBOL, MARKET, CURRENCY = prior.SYMBOL, prior.MARKET, prior.CURRENCY
VERSION = VERSIONS[SYMBOL]
HISTORY_START, TRACKING_START, SCORE_HISTORY_START = (
    prior.HISTORY_START,
    prior.TRACKING_START,
    prior.SCORE_HISTORY_START,
)
SOURCE_BUNDLE, SOURCE_CACHE_KEY, BUNDLE = prior.SOURCE_BUNDLE, prior.SOURCE_CACHE_KEY, prior.BUNDLE
COEFFICIENTS, DEPENDENCIES, SEED_EXCLUDE_LATEST = prior.COEFFICIENTS, prior.DEPENDENCIES, prior.SEED_EXCLUDE_LATEST
CODE_DEPENDENCIES = [
    "brkb_disclosure_model.py",
    "brkb_calibrated_model.py",
    "fixed_score_shape.py",
    "timing_candidates.py",
]
raw_scores = prior.raw_scores
_HISTORY = Path(__file__).resolve().parents[2] / "config/brkb-timing-v3.json"


def definition():
    return candidate_definition(SYMBOL)


def _reports(item, target):
    data = _HISTORY.read_bytes()
    if hashlib.sha256(data).hexdigest() != "2c135a192b345193a2bbea7468a10e9d9592bf39c4aa37a8616838f07397c80f":
        raise ValueError("BRK-B 历史披露证据发生变化")
    history = json.loads(data)
    rows = [dict(r) for r in item["reports"]]
    if not rows or any(
        r.get("withdrawn") or max(r.get("filed") or "", r.get("release_date") or "") > target for r in rows
    ):
        raise ValueError("BRK-B 财报未披露或已撤回")
    receipt = item["verification"]
    if receipt.get("status") != "passed" or instant(receipt["checked_at"]) > instant(item["collected_at"]):
        raise ValueError("BRK-B 财报核对未完成")
    for row in rows:
        if (row.get("revision_effective_date") or "") > target:
            raise ValueError("财报修订尚未生效")
        if row.get("revision_effective_date") or row.get("form", "").endswith("/A"):
            continue
        if row["accession"] in history and history[row["accession"]] < target:
            if row["filed"] != history[row["accession"]] or (row.get("release_date") or "") > row["filed"]:
                raise ValueError("历史披露与核定期次不符")
            row["effective_date"] = row["filed"]
    latest = rows[-1]
    if (
        not latest.get("revision_effective_date")
        and max(latest.get("filed") or "", latest.get("release_date") or "", latest["effective_date"]) >= target
    ):
        release = latest.get("release_source") or {}
        matches = [r for r in receipt.get("originals", []) if r.get("accession") == latest["accession"]]
        if (
            not latest.get("filed")
            or not latest.get("release_date")
            or max(latest["filed"], latest["release_date"]) > target
            or latest["form"] not in ("10-K", "10-Q")
            or latest["accession"] != receipt["latest_accession"]
            or len(matches) != 1
            or not receipt.get("submissions_sha256")
            or not latest.get("raw_sha256")
            or not release.get("pdf_sha256")
            or not release.get("url")
            or matches[0].get("sec_sha256") != latest["raw_sha256"]
            or matches[0].get("issuer_pdf_sha256") != release["pdf_sha256"]
            or matches[0].get("release_url") != release["url"]
        ):
            raise ValueError("BRK-B 申报当班未收齐对应 SEC、发行人原件和核验凭证")
        latest["effective_date"] = max(latest["filed"], latest["release_date"])
    return dict(item, reports=rows)


def adopted(snapshot, target):
    item = snapshot["series"]["financials"]
    if instant(item["collected_at"]) > instant(snapshot["collected_at"]):
        raise ValueError("财报晚于冻结时点")
    return dict(snapshot, series=dict(snapshot["series"], financials=_reports(item, target)))


def frames(snapshot):
    return prior.frames(adopted(snapshot, snapshot["requested_target"]))


def raw_usage(item, target):
    return prior.raw_usage(item if item["object"] == "DFF" else _reports(item, target), target)


def validate_snapshot(snapshot, target, now):
    return prior.validate_snapshot(adopted(snapshot, target), target, now)


def calculate(snapshot, target):
    return prior.calculate(adopted(snapshot, target), target)


def check_timing(fields, snapshot, rules, day, now):
    try:
        actual = adopted(snapshot, day)
    except (KeyError, ValueError, TypeError, IndexError):
        return ["financials"], []
    return check_quant_timing(fields, actual, rules, day, now)

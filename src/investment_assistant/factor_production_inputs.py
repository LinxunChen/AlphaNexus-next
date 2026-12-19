"""Read the actual field values from immutable scoring inputs, preserving source identity."""

from __future__ import annotations

import math
from datetime import datetime

from . import gold_ai_dollar
from .ai_observation_model import TECHNICAL
from .pipeline import digest


def _present(value):
    if isinstance(value, list):
        return any(isinstance(point, dict) and _present(point.get("value")) for point in value)
    return type(value) in (int, float) and math.isfinite(value)


def ai_fields(snapshot):
    """One row per nonempty input actually sent; card citations belong to a different axis."""
    rows = []
    quote = snapshot["quote"]

    def add(card, attr, value, meta, source, window=None):
        if _present(value):
            rows.append(
                {
                    "field": card if card == gold_ai_dollar.FIELD else f"{card}.{attr}",
                    "kind": "AI输入",
                    "value": value,
                    "observation_date": meta.get("date"),
                    "revision": source.get("revision"),
                    "source": source.get("source"),
                    "source_version": source.get("source_version"),
                    "collected_at": source.get("collected_at"),
                    "unit": (window or {}).get("unit") or meta.get("unit"),
                    "window": {
                        k: v
                        for k, v in (window or {}).items()
                        if k
                        in (
                            "years",
                            "method",
                            "actual_start",
                            "start",
                            "end",
                            "samples",
                            "status",
                            "coverage_fraction",
                            "start_date",
                            "end_date",
                            "window_start",
                            "coverage_start",
                            "price_basis",
                        )
                    },
                    "status": meta.get("status"),
                    "subject": meta.get("subject", snapshot["symbol"]),
                    "available_at": source.get("source_available_at"),
                    "published_at": source.get("published_at"),
                    "expected_quote_date": meta.get("expected_quote_date"),
                }
            )

    add("quote", "close", quote.get("close"), quote, quote)
    add("quote", "change1", quote.get("change_percent"), quote, quote)
    previous_source = quote.get("previous_change_source")
    prior = dict(
        quote,
        date=quote.get("previous_change_date"),
        source=previous_source,
        source_version=quote.get("source_version") if previous_source == quote.get("source") else None,
    )
    add("quote", "previous_change_percent", quote.get("previous_change_percent"), prior, prior)
    for metric in snapshot["metrics"]:
        card = metric["key"]
        source = quote if card in TECHNICAL else metric
        add(card, "value", metric.get("value"), metric, source, metric)
        for slot in ("percentile", "other_window"):
            if window := metric.get(slot):
                add(card, "display_p" + str(window["years"]), window.get("value"), metric, source, window)
        for period, change in metric.get("changes", {}).items():
            add(card, "change" + str(period), change.get("value"), metric, source, change)
        add(card, "trend60", metric.get("trend"), metric, source)
        for field, value in metric.get("book_basis", {}).items():
            add(card, "book:" + field, value, metric, source)
    return rows


def quant_fields(record, snapshot):
    """Model parameters are constants. The issuer financial row retains its three raw inputs."""
    rows = []
    day = record["date"]
    version = record["model_version"]
    for factor in record["factors"]:
        if factor.get("id") in {"initial_reference_difference", "common_display_mapping"}:
            continue
        parts = factor.get("components") or [factor]
        for part in parts:
            if part.get("provenance_kind") == "final_model_output":
                continue
            rows.append(
                {
                    "field": part["id"],
                    "kind": "computed",
                    "value": part.get("subscore"),
                    "source": "模型计算",
                    "source_version": version,
                    "observation_date": day,
                }
            )
        for v in factor.get("inputs", []):
            field = v.get("series_id")
            if not field or v.get("provenance_kind") == "fixed_model_parameter":
                continue
            if field in ("own_close", "adj_close"):
                info = {
                    "source": snapshot.get("price_source") or snapshot.get("source"),
                    "source_version": snapshot.get("price_source_version") or snapshot.get("source_version"),
                }
            else:
                if field == "index_peak" and record["symbol"] == "159209":
                    field = "index_total"  # same index on the peak date
                info = snapshot.get("series", {}).get(field, {})
            base = {
                "kind": "raw",
                "source": info.get("source"),
                "source_version": info.get("source_version") or info.get("version"),
                "observation_date": v.get("observation_date"),
                "adopted_session": v.get("adopted_session"),
                "collected_at": info.get("collected_at"),
                "subject": info.get("object"),
                "unit": info.get("unit"),
            }
            if field == "financials" and version in ("BRK-B-X-CAL-v2","BRK-B-X-CAL-v3"):
                observation: dict = next(
                    (r for r in info.get("reports", []) if r["report_date"] == base["observation_date"]), {}
                )
                for name in (
                    "equivalent_b_shares",
                    "reported_operating_ytd_million",
                    "investment_income_aftertax_ytd_million",
                ):
                    rows.append(
                        {
                            **base,
                            "field": name,
                            "value": observation.get(name),
                            "raw_sha256": observation.get("raw_sha256"),
                        }
                    )
            else:
                rows.append({**base, "field": field, "value": v.get("value"), "unit": v.get("unit")})
    return rows


def assess_fields(fields, qualifications, has_contract, pair_witnesses=None, input_check=None):
    """Unknown historical versions cannot inherit a present-day qualification."""
    accepted = {(r["field"], r["source"], r["source_version"]): r for r in qualifications}
    failed, unknown = [], []
    pairs = {}
    for field in fields:
        key = field["field"], field["source"], field["source_version"]
        qualified = accepted.get(key)
        if not has_contract or None in key:
            field["qualified"] = None
            unknown.append(field["field"])
        else:
            valid = bool(qualified)
            if qualified and field["kind"] == "AI输入":
                scope = qualified.get("window") or {}
                observed = field.get("window") or {}
                if qualified.get("subject") and field.get("subject") != qualified["subject"]:
                    valid = False
                if qualified.get("method"):
                    valid = (
                        valid
                        and qualified["method"] == observed.get("method")
                        and scope.get("years") == observed.get("years")
                        and observed.get("end") == field["observation_date"]
                        and bool(observed.get("actual_start"))
                        and observed["actual_start"] <= observed["end"]
                        and observed.get("status") in {"available", scope.get("status")}
                    )
                if field.get("status") in ("stale", "missing", "unavailable", "invalid", "conflict"):
                    valid = False
                if field.get("expected_quote_date") and field["observation_date"] != field["expected_quote_date"]:
                    valid = False
            field["qualified"] = valid
            if qualified:
                field["record_id"] = qualified["record_id"]
                if qualified.get("paired_qualification"):
                    pairs[qualified["key"]] = (qualified["paired_qualification"], field)
            if not valid:
                failed.append(field["field"])
        if input_check and field["field"] == input_check["field"]:
            if input_check["status"] == "invalid":
                field["qualified"] = False
                failed.append(field["field"])
            elif input_check["status"] == "unverified" and field["qualified"] is not False:
                field["qualified"] = None
                unknown.append(field["field"])
    for peer, field in pairs.values():
        if peer not in pairs:
            field["qualified"] = False
            failed.append(field["field"])
            continue
        members = (field, pairs[peer][1])
        for member in members:
            witness = (pair_witnesses or {}).get(member["field"])
            if not witness or witness["status"] == "insufficient" and not witness.get("awaiting_observation"):
                if field["field"] not in failed:
                    field["qualified"] = None
                    unknown.append(field["field"])
                continue
            window = witness.get("window") or {}
            if (
                witness["status"] != "passed"
                or member["field"] in failed
                or any(
                    member.get(k) != witness.get(k) for k in ("observation_date", "revision", "collected_at", "value")
                )
                or window.get("years")
                and any(
                    (member.get("window") or {}).get(k) != window.get(k)
                    for k in ("years", "method", "samples", "actual_start", "end")
                )
            ):
                field["qualified"] = False
                failed.append(field["field"])
    return sorted(set(failed)), sorted(set(unknown) - set(failed))


def recompute_quant(record, snapshot):
    from .observation_models import explain_model, model_for_version
    from .qqqm_models import for_version
    from .score_reconstruction import replay

    version = record["model_version"]
    if record["symbol"] == "QQQM":
        model = for_version(version, strict=True)
        if model.VERSION != version:
            raise ValueError("unavailable historical QQQM implementation")
        value, factors = replay(snapshot, model, record["date"])
    else:
        model = model_for_version(version)
        if model.SYMBOL != record["symbol"]:
            raise ValueError("observation model subject mismatch")
        result = explain_model(model, snapshot, record["date"])
        value, factors = result["score"], result["factors"]

    def facts(items):
        return {m["id"]: m.get("subscore") for r in items for m in (r, *r.get("components", []))}

    expected, stored = facts(factors), facts(record["factors"])
    matches = set(expected) == set(stored) and all(
        _present(v) and _present(stored[k]) and math.isclose(v, stored[k], rel_tol=0, abs_tol=1e-8)
        for k, v in expected.items()
    )

    def consumed(items):
        return [
            (factor["id"], inp.get("series_id"), inp.get("observation_date"), inp.get("value"), inp.get("unit"))
            for factor in items
            for inp in factor.get("inputs", [])
        ]

    inputs_match = consumed(factors) == consumed(record["factors"])
    return {
        "inputs_match": inputs_match,
        "value": value,
        "score_matches": math.isclose(value, record["score"], rel_tol=0, abs_tol=1e-8),
        "factors_match": matches,
        "factors_sha256": digest(expected),
    }


def instant(value):
    if not value:
        return None
    t = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if t.utcoffset() is None:
        raise ValueError("timestamp lacks timezone")
    return t

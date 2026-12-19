"""Project a verified frozen observation into the evidence actually sent to the AI."""

from . import gold_ai_dollar
from .ai_observation_model import FRESHNESS_FIELDS, SOURCE_FIELDS, _blind_packet
from .factor_production_inputs import ai_fields
from .pipeline import digest

VERSION = "dashboard-ai-qualified-packet-v1"

# These describe the selected value's own measurement window.
WINDOW_FIELDS = {
    "ma60": ("samples", "window_start", "price_basis"),
    "ma250": ("samples", "window_start", "price_basis"),
    "rsi14": ("samples", "window_start", "coverage_start", "price_basis"),
    "drawdown_history": ("high_date", "coverage_start", "price_basis"),
    "drawdown_previous": ("peak_date", "trough_date", "recovery_date", "coverage_start", "price_basis"),
    gold_ai_dollar.FIELD: ("window_start",),
}


def build(snapshot, proof):
    if (
        proof.get("status") != "passed"
        or proof.get("missing_required")
        or proof.get("snapshot_sha256") != digest(snapshot)
    ):
        raise ValueError("模型输入缺少通过本次冻结核验的 L2 回执")
    source = _blind_packet(snapshot)
    selected = set(proof["used"])
    cards = {name.partition(".")[0] for name in selected}
    metrics = []
    for row in source["metrics"]:
        key = row["key"]
        if key not in cards:
            continue
        base = key if key == gold_ai_dollar.FIELD else key + ".value"
        keys: tuple[str, ...] = ("key", "label", "group", "subject", "date", *SOURCE_FIELDS)
        if base in selected:
            keys += (
                "value",
                "status",
                "published_at",
                "expected_quote_date",
                "publication_lag_sessions",
                *WINDOW_FIELDS.get(key, ()),
            )
        metric = {k: row[k] for k in keys if k in row}
        if base in selected and "freshness" in row:
            metric["freshness"] = {k: row["freshness"][k] for k in FRESHNESS_FIELDS if k in row["freshness"]}
        for slot in ("percentile", "other_window"):
            if slot in row and f"{key}.display_p{row[slot]['years']}" in selected:
                metric[slot] = row[slot]
        changes = {p: v for p, v in row.get("changes", {}).items() if f"{key}.change{p}" in selected}
        if changes:
            metric["changes"] = changes
        if f"{key}.trend60" in selected:
            metric.update(trend=row["trend"], trend_missing_dates=row["trend_missing_dates"])
        book = {k: v for k, v in row.get("book_basis", {}).items() if f"{key}.book:{k}" in selected}
        if book:
            metric["book_basis"] = book
        metrics.append(metric)

    # Quote was already projected field-by-field by require_ai; strip context specific to a missing change.
    quote = dict(source["quote"]) if "quote" in cards else {}
    for name, keys in (
        ("quote.close", ("close",)),
        ("quote.change1", ("change_percent",)),
        (
            "quote.previous_change_percent",
            ("previous_change_percent", "previous_change_date", "previous_change_source"),
        ),
    ):
        if name not in selected:
            for key in keys:
                quote.pop(key, None)
    packet = dict(source, metrics=metrics, quote=quote)
    expected = {f["field"]: f for f in ai_fields(source)}
    actual = ai_fields(packet)
    if (
        len(metrics) != len({m["key"] for m in metrics})
        or {f["field"] for f in actual} != selected
        or len(actual) != len(selected)
        or any(f["value"] != expected[f["field"]]["value"] for f in actual)
    ):
        raise ValueError("发送字段与本次准入清单不一致")
    return packet


def receipt(packet):
    return {"version": VERSION, "sha256": digest(packet), "packet": packet}


def verify(snapshot, proof, saved):
    packet = build(snapshot, proof)
    if not isinstance(saved, dict) or receipt(packet) != saved:
        raise ValueError("实际发送包与冻结资格回执不一致")
    return packet

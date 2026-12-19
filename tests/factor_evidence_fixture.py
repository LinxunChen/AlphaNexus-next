"""Synthetic immutable upstream records for formal research integration tests."""

import csv
import json

from investment_assistant.market_clock import session_close_at
from investment_assistant.score_promotion_research import reference


def make_native_sources(directory, study, rows):
    directory.mkdir(parents=True, exist_ok=True)

    def put(name, payload):
        path = directory / name
        path.write_text(json.dumps(payload))
        return reference(path)

    asset, market = study["asset"], study["market"]
    identity = {"subject": asset, "market": market}
    result = {}
    for kind, columns in (("adjusted_prices", ["open", "close"]), ("cash", ["cash_factor"])):
        data = directory / (kind + ".csv")
        with data.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, ["date", *columns], extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        result[kind] = put(
            kind + ".json",
            {
                **identity,
                "schema_version": "score-native-market-evidence-v1",
                "kind": kind,
                "source": "test",
                "source_version": "1",
                "currency": "USD" if market == "US" else "CNY",
                "data": reference(data),
                **({"price_basis": "split_dividend_adjusted"} if kind == "adjusted_prices" else {}),
            },
        )
    observations = []
    days = []
    for row in rows:
        score = row["score"]
        if score is None or score == "":
            continue
        day = row["date"]
        inputs = []
        for field in study["factor_inputs"]:
            key = f"{day}:{field['qualification_id']}"
            observations.append(
                {
                    "id": key,
                    **{k: field[k] for k in ("field", "source", "source_version")},
                    "observation_date": day,
                    "source_available_at": session_close_at(day, market).isoformat(),
                    "value": float(score),
                }
            )
            inputs.append(key)
        days.append({"date": day, "algorithm_score": float(score), "mapped_score": float(score), "inputs": inputs})
    origin = put(
        "observations.json",
        {
            "schema_version": "score-factor-observations-v1",
            "subject": asset,
            "observations": observations,
        },
    )
    result["point_in_time"] = put(
        "point-in-time.json",
        {
            "schema_version": "score-daily-factor-evidence-v1",
            **identity,
            **{k: study[k] for k in ("model_version", "model_definition_id", "algorithm_definition_id")},
            "days": days,
            "observations": origin,
        },
    )
    return result

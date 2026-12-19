"""Purpose-specific verification of the isolated 518850 Treasury qualifications."""

import sqlite3

from . import gold_treasury as rates
from .feature_timing import LOCAL, check_quant_timing, instant


def weekly_witness(db, rule, day, cutoff, cache, release):
    from .factor_catalog import DIMENSIONS
    from .factor_catalog_values import WitnessError, _verify_calculation

    expected = rates.rate_rule(rule["field"])
    if (
        not release
        or any(rule.get(k) != v for k, v in expected.items() if k != "availability_policy")
        or rule.get("receipt_series") != rates.FIELDS[0]
        or rule.get("receipt_source_version") != rates.treasury.VERSION
        or rule.get("lookback_cn_sessions") != (60 if rule["field"] == rates.FIELDS[1] else 0)
        or rule.get("cutoff_cn") != "19:30"
    ):
        raise WitnessError("failed", "accuracy", "黄金利率的用途、版本或观察窗口不符")
    formula = ("formula", release["id"], rates.VALIDATOR)
    if formula not in cache:
        cache[formula] = _verify_calculation(release, rates.VALIDATOR)
    limit = min(instant(cutoff), instant(day + "T19:30:00+08:00"))
    key = (rates.VALIDATOR, day, limit)
    if key not in cache:
        try:
            cache[key] = rates.read_rates(db, day, limit)
        except rates.MissingPeriod as exc:
            raise WitnessError("insufficient", "timeliness", str(exc)) from exc
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise WitnessError("failed", "reproducibility", "财政部原件或窗口复算未通过") from exc
    r = cache[key]
    value = r["level"] if rule["field"] == rates.FIELDS[0] else r["change_60cn"]
    return dict(
        status="passed",
        reason="按美国财政部当期原件与年表核对最新应到期次及两端原值",
        value=value,
        observation_date=r["latest"]["date"],
        collected_at=r["received_at"],
        published_at=r["visible_at"],
        evidence=r,
        calculation_sha256=cache[formula],
        dimensions=dict.fromkeys(DIMENSIONS, "passed"),
    )


def check_timing(fields, snapshot, rules, day, now):
    """Only the new source is subject to this rule. Do not reclassify historical v18 inputs."""
    required = set(rates.FIELDS)
    others = [f for f in fields if f["field"] not in required]
    errors, checks = check_quant_timing(others, snapshot, rules, day, now)
    try:
        frozen = snapshot["series"]
        used = [f for f in fields if f["field"] in required]
        if len(used) != 3 or {f["field"] for f in used} != required:
            raise ValueError("黄金三个必需输入未配齐")
        # Always re-read the original captured version through the same selector.
        selected = rates.source_fields(snapshot["gold_primary"], day, now)
        grants = {(r["field"], r["source"], r["source_version"]): r for r in rules}
        for field in used:
            name = field["field"]
            actual = selected[name]
            q = grants[name, actual["source"], actual["source_version"]]
            if (
                actual != frozen[name]
                or q["use"] != "量化评分"
                or q["asset"] != "518850"
                or any(
                    field.get(k) != actual[k]
                    for k in ("value", "source", "source_version", "observation_date", "collected_at")
                )
            ):
                raise ValueError("冻结期次、实收值或资格不一致")
            if name != rates.FIELDS[2] and (
                q["key"] != rates.rate_rule(name)["key"]
                or any(
                    q["availability_policy"].get(k) != v
                    for k, v in rates.rate_rule(name)["availability_policy"].items()
                )
            ):
                raise ValueError("来源不符")
            evidence = actual["evidence"]
            limit = instant(now).astimezone(LOCAL)
            if name == rates.FIELDS[2]:
                limit = limit.replace(hour=15, minute=0, second=0, microsecond=0)
            checks.append(
                dict(
                    qualification_id=q["key"],
                    field=name,
                    endpoint=day,
                    revision=evidence.get("revision") or evidence["receipt_id"],
                    value=actual["value"],
                    observation_date=actual["observation_date"],
                    received_at=actual["collected_at"],
                    visible_at=evidence.get("visible_at", actual["collected_at"]),
                    cutoff=limit.isoformat(),
                    previous_date=evidence["lookback"]["date"] if name != rates.FIELDS[0] else None,
                    window=q["availability_policy"]["window"],
                    policy_version=q["availability_policy"]["version"],
                    age=0,
                )
            )
    except (ValueError, TypeError, KeyError, IndexError, OSError, RuntimeError, sqlite3.Error):
        errors.extend(rates.FIELDS)
    return errors, checks


def admit_field(binding, item):
    """Reconstruct all three frozen series before approving one source identity."""
    from .source_admission import SourceAdmissionError, _hash, implementation_hash

    name = binding.rsplit("/", 1)[-1]
    try:
        if (
            name not in rates.FIELDS
            or item != rates.source_fields(item["primary"], item["target"], item["decision_at"])[name]
        ):
            raise ValueError("冻结原件不一致")
    except (ValueError, TypeError, KeyError, IndexError, OSError, RuntimeError, sqlite3.Error) as exc:
        raise SourceAdmissionError("黄金宏观冻结原件、采用值或期次核验不通过") from exc
    return dict(
        version=rates.VALIDATOR,
        binding=binding,
        semantic_id=item["source_version"],
        contract_sha256=_hash([name, item["source_version"], implementation_hash("gold_treasury.py:source_fields")]),
        payload_sha256=_hash(item),
    )


def freeze(db, day, at):
    """Build the three macro inputs together. The scoring route remains a separate decision."""
    when = instant(at)
    selected = rates.source_fields(db, day, when)
    return dict(
        gold_primary=selected[rates.FIELDS[0]]["primary"],
        series=selected,
        collected_at=when.isoformat(),
        requested_target=day,
    )

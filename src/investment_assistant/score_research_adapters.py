"""Input adapters only: asset identity never changes evaluation rules."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs, load_inputs
from .score_evaluation import ROOT, validate_inputs


@dataclass
class Case:
    inputs: ResearchInputs
    frame: pd.DataFrame
    universe: list[str]
    aliases: dict
    sample_identity: str
    monthly_frame: pd.DataFrame | None = None


def resolved(path: str, root: Path = ROOT) -> Path:
    value = Path(path)
    return (root / value).resolve() if not value.is_absolute() else value.resolve()


def input_files(profile: dict) -> list[Path]:
    adapter = profile.get("input_adapter")
    source = resolved(profile.get("source", "."))
    if adapter == "nasdaq-frozen":
        return [source / "manifest.json", *sorted((source / "frozen").glob("*"))]
    if adapter == "dividend-frozen":
        return [p for p in sorted(source.rglob("*")) if p.is_file()]
    if adapter == "portable":
        manifest = json.loads((source / "bundle.json").read_text())
        files = [source / "bundle.json"]
        for row in manifest["cases"].values():
            for key in ("inputs", "features"):
                p = (source / row[key]).resolve()
                if not p.is_relative_to(source):
                    raise ValueError("bundle file escapes source")
                files.append(p)
        return files
    raise ValueError("input_adapter required: portable, nasdaq-frozen or dividend-frozen")


def validate_profile(profile: dict) -> None:
    required = (
        "asset",
        "product_asset",
        "market",
        "currency",
        "cash",
        "costs",
        "source",
        "input_adapter",
        "factor_contracts",
        "maximum_factors",
        "sample_policy",
        "historical_pit",
    )
    missing = [key for key in required if profile.get(key) is None or profile.get(key) == ""]
    if missing:
        raise ValueError("missing asset configuration: " + ", ".join(missing))
    if not isinstance(profile["maximum_factors"], int) or profile["maximum_factors"] < 1:
        raise ValueError("maximum_factors must be an explicit positive startup bound")
    if profile["costs"] != [0, 0.0005, 0.001]:
        raise ValueError("cost scenarios must inherit the common standard")
    if not profile["cash"] or not profile["factor_contracts"]:
        raise ValueError("cash contract and factor contracts required")
    for key, factor in profile["factor_contracts"].items():
        for field in ("subject", "unit", "definition", "availability", "daily_update"):
            if not factor.get(field):
                raise ValueError(f"factor {key} missing {field}")
    policy = profile["sample_policy"]
    if not policy.get("native_subject"):
        raise ValueError("native sample identity required")
    proxy = policy.get("proxy")
    if proxy:
        if not proxy.get("authorization") or not proxy.get("subjects"):
            raise ValueError("proxy subjects and existing user authorization required")
        start, end, native = map(pd.Timestamp, (proxy["start_including_warmup"], proxy["end"], policy["native_start"]))
        cap = proxy["maximum_months_including_warmup"]
        if (
            not isinstance(cap, int)
            or cap < 1
            or end < start
            or end >= native
            or start < native - pd.DateOffset(months=cap)
        ):
            raise ValueError("proxy exceeds approved pre-native history including warmup")
    if not policy.get("registered_cases"):
        raise ValueError("explicit sample cases required; no inherited asset dates")


def load_cases(profile: dict) -> dict[str, Case]:
    validate_profile(profile)
    source = resolved(profile["source"])
    adapter = profile["input_adapter"]
    if adapter == "nasdaq-frozen":
        from .research import verify_bundle

        verify_bundle(source)
        frozen = source / "frozen"
        inputs = load_inputs(frozen / "inputs.npz")
        # The frozen bundle includes one post-study observation signal; it is not
        # a tradable month in this experiment. Preserve the bundle itself.
        inputs.decision_dates = inputs.decision_dates[: len(inputs.execution_indices)]
        inputs.stages = tuple(tuple(v) for v in profile["stages"])
        frame = pd.read_csv(frozen / "daily-atoms.csv.gz", index_col="date", float_precision="round_trip")
        protocol = json.loads((frozen / "neighbor-protocol.json").read_text())
        names = json.loads((frozen / "atom-names.json").read_text())
        with np.load(frozen / "atoms.npz", allow_pickle=False) as saved:
            monthly_frame = pd.DataFrame(
                {key: saved["a" + str(i)].copy() for i, key in enumerate(names)},
                index=list(map(str, inputs.decision_dates)),
            )
        data = {
            "QQQ_native": Case(
                inputs, frame, protocol["neighbor_universe"], protocol["atom_aliases"], "QQQ", monthly_frame
            )
        }
    elif adapter == "dividend-frozen":
        from .dividend_optimization import read_frozen

        _, legacy = read_frozen(source)
        proxy = profile["sample_policy"].get("proxy")
        prices = pd.read_csv(source / "stitched-prices.csv.gz", usecols=["date", "price_subject"])
        native_start = profile["sample_policy"]["native_start"]
        if not prices.loc[prices.date >= native_start, "price_subject"].astype(str).eq(profile["asset"]).all():
            raise ValueError("post-listing proxy substitution")
        old = prices.loc[prices.date < native_start]
        if len(old) and (
            not proxy
            or old.date.min() < proxy["start_including_warmup"]
            or old.date.max() > proxy["end"]
            or not old.price_subject.astype(str).isin(proxy["subjects"]).all()
        ):
            raise ValueError("actual proxy data exceeds profile authorization")
        data = {key: Case(inputs, frame, list(frame), {}, key) for key, (inputs, frame) in legacy.items()}
    else:
        manifest = json.loads((source / "bundle.json").read_text())
        if (manifest["asset"], manifest["market"], manifest["currency"]) != (
            profile["asset"],
            profile["market"],
            profile["currency"],
        ):
            raise ValueError("bundle subject/currency/calendar mismatch")
        if manifest["sample_policy"] != profile["sample_policy"]:
            raise ValueError("bundle provenance differs from approved sample policy")
        data = {}
        for key, row in manifest["cases"].items():
            inputs = load_inputs(source / row["inputs"])
            inputs.market = profile["market"]
            inputs.stages = tuple(tuple(s) for s in row["stages"])
            frame = pd.read_csv(source / row["features"], index_col="date", float_precision="round_trip")
            data[key] = Case(inputs, frame, row["universe"], row.get("aliases", {}), row["sample_identity"])
    if set(data) != set(profile["sample_policy"]["registered_cases"]):
        raise ValueError("registered sample cases differ from input bundle")
    for case in data.values():
        if case.inputs.market != profile["market"]:
            raise ValueError("input calendar differs from asset profile")
        validate_inputs(case.inputs)
        if len(case.inputs.decision_dates) != len(case.inputs.execution_indices):
            raise ValueError("signal count must match executable monthly blocks")
        frame = case.frame
        frame.index = pd.DatetimeIndex(frame.index).strftime("%Y-%m-%d")
        if frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
            raise ValueError("feature dates duplicated or unsorted")
        if frame.index[0] > str(case.inputs.decision_dates[0]) or frame.index[-1] < str(case.inputs.dates[-1]):
            raise ValueError("features must cover the registered daily signal interval")
        if not set(case.inputs.decision_dates) <= set(frame.index):
            raise ValueError("monthly signal inputs missing")
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", key) for key in data):
        raise ValueError("invalid case identifier")
    return data

"""Strict legacy SEC instance facts for Berkshire's period-end book value."""

import hashlib
import io
import math
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import cast

X = "http://www.xbrl.org/2003/instance"
D = "http://xbrl.org/2006/xbrldi"
ISO = "http://www.xbrl.org/2003/iso4217"


def berkshire_instance(raw: bytes, filing: dict, version: str) -> dict:
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("SEC instance declarations are not supported")
    namespaces: dict[str, str] = {}
    try:
        for _, binding in ET.iterparse(io.BytesIO(raw), events=["start-ns"]):
            prefix, uri = cast(tuple[str, str], binding)
            if prefix in namespaces and namespaces[prefix] != uri:
                raise ValueError("SEC instance namespace rebinding")
            namespaces[prefix] = uri
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise ValueError("invalid SEC instance XML") from None
    if root.tag != f"{{{X}}}xbrl":
        raise ValueError("SEC instance root identity mismatch")

    def qname(value):
        prefix, local = value.split(":", 1) if ":" in value else ("", value)
        return namespaces.get(prefix), local

    contexts = {r.get("id"): r for r in root.findall(f"{{{X}}}context")}
    units = {r.get("id"): r for r in root.findall(f"{{{X}}}unit")}
    values: dict[str, float] = {}
    for fact in root:
        namespace, _, name = fact.tag[1:].partition("}")
        if not re.fullmatch(r"https?://fasb.org/us-gaap/\d{4}(?:-\d{2}-\d{2})?", namespace):
            continue
        if name not in {"StockholdersEquity", "CommonStockSharesOutstanding"}:
            continue
        context, unit = contexts.get(fact.get("contextRef")), units.get(fact.get("unitRef"))
        if context is None or unit is None:
            continue
        instant = context.find(f"{{{X}}}period/{{{X}}}instant")
        identifier = context.find(f"{{{X}}}entity/{{{X}}}identifier")
        if instant is None or instant.text != filing["report_date"] or identifier is None or (identifier.text or "").lstrip("0") != "1067983":
            continue
        if instant.text > filing["filed"]:
            raise ValueError("SEC instance fact after filing")
        members = context.findall(f".//{{{D}}}explicitMember")
        if context.findall(f".//{{{D}}}typedMember"):
            continue
        measures = unit.findall(f"{{{X}}}measure")
        if len(unit) != 1 or len(measures) != 1:
            continue
        measure = qname(measures[0].text or "")
        key = None
        if name == "StockholdersEquity" and not members and measure == (ISO, "USD"):
            key = "parent_equity_usd"
        elif name == "CommonStockSharesOutstanding" and len(members) == 1 and measure == (X, "shares"):
            member = members[0]
            if qname(member.get("dimension", "")) != (namespace, "StatementClassOfStockAxis"):
                continue
            key = {(namespace, "CommonClassAMember"): "class_a_shares",
                   (namespace, "CommonClassBMember"): "class_b_shares"}.get(qname(member.text or ""))
        if key is None:
            continue
        text = (fact.text or "").strip()
        if fact.get("{http://www.w3.org/2001/XMLSchema-instance}nil") in {"true", "1"} or not re.fullmatch(r"\d+(?:\.\d+)?", text):
            raise ValueError("invalid SEC instance number")
        value = float(text)
        if not math.isfinite(value) or value <= 0:
            raise ValueError("invalid SEC instance value")
        if key in values and values[key] != value:
            raise ValueError("conflicting SEC instance facts")
        values[key] = value
    if set(values) != {"parent_equity_usd", "class_a_shares", "class_b_shares"}:
        raise ValueError("SEC instance lacks period-end parent equity or class shares")
    equivalent = values["class_a_shares"] * 1500 + values["class_b_shares"]
    return {**filing, **values, "parser_version": version, "share_date": filing["report_date"],
            "class_a_to_b": 1500, "equivalent_b_shares": equivalent,
            "book_value_per_b_share": values["parent_equity_usd"] / equivalent,
            "effective_date": (date.fromisoformat(filing["filed"]) + timedelta(days=1)).isoformat(),
            "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "calculation": "母公司股东权益 / (A股数量×1500+B股数量)；独立XBRL同一期末、明确类股与单位。"}

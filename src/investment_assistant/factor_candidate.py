"""Bind a formal scoring candidate to published, use-specific L2 qualifications."""

import json
import math

from .factor_catalog import eligible_fields, fingerprint, load_catalog
from .storage import connection


def input_difference(declared, actual):
    def identity(field):
        return field["field"], field.get("source"), field.get("source_version")

    required = {identity(f) for f in declared if f["role"] == "required"}
    optional = {identity(f) for f in declared if f["role"] == "optional"}
    used = {identity(f) for f in actual}
    return tuple(sorted(group, key=repr) for group in (required - used, optional - used, used - required - optional))


def check_fields(asset, use, fields, as_of, model=None):
    """Used at formal pre-registration and again against the actual release sample."""
    catalog = load_catalog(as_of)
    admitted = {q["key"]: q for q in eligible_fields(as_of, asset, use)}
    if not fields or not catalog["version"]:
        raise ValueError("正式评分候选缺少输入清单或当时的 L2 目录")
    displayed = {
        (v.get("qualification_id"), v["field"], v.get("version"), v.get("uses"))
        for item in catalog["levels"]["L2"] if asset in item["assets"] for v in item["variants"]
    }
    identities, grants = set(), []
    for f in fields:
        name = f["field"]
        q = admitted.get(f.get("qualification_id"))
        identity = (name, f.get("source"), f.get("source_version"))
        if identity in identities or f.get("role") not in ("required", "optional"):
            raise ValueError("评分候选重复登记同一来源字段或缺少必需、选配标记")
        if not q or any(f.get(k) != q.get(k) for k in ("field", "source", "source_version")):
            raise ValueError(f"{asset} {use} 输入未获此版本 L2 资格：{name}")
        if (q["key"], name, q["source_version"], use) not in displayed:
            raise ValueError(f"{asset} {use} 已有资格但同版 L2 展示目录漏登：{name}")
        if model and q["source"] == "模型计算" and (
            q["source_version"] != model["model_version"]
            or q.get("definition_id") not in (None, model["model_definition_id"])
        ):
            raise ValueError(f"{asset} 计算特征的 L2 资格属于另一模型版本或定义：{name}")
        identities.add(identity)
        grants.append(
            dict(
                field=name,
                source=q["source"],
                source_version=q["source_version"],
                qualification_id=q["key"],
                role=f["role"],
                rule_sha256=fingerprint(q),
            )
        )
    selected = {g["qualification_id"]: g for g in grants}
    for key, grant in selected.items():
        prerequisite = admitted[key].get("requires_qualification")
        if prerequisite and (prerequisite not in selected or grant["role"] != "optional"):
            raise ValueError("该选配资格须与获准的原值共同登记：" + grant["field"])
        partner = admitted[key].get("paired_qualification")
        if partner and (
            partner not in selected or grant["role"] != "required" or selected[partner]["role"] != "required"
        ):
            raise ValueError("该评分用途要求配对字段均以必需项登记：" + grant["field"])
    return dict(version=catalog["version"], asset=asset, use=use, fields=grants)


def release_evidence(identity, package, isolated, as_of, *, database=None):
    """Compare signed-off inputs in a new work order with the frozen preview. Never opens a writer."""
    if not load_catalog(as_of)["version"]:
        return None
    from .factor_production_inputs import quant_fields
    from .x0599_runtime import model_path

    asset, day = identity["asset"], identity["target"]
    fields = package.get("factor_inputs") or []
    receipt = check_fields(asset, "量化评分", fields, as_of, identity)
    if database is None:
        database = isolated if asset == "QQQM" else model_path(isolated, asset)
    with connection(database, readonly=True) as conn:
        rows = conn.execute(
            """SELECT r.payload result,s.payload snapshot
                FROM score_records r JOIN score_snapshots s ON r.snapshot_id=s.id
                WHERE r.symbol=? AND r.date=? AND r.model_version=? AND r.record_kind='original'""",
            (asset, day, identity["model_version"]),
        ).fetchall()
    if len(rows) != 1:
        raise ValueError("候选需要同版同日唯一的隔离原分和冻结输入")
    result, snapshot = (json.loads(rows[0][key]) for key in ("result", "snapshot"))
    if (result.get("model_definition_id"), result.get("model_version"), result.get("symbol"), result.get("date")) != (
        identity["model_definition_id"],
        identity["model_version"],
        asset,
        day,
    ):
        raise ValueError("候选冻结原分与登记的模型身份不同")
    actual = quant_fields(result, snapshot)
    if not actual:
        raise ValueError("候选冻结原分缺少实际输入")
    for f in actual:
        if (
            type(f.get("value")) not in (float, int)
            or not math.isfinite(f["value"])
            or f.get("observation_date") is None
            or f["observation_date"] > day
        ):
            raise ValueError("隔离候选用了缺值或事后观察的字段：" + f["field"])

    missing, omitted, extra = input_difference(fields, actual)
    if missing or extra:
        raise ValueError("冻结原分实取字段与登记的 L2 清单不符")
    return dict(
        **receipt,
        preview_record_sha256=fingerprint(result),
        snapshot_sha256=fingerprint(snapshot),
        omitted_optional=sorted(f[0] for f in omitted),
    )


def main():
    import argparse
    from datetime import datetime
    from pathlib import Path

    parser = argparse.ArgumentParser(description="正式候选逐字段核对 L2 用途资格")
    parser.add_argument("--asset", required=True)
    parser.add_argument("--use", choices=["量化评分", "AI评分"], required=True)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    parser.add_argument("--package", type=Path, required=True)
    args = parser.parse_args()
    package = json.loads(args.package.read_bytes())
    receipt = check_fields(args.asset, args.use, package.get("factor_inputs"), args.as_of,
                           package if "model_definition_id" in package else None)
    print(json.dumps(receipt, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

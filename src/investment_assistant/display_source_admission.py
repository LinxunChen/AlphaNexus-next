"""Verify publication originals for dashboard-only sources at each write boundary."""

import json

from . import source_admission as common

TREASURY = "dashboard/DFII10/treasury"
CFETS = "dashboard/CFETS_USDCNY_1630"
TIINGO_FX = "dashboard/TIINGO_USDCNY_DAILY"


def _admit_treasury(payload):
    policy, fingerprint = common.load_contract()
    try:
        rule = policy["display_variants"][TREASURY]
        if rule["status"] != "existing_primary":
            raise common.SourceAdmissionError(f"{TREASURY}: 来源未准入")
        expected = rule["expected"]
        required = common._required_fields("dashboard/DFII10") | {"source", "source_version", "source_url"}
        if (not isinstance(rule["semantic_id"], str) or not rule["semantic_id"]
                or not isinstance(expected, dict) or not required <= expected.keys()
                or expected["source"] != "us-treasury"
                or any(not isinstance(value, str) or not value for value in expected.values())
                or not isinstance(rule["implementation"], dict) or not rule["implementation"]):
            raise ValueError("incomplete display source rule")
        actual = {ref: common.implementation_hash(ref) for ref in rule["implementation"]}
        transport = (payload.get("treasury_receipt") or {}).get("manifest_transport")
        review = None
        if actual != rule["implementation"] or transport is not None:
            review = json.loads(common.CONTRACT_PATH.with_name("treasury-manifest-transport.json").read_bytes(),
                                object_pairs_hook=common._unique)
            if "transport_review_sha256" in rule:
                reviewed = actual == rule["implementation"] and common._hash(review) == rule["transport_review_sha256"]
            else:
                reviewed = (review["previous_rule_sha256"] == common._hash(rule)
                            and review["reviewed_rule_sha256"] == common._hash({**rule, "implementation": actual}))
            if review["binding"] != TREASURY or not reviewed:
                raise common.SourceAdmissionError(f"{TREASURY}: 来源计算实现变化，需重新核验")
            if transport is not None and (transport.get("version") != review["version"]
                    or type(transport.get("bytes")) is not int or not 0 < transport["bytes"] <= 64 * 1024**2
                    or len(bytes.fromhex(transport["sha256"])) != 32):
                raise common.SourceAdmissionError(f"{TREASURY}: 发布清单的传输记录无效")
        for key, value in expected.items():
            if payload.get(key) != value:
                raise common.SourceAdmissionError(f"{TREASURY}: 来源语义不符 ({key})")
    except common.SourceAdmissionError:
        raise
    except (KeyError, TypeError, ValueError, OSError, SyntaxError, StopIteration, AttributeError) as exc:
        raise common.SourceAdmissionError(f"{TREASURY}: 展示来源合同或实现证据无效") from exc
    from .fred_api import capture_proof
    try:
        if capture_proof(payload) is not None:
            raise ValueError("Treasury payload carries a FRED primary receipt")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise common.SourceAdmissionError(f"{TREASURY}: 夹带了不匹配的 FRED 接口证据") from exc
    return {**({"transport_review_sha256": common._hash(review)} if transport is not None else {}),
            "version": policy["version"], "binding": TREASURY, "contract_sha256": fingerprint,
            "semantic_id": rule["semantic_id"], "payload_sha256": common._hash(payload)}


def admit(binding, payload):
    if not binding.startswith("dashboard/"):
        raise common.SourceAdmissionError("展示来源准入只接受仪表盘数据")
    if binding == TREASURY or (binding == "dashboard/DFII10" and payload.get("source") == "us-treasury"):
        from .treasury_real_yield import verify
        proof = _admit_treasury(payload)
    else:
        proof = common.admit(binding, payload)
        if binding == TIINGO_FX:
            from .tiingo_fx import verify
        elif binding == CFETS:
            from .cfets_usdcny import verify
        else:
            return proof
    try:
        proof["publication_proof"] = verify(payload)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        raise common.SourceAdmissionError(f"{proof['binding']}: 官方发布原件与采用值不一致") from exc
    return proof


def recheck(proof, payload):
    current = admit(proof["binding"], payload)
    if current != proof:
        raise common.SourceAdmissionError("来源合同或输入在核验后变化；拒绝提交")
    return current

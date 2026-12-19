"""Exact source/method admission, shared by publishers and live consumers.

This is a trusted local policy, not a provider-supplied approval. Candidates
remain outside the live bindings. Availability/quality checks are additional.
"""
import ast
import hashlib
import json
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from .asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "config/source-admission.json"
SOURCE_ROOT = Path(__file__).resolve().parent


class SourceAdmissionError(ValueError):
    pass


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SourceAdmissionError("来源合同存在重复键")
        result[key] = value
    return result


def required_bindings():
    return ({"price/QQQ/tiingo","price/QQQM/tiingo","tracking/QQQM/tiingo","model-price/BRK-B/tiingo","dashboard/price:BRK-B/tiingo"}
            | {"dashboard/" + key for key in DATASETS}
            | {"price/QQQ", "price/QQQM", "model-price/563020", "model-price/518850", "model-price/BRK-B", "model/BRK-B/financials", "model/BRK-B/cash", "tracking/QQQM", "cash/DFF"}
            | {"model/QQQM/" + key for key in ("DGS1MO", "DGS2", "DGS5", "T10YIE", "pe_ratio", "pb_ratio", "pe_percentile_5y")}
            | {"model/563020/" + key for key in ("dy", "cn10y", "cn1y", "cash")}
            | {"model/518850/cash", "opening/563020/futu", "opening/518850/futu", "opening/518850/tencent"}
            | {"model-price/159361", "opening/159361/futu"}
            | {"model/159361/" + key for key in ("a500_total", "a500_price", "market800_pe", "market800_pb", "cash")}
            | {"model-price/159209", "opening/159209/futu", "model/159209/session-tushare", "model/159209/session-tencent"}
            | {"opening/" + symbol + "/tencent" for symbol in ("563020", "159361", "159209")}
            | {"model/159209/" + key for key in ("index_total", "ppi", "cd1y", "cn1y", "cash")})


OPEN_SOURCES = {'futu+Tushare fund_div': 'futu', **{
    'https://qt.gtimg.cn/q=' + code + '+Tushare fund_div': 'tencent'
    for code in ('sh563020', 'sz159361', 'sz159209', 'sh518850')}}


@lru_cache(maxsize=128)
def _definition_hash(raw, qualified):
    tree: ast.Module | ast.ClassDef | ast.FunctionDef = ast.parse(raw)
    for part in qualified.split('.'):
        tree = next(n for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name == part)
    # Formatting/comments do not change method identity; executable AST does.
    return hashlib.sha256(ast.dump(tree, include_attributes=False).encode()).hexdigest()


def implementation_hash(reference):
    filename, qualified = reference.split(':', 1)
    path = SOURCE_ROOT / filename
    if path.parent != SOURCE_ROOT or path.suffix != '.py':
        raise SourceAdmissionError('来源实现引用越界')
    return _definition_hash(path.read_bytes(), qualified)


def _required_fields(binding):
    if binding.startswith('dashboard/'):
        contract = DATASETS[binding.removesuffix("/tiingo").split('/', 1)[1]]
        fields = {'kind', 'subject', 'unit', 'market', 'calendar'} | ({'symbol', 'currency'} if contract['kind'] == 'price' else set())
        return fields | ({'source_metric'} if binding.split('/', 1)[1] in LIXINGER_INDEX_FIELDS else set())
    if binding.startswith('opening/'):
        return {'symbol', 'unit', 'market'}
    if binding.startswith('price/'):
        return {'symbol', 'market', 'currency', 'unit'}
    if binding.startswith('model-price/'):
        return {'symbol', 'market'}
    if binding.startswith('tracking/'):
        return {'symbol'}
    return {'object', 'unit'}


def load_contract():
    try:
        raw = CONTRACT_PATH.read_bytes()
        value = json.loads(raw, object_pairs_hook=_unique)
        if value["version"] != "source-admission-v1" or set(value["bindings"]) != required_bindings():
            raise ValueError("coverage/version")
        for binding, rule in value["bindings"].items():
            expected = rule["expected"]
            if (rule["status"] not in {"existing_primary", "shadow", "revoked"}
                    or not isinstance(rule["semantic_id"], str) or not rule["semantic_id"]
                    or not isinstance(expected, dict) or not {"source", "source_version"} <= expected.keys()
                    or not _required_fields(binding) <= expected.keys()
                    or not isinstance(rule.get('implementation'), dict) or not rule['implementation']
                    or any(not isinstance(v, str) or len(v) != 64 for v in rule['implementation'].values())
                    or any(not isinstance(v, str) or not v for v in expected.values())):
                raise ValueError("rule")
        return value, hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise SourceAdmissionError("来源准入合同不可用或覆盖不完整；拒绝正式采用") from exc


def model_contract_fingerprint(symbol):
    """Bind all live input/opening policies for this asset, independent of others."""
    policy, _ = load_contract()
    bindings = {key: value for key, value in policy['bindings'].items()
                if key in {'model-price/' + symbol, 'model-price/' + symbol + '/tiingo'} or key.startswith(('model/' + symbol + '/', 'opening/' + symbol + '/'))}
    if 'model-price/' + symbol not in bindings:
        raise SourceAdmissionError('模型来源合同覆盖不完整')
    return _hash({'version': policy['version'], 'bindings': bindings})


def review_contract_matches(review, symbol):
    if 'source_contract_scope_sha256' in review:
        return review['source_contract_scope_sha256'] == model_contract_fingerprint(symbol)
    return review.get('source_contract_sha256') == load_contract()[1]


def admit(binding, payload):
    if binding in {"model/518850/DFII10", "model/518850/DFII10_chg60", "model/518850/ECB_FIXED6_CHANGE"}:
        if payload.get("selector") == "gold_treasury_latest_v1":
            from .gold_treasury_qualification import admit_field
        else:
            from .gold_v18_sources import admit_field
        return admit_field(binding, payload)
    policy, fingerprint = load_contract()
    if payload.get("source") == "tiingo" and binding + "/tiingo" in policy["bindings"]:
        binding += "/tiingo"
    rule = policy["bindings"].get(binding)
    if not rule or rule["status"] != "existing_primary":
        raise SourceAdmissionError(f"{binding}: 来源未准入；候选或撤销来源不可正式采用")
    try:
        for reference, expected_hash in rule['implementation'].items():
            if implementation_hash(reference) != expected_hash:
                raise SourceAdmissionError(f'{binding}: 来源计算实现变化，需重新核验 ({reference})')
    except SourceAdmissionError:
        raise
    except (OSError, ValueError, SyntaxError, StopIteration, AttributeError) as exc:
        raise SourceAdmissionError(f'{binding}: 来源实现证据无效，拒绝采用') from exc
    for key, expected in rule["expected"].items():
        if payload.get(key) != expected:
            raise SourceAdmissionError(f"{binding}: 来源语义不符 ({key})")
    result = {"version": policy["version"], "binding": binding, "contract_sha256": fingerprint,
              "semantic_id": rule["semantic_id"], "payload_sha256": _hash(payload)}
    if binding.endswith('/tiingo'):
        from .tiingo_prices import verify
        try:
            if binding.startswith("dashboard/"):
                from .web_read_cache import verified_daily_prices
                result["prices_sha256"] = verified_daily_prices(payload, result["payload_sha256"], verify)
            else:
                result["prices_sha256"] = verify(payload)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
            raise SourceAdmissionError('Tiingo原始日线与实际采用值核验失败') from exc
    if binding in {'model/159209/session-tushare', 'model/159209/session-tencent'}:
        from .dividend_session import verify_session
        try:
            verify_session(payload, payload['target'], datetime.now(UTC))
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise SourceAdmissionError('159209 交易日成交原始回执未通过核验') from exc
    if binding == 'model/159209/index_total':
        from .dividend_index import DividendIndex
        try:
            result['index_delivery'] = DividendIndex.verifier(payload)
        except (KeyError, OSError, ValueError, TypeError, RuntimeError) as exc:
            raise SourceAdmissionError('全收益指数双源回执未通过核验') from exc
    from .fred_api import capture_proof
    try:
        interface_proof = capture_proof(payload)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SourceAdmissionError(f'{binding}: FRED接口证据失效；拒绝采用') from exc
    if interface_proof is not None:
        result['interface_qualification_sha256'] = interface_proof
    return result


def recheck(proof, payload):
    current = admit(proof["binding"], payload)
    if current != proof:
        raise SourceAdmissionError("来源合同或输入在核验后变化；拒绝提交")
    return current


def admit_model(snapshot, *, publication=None, retained_preflight=False):
    symbol = snapshot["symbol"]
    price = publication if publication is not None else snapshot
    if symbol == "QQQM" and publication is None:
        price = {**snapshot.get('price_identity', {}), 'source': snapshot.get('price_source'),
                 'source_version': snapshot.get('price_source_version'), 'rows': snapshot.get('prices'), **({'price_receipt':snapshot['price_receipt']} if snapshot.get('price_source') == 'tiingo' and 'price_receipt' in snapshot else {})}
    if symbol == '159209' and snapshot.get('input_scope') == 'score_only':
        receipt = snapshot.get('session_receipt') or {}
        source = {'tushare/fund_daily': 'tushare', 'tencent/spot': 'tencent'}.get(receipt.get('source') or '')
        if (not source or receipt.get('target') != snapshot.get('requested_target') or publication is not None
                or set(snapshot.get('series', {})) != {'index_total', 'ppi', 'cd1y', 'cn1y'}):
            raise SourceAdmissionError('159209 交易日或必需评分输入缺失')
        proofs = [(admit('model/159209/session-' + source, receipt), receipt)]
    else:
        proofs = [(admit(("price/" if symbol == "QQQM" else "model-price/") + symbol, price), price)]
    for key, value in snapshot["series"].items():
        binding = "model/" + symbol + "/" + key
        if retained_preflight and binding == 'model/159209/index_total':
            legacy = load_contract()[0]['bindings'][binding].get('retained_preflight', {})
            if (legacy.get('snapshot_sha256') == _hash(snapshot)
                    and legacy.get('payload_sha256') == _hash(value)
                    and value.get('source_version') == legacy.get('source_version')):
                # This record is usable only for reproducing the frozen release preflight.
                # Live writers recheck through admit() and require the new source evidence.
                proofs.append((dict(binding=binding, retained_preflight=True, **legacy), value))
                continue
        proofs.append((admit(binding, value), value))
    return proofs


def recheck_all(proofs):
    if not proofs:
        raise SourceAdmissionError("缺少来源准入证据")
    for proof, payload in proofs:
        recheck(proof, payload)


def admit_tracking(snapshot):
    symbol = snapshot["symbol"]
    if symbol == "QQQM":
        proofs = [(admit("tracking/QQQM", snapshot), snapshot),
                  (admit("cash/DFF", snapshot["dff"]), snapshot["dff"])]
    else:
        proofs = [(admit("model-price/" + symbol, snapshot), snapshot),
                  (admit("model/" + symbol + "/cash", snapshot["dff"]), snapshot["dff"])]
        if symbol in {'563020','518850','159361','159209'} and (snapshot.get('opening_receipt') or any(row.get('close') is None for row in snapshot.get('rows', []))):
            receipt = snapshot.get('opening_receipt', {})
            method = OPEN_SOURCES.get(receipt.get('source'), 'unknown')
            proofs.append((admit(f'opening/{symbol}/{method}', receipt), receipt))
    return proofs

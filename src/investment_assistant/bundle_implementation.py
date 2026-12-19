"""Explicit compatibility receipts alongside immutable frozen model bundles."""
import ast
import hashlib
import json
import re
from pathlib import Path

RESEARCH_ONLY = {'src/investment_assistant/fixed_score_warp.py': frozenset({'parameters'})}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def calculation_sha(path, name):
    """Ignore only reviewed research function bodies; retain all live code/globals.

    Function signatures remain bound. Decorators are forbidden for excluded
    functions because they could execute/inspect their bodies during import.
    """
    ignored = RESEARCH_ONLY[name]
    tree = ast.parse(Path(path).read_text())
    found = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in ignored:
            if node.decorator_list:
                raise ValueError('research-only compatibility excludes decorated functions')
            node.body = [ast.Pass()]
            found.add(node.name)
    if found != ignored:
        raise ValueError('research-only function boundary changed')
    return hashlib.sha256(ast.dump(tree, include_attributes=False).encode()).hexdigest()


def _code_matches(code, scopes, root):
    if not set(scopes) <= set(code) & set(RESEARCH_ONLY):
        return False
    return all(sha(root / name) == expected or name in scopes and
               calculation_sha(root / name, name) == scopes[name] for name, expected in code.items())


def review_directory(bundle):
    bundle = Path(bundle).resolve()
    return bundle.parent / 'implementation-reviews' / bundle.name


def _proof_location_allowed(path, root, bundle):
    if path.is_relative_to(root):
        return True
    # The isolated service mounts its registered models and their retained
    # evidence from the same data store. Code is always checked under root.
    models = (root / 'data/model-bundles').resolve()
    archive = models.parent / 'local-artifacts'
    return (models.name == 'model-bundles' and bundle.parent == models
            and path.is_relative_to(archive) and archive.resolve() == archive)


def verify(bundle, manifest, definition_id, *, root):
    """A receipt replaces only code fingerprints, never the frozen data checks."""
    bundle, root = Path(bundle).resolve(), Path(root).resolve()
    original = manifest['implementation_files']
    if all(sha(root / name) == h for name, h in original.items()):
        return
    try:
        directory = review_directory(bundle)
        pointer = json.loads((directory / 'current.json').read_text())
        identity = pointer['id']
        if not re.fullmatch('[0-9a-f]{64}', identity):
            raise ValueError('invalid compatibility receipt identity')
        receipt_path = directory / (identity + '.json')
        if sha(receipt_path) != identity:
            raise ValueError('compatibility receipt changed')
        receipt = json.loads(receipt_path.read_text())
        if (receipt['bundle'] != str(bundle) or receipt['model_definition_id'] != definition_id
                or receipt['manifest_sha256'] != sha(bundle / 'manifest.json')
                or receipt['admission_sha256'] != sha(bundle / 'admission.json')):
            raise ValueError('compatibility receipt belongs to another frozen model')
        required = set(original) | {'src/investment_assistant/bundle_implementation.py'}
        scopes = receipt.get('code_scope_sha256', {})
        if set(receipt['code_sha256']) != required or not _code_matches(receipt['code_sha256'], scopes, root):
            raise ValueError('reviewed calculation or verification code changed')
        proof_path = Path(receipt['proof_path']).resolve()
        if not _proof_location_allowed(proof_path, root, bundle) or sha(proof_path) != receipt['proof_sha256']:
            raise ValueError('compatibility evidence changed')
        proof = json.loads(proof_path.read_text())
        if (proof.get('status') != 'passed' or not proof.get('daily_path_parity')
                or not proof.get('original_records_preserved') or proof.get('model_definition_id') != definition_id
                or proof.get('code_sha256') != receipt['code_sha256']
                or proof.get('code_scope_sha256', {}) != scopes):
            raise ValueError('missing actual path and preservation compatibility evidence')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError('calibrated QQQM implementation requires re-admission') from exc


def attest(bundle, proof_path, definition_id, *, root):
    """Operator-authorized append; original manifest/admission remain untouched."""
    bundle, root, proof_path = Path(bundle).resolve(), Path(root).resolve(), Path(proof_path).resolve()
    proof = json.loads(proof_path.read_text())
    manifest = json.loads((bundle / 'manifest.json').read_text())
    required = set(manifest['implementation_files']) | {'src/investment_assistant/bundle_implementation.py'}
    if (proof.get('status') != 'passed' or not proof.get('daily_path_parity') or not proof.get('original_records_preserved')
            or proof.get('model_definition_id') != definition_id or set(proof.get('code_sha256', {})) != required
            or not _proof_location_allowed(proof_path, root, bundle)
            or not _code_matches(proof['code_sha256'], proof.get('code_scope_sha256', {}), root)):
        raise ValueError('compatibility must be proved against the current exact implementation')
    receipt = dict(bundle=str(bundle), model_definition_id=definition_id, manifest_sha256=sha(bundle/'manifest.json'),
                   admission_sha256=sha(bundle/'admission.json'), proof_path=str(proof_path), proof_sha256=sha(proof_path),
                   code_sha256=proof['code_sha256'], code_scope_sha256=proof.get('code_scope_sha256', {}))
    raw = json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode()
    identity = hashlib.sha256(raw).hexdigest()
    directory = review_directory(bundle)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / (identity + '.json')
    if not destination.exists():
        with destination.open('xb') as stream:
            stream.write(raw)
    temporary = directory / (identity + '.pointer')
    temporary.write_text(json.dumps({'id': identity}))
    temporary.replace(directory / 'current.json')
    verify(bundle, manifest, definition_id, root=root)
    return receipt

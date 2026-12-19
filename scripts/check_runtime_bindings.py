"""Read active scoring admissions and report their bound implementation paths."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_assistant.artifact_store import sha
from investment_assistant.cli_parser import build_parser
from investment_assistant.daily_scoring import load_admission
from investment_assistant.notification_store import model_routes
from investment_assistant.qqqm_models import active_activation
from investment_assistant import source_admission
from investment_assistant.storage import connection
from investment_assistant.x0599_runtime import activation_valid
from run_qqqm import configured_bundle


def table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def qqqm_bindings(primary, root):
    with connection(primary, readonly=True) as conn:
        active = active_activation(conn)
        scored = table_exists(conn, "score_records") and conn.execute("SELECT 1 FROM score_records LIMIT 1").fetchone()
    configured = configured_bundle(root, root / "data/runtime-settings.json")
    if not (active or configured or scored):
        return None
    bundle = (configured or root / build_parser().get_default("bundle")).resolve()
    if active and Path(active["bundle"]).resolve() != bundle:
        raise ValueError("QQQM 运行配置的研究包与当前激活记录不符")
    admission = load_admission(bundle / "admission.json")
    # The original R006 admission may omit model_version. Its loader still checks the algorithm and evidence.
    version = admission.get("model_version") or "QQQM-R006-v1"
    if admission["symbol"] != "QQQM" or active and active["model_version"] != version:
        raise ValueError("QQQM 生效版本与验收的研究包不符")
    manifest = json.loads((bundle / "manifest.json").read_text())
    files = manifest.get("implementation_files", {})
    bound = {root / name for name in files}
    if any(sha(root / name) != expected for name, expected in files.items()):
        # A successful calibrated-model loader has verified its separate compatibility receipt.
        bound.add(root / "src/investment_assistant/bundle_implementation.py")
    return version, bound


def observation_bindings(path, symbol, root):
    with connection(path, readonly=True) as conn:
        admission = activation_valid(conn)
        if admission["symbol"] != symbol:
            raise ValueError(f"{symbol} 注册指向其他标的的激活记录")
        code = admission["code_sha256"]
        extra = set()
        if table_exists(conn, "model_implementation_reviews"):
            row = conn.execute("SELECT payload FROM model_implementation_reviews ORDER BY rowid DESC LIMIT 1").fetchone()
            if row:
                review = json.loads(row[0])
                code = review["code_sha256"]
                if "source_contract_sha256" in review:
                    extra.add(root / "config/source-admission.json")
    return admission["model_version"], {root / "src/investment_assistant" / name for name in code} | extra


def check_source_methods(paths, *, all_methods=False):
    """A valid model signature alone does not verify the collector used for account closing."""
    policy, _ = source_admission.load_contract()
    failures = []
    for binding, rule in policy['bindings'].items():
        if rule['status'] != 'existing_primary':
            continue
        for reference, expected in rule['implementation'].items():
            method_path = source_admission.SOURCE_ROOT / reference.split(':', 1)[0]
            if all_methods or source_admission.CONTRACT_PATH in paths or method_path in paths:
                if source_admission.implementation_hash(reference) != expected:
                    failures.append(f'{binding} ({reference})')
    if failures:
        raise ValueError('来源实现尚未通过核验：' + '、'.join(failures))


def check_catalog_sources():
    """A collector can match its policy while the catalog still declares its predecessor."""
    from investment_assistant import factor_catalog as catalog

    version = catalog.releases()[-1]
    origin = catalog._part(version, "origins")
    live = catalog._live_declarations(origin)
    expected, actual = catalog._indexed(origin), catalog._indexed(live)
    drift = {key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key)}
    drift.update(live["errors"])
    inputs = set(origin["input_files"])
    references = {path for row in origin["registrations"].values() for path in row[4]}
    drift.update(references ^ inputs)
    drift.update(inputs ^ origin["input_fingerprints"].keys())
    for name in inputs:
        if name.startswith("config/factor-library/originals/") and Path(name).stem != origin["input_fingerprints"].get(name):
            drift.add(name)
    drift.update(catalog._changed_inputs(origin))
    if drift:
        raise ValueError(f"因子库 {version['id']} 来源或登记原件不一致，共 {len(drift)} 项：" + "、".join(sorted(drift)))


def check_frozen_ai_catalogs(db):
    """A proposed effective time must not change the catalog selected by a frozen AI input."""
    from investment_assistant.ai_observation_store import _db
    from investment_assistant.factor_catalog import _release

    with _db(db) as conn:
        if conn is None:
            return
        for symbol, day, frozen, version in conn.execute("""
            SELECT symbol,session,json_extract(snapshot,'$.as_of'),
                   json_extract(metadata,'$.input_qualification.catalog_version')
            FROM judgments WHERE json_type(metadata,'$.input_qualification.catalog_version') IS NOT NULL
        """):
            selected = _release(frozen) if frozen else None
            if not selected or selected['id'] != version:
                raise ValueError(f"{symbol} {day} 目录生效时间与已冻结的 AI评分输入不符")


def check(db, paths=(), *, root=ROOT, all_source_methods=False):
    models, owners = {}, {name: [] for name in paths}
    for symbol, path in model_routes(db).items():
        try:
            result = qqqm_bindings(path, root) if symbol == "QQQM" else observation_bindings(path, symbol, root)
        except Exception as exc:
            raise ValueError(f"{symbol} 量化评分准入核验失败：{exc}") from exc
        if result is None:
            continue
        version, dependencies = result
        models[symbol] = version
        for name in owners:
            if (root / name).resolve() in dependencies:
                owners[name].append(symbol)
    if paths or all_source_methods:
        check_source_methods({(root / name).resolve() for name in paths}, all_methods=all_source_methods)
    if all_source_methods:
        check_catalog_sources()
        check_frozen_ai_catalogs(db)
    return {"models": models, "bound_paths": owners}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--all-source-methods", action="store_true", help="核对所有正式来源的实现与已审合同")
    parser.add_argument("--path", nargs="+", action="extend", default=[], help="待改的仓库相对路径，可重复")
    parser.add_argument("--release-pages", action="store_true", help="演练正式发布的目录与页面检查")
    args = parser.parse_args()
    result = check(args.db, args.path, all_source_methods=args.all_source_methods)
    # The immutable release operator invokes the complete binding check during preflight and after cutover.
    if args.release_pages or (args.all_source_methods and (ROOT / "release-id.json").is_file()):
        from check_factor_release import check as check_factor_pages
        result["factor_catalog"] = check_factor_pages(args.db.resolve())
    print(json.dumps(result, ensure_ascii=False, indent=2))

import json

import pytest

from investment_assistant.bundle_implementation import attest, sha, verify


@pytest.mark.parametrize("location", ["shared", "foreign", "traversal", "foreign_model"])
def test_release_checks_only_its_own_shared_model_evidence(tmp_path, location):
    root = tmp_path / "release"
    data = tmp_path / "state"
    models = data / "model-bundles"
    models.mkdir(parents=True)
    archive = data / "local-artifacts"
    archive.mkdir()
    (root / "data").mkdir(parents=True)
    (root / "data/model-bundles").symlink_to(models, target_is_directory=True)
    bundle = (models if location != "foreign_model" else tmp_path / "other") / "sample"
    bundle.mkdir(parents=True)
    code = root / "calc.py"
    code.write_text("original")
    manifest = {"implementation_files": {"calc.py": sha(code)}}
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    (bundle / "admission.json").write_text("{}")
    verifier = "src/investment_assistant/bundle_implementation.py"
    (root / verifier).parent.mkdir(parents=True)
    (root / verifier).write_text("reviewed verifier")
    code.write_text("reviewed")
    proof = archive / "proof.json"
    if location == "traversal":
        proof.symlink_to(tmp_path / "foreign.json")
    if location == "foreign":
        proof = tmp_path / "foreign.json"
    proof.write_text(json.dumps(dict(status="passed", daily_path_parity=True,
        original_records_preserved=True, model_definition_id="sample",
        code_sha256={"calc.py": sha(code), verifier: sha(root / verifier)})))
    if location != "shared":
        with pytest.raises(ValueError):
            attest(bundle, proof, "sample", root=root)
        return
    attest(bundle, proof, "sample", root=root)
    verify(bundle, manifest, "sample", root=root)
    proof.write_text("{}")
    with pytest.raises(ValueError):
        verify(bundle, manifest, "sample", root=root)

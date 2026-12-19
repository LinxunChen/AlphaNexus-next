import json

from investment_assistant import artifact_read_cache as cache
from investment_assistant.web_read_cache import WebReadCache


def test_pages_only_read_and_formal_verification_never_reuses_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "DIRECTORY", tmp_path / "cache")
    cache.record("one", {"status": "passed"})
    assert not cache.DIRECTORY.exists()
    with cache.build_projections():
        cache.record("one", {"status": "passed"})
    assert cache.read("one") is None
    web = WebReadCache()
    try:
        with web.scope():
            assert cache.read("one") == {"status": "passed"}
            with cache.build_projections():
                assert cache.read("one") is None
            p = cache.DIRECTORY / "one.json"
            saved = json.loads(p.read_text())
            saved["result"]["status"] = "forged"
            p.write_text(json.dumps(saved))
            assert cache.read("one") is None
            p.write_text("{broken")
            assert cache.read("one") is None
    finally:
        web.close()


def test_every_input_and_implementation_change_invalidates_key(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "__file__", str(tmp_path / "artifact_read_cache.py"))
    (tmp_path / "artifact_read_cache.py").write_text("cache v1")
    implementation = tmp_path / "calculation.py"
    implementation.write_text("implementation v1")
    before = cache.key("effect", {"rows": [1]}, ["calculation.py"])
    assert cache.key("effect", {"rows": [2]}, ["calculation.py"]) != before
    implementation.write_text("implementation v2")
    assert cache.key("effect", {"rows": [1]}, ["calculation.py"]) != before


def test_effect_cache_result_exact_and_input_changes_recompute(tmp_path, monkeypatch):
    from investment_assistant import score_effects as effects

    monkeypatch.setattr(cache, "DIRECTORY", tmp_path / "cache")
    expected = effects.evaluate([], {}, {})
    with cache.build_projections():
        assert effects.evaluate([], {}, {}) == expected
    calls = []

    def calculate(*args):
        calls.append(args)
        return json.dumps(expected)

    monkeypatch.setattr(effects, "_evaluate", calculate)
    web = WebReadCache()
    try:
        with web.scope():
            assert effects.evaluate([], {}, {}) == expected and not calls
            effects.evaluate([], {"changed": True}, {})
            assert len(calls) == 1
    finally:
        web.close()

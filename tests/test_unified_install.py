import gzip
import json
import runpy
from unittest.mock import patch

import pytest

from investment_assistant import personal_install as app

problem = runpy.run_path(str(app.ROOT / "scripts/check_share.py"))["problem"]


def test_only_public_content():
    assert problem("data/example", b"") is not None
    assert problem("config/fixture.json.gz", gzip.compress(b"/Users" + b"/example/notes")) is not None
    assert problem("docs/install.md", b"ghp_" + b"Z" * 42) is not None
    assert problem("config/fixture.json.gz", gzip.compress(b'{"price": 4}')) is None


def test_seed_refuses_to_replace_existing_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "ROOT", tmp_path)
    evidence = tmp_path / "research/assets/index.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_bytes(b"existing")
    with pytest.raises(ValueError, match="拒绝覆盖"):
        app.seed_workspace()
    assert evidence.read_bytes() == b"existing"
    assert not (tmp_path / "config").exists()


def test_promotion_never_uses_personal_training():
    from investment_assistant import personal_gold as gold
    from investment_assistant.pipeline import digest

    row = dict(model_version=gold.model.VERSION, model_definition_id=digest(gold.model.definition()),
               formal_promotion=True, promotion_report_id="controlled")
    with patch("sqlite3.connect") as conn:
        value = conn.execute.return_value.fetchone
        value.return_value = (json.dumps(row),)
        assert gold.origins(conn, "2027-01-04", None) == {}
        value.return_value = (json.dumps(dict(row, training_policy=gold.POLICY)),)
        with pytest.raises(ValueError, match="准入"):
            gold.origins(conn, "2027-01-04", None)

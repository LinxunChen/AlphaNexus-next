"""Refuse personal files and identity metadata, including material removed in later commits."""

import importlib
from pathlib import Path

import pytest


@pytest.fixture
def publish(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return importlib.import_module("check_publish")


def test_private_local_inputs_stay_out_of_history(publish):
    for name in (
        "research/static-allocation-quarterly/settings.json",
        "data/private/quarterly-archive.json",
        ".agents/skills/static-allocation-research/references/quarterly-local.md",
    ):
        assert publish.problem(name, b"{}")
    assert not publish.problem("research/static-allocation-quarterly/settings.example.json", b"{}")


def test_public_commits_require_reviewable_metadata(publish):
    alias = b"AlphaNexus <demo" + b"@users.noreply.github.com> 1750000000 +0000"
    raw = b"tree value\nauthor " + alias + b"\ncommitter " + alias + b"\n\nPublic revision"
    assert publish.metadata(raw) == []
    for changed in (
        raw.replace(b"AlphaNexus", b"Private Name", 1),
        raw.replace(b"users.noreply.github.com", b"example.org"),
        raw + b"\n" + b"/Users" + b"/example/file",
        raw.replace(b"tree value", b"tree value\nextra unknown"),
    ):
        with pytest.raises(ValueError):
            publish.metadata(changed)


def test_single_registered_branch_and_destination_only(publish, monkeypatch):
    destination = b"local-fixture"
    tip = b"1" * 40
    row = b"refs/heads/main " + tip + b" refs/heads/main " + b"0" * 40
    monkeypatch.setattr(publish, "configured", lambda key: destination)
    monkeypatch.setattr(publish, "git", lambda *args: tip)
    assert publish.proposed([row], "origin", destination)[0] == tip
    for lines, remote, url in (
        ([row, row], "origin", destination),
        ([row.replace(b"refs/heads/main", b"refs/tags/old")], "origin", destination),
        ([row.replace(b"main", b"local", 1)], "origin", destination),
        ([row], "other", destination),
        ([row], "origin", b"other"),
    ):
        with pytest.raises(ValueError):
            publish.proposed(lines, remote, url)

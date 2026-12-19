"""Publisher metadata has a separate bounded HTTP boundary in product tests."""

import pytest


@pytest.fixture(autouse=True)
def no_live_release_metadata(monkeypatch):
    # Controlled CSV fixtures must never borrow today's real release calendar.
    # Release parsing and freshness evidence are exercised with bound fixtures.
    def unavailable(*args, **kwargs):
        raise OSError('controlled publisher metadata unavailable')

    monkeypatch.setattr('investment_assistant.source_release.urlopen', unavailable)


@pytest.fixture(autouse=True)
def isolate_yahoo_runtime(tmp_path, monkeypatch):
    """A test checkout can itself sit beneath a live runtime's data directory."""
    from investment_assistant import dashboard_sources, provider
    from investment_assistant.yahoo_cooldown import state_directory

    def isolated(cache):
        directory = state_directory(cache)
        if cache.resolve().is_relative_to(tmp_path) and not directory.is_relative_to(tmp_path):
            return tmp_path / 'provider-state'
        return directory

    monkeypatch.setattr(provider, 'state_directory', isolated)
    monkeypatch.setattr(dashboard_sources, 'state_directory', isolated)


@pytest.fixture(scope="session", autouse=True)
def isolate_snapshot_store(tmp_path_factory):
    """Stop project discovery before an in-repo pytest root reaches a live store."""
    (tmp_path_factory.getbasetemp() / "pyproject.toml").touch(exist_ok=True)

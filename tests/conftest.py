"""Shared fixtures: every test that touches git does so with a config of its own."""

import pytest

_AMBIENT_GIT_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch):
    """No signing, hooks or identity from the machine: CI has none, a laptop may have any."""
    for name in _AMBIENT_GIT_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")


@pytest.fixture(autouse=True)
def _no_backup_config(monkeypatch):
    """Never inherit a real output folder or mirror from the shell running the tests."""
    for name in ("CLAUDE_BACKUP_DIR", "CLAUDE_BACKUP_MIRROR", "CLAUDE_BACKUP_PRUNE"):
        monkeypatch.delenv(name, raising=False)

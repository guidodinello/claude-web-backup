"""Shared fixtures: every test that touches git does so with a config of its own, and nothing
reaches the desktop or the backup settings of the machine that runs the tests."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest

_AMBIENT_GIT_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")
# Python and the shell scripts both notify with the notify-send in PATH, so one fake counts
# what reached the user from either of them.
_FAKE_NOTIFY_SEND = """\
#!/usr/bin/env bash
[ -z "${FAKE_NOTIFY_SEND_FAILS:-}" ] || exit 1
printf '%s\\0' "$2" >> "$(dirname "$0")/notified"
"""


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


@pytest.fixture
def machine(tmp_path_factory, monkeypatch) -> Callable[..., Path]:
    """The git settings of a real machine, which the isolation above hides: a home folder with a
    global config, and no identity in the environment. Call it with more of that config, or with
    `identity=False` for one that names no author. Returns the home folder.
    """
    home: Path = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    for name in ("XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "EMAIL"):
        monkeypatch.delenv(name, raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        for part in ("NAME", "EMAIL"):
            monkeypatch.delenv(f"GIT_{role}_{part}")

    def configure(more: str = "", *, identity: bool = True) -> Path:
        author = "[user]\n\tname = Machine\n\temail = machine@example.invalid\n"
        (home / ".gitconfig").write_text((author if identity else "") + more)
        return home

    configure()
    return configure


@pytest.fixture(autouse=True)
def _no_backup_config(monkeypatch):
    """Never inherit a real token, output folder or mirror from the shell running the tests."""
    for name in list(os.environ):
        if name.startswith("CLAUDE_BACKUP_"):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def notified(tmp_path_factory, monkeypatch) -> Callable[[], list[str]]:
    """Replaces notify-send. Call it to get the text of every notification shown so far."""
    folder: Path = tmp_path_factory.mktemp("bin")
    fake = folder / "notify-send"
    fake.write_text(_FAKE_NOTIFY_SEND)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    def messages() -> list[str]:
        log = folder / "notified"
        return log.read_text().split("\0")[:-1] if log.exists() else []

    return messages

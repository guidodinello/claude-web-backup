"""scripts/commit-backup.sh, run for real in temporary git repos."""

import os
import re
import subprocess

import pytest

from .git_repo import SCRIPT, committed, git, subjects

GOOD = r"backup \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}"
NOTE = "2 failure(s)"
PARTIAL = rf"{GOOD} \(partial: 2 failure\(s\)\)"


@pytest.fixture
def backup(tmp_path):
    return tmp_path / "backup"


def _commit(backup, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), *args],
        env={**os.environ, "CLAUDE_BACKUP_DIR": str(backup), **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _save(backup, name: str, text: str = "text") -> None:
    backup.mkdir(exist_ok=True)
    (backup / name).write_text(text)


def _assert_subjects(backup, *patterns: str) -> None:
    found = subjects(backup)
    assert len(found) == len(patterns), found
    for subject, pattern in zip(found, patterns, strict=True):
        assert re.fullmatch(pattern, subject), subject


def test_a_good_run_is_committed(backup):
    _save(backup, "a.md")

    assert _commit(backup).returncode == 0

    _assert_subjects(backup, GOOD)
    assert committed(backup) == {"a.md"}


def test_a_good_run_without_changes_still_leaves_a_commit(backup):
    _save(backup, "a.md")
    _commit(backup)

    _commit(backup)

    _assert_subjects(backup, GOOD, GOOD)


def test_a_partial_run_is_committed_and_says_so(backup):
    _save(backup, "a.md")
    _commit(backup)
    _save(backup, "b.md")

    assert _commit(backup, "--partial", NOTE).returncode == 0

    _assert_subjects(backup, PARTIAL, GOOD)
    assert committed(backup) == {"a.md", "b.md"}


def test_the_first_run_ever_can_be_partial(backup):
    _save(backup, "a.md")

    _commit(backup, "--partial", NOTE)

    _assert_subjects(backup, PARTIAL)


def test_a_partial_run_that_only_deleted_is_committed(backup):
    _save(backup, "a.md")
    _save(backup, "b.md")
    _commit(backup)
    (backup / "b.md").unlink()

    _commit(backup, "--partial", NOTE)

    _assert_subjects(backup, PARTIAL, GOOD)
    assert committed(backup) == {"a.md"}


def test_a_failed_run_that_saved_nothing_leaves_no_commit(backup):
    _save(backup, "a.md")
    _commit(backup)

    done = _commit(backup, "--partial", NOTE)

    assert done.returncode == 0
    _assert_subjects(backup, GOOD)
    assert "no snapshot" in done.stdout


def test_a_failed_first_run_that_saved_nothing_leaves_no_commit(backup):
    backup.mkdir()

    done = _commit(backup, "--partial", NOTE)

    assert subjects(backup) == []
    assert "no snapshot" in done.stdout


def test_a_failed_run_without_a_backup_folder_does_not_create_it(backup):
    done = _commit(backup, "--partial", NOTE)

    assert done.returncode == 0
    assert not backup.exists()
    assert "no snapshot" in done.stdout


@pytest.mark.parametrize("args", [(), ("--partial", NOTE)])
def test_nothing_is_committed_if_git_add_fails(backup, args):
    """An empty commit here would look like a good snapshot of files it doesn't have."""
    _save(backup, "a.md")
    _commit(backup)
    _save(backup, "b.md")
    git(backup, "init", "--quiet", "nested")  # `add` refuses a repo without commits

    done = _commit(backup, *args)

    assert done.returncode == 0
    _assert_subjects(backup, GOOD)
    assert "failed to commit" in done.stderr
    assert "succeeded" not in done.stderr


@pytest.mark.parametrize("args", [("--partial",), ("--partial", ""), ("--unknown",)])
def test_wrong_arguments_are_refused(backup, args):
    _save(backup, "a.md")

    assert _commit(backup, *args).returncode == 2
    assert subjects(backup) == []


def test_a_partial_snapshot_is_pushed_to_the_mirror(backup, tmp_path):
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(mirror)], check=True)
    _save(backup, "a.md")

    _commit(backup, "--partial", NOTE, CLAUDE_BACKUP_MIRROR=str(mirror))

    pushed = git(mirror, "log", "--format=%s", "refs/heads/main").splitlines()
    assert pushed == subjects(backup)
    assert len(pushed) == 1

"""scripts/commit-backup.sh, run for real in temporary git repos."""

import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from .git_repo import SCRIPT, block_commits, break_pushes, committed, fake_checkout, git, subjects

GOOD = r"backup \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}"
NOTE = "2 failure(s)"
PARTIAL = rf"{GOOD} \(partial: 2 failure\(s\)\)"
COMMIT_FAILED, PUSH_FAILED, BOTH_FAILED = 3, 4, 5
MODES = [pytest.param((), id="good"), pytest.param(("--partial", NOTE), id="partial")]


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
    (backup / name).parent.mkdir(parents=True, exist_ok=True)
    (backup / name).write_bytes(text.encode())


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


@pytest.mark.parametrize("args", MODES)
def test_nothing_is_committed_if_git_add_fails(backup, args):
    """An empty commit here would look like a good snapshot of files it doesn't have."""
    _save(backup, "a.md")
    _commit(backup)
    _save(backup, "b.md")
    git(backup, "init", "--quiet", "nested")  # `add` refuses a repo without commits

    done = _commit(backup, *args)

    assert done.returncode == COMMIT_FAILED
    _assert_subjects(backup, GOOD)
    assert "failed to commit" in done.stderr
    assert "succeeded" not in done.stderr


@pytest.mark.parametrize("args", [("--partial",), ("--partial", ""), ("--unknown",)])
def test_wrong_arguments_are_refused(backup, args):
    _save(backup, "a.md")

    assert _commit(backup, *args).returncode == 2
    assert subjects(backup) == []


@pytest.fixture
def mirror(tmp_path):
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(mirror)], check=True)
    return mirror


def test_a_failed_run_without_changes_still_pushes_what_the_mirror_missed(backup, mirror):
    _save(backup, "a.md")
    _commit(backup)  # the disk wasn't mounted

    done = _commit(backup, "--partial", NOTE, CLAUDE_BACKUP_MIRROR=str(mirror))

    assert "no snapshot" in done.stdout
    assert git(mirror, "log", "--format=%s", "refs/heads/main").splitlines() == subjects(backup)
    assert len(subjects(backup)) == 1


def test_a_failed_first_run_that_saved_nothing_has_nothing_to_push(backup, mirror):
    backup.mkdir()

    done = _commit(backup, "--partial", NOTE, CLAUDE_BACKUP_MIRROR=str(mirror))

    assert done.returncode == 0
    assert done.stderr == ""


@pytest.mark.parametrize("args", MODES)
def test_a_failed_commit_is_not_hidden_by_a_mirror_that_works(backup, mirror, args):
    """The mirror may still miss an earlier snapshot, so it's pushed anyway."""
    _save(backup, "a.md")
    _commit(backup)
    _save(backup, "b.md")
    block_commits(backup)

    done = _commit(backup, *args, CLAUDE_BACKUP_MIRROR=str(mirror))

    assert done.returncode == COMMIT_FAILED
    assert committed(backup) == {"a.md"}
    assert git(mirror, "rev-parse", "refs/heads/main") == git(backup, "rev-parse", "HEAD")


@pytest.mark.parametrize("args", MODES)
def test_a_failed_push_fails_but_the_local_snapshot_is_made(backup, mirror, args):
    _save(backup, "a.md")
    break_pushes(mirror)

    done = _commit(backup, *args, CLAUDE_BACKUP_MIRROR=str(mirror))

    assert done.returncode == PUSH_FAILED
    assert committed(backup) == {"a.md"}
    assert "failed to push" in done.stderr


def test_a_failed_commit_and_a_failed_push_are_both_reported(backup, mirror):
    _save(backup, "a.md")
    _commit(backup)
    block_commits(backup)
    break_pushes(mirror)

    assert _commit(backup, CLAUDE_BACKUP_MIRROR=str(mirror)).returncode == BOTH_FAILED


def test_a_push_that_hangs_is_cut_and_fails(backup, mirror):
    _save(backup, "a.md")
    break_pushes(mirror, "sleep 20")
    started = time.monotonic()

    done = _commit(backup, CLAUDE_BACKUP_MIRROR=str(mirror), CLAUDE_BACKUP_PUSH_TIMEOUT="1s")

    assert done.returncode == PUSH_FAILED
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("args", MODES)
def test_an_unplugged_mirror_is_not_a_failure(backup, tmp_path, args):
    _save(backup, "a.md")

    done = _commit(backup, *args, CLAUDE_BACKUP_MIRROR=str(tmp_path / "unplugged/mirror.git"))

    assert done.returncode == 0
    assert "not mounted?" in done.stderr
    assert len(subjects(backup)) == 1


def test_a_failed_first_commit_leaves_nothing_to_push(backup, mirror):
    """One failure, not two: there is no snapshot for the mirror to miss."""
    _save(backup, "a.md")
    git(backup, "init", "--quiet")
    block_commits(backup)

    done = _commit(backup, CLAUDE_BACKUP_MIRROR=str(mirror))

    assert done.returncode == COMMIT_FAILED
    assert git(mirror, "for-each-ref") == ""


# ------------------------------------------------- never the checkout that holds the script


def _commit_from(checkout, script, *args: str, backup_dir: str) -> subprocess.CompletedProcess[str]:
    """Like the unit: the working directory is the checkout."""
    return subprocess.run(
        [str(script), *args],
        cwd=checkout,
        env={**os.environ, "CLAUDE_BACKUP_DIR": backup_dir},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("args", MODES)
@pytest.mark.parametrize("where", [".", "absolute", "symlink", "scripts/.."])
def test_the_checkout_itself_is_never_committed(tmp_path, args, where):
    checkout = tmp_path / "checkout"
    script = fake_checkout(checkout)
    (tmp_path / "link").symlink_to(checkout)
    backup_dir = {"absolute": str(checkout), "symlink": str(tmp_path / "link")}.get(where, where)

    done = _commit_from(checkout, script, *args, backup_dir=backup_dir)

    assert done.returncode == 1
    assert "refusing" in done.stderr
    assert subjects(checkout) == ["source"]
    assert git(checkout, "status", "--porcelain") == "?? unfinished.py\n"  # not even staged


@pytest.mark.parametrize("args", MODES)
@pytest.mark.parametrize("blank", ["", "  ", "\t"])
def test_a_blank_backup_folder_means_the_default_one(tmp_path, args, blank):
    checkout = tmp_path / "checkout"
    script = fake_checkout(checkout)
    _save(checkout / "claude-backup", "a.md")

    done = _commit_from(checkout, script, *args, backup_dir=blank)

    assert done.returncode == 0
    assert committed(checkout / "claude-backup") == {"a.md"}
    assert subjects(checkout) == ["source"]


@pytest.mark.parametrize("args", MODES)
def test_a_damaged_backup_repo_never_falls_back_to_the_checkout_around_it(tmp_path, mirror, args):
    """Git looks for a repo in the parent folders when the one it's in doesn't work."""
    checkout = tmp_path / "checkout"
    script = fake_checkout(checkout)
    backup = checkout / "claude-backup"
    _save(backup, "a.md")
    (backup / ".git").mkdir()  # what a power cut can leave: a .git without a valid HEAD

    done = subprocess.run(
        [str(script), *args],
        cwd=checkout,
        env={**os.environ, "CLAUDE_BACKUP_MIRROR": str(mirror)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == COMMIT_FAILED
    assert subjects(checkout) == ["source"]
    assert git(mirror, "for-each-ref") == ""


def test_the_default_backup_folder_is_ignored_by_this_repo():
    """It holds private chats, and this repo is public."""
    ignored = git(SCRIPT.parent.parent, "check-ignore", "claude-backup/")

    assert ignored == "claude-backup/\n"


def test_a_partial_snapshot_is_pushed_to_the_mirror(backup, mirror):
    _save(backup, "a.md")

    _commit(backup, "--partial", NOTE, CLAUDE_BACKUP_MIRROR=str(mirror))

    pushed = git(mirror, "log", "--format=%s", "refs/heads/main").splitlines()
    assert pushed == subjects(backup)
    assert len(pushed) == 1


# ------------------------------------------------------------ the machine's own git settings


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def _stored(repo: Path, name: str) -> bytes:
    """A file of the last snapshot, byte for byte."""
    command = ["git", "-C", str(repo), "cat-file", "blob", f"HEAD:{name}"]
    return subprocess.run(command, check=True, capture_output=True).stdout


@pytest.mark.parametrize("args", MODES)
@pytest.mark.parametrize("where", ["core.excludesFile", "the default one"])
def test_the_machines_ignore_file_hides_nothing_from_the_history(backup, machine, where, args):
    home = machine()
    ignore = home / ".config" / "git" / "ignore"
    if where == "core.excludesFile":
        ignore = home / "ignore"
        machine(f"[core]\n\texcludesFile = {ignore}\n")
    ignore.parent.mkdir(parents=True, exist_ok=True)
    ignore.write_text("build/\n*.log\n")
    _save(backup, "account/build/project.md")  # a project called "Build"
    _save(backup, "account/notes/docs/server.log")

    assert _commit(backup, *args).returncode == 0

    assert committed(backup) == {"account/build/project.md", "account/notes/docs/server.log"}


@pytest.mark.parametrize("setting", ["autocrlf", "attributes"])
def test_files_are_stored_as_they_are_on_disk(backup, machine, setting):
    home = machine("[core]\n\tautocrlf = input\n" if setting == "autocrlf" else "")
    if setting == "attributes":
        (home / ".config" / "git").mkdir(parents=True)
        (home / ".config" / "git" / "attributes").write_text("* text=auto\n")
    _save(backup, "a.md", "one\r\ntwo\r\n")

    assert _commit(backup).returncode == 0

    assert _stored(backup, "a.md") == b"one\r\ntwo\r\n"


@pytest.mark.parametrize("args", MODES)
def test_the_machines_signing_and_hooks_do_not_stop_a_snapshot(backup, machine, tmp_path, args):
    _script(tmp_path / "hooks" / "pre-commit", "exit 1")
    machine(
        f"[core]\n\thooksPath = {tmp_path / 'hooks'}\n"
        "[commit]\n\tgpgSign = true\n[gpg]\n\tprogram = /usr/bin/false\n"
    )
    _save(backup, "a.md")

    done = _commit(backup, *args)

    assert done.returncode == 0, done.stderr
    assert committed(backup) == {"a.md"}


def test_a_new_backup_repo_does_not_take_the_machines_template_or_branch(backup, machine, tmp_path):
    _script(tmp_path / "template" / "hooks" / "pre-commit", "exit 1")
    machine(f"[init]\n\tdefaultBranch = trunk\n\ttemplateDir = {tmp_path / 'template'}\n")
    _save(backup, "a.md")

    done = _commit(backup)

    assert done.returncode == 0, done.stderr
    assert git(backup, "symbolic-ref", "--short", "HEAD") == "main\n"


@pytest.mark.parametrize("through", ["global", "includeIf", "the backup's own config"])
def test_the_commit_is_still_by_the_machines_author(backup, machine, tmp_path, through):
    home = machine("[committer]\n\tname = Committer\n")
    _save(backup, "a.md")
    name = "Machine"
    if through == "includeIf":
        name = "Included"
        (home / "backup.gitconfig").write_text("[user]\n\tname = Included\n")
        machine(
            "[committer]\n\tname = Committer\n"
            f'[includeIf "gitdir:{backup.resolve()}/"]\n\tpath = {home / "backup.gitconfig"}\n'
        )
    elif through == "the backup's own config":
        name = "Own"
        git(backup, "init", "--quiet")
        git(backup, "config", "user.name", "Own")

    assert _commit(backup).returncode == 0

    assert git(backup, "log", "--format=%an <%ae>, %cn").strip() == (
        f"{name} <machine@example.invalid>, Committer"
    )


@pytest.mark.parametrize("args", MODES)
def test_a_machine_without_an_author_still_fails_the_commit(backup, machine, args):
    machine("[user]\n\tuseConfigOnly = true\n", identity=False)
    _save(backup, "a.md")

    done = _commit(backup, *args)

    assert done.returncode == COMMIT_FAILED
    assert subjects(backup) == []


def test_the_push_still_uses_the_machines_settings(backup, mirror, machine, tmp_path):
    """It may need `safe.directory` for the disk, or credentials."""
    pushed = tmp_path / "pre-push-ran"
    _script(tmp_path / "hooks" / "pre-push", f'touch "{pushed}"')
    machine(f"[core]\n\thooksPath = {tmp_path / 'hooks'}\n")
    _save(backup, "a.md")

    assert _commit(backup, CLAUDE_BACKUP_MIRROR=str(mirror)).returncode == 0

    assert pushed.exists()

"""A whole night, as the systemd unit runs it: the real client over a fake claude.ai, then
the real commit script in a real git repo.

What matters each morning: is what was saved in the history, does the history say when
something is missing, and did a failure reach the user.
"""

import logging
import re
import subprocess
from pathlib import Path

import pytest
from curl_cffi.requests.exceptions import DNSError, Timeout

from claude_web_backup import backup

from .fake_claude import DEAD_TOKEN, HTML_PAGE, PDF_BYTES, FakeClaude, image, status
from .git_repo import SCRIPT, committed, fake_checkout, git, subjects

SYSTEMD_UNIT = SCRIPT.parent.parent / "systemd" / "claude-backup.service"
P = "p1"
CHAT, CHAT_MD = "chat-1", "personal/project/conversations/plans-chat-1.md"
GOOD = r"backup [^ ]+"


def _partial(failures: int) -> str:
    return rf"{GOOD} \(partial: {failures} failure\(s\)\)"


@pytest.fixture
def server():
    """An account with one of everything, all of it fine."""
    fake = FakeClaude()
    fake.add_project(P)
    fake.add_doc(P, "doc-1", "notes.md", content="notes")
    fake.add_file(P, "file-1", "report.pdf")
    fake.add_chat(CHAT, "plans", project=P)
    fake.add_chat("alone-1", "alone")
    fake.memory["/profile.md"] = ("v1", "profile")
    with fake.serve():
        yield fake


@pytest.fixture
def out(tmp_path, monkeypatch) -> Path:
    out = tmp_path / "backup"
    monkeypatch.setenv("CLAUDE_BACKUP_DIR", str(out))
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_PERSONAL", "synthetic-token")
    monkeypatch.setattr(backup.time, "sleep", lambda _seconds: None)
    return out


@pytest.fixture
def notified(monkeypatch) -> list[str]:
    messages: list[str] = []
    monkeypatch.setattr(backup, "_notify", messages.append)
    return messages


@pytest.fixture
def night(server, out, notified):
    """Runs one night like the unit does: ExecStartPost only follows an exit 0."""

    def run(**options: bool) -> int:
        code = backup.run_backup(commit=True, **options)
        if code == 0:
            subprocess.run([str(SCRIPT)], check=True)
        return code

    return run


def _assert_history(out: Path, *patterns: str) -> None:
    found = subjects(out)
    assert len(found) == len(patterns), found
    for subject, pattern in zip(found, patterns, strict=True):
        assert re.fullmatch(pattern, subject), subject


def test_the_unit_still_commits_a_good_run_with_the_script_and_no_arguments():
    """`night` copies this. If the unit changes, so must the copy."""
    lines = SYSTEMD_UNIT.read_text().splitlines()

    commands = [line for line in lines if line.startswith("Exec")]

    assert len(commands) == 2
    assert commands[0].endswith("uv run claude-backup")
    assert re.fullmatch(r"ExecStartPost=\S+/scripts/commit-backup\.sh", commands[1])


def test_a_good_night_is_committed_and_quiet(night, out, notified):
    assert night() == 0

    _assert_history(out, GOOD)
    assert {
        CHAT_MD,
        "personal/project/project.md",
        "personal/project/docs/notes.md",
        "personal/project/files/file-1-report.pdf",
        "personal/conversations/alone-alone-1.md",
        "personal/memory/org-1/profile.md",
    } <= committed(out)
    assert notified == []


# What fails -> how the failure is named. Everything else must still be saved.
ONE_FAILURE = {
    "chat": (f"/{CHAT}?", status(500), "personal/project: conversation plans-chat-1.md [chat-1]"),
    "standalone chat": (
        "/alone-1?",
        status(500),
        "personal/conversations: conversation alone-alone-1.md [alone-1]",
    ),
    "project file": ("/files/file-1/", status(500), "personal/project: file "),
    "files listing": (f"/projects/{P}/files", status(500), "personal/project: file "),
    "memory file": ("/profile.md", status(500), "personal/memory: memory org-1/profile.md"),
}


@pytest.mark.parametrize("what", ONE_FAILURE)
def test_one_failed_item_fails_the_night_but_the_rest_is_committed(
    night, server, out, notified, what
):
    fragment, fault, label = ONE_FAILURE[what]
    server.faults[fragment] = fault

    assert night() == 1

    _assert_history(out, _partial(1))
    assert "personal/project/docs/notes.md" in committed(out)
    assert git(out, "status", "--porcelain") == ""
    [message] = notified
    header, failure = message.splitlines()
    assert header == "1 failure(s):"
    assert failure.startswith(label)
    assert failure.endswith("http (500)")


def test_a_doc_without_content_fails_the_night(night, server, out, notified):
    server.add_doc(P, "doc-2", "empty.md")

    assert night() == 1

    _assert_history(out, _partial(1))
    assert "doc empty.md [doc-2]: content missing" in notified[0]


@pytest.mark.parametrize("project", [P, None], ids=["in a project", "standalone"])
def test_an_answer_that_is_not_an_image_is_one_failure(night, server, out, notified, project):
    server.add_chat("pic-1", "pic", project=project, files=[image("img-1")])
    server.faults["/files/img-1/preview"] = HTML_PAGE

    assert night() == 1

    _assert_history(out, _partial(1))
    assert len(notified[0].splitlines()) == 2
    assert "image" in notified[0]
    assert any(name.endswith("/pic-pic-1.md") for name in committed(out))


def test_the_night_after_a_failure_is_a_good_one_if_it_recovers(night, server, out):
    server.faults[f"/{CHAT}?"] = Timeout("slow", 28)
    night()
    assert CHAT_MD not in committed(out)
    server.faults.clear()

    assert night() == 0

    _assert_history(out, GOOD, _partial(1))
    assert CHAT_MD in committed(out)


@pytest.mark.parametrize(
    "fault", [DEAD_TOKEN, DNSError("no such host", 6)], ids=["bad token", "no network"]
)
def test_a_night_that_saved_nothing_leaves_no_snapshot(night, server, out, notified, fault):
    server.faults["/api/"] = fault

    assert night() == 1
    assert subjects(out) == []

    server.faults.clear()
    night()
    server.faults["/api/"] = fault

    assert night() == 1
    _assert_history(out, GOOD)
    assert len(notified) == 2


def test_what_was_saved_before_the_token_died_is_committed(night, server, out, notified):
    server.add_project("p2", "Second")
    server.token_dies_at = "/projects/p2"

    assert night() == 1

    _assert_history(out, _partial(1))
    assert CHAT_MD in committed(out)
    assert len(notified) == 1


def test_project_files_without_a_download_never_fail_or_notify(
    night, server, out, notified, caplog
):
    server.add_file(P, "sheet-1", "numbers.xlsx", kind="blob")
    caplog.set_level(logging.INFO, logger="claude_web_backup.backup")

    for _night in range(2):
        caplog.clear()
        assert night() == 0
        summaries = [r for r in caplog.records if "incomplete or out of place" in r.getMessage()]
        assert [r.levelno for r in summaries] == [logging.INFO]
        assert "1 item(s)" in summaries[0].getMessage()

    _assert_history(out, GOOD, GOOD)
    assert notified == []


def _orphans(out: Path) -> tuple[Path, Path]:
    """A leftover doc no manifest knows, which --reconcile removes, and one in files/."""
    doc = out / "personal/project/docs/orphan.md"
    file = out / "personal/project/files/orphan.pdf"
    doc.write_text("old")
    file.write_text("old")
    return doc, file


def test_reconcile_is_skipped_when_one_item_was_not_saved(night, server, out):
    night()
    doc, file = _orphans(out)
    server.add_chat("chat-2", "new", project=P)
    server.faults["/chat-2?"] = status(500)

    assert night(prune=True, reconcile=True) == 1

    assert doc.exists()
    assert file.exists()


def test_reconcile_after_a_good_night_leaves_project_files_alone(night, out):
    night()
    doc, file = _orphans(out)

    assert night(prune=True, reconcile=True) == 0

    assert not doc.exists()
    assert file.exists()
    assert (out / "personal/project/files/file-1-report.pdf").read_bytes() == PDF_BYTES
    assert (out / "personal/project/files/index.md").exists()


def test_a_sweep_that_cannot_delete_fails_the_run(night, out, notified, monkeypatch):
    def refuse(*_args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(backup, "_reconcile_account", refuse)

    assert night(prune=True, reconcile=True) == 1

    assert "personal: reconcile failed" in notified[0]


def test_a_failed_reconcile_run_leaves_its_deletions_to_be_inspected(
    night, server, out, monkeypatch
):
    """One account is swept while another fails."""
    night()
    doc, _file = _orphans(out)
    subprocess.run([str(SCRIPT)], check=True)
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_WORK", "synthetic-token-2")
    pull_everything = backup.backup_account

    def fail_work(account, *args, **kwargs):
        if account.slug == "work":
            return backup.BackupReport(failures=["work: boom"])
        return pull_everything(account, *args, **kwargs)

    monkeypatch.setattr(backup, "backup_account", fail_work)

    assert night(prune=True, reconcile=True) == 1

    assert not doc.exists()
    _assert_history(out, GOOD, GOOD)
    assert git(out, "status", "--porcelain") == " D personal/project/docs/orphan.md\n"


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_backup_folder_never_commits_the_checkout(
    server, notified, tmp_path, monkeypatch, blank
):
    """The unit runs in the checkout of a public repo, and a blank path means "here"."""
    checkout = tmp_path / "checkout"
    monkeypatch.setattr(backup, "_COMMIT_SCRIPT", fake_checkout(checkout))
    monkeypatch.setattr(backup.time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("CLAUDE_BACKUP_DIR", blank)
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_PERSONAL", "synthetic-token")
    monkeypatch.chdir(checkout)
    server.faults[f"/{CHAT}?"] = status(500)

    assert backup.run_backup(commit=True) == 1

    assert subjects(checkout) == ["source"]
    assert not (checkout / "personal").exists()
    _assert_history(checkout / "claude-backup", _partial(1))


def test_a_failed_run_without_commit_leaves_the_files_uncommitted(server, out, notified):
    server.faults[f"/{CHAT}?"] = status(500)

    assert backup.run_backup(commit=False) == 1

    assert (out / "personal/project/project.md").exists()
    assert not (out / ".git").exists()


def test_a_good_run_leaves_the_commit_to_the_unit(server, out):
    assert backup.run_backup(commit=True) == 0

    assert not (out / ".git").exists()


def test_a_commit_that_cannot_run_hides_neither_the_exit_code_nor_the_notification(
    server, out, notified, monkeypatch, caplog
):
    server.faults[f"/{CHAT}?"] = status(500)
    monkeypatch.setattr(backup, "_COMMIT_SCRIPT", Path("/nonexistent/commit-backup.sh"))

    assert backup.run_backup(commit=True) == 1

    assert len(notified) == 1
    assert "Could not run" in caplog.text

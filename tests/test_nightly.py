"""A whole night, as the systemd unit runs it: the real client over a fake claude.ai, then
the real commit script in a real git repo.

What matters each morning: is what was saved in the history, does the history say when
something is missing, and did a failure reach the user, once.
"""

import logging
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from curl_cffi.requests.exceptions import DNSError, Timeout

from claude_web_backup import backup
from claude_web_backup.backup import Commit

from .fake_claude import DEAD_TOKEN, HTML_PAGE, FakeClaude, FakeResponse, image, status
from .git_repo import SCRIPT, block_commits, break_pushes, committed, fake_checkout, git, subjects

SYSTEMD_UNIT = SCRIPT.parent.parent / "systemd" / "claude-backup.service"
FAILED_AND_NOTIFIED = 80
P = "p1"
CHAT, CHAT_MD = "chat-1", "personal/project/conversations/plans-chat-1.md"
GOOD = r"backup [^ ]+"
ORG_2 = "org-2"
# Where the client notes which organization everything in a folder came from.
ORG_RECORDS = {
    "personal/.claude-pull-orgs.json",
    "personal/conversations/.claude-pull-orgs.json",
}
ORG_2_FILES = {
    "personal/second/project.md",
    "personal/second/docs/other.md",
    "personal/second/conversations/work-chat-2.md",
    "personal/conversations/there-there-1.md",
    "personal/memory/org-2/profile.md",
}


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
    fake.add_memory("/profile.md", "profile")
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
def second_org(server):
    """A second organization, with something of everything a backup keeps."""
    server.orgs[ORG_2] = ["chat"]
    server.add_project("p2", "Second", org=ORG_2)
    server.add_doc("p2", "doc-2", "other.md", content="other")
    server.add_chat("chat-2", "work", project="p2", org=ORG_2)
    server.add_chat("there-1", "there", org=ORG_2)
    server.add_memory("/profile.md", "profile", org=ORG_2)


def _unit_settings() -> dict[str, str]:
    """The [Service] section of the unit."""
    lines = SYSTEMD_UNIT.read_text().partition("[Service]")[2].splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")


def _claude_backup(monkeypatch, *args: str) -> int:
    """The command as installed. Returns its exit code."""
    monkeypatch.setattr(sys, "argv", ["claude-backup", *args])
    with pytest.raises(SystemExit) as exit_info:
        backup.main()
    return exit_info.value.code


@pytest.fixture
def new_unit_night(server, out, monkeypatch):
    """One night under the unit in this checkout: its ExecStart, then its ExecStopPost."""
    unit = _unit_settings()
    args = unit["ExecStart"].partition("uv run claude-backup")[2].split()
    stop_post = SCRIPT.parent / Path(unit["ExecStopPost"]).name

    def run() -> int:
        code = _claude_backup(monkeypatch, *args)
        result = {"SERVICE_RESULT": "exit-code" if code else "success", "EXIT_STATUS": str(code)}
        subprocess.run([str(stop_post)], env={**os.environ, **result}, check=True)
        return code

    return run


@pytest.fixture
def old_unit_night(server, out, monkeypatch):
    """One night under the unit as it was before `--commit`, which systemd keeps using until a
    daemon-reload: no arguments, and an ExecStartPost that only follows an exit 0."""

    def run() -> int:
        return _claude_backup(monkeypatch) or subprocess.run([str(SCRIPT)]).returncode

    return run


@pytest.fixture(params=["old_unit_night", "new_unit_night"])
def night(request):
    """One night. A good or a failed one must end the same under either unit."""
    return request.getfixturevalue(request.param)


def _assert_history(out: Path, *patterns: str) -> None:
    found = subjects(out)
    assert len(found) == len(patterns), found
    for subject, pattern in zip(found, patterns, strict=True):
        assert re.fullmatch(pattern, subject), subject


def test_the_unit_only_runs_what_the_nights_here_run():
    unit = _unit_settings()

    assert [key for key in unit if key.startswith("Exec")] == ["ExecStart", "ExecStopPost"]
    assert unit["ExecStart"].endswith("uv run claude-backup --commit")
    assert os.access(SCRIPT.parent / Path(unit["ExecStopPost"]).name, os.X_OK)


def test_the_unit_starts_without_its_env_file_and_never_runs_forever():
    """Without the file, Python starts anyway and says that no account is configured."""
    unit = _unit_settings()

    assert unit["EnvironmentFile"].startswith("-/")
    assert unit["TimeoutStartSec"] == "6h"  # a oneshot has no limit by default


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
    assert notified() == []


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

    assert night() == FAILED_AND_NOTIFIED

    _assert_history(out, _partial(1))
    assert "personal/project/docs/notes.md" in committed(out)
    assert git(out, "status", "--porcelain") == ""
    [message] = notified()
    header, failure = message.splitlines()
    assert header == "1 failure(s):"
    assert failure.startswith(label)
    assert failure.endswith("http (500)")


def test_a_doc_without_content_fails_the_night(night, server, out, notified):
    server.add_doc(P, "doc-2", "empty.md")

    assert night() == FAILED_AND_NOTIFIED

    _assert_history(out, _partial(1))
    assert "doc empty.md [doc-2]: content missing" in notified()[0]


@pytest.mark.parametrize("project", [P, None], ids=["in a project", "standalone"])
def test_an_answer_that_is_not_an_image_is_one_failure(night, server, out, notified, project):
    server.add_chat("pic-1", "pic", project=project, files=[image("img-1")])
    server.faults["/files/img-1/preview"] = HTML_PAGE

    assert night() == FAILED_AND_NOTIFIED

    _assert_history(out, _partial(1))
    assert len(notified()[0].splitlines()) == 2
    assert "image" in notified()[0]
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

    assert night() == FAILED_AND_NOTIFIED
    assert subjects(out) == []
    assert [path.name for path in out.iterdir()] == [".git"]  # a repo without commits

    server.faults.clear()
    assert night() == 0  # and that doesn't bother the next night
    _assert_history(out, GOOD)
    server.faults["/api/"] = fault

    assert night() == FAILED_AND_NOTIFIED
    _assert_history(out, GOOD)
    assert len(notified()) == 2


def test_what_was_saved_before_the_token_died_is_committed(night, server, out, notified):
    server.add_project("p2", "Second")
    server.token_dies_at = "/projects/p2"

    assert night() == FAILED_AND_NOTIFIED

    _assert_history(out, _partial(1))
    assert CHAT_MD in committed(out)
    assert len(notified()) == 1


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
    assert notified() == []


@pytest.mark.parametrize("commit", [Commit.IF_FAILED, Commit.ALWAYS])
@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_backup_folder_never_commits_the_checkout(
    server, tmp_path, monkeypatch, blank, commit
):
    """The unit runs in the checkout of a public repo, and a blank path means "here"."""
    checkout = tmp_path / "checkout"
    monkeypatch.setattr(backup, "_COMMIT_SCRIPT", fake_checkout(checkout))
    monkeypatch.setattr(backup.time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("CLAUDE_BACKUP_DIR", blank)
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_PERSONAL", "synthetic-token")
    monkeypatch.chdir(checkout)
    server.faults[f"/{CHAT}?"] = status(500)

    assert backup.run_backup(commit=commit) == FAILED_AND_NOTIFIED

    assert subjects(checkout) == ["source"]
    assert not (checkout / "personal").exists()
    _assert_history(checkout / "claude-backup", _partial(1))


def test_a_failed_run_without_commit_leaves_the_files_uncommitted(server, out, monkeypatch):
    server.faults[f"/{CHAT}?"] = status(500)

    assert _claude_backup(monkeypatch, "--no-commit") == FAILED_AND_NOTIFIED

    assert (out / "personal/project/project.md").exists()
    assert not (out / ".git").exists()


def test_a_good_manual_run_does_not_commit(server, out, monkeypatch):
    assert _claude_backup(monkeypatch) == 0

    assert not (out / ".git").exists()


# ------------------------------------------------------------- the snapshot wasn't made


@pytest.fixture
def mirror(tmp_path, monkeypatch) -> Path:
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(mirror)], check=True)
    monkeypatch.setenv("CLAUDE_BACKUP_MIRROR", str(mirror))
    return mirror


def _assert_says_nothing_of_the_disk(message: str, out: Path) -> None:
    """Git's own words can hold a file name, which is a chat's title."""
    for private in ("fatal", ".git", "plans", str(out)):
        assert private not in message


def test_a_failed_commit_after_a_good_pull_fails_the_night(new_unit_night, out, notified):
    new_unit_night()
    block_commits(out)

    assert new_unit_night() == FAILED_AND_NOTIFIED

    _assert_history(out, GOOD)
    [message] = notified()
    assert message.startswith("1 failure(s):\nsnapshot: ")
    _assert_says_nothing_of_the_disk(message, out)


def test_a_failed_push_after_a_good_pull_fails_the_night(new_unit_night, out, mirror, notified):
    break_pushes(mirror)

    assert new_unit_night() == FAILED_AND_NOTIFIED

    _assert_history(out, GOOD)
    [message] = notified()
    assert message.startswith("1 failure(s):\nmirror: ")
    _assert_says_nothing_of_the_disk(message, out)


def test_a_push_that_hangs_ends_and_fails_the_night(
    new_unit_night, out, mirror, notified, monkeypatch
):
    monkeypatch.setenv("CLAUDE_BACKUP_PUSH_TIMEOUT", "1s")
    break_pushes(mirror, "sleep 20")

    assert new_unit_night() == FAILED_AND_NOTIFIED

    _assert_history(out, GOOD)
    assert "mirror: " in notified()[0]


@pytest.mark.parametrize("step", ["commit", "push"])
def test_the_old_unit_fails_too_if_the_snapshot_was_not_made(old_unit_night, out, mirror, step):
    """Its ExecStartPost can't notify, but the service is no longer green."""
    old_unit_night()
    block_commits(out) if step == "commit" else break_pushes(mirror)

    assert old_unit_night() != 0


def test_a_failed_commit_and_push_after_a_failed_pull_are_in_the_same_notification(
    night, server, out, mirror, notified
):
    break_pushes(mirror)
    night()  # so the mirror misses a snapshot
    block_commits(out)
    server.add_chat("new-1", "new")  # so there is something to commit
    server.add_chat("chat-2", "other")
    server.faults["/chat-2?"] = status(500)

    assert night() == FAILED_AND_NOTIFIED

    message = notified()[-1]
    header, *failures = message.splitlines()
    assert header == "3 failure(s):"
    assert [failure.partition(":")[0] for failure in failures] == [
        "snapshot",
        "mirror",
        "personal/conversations",
    ]


def test_a_failed_commit_is_not_cut_from_a_long_notification(night, server, out, notified):
    night()
    block_commits(out)
    for i in range(12):
        server.add_chat(f"bad-{i}", "bad")
    server.add_chat("new-1", "new")
    server.faults["/bad-"] = status(500)

    assert night() == FAILED_AND_NOTIFIED

    [message] = notified()
    assert message.startswith("13 failure(s):\nsnapshot: ")
    assert message.endswith("and 3 more, see the log")


def test_an_unplugged_mirror_is_a_good_night(night, out, tmp_path, notified, monkeypatch):
    monkeypatch.setenv("CLAUDE_BACKUP_MIRROR", str(tmp_path / "unplugged/mirror.git"))

    assert night() == 0

    _assert_history(out, GOOD)
    assert notified() == []


def test_a_first_night_that_saves_nothing_is_one_failure(night, server, out, mirror, notified):
    server.faults["/api/"] = DEAD_TOKEN

    assert night() == FAILED_AND_NOTIFIED

    assert subjects(out) == []
    assert notified()[0].startswith("1 failure(s):\npersonal: ")


@pytest.mark.parametrize(
    "script", [Path("/nonexistent/commit-backup.sh"), Path("/usr/bin/false")], ids=lambda p: p.name
)
def test_a_commit_script_that_cannot_run_fails_the_night(
    server, out, notified, monkeypatch, script
):
    monkeypatch.setattr(backup, "_COMMIT_SCRIPT", script)

    assert _claude_backup(monkeypatch, "--commit") == FAILED_AND_NOTIFIED

    assert notified()[0].startswith("1 failure(s):\nsnapshot: ")


def test_a_commit_script_that_is_killed_does_not_say_what_it_cannot_know(
    server, out, notified, monkeypatch, tmp_path
):
    """It may have been killed after the commit, while it pushed."""
    script = tmp_path / "commit-backup.sh"
    script.write_text(f'#!/bin/sh\n"{SCRIPT}"\nkill -9 $$\n')
    script.chmod(0o755)
    monkeypatch.setattr(backup, "_COMMIT_SCRIPT", script)

    assert _claude_backup(monkeypatch, "--commit") == FAILED_AND_NOTIFIED

    _assert_history(out, GOOD)
    [message] = notified()
    assert message.startswith("1 failure(s):\nsnapshot: ")
    assert "was killed" in message
    assert "nothing was committed" not in message


# ------------------------------------------------------------- nothing could even start


def test_a_night_without_tokens_notifies_and_leaves_nothing_behind(
    new_unit_night, notified, tmp_path, monkeypatch
):
    """Without the unit's env file there is no backup folder either, only the default one."""
    monkeypatch.delenv("CLAUDE_BACKUP_TOKEN_PERSONAL")
    monkeypatch.delenv("CLAUDE_BACKUP_DIR")
    monkeypatch.chdir(tmp_path)

    assert new_unit_night() == FAILED_AND_NOTIFIED

    [message] = notified()
    assert "CLAUDE_BACKUP_TOKEN_" in message
    assert list(tmp_path.iterdir()) == []


def test_a_backup_folder_that_cannot_be_used_notifies(new_unit_night, out, notified):
    out.write_text("a file, not a folder")

    assert new_unit_night() == FAILED_AND_NOTIFIED

    assert "backup folder" in notified()[0]


def test_a_notification_that_did_not_get_through_is_not_taken_as_shown(
    server, out, notified, monkeypatch, caplog
):
    """The exit code leaves it to the unit's ExecStopPost to try again."""
    server.faults[f"/{CHAT}?"] = status(500)
    monkeypatch.setenv("FAKE_NOTIFY_SEND_FAILS", "1")

    assert _claude_backup(monkeypatch, "--commit") == 1

    assert notified() == []
    assert "notification" in caplog.text


def test_a_crash_notifies_once(new_unit_night, notified, monkeypatch):
    def crash(*_args, **_kwargs):
        sys.exit(1)  # what the interpreter does after an unexpected error

    monkeypatch.setattr(backup, "run_backup", crash)

    assert new_unit_night() == 1

    assert len(notified()) == 1


def test_a_machine_without_an_author_is_told_that_the_commit_failed(
    new_unit_night, out, notified, machine
):
    machine("[user]\n\tuseConfigOnly = true\n", identity=False)

    assert new_unit_night() == FAILED_AND_NOTIFIED

    assert subjects(out) == []
    assert notified() == [
        "1 failure(s):\nsnapshot: the commit failed, so tonight's changes are not in the history"
    ]


# ----------------------------------------------------------------------- two runs at once


@pytest.mark.parametrize("second", list(Commit))
def test_a_run_stops_if_another_one_is_working_on_the_same_folder(
    new_unit_night, server, out, notified, monkeypatch, second
):
    pull = backup.backup_account
    codes: list[int] = []

    def pull_with_company(*args, **kwargs):
        if not codes:
            codes.append(0)  # the second run must not start a third
            before = len(server.requested)
            codes[0] = backup.run_backup(commit=second)
            assert len(server.requested) == before
            assert list(out.iterdir()) == []
        return pull(*args, **kwargs)

    monkeypatch.setattr(backup, "backup_account", pull_with_company)

    assert new_unit_night() == 0

    assert codes == [FAILED_AND_NOTIFIED]
    [message] = notified()
    assert "another backup is running" in message
    _assert_history(out, GOOD)
    assert CHAT_MD in committed(out)


def test_a_killed_run_never_blocks_the_next_one(new_unit_night, out):
    """Not even while something it started, like a stuck push, is still alive."""
    code = """
import subprocess, sys, time
from pathlib import Path
from claude_web_backup.backup import _lock
held = _lock(Path(sys.argv[1]))
child = subprocess.Popen(["sleep", "30"], stdout=subprocess.DEVNULL)
print(child.pid, flush=True)
time.sleep(30)
"""
    run = subprocess.Popen(
        [sys.executable, "-c", code, str(out)], stdout=subprocess.PIPE, text=True
    )
    child = int(run.stdout.readline())
    try:
        assert new_unit_night() == FAILED_AND_NOTIFIED  # it does hold the lock

        run.kill()
        run.wait()
        os.kill(child, 0)  # still alive

        assert new_unit_night() == 0
    finally:
        run.kill()
        os.kill(child, signal.SIGKILL)
        run.stdout.close()


# --------------------------------------------------- incomplete answers and organizations


def _asked_for_chat(server: FakeClaude) -> bool:
    return any(f"/chat_conversations/{CHAT}?" in url for url in server.requested)


def test_a_night_commits_which_organization_everything_came_from(night, out, notified):
    assert night() == 0
    assert committed(out) >= ORG_RECORDS

    assert night() == 0

    _assert_history(out, GOOD, GOOD)
    assert git(out, "diff", "--name-only", "HEAD~1", "HEAD") == ""
    assert notified() == []


def test_a_chat_without_its_messages_fails_the_night_and_keeps_the_old_copy(
    night, server, out, notified
):
    night()
    old = (out / CHAT_MD).read_text()
    server.add_chat(CHAT, "plans", project=P, updated_at="t2")
    del server.conversations[CHAT]["chat_messages"]

    assert night() == FAILED_AND_NOTIFIED

    assert (out / CHAT_MD).read_text() == old
    [message] = notified()
    assert message.splitlines() == [
        "1 failure(s):",
        f"personal/project: conversation plans-chat-1.md [{CHAT}]: malformed (ValueError)",
    ]


def test_a_chat_with_a_part_missing_is_saved_marked_and_asked_for_until_it_is_whole(
    night, server, out, notified
):
    parts = server.conversations[CHAT]["chat_messages"][0]["content"]
    parts.append({"type": "text"})  # a text block without its text

    for _night in range(2):
        server.requested.clear()
        assert night() == 0
        assert _asked_for_chat(server)
        assert '[Not shown: block of type "text"]' in git(out, "show", f"HEAD:{CHAT_MD}")
    assert notified() == []

    parts[1]["text"] = "the rest"
    night()
    assert "the rest" in git(out, "show", f"HEAD:{CHAT_MD}")
    server.requested.clear()
    night()
    assert not _asked_for_chat(server)


@pytest.mark.parametrize(
    ("capabilities", "reason"),
    [(None, "malformed (capabilities)"), (["api"], "listing gone (no chat)")],
    ids=["no capabilities", "no chat any more"],
)
def test_a_skipped_organization_is_one_failure_every_night_and_loses_nothing(
    night, server, second_org, out, notified, monkeypatch, capabilities, reason
):
    monkeypatch.setenv("CLAUDE_BACKUP_PRUNE", "1")
    night()
    server.orgs[ORG_2] = capabilities
    del server.conversations["alone-1"]  # deleted on the web, in the organization that is fine

    for _night in range(2):
        assert night() == FAILED_AND_NOTIFIED
        assert notified()[-1].splitlines() == [
            "1 failure(s):",
            f"personal: organization {ORG_2}: {reason}",
        ]

    assert committed(out) >= ORG_2_FILES
    assert "personal/conversations/alone-alone-1.md" not in committed(out)


def test_the_only_organization_without_capabilities_changes_nothing(
    night, server, out, notified, monkeypatch
):
    monkeypatch.setenv("CLAUDE_BACKUP_PRUNE", "1")
    night()
    before = committed(out)
    server.orgs["org-1"] = None

    assert night() == FAILED_AND_NOTIFIED

    assert committed(out) == before
    assert git(out, "status", "--porcelain") == ""
    assert "no organization with chats" in notified()[0]
    assert "org-1" in notified()[0]


def test_an_organization_listed_as_something_else_than_an_object_changes_nothing(
    night, server, second_org, out, notified, monkeypatch
):
    monkeypatch.setenv("CLAUDE_BACKUP_PRUNE", "1")
    night()
    before = committed(out)
    healthy = {"uuid": "org-1", "name": "org-1", "capabilities": ["chat"]}
    server.faults["api/organizations"] = FakeResponse.of([healthy, ORG_2])
    server.requested.clear()

    assert night() == FAILED_AND_NOTIFIED

    assert server.requested == ["https://claude.ai/api/organizations"]
    assert committed(out) == before
    assert git(out, "status", "--porcelain") == ""
    [message] = notified()
    assert message.splitlines() == [
        "1 failure(s):",
        "personal: claude.ai sent the organizations, but one isn't an object",
    ]


def test_a_manifest_that_cannot_be_looked_at_fails_the_night_and_changes_nothing(
    night, server, out, notified
):
    night()
    manifest = out / "personal" / ".claude-pull-manifest.json"
    manifest.unlink()
    manifest.symlink_to("x" * 300)  # following it is a disk error, not "nothing there"
    git(out, "add", "-A")
    git(out, "commit", "--quiet", "-m", "arranged")
    head = git(out, "rev-parse", "HEAD")
    server.add_chat("new-1", "new")

    assert night() == FAILED_AND_NOTIFIED

    [message] = notified()
    assert message.startswith("1 failure(s):\npersonal: ")
    assert manifest.is_symlink()
    assert git(out, "rev-parse", "HEAD") == head
    assert git(out, "status", "--porcelain") == ""


def test_an_organization_that_only_the_projects_remember_is_still_reported(
    night, server, second_org, out, notified
):
    """The first night never got to note it for the chats, and it has no memory files."""
    del server.memory[ORG_2, "/profile.md"]
    server.faults["/chat_conversations?"] = status(500)  # the standalone listing
    assert night() == FAILED_AND_NOTIFIED
    server.faults.clear()
    server.orgs[ORG_2] = ["api"]

    for _night in range(2):
        assert night() == FAILED_AND_NOTIFIED
        assert notified()[-1].splitlines() == [
            "1 failure(s):",
            f"personal: organization {ORG_2}: listing gone (no chat)",
        ]


# ----------------------------------------------------------------------- retrying a project

# What fails a project -> the URL that does: the pull stops halfway, or only its project.md is
# missed.
FAILS_A_PROJECT = {"docs listing": "/projects/{}/docs", "memory": "?project_uuid={}&"}


def _at_the_retry_wait(monkeypatch, server, change) -> list[int]:
    """Calls `change` when the run waits to retry. Returns how much had been asked by then."""
    asked: list[int] = []

    def sleep(seconds: float) -> None:
        if seconds == backup._PROJECT_RETRY_BACKOFF_SECONDS:
            asked.append(len(server.requested))
            change()

    monkeypatch.setattr(backup.time, "sleep", sleep)
    return asked


def _tree(root: Path) -> dict[str, bytes]:
    """Every file of a backup folder, manifests included."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


@pytest.mark.parametrize("prune", ["", "1"], ids=["keeping", "pruning"])
@pytest.mark.parametrize("project", [P, "p2"], ids=["org-1", "org-2"])
@pytest.mark.parametrize("what", FAILS_A_PROJECT)
def test_a_retried_project_ends_like_a_clean_pull_and_nothing_else_is_asked_again(
    night, server, second_org, out, tmp_path, monkeypatch, notified, what, project, prune
):
    monkeypatch.setenv("CLAUDE_BACKUP_PRUNE", prune)
    clean = tmp_path / "clean"
    server.add_doc(project, "doc-gone", "gone.md", content="deleted on the web later")
    night()
    _claude_backup(monkeypatch, "--out", str(clean))
    server.docs[project].pop()
    _claude_backup(monkeypatch, "--out", str(clean))
    server.faults[FAILS_A_PROJECT[what].format(project)] = status(500)
    waited = _at_the_retry_wait(monkeypatch, server, server.faults.clear)

    assert night() == 0

    assert _tree(out) == _tree(clean)
    after = server.requested[waited[0] :]
    standalone = next(i for i, url in enumerate(after) if "/chat_conversations?" in url)
    retry = after[:standalone]
    assert retry
    assert all(project in url for url in retry), retry
    assert notified() == []


def test_the_retry_cannot_break_a_project_that_was_fine(
    night, server, second_org, monkeypatch, notified
):
    def fail_the_other_one() -> None:
        server.faults.clear()
        server.faults["/projects/p2"] = status(500)

    server.faults[f"/projects/{P}/docs"] = status(500)
    _at_the_retry_wait(monkeypatch, server, fail_the_other_one)

    assert night() == 0

    assert notified() == []


def test_a_project_that_fails_twice_is_one_line_and_a_partial_commit(
    night, server, second_org, out, notified
):
    server.faults[f"/projects/{P}/docs"] = status(500)

    assert night() == FAILED_AND_NOTIFIED

    _assert_history(out, _partial(1))
    assert sum(f"/projects/{P}/docs" in url for url in server.requested) == 2
    assert "personal/second/project.md" in committed(out)
    assert notified()[0].splitlines() == [
        "1 failure(s):",
        f"personal/project: project Project [{P}]: http (500)",
    ]


# -------------------------------------------------------------- what counts as a backup folder

NOT_A_BACKUP = (
    "the backup folder has other things in it and no earlier backup, so nothing was saved. "
    "Set CLAUDE_BACKUP_DIR to your backup, or to a new or empty folder."
)


def _everything_in(folder: Path) -> dict[str, bytes]:
    """Every file and folder in it, `.git` included."""
    return {
        str(path.relative_to(folder)): path.read_bytes() if path.is_file() else b""
        for path in folder.rglob("*")
    }


@pytest.fixture
def wrong_folder(request, server, tmp_path, monkeypatch) -> Path:
    """A folder that isn't a backup, which CLAUDE_BACKUP_DIR points at by mistake."""
    folder = tmp_path / "wrong"
    folder.mkdir()
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_PERSONAL", "synthetic-token")
    match getattr(request, "param", "other files"):
        case "other files":
            (folder / "docs").mkdir()
            (folder / "docs" / "taxes.txt").write_text("private")
        case "a link":
            (folder / "elsewhere").symlink_to(tmp_path)
        case "another repo":
            (folder / "main.py").write_text("code")
            git(folder, "init", "--quiet")
            git(folder, "add", "-A")
            git(folder, "commit", "--quiet", "-m", "code")
        case inside:  # a folder inside a real backup
            _claude_backup(monkeypatch, "--out", str(folder / "backup"))
            server.requested.clear()
            folder = folder / "backup" / inside
    monkeypatch.setenv("CLAUDE_BACKUP_DIR", str(folder))
    return folder


@pytest.mark.parametrize(
    "wrong_folder",
    [
        "other files",
        "a link",
        "another repo",
        "personal",
        "personal/project",
        "personal/conversations",
        "personal/memory",
    ],
    indirect=True,
)
@pytest.mark.parametrize("args", [("--commit",), ("--no-commit",), ()], ids=str)
def test_a_folder_that_is_not_a_backup_is_left_alone(
    server, wrong_folder, monkeypatch, notified, args
):
    before = _everything_in(wrong_folder)

    assert _claude_backup(monkeypatch, *args) == FAILED_AND_NOTIFIED

    assert server.requested == []
    assert _everything_in(wrong_folder) == before
    assert notified() == [f"1 failure(s):\n{NOT_A_BACKUP}"]


def test_a_memory_folder_is_refused_if_the_account_records_cannot_be_followed(
    new_unit_night, server, out, monkeypatch, notified
):
    new_unit_night()
    memory = out / "personal" / "memory"
    for name in (".claude-pull-manifest.json", ".claude-pull-orgs.json"):
        (memory.parent / name).unlink()
        (memory.parent / name).symlink_to("x" * 300)
    monkeypatch.setenv("CLAUDE_BACKUP_DIR", str(memory))
    server.requested.clear()
    before = _everything_in(memory)

    assert new_unit_night() == FAILED_AND_NOTIFIED

    assert server.requested == []
    assert _everything_in(memory) == before
    assert notified() == [f"1 failure(s):\n{NOT_A_BACKUP}"]


@pytest.fixture
def unreadable():
    """Makes a folder that can't be looked into, like a disk's lost+found."""
    folders: list[Path] = []

    def make(folder: Path) -> None:
        folder.mkdir()
        folder.chmod(0)
        folders.append(folder)

    yield make
    for folder in folders:
        folder.chmod(0o755)


def test_a_backup_next_to_a_folder_that_cannot_be_read_is_still_one(
    new_unit_night, out, unreadable
):
    new_unit_night()
    unreadable(out / "lost+found")

    assert new_unit_night() == 0


def test_a_folder_that_cannot_be_read_is_not_taken_for_an_empty_one(
    server, out, monkeypatch, notified, unreadable
):
    out.mkdir()
    unreadable(out / "private")

    assert _claude_backup(monkeypatch, "--commit") == FAILED_AND_NOTIFIED

    assert server.requested == []
    assert notified() == [f"1 failure(s):\n{NOT_A_BACKUP}"]


def test_the_checkout_is_refused_before_anything_is_pulled_into_it(
    server, tmp_path, monkeypatch, notified
):
    checkout = tmp_path / "checkout"
    monkeypatch.setattr(backup, "_COMMIT_SCRIPT", fake_checkout(checkout))
    monkeypatch.setenv("CLAUDE_BACKUP_DIR", str(checkout))
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_PERSONAL", "synthetic-token")
    before = _everything_in(checkout)

    assert _claude_backup(monkeypatch, "--commit") == FAILED_AND_NOTIFIED

    assert server.requested == []
    assert _everything_in(checkout) == before


def test_a_one_off_copy_can_go_into_any_folder(server, wrong_folder, monkeypatch):
    assert _claude_backup(monkeypatch, "--out", str(wrong_folder)) == 0

    assert (wrong_folder / "personal/project/project.md").exists()


@pytest.mark.parametrize("what", ["nothing", "empty folders", "a repo"])
def test_a_new_folder_is_backed_up_into(new_unit_night, out, what):
    if what != "nothing":
        (out / "personal" / "project").mkdir(parents=True)
    if what == "a repo":
        git(out, "init", "--quiet")

    assert new_unit_night() == 0

    assert CHAT_MD in committed(out)


@pytest.mark.parametrize("client", ["current", "without organization records"])
def test_an_earlier_backup_is_recognised_without_its_history(
    new_unit_night, out, monkeypatch, client
):
    """As the first night after the backup was moved, or made before it was a git repo."""
    _claude_backup(monkeypatch, "--out", str(out))
    if client != "current":
        for record in out.rglob(".claude-pull-orgs.json"):
            record.unlink()
    (out / "my-notes.txt").write_text("kept beside the backup")

    assert new_unit_night() == 0

    assert {CHAT_MD, "my-notes.txt"} <= committed(out)


# ---------------------------------------------------------------- leftovers of a killed run


def test_what_a_killed_run_left_half_written_is_not_in_the_next_snapshot(
    new_unit_night, out, tmp_path, caplog
):
    new_unit_night()
    old = out / "personal/project/docs/.claude-pull.part"
    old.write_text("half a doc")
    git(out, "add", "-A")
    git(out, "commit", "--quiet", "-m", "from before leftovers were deleted")
    new = [
        out / "personal/.claude-pull-manifest.json.tmp",
        out / "personal/conversations/.claude-pull.part",
    ]
    for leftover in new:
        leftover.write_text("half")
    # None of these is a leftover: a link, what is behind one, and git's own files.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / ".claude-pull.part").write_text("not ours")
    (out / "personal/linked").symlink_to(elsewhere)
    (out / "personal/.claude-pull.part").symlink_to(elsewhere / ".claude-pull.part")
    (out / ".git/.claude-pull.part").write_text("git's")
    caplog.set_level(logging.INFO, logger="claude_web_backup.backup")

    assert new_unit_night() == 0

    assert not any(path.exists() for path in [old, *new])
    assert {name for name in committed(out) if name.endswith((".part", ".tmp"))} == {
        "personal/.claude-pull.part"  # the link itself
    }
    assert (elsewhere / ".claude-pull.part").read_text() == "not ours"
    assert (out / ".git/.claude-pull.part").exists()
    [line] = [r.getMessage() for r in caplog.records if "half written" in r.getMessage()]
    assert "3 file(s)" in line
    assert "personal" not in line


def test_a_one_off_copy_deletes_nothing(server, wrong_folder, monkeypatch):
    (wrong_folder / ".claude-pull.part").write_text("someone's")

    _claude_backup(monkeypatch, "--out", str(wrong_folder))

    assert (wrong_folder / ".claude-pull.part").exists()


def test_a_run_that_will_not_commit_deletes_nothing(server, out, monkeypatch):
    _claude_backup(monkeypatch, "--commit")
    leftover = out / "personal/.claude-pull.part"
    leftover.write_text("half")

    assert _claude_backup(monkeypatch, "--no-commit") == 0

    assert leftover.exists()


def test_a_first_run_killed_at_its_first_file_does_not_block_the_next(new_unit_night, out):
    (out / "personal").mkdir(parents=True)
    (out / "personal/.claude-pull.part").write_text("half a record")

    assert new_unit_night() == 0

    assert CHAT_MD in committed(out)


def test_a_half_written_file_is_not_taken_for_a_record(server, out, monkeypatch, tmp_path):
    """Or a project's folder would make the folder above it look like a backup."""
    _claude_backup(monkeypatch, "--out", str(out))
    (out / "personal/project/.claude-pull.part").write_text("half a project.md")
    monkeypatch.setenv("CLAUDE_BACKUP_DIR", str(out / "personal"))

    assert _claude_backup(monkeypatch) == FAILED_AND_NOTIFIED


@pytest.mark.parametrize("slug", ["conversations", "docs", "files", "memory"])
def test_an_account_named_like_a_folder_inside_a_backup_is_refused(
    server, out, monkeypatch, notified, slug
):
    """Its folder would not be taken for an account's, so the next run would refuse the backup."""
    monkeypatch.setenv(f"CLAUDE_BACKUP_TOKEN_{slug.upper()}", "synthetic-token")

    assert _claude_backup(monkeypatch, "--commit") == FAILED_AND_NOTIFIED

    assert server.requested == []
    assert not out.exists()
    assert notified() == [
        f"1 failure(s):\nno account can be named {slug}, so nothing was saved. Rename "
        f"CLAUDE_BACKUP_TOKEN_{slug.upper()}, and the {slug} folder in the backup folder if "
        "there is one, to the same new name (the folder's in lowercase)."
    ]


@pytest.fixture
def read_only():
    """Makes a folder that nothing can be deleted from, until the test is over."""
    folders: list[Path] = []

    def make(folder: Path) -> None:
        folder.chmod(0o555)
        folders.append(folder)

    yield make
    for folder in folders:
        if folder.exists():
            folder.chmod(0o755)


def test_a_deleted_project_whose_folder_stays_is_reported_until_it_can_be_removed(
    new_unit_night, server, out, notified, caplog, monkeypatch, read_only
):
    monkeypatch.setenv("CLAUDE_BACKUP_PRUNE", "1")
    server.add_project("gone-p", "Gone")
    server.add_doc("gone-p", "gone-doc", "old.md", content="old")
    server.add_chat("gone-chat", "old", project="gone-p")
    new_unit_night()
    folder = out / "personal/gone"
    del server.projects["gone-p"], server.conversations["gone-chat"]
    read_only(folder / "docs")
    server.requested.clear()
    caplog.set_level(logging.INFO, logger="claude_web_backup.backup")

    assert new_unit_night() == FAILED_AND_NOTIFIED

    assert notified() == [
        "1 failure(s):\npersonal/gone: project gone [gone-p]: "
        "local file (EACCES, folder not removed)"
    ]
    assert "Backed up personal/project" in caplog.text
    assert "Backed up personal/gone" not in caplog.text
    assert not [url for url in server.requested if "gone-" in url]
    _assert_history(out, _partial(1), GOOD)
    assert "personal/gone/docs/old.md" in committed(out)

    (folder / "docs").chmod(0o755)

    assert new_unit_night() == 0

    assert not folder.exists()
    assert not [name for name in committed(out) if name.startswith("personal/gone/")]

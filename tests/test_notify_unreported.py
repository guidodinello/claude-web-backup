"""scripts/notify-unreported.sh, with the variables systemd gives an ExecStopPost."""

import os
import subprocess

import pytest

from .git_repo import SCRIPT

NOTIFY = SCRIPT.parent / "notify-unreported.sh"


def _stop_post(**variables: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in ("SERVICE_RESULT", "EXIT_STATUS")}
    return subprocess.run(
        [str(NOTIFY)], env={**env, **variables}, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(
    ("result", "status"),
    [("success", "0"), ("exit-code", "80")],
    ids=["good night", "claude-backup already notified"],
)
def test_it_is_quiet_when_there_is_nothing_new_to_say(notified, result, status):
    assert _stop_post(SERVICE_RESULT=result, EXIT_STATUS=status).returncode == 0

    assert notified() == []


# Every other result in systemd.exec(5).
@pytest.mark.parametrize(
    ("result", "status"),
    [
        ("exit-code", "1"),  # Python crashed, or its own notification failed
        ("exit-code", "2"),  # uv could not start it
        ("exit-code", "203"),  # there is no uv
        ("signal", "KILL"),
        ("core-dump", "SEGV"),
        ("timeout", "TERM"),
        ("oom-kill", "KILL"),
        ("watchdog", "ABRT"),
        ("protocol", "0"),
        ("start-limit-hit", ""),
        ("resources", ""),
        ("exec-condition", "1"),
    ],
)
def test_it_notifies_what_nobody_else_could(notified, result, status):
    assert _stop_post(SERVICE_RESULT=result, EXIT_STATUS=status).returncode == 0

    [message] = notified()
    assert "failed, did not start or was cut short" in message  # it can't know which
    assert result in message
    assert "journalctl --user -u claude-backup.service" in message


def test_it_notifies_if_systemd_says_nothing(notified):
    _stop_post()

    assert len(notified()) == 1


def test_a_notification_that_fails_is_in_the_log(notified):
    done = _stop_post(SERVICE_RESULT="signal", EXIT_STATUS="KILL", FAKE_NOTIFY_SEND_FAILS="1")

    assert done.returncode != 0
    assert "notification" in done.stderr

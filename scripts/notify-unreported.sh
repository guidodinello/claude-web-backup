#!/usr/bin/env bash
# The systemd unit's ExecStopPost: notifies the failed runs that claude-backup couldn't.
#
# That is a run that never started (no uv, or no network to download something), that was cut
# short (a crash, a kill, no memory, the unit's time limit), or that failed and couldn't show its
# own notification. From here they can't be told apart, so the text doesn't try: the log can.
# systemd calls this however the run ended, with SERVICE_RESULT and EXIT_STATUS set: see
# systemd.exec(5).
set -uo pipefail

# claude-backup's own code for "failed, and the user was already told" (backup.py).
ALREADY_NOTIFIED=80

result="${SERVICE_RESULT:-unknown}"
status="${EXIT_STATUS:-none}"

if [[ "$result" == success ]]; then
    exit 0
fi
if [[ "$result" == exit-code && "$status" == "$ALREADY_NOTIFIED" ]]; then
    exit 0
fi

if ! timeout 10 notify-send "Claude backup failed" \
    "The backup failed, did not start or was cut short (result: $result, status: $status).
See: journalctl --user -u claude-backup.service"; then
    echo "error: could not show the desktop notification (result: $result, status: $status)" >&2
    exit 1
fi

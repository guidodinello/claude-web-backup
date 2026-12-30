"""Reads what `scripts/commit-backup.sh` left in a real git repo."""

import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "commit-backup.sh"


def fake_checkout(path: Path) -> Path:
    """A throwaway clone-like folder of this repo, holding a copy of the script. Returns that
    copy, so a test can point the backup at the checkout without risking the real one."""
    script = path / "scripts" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    git(path, "init", "--quiet")
    git(path, "add", "-A")
    git(path, "commit", "--quiet", "-m", "source")
    (path / "unfinished.py").write_text("an edit nobody asked to commit")
    return script


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout


def subjects(repo: Path) -> list[str]:
    """The subject of every commit, newest first. Empty without a repo or before the first."""
    if not (repo / ".git").is_dir() or not git(repo, "for-each-ref"):
        return []
    return git(repo, "log", "--format=%s").splitlines()


def committed(repo: Path) -> set[str]:
    """Every file in the last snapshot."""
    return set(git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())


def block_commits(repo: Path) -> None:
    """What a power cut in the middle of a commit leaves: every later one fails."""
    (repo / ".git" / "index.lock").touch()


def break_pushes(mirror: Path, command: str = "exit 1") -> None:
    """The mirror is there, but `command` runs on every push to it: by default it refuses."""
    hook = mirror / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{command}\n")
    hook.chmod(0o755)

"""Reads what `scripts/commit-backup.sh` left in a real git repo."""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "commit-backup.sh"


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

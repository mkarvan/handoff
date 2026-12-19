"""Capture repository state via the git CLI (no third-party deps)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class GitState:
    root: Path | None = None
    branch: str = ""
    status: list[tuple[str, str]] = field(default_factory=list)  # (XY code, path)
    diff_stat: str = ""
    staged_stat: str = ""


def _git(cwd: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def repo_root(cwd: Path) -> Path | None:
    out = _git(cwd, "rev-parse", "--show-toplevel")
    return Path(out.strip()).resolve() if out and out.strip() else None


def parse_porcelain(text: str) -> list[tuple[str, str]]:
    entries = []
    for line in text.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:  # rename: "old -> new"
            path = path.split(" -> ", 1)[1]
        entries.append((code, path.strip('"')))
    return entries


def capture(cwd: Path) -> GitState:
    root = repo_root(cwd)
    if root is None:
        return GitState()
    branch = (_git(root, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
    if branch in ("", "HEAD"):  # unborn branch or detached HEAD
        branch = (_git(root, "symbolic-ref", "--short", "HEAD") or "").strip() or branch
    return GitState(
        root=root,
        branch=branch,
        status=parse_porcelain(_git(root, "status", "--porcelain=v1", "-uall") or ""),
        diff_stat=(_git(root, "diff", "--stat") or "").rstrip(),
        staged_stat=(_git(root, "diff", "--cached", "--stat") or "").rstrip(),
    )

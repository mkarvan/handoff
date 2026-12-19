"""Capture repository state via the git CLI (no third-party deps).

Collection failures are kept distinct from empty results: a field is ``None`` when git
could not produce it (timeout, error, missing binary) and an empty value only when git
succeeded and reported nothing.
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, NamedTuple

GIT_TIMEOUT = 15.0


class Deadline:
    """Overall time budget shared by several subprocess calls."""

    def __init__(self, seconds: float | None) -> None:
        self.end = None if seconds is None else time.monotonic() + seconds

    def timeout(self, cap: float = GIT_TIMEOUT) -> float:
        if self.end is None:
            return cap
        return max(0.0, min(cap, self.end - time.monotonic()))


class GitResult(NamedTuple):
    ok: bool
    out: bytes
    error: str


class StatusEntry(NamedTuple):
    code: str  # two-letter XY status
    path: str
    orig: str = ""  # source path for renames/copies


@dataclass
class GitState:
    root: Path | None = None
    branch: str = ""
    status: list[StatusEntry] | None = field(default_factory=list)
    diff_stat: str | None = ""
    staged_stat: str | None = ""
    error: str | None = None  # repository detection failed (not the same as "not a repo")
    errors: list[str] = field(default_factory=list)  # per-command collection failures


def _git(cwd: Path, *args: str, deadline: Deadline | None = None) -> GitResult:
    timeout = (deadline or Deadline(None)).timeout()
    if timeout <= 0:
        return GitResult(False, b"", f"git {args[0]} skipped: time budget exhausted")
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, timeout=timeout, check=False, env=env,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        if not cwd.is_dir():
            return GitResult(False, b"", f"directory not found: {cwd}")
        return GitResult(False, b"", f"git not available ({exc.strerror or exc})")
    except subprocess.TimeoutExpired:
        return GitResult(False, b"", f"git {args[0]} timed out after {timeout:.0f}s")
    except (OSError, subprocess.SubprocessError) as exc:
        return GitResult(False, b"", f"git {args[0]} failed: {exc}")
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        return GitResult(False, proc.stdout, msg[0] if msg else f"git {args[0]} exited {proc.returncode}")
    return GitResult(True, proc.stdout, "")


def find_root(cwd: Path, deadline: Deadline | None = None) -> tuple[Path | None, str | None]:
    """(root, None) inside a repo; (None, None) outside one; (None, error) if git failed."""
    res = _git(cwd, "rev-parse", "--show-toplevel", deadline=deadline)
    if res.ok:
        out = os.fsdecode(res.out).strip()
        return (Path(out).resolve(), None) if out else (None, "git rev-parse returned no path")
    if "not a git repository" in res.error.lower():
        return None, None
    return None, res.error


def repo_root(cwd: Path, deadline: Deadline | None = None) -> Path | None:
    return find_root(cwd, deadline)[0]


def parse_porcelain_z(data: bytes) -> list[StatusEntry]:
    """Parse ``git status --porcelain=v1 -z`` output (NUL-delimited, unquoted paths)."""
    recs = data.split(b"\0")
    entries: list[StatusEntry] = []
    i = 0
    while i < len(recs):
        rec = recs[i]
        i += 1
        if len(rec) < 4 or rec[2:3] != b" ":
            continue
        code = rec[:2].decode("ascii", "replace")
        path = os.fsdecode(rec[3:])
        orig = ""
        if "R" in code or "C" in code:  # the next record is the source path
            if i < len(recs):
                orig = os.fsdecode(recs[i])
                i += 1
        entries.append(StatusEntry(code, path, orig))
    return entries


def _pathspec(exclude: Iterable[str]) -> list[str]:
    spec = ["--", ":(top)"]
    spec += [f":(top,exclude,literal){p}" for p in exclude if p and not p.startswith("..")]
    return spec


def capture(
    cwd: Path,
    *,
    include_diff: bool = True,
    exclude: Iterable[str] = (),
    deadline: Deadline | None = None,
) -> GitState:
    root, error = find_root(cwd, deadline)
    if root is None:
        return GitState(error=error, status=None if error else [])
    state = GitState(root=root)
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD", deadline=deadline)
    name = os.fsdecode(branch.out).strip() if branch.ok else ""
    if name in ("", "HEAD"):  # unborn branch or detached HEAD
        sym = _git(root, "symbolic-ref", "--short", "HEAD", deadline=deadline)
        name = (os.fsdecode(sym.out).strip() if sym.ok else "") or name
    state.branch = name
    spec = _pathspec(list(exclude))
    status = _git(root, "status", "--porcelain=v1", "-z", "-uall", *spec, deadline=deadline)
    if status.ok:
        state.status = parse_porcelain_z(status.out)
    else:
        state.status = None
        state.errors.append(f"status: {status.error}")
    if not include_diff:
        state.diff_stat = state.staged_stat = None
        return state
    for attr, args in (("diff_stat", ("diff", "--stat")), ("staged_stat", ("diff", "--cached", "--stat"))):
        res = _git(root, *args, *spec, deadline=deadline)
        if res.ok:
            setattr(state, attr, os.fsdecode(res.out).rstrip())
        else:
            setattr(state, attr, None)
            state.errors.append(f"{' '.join(args)}: {res.error}")
    return state

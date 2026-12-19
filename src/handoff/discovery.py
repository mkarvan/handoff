"""Locate session logs on disk and match them to a project directory.

CWD policy: a session belongs to the directory it *started* in (the first recorded cwd).
Both discovery and the full parsers use that same value, so a session that later ``cd``s
elsewhere is still attributed to its original project.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.models import Session, ToolName, as_dict, as_str

HEAD_LINES = 40  # enough to find cwd/session id without reading whole logs
HEAD_BYTES = 4 * 1024 * 1024  # cap on bytes read while sniffing a log head
SAFE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class AmbiguousSession(Exception):
    def __init__(self, session: str, candidates: list["SessionRef"]) -> None:
        self.session = session
        self.candidates = candidates
        super().__init__(f"session prefix {session!r} matches {len(candidates)} sessions")


@dataclass
class SessionRef:
    tool: ToolName
    path: Path
    id: str
    cwd: str
    mtime: float

    @property
    def modified(self) -> str:
        return datetime.fromtimestamp(self.mtime, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def _head_objects(path: Path):
    read = 0
    with path.open("rb") as fh:
        for i, raw in enumerate(fh):
            read += len(raw)
            if i >= HEAD_LINES or read > HEAD_BYTES:
                return
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, RecursionError):
                continue
            if isinstance(obj, dict):
                yield obj


def detect_tool(path: Path) -> ToolName:
    """Sniff a log file's format from its first parseable lines."""
    try:
        for obj in _head_objects(path):
            if "payload" in obj or obj.get("type") == "session_meta":
                return "codex"
            if "sessionId" in obj or obj.get("type") in ("user", "assistant", "summary"):
                return "claude"
    except OSError:
        pass
    return "codex" if path.name.startswith("rollout-") else "claude"


def parse_session(path: Path, tool: ToolName | None = None) -> Session:
    tool = tool or detect_tool(path)
    return parse_claude(path) if tool == "claude" else parse_codex(path)


def _head(path: Path, tool: ToolName) -> tuple[str, str]:
    """Return (session_id, first cwd) from the first lines of a log."""
    sid, cwd = "", ""
    try:
        for obj in _head_objects(path):
            if sid and cwd:
                break
            if tool == "claude":
                if obj.get("isSidechain") is True:
                    continue
                sid = sid or as_str(obj.get("sessionId"))
                cwd = cwd or as_str(obj.get("cwd"))
            else:
                kind = obj.get("type")
                p = as_dict(obj.get("payload"))
                if kind == "session_meta":
                    p = as_dict(p.get("meta")) or p
                    sid = sid or as_str(p.get("id")) or as_str(p.get("session_id"))
                if kind in ("session_meta", "turn_context"):
                    cwd = cwd or as_str(p.get("cwd"))
    except OSError:
        pass
    if not sid and tool == "codex":
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", path.stem)
        sid = m.group(1) if m else ""
    return sid or path.stem, cwd


def _refs(found: list[tuple[ToolName, Path]]) -> list[SessionRef]:
    refs = []
    for t, p in found:
        try:
            if not p.is_file():
                continue
            mtime = p.stat().st_mtime
            sid, cwd = _head(p, t)
        except Exception:  # noqa: BLE001 - one bad log must not break discovery
            continue
        refs.append(SessionRef(t, p, sid, cwd, mtime))
    return sorted(refs, key=lambda r: r.mtime, reverse=True)


def discover(tool: str = "auto") -> list[SessionRef]:
    """All sessions on disk, newest first."""
    found: list[tuple[ToolName, Path]] = []
    if tool in ("auto", "claude"):
        found += [
            ("claude", p)
            for p in (claude_home() / "projects").glob("*/*.jsonl")
            if not p.name.startswith("agent-")
        ]
    if tool in ("auto", "codex"):
        found += [("codex", p) for p in (codex_home() / "sessions").rglob("rollout-*.jsonl")]
    return _refs(found)


def find_by_id(session_id: str, tool: str = "auto") -> list[SessionRef]:
    """Fast exact-id lookup using the log file naming conventions (no full scan)."""
    if not SAFE_ID_RE.fullmatch(session_id):
        return []
    found: list[tuple[ToolName, Path]] = []
    if tool in ("auto", "claude"):
        found += [("claude", p) for p in (claude_home() / "projects").glob(f"*/{session_id}.jsonl")]
    if tool in ("auto", "codex"):
        found += [("codex", p) for p in (codex_home() / "sessions").rglob(f"rollout-*{session_id}.jsonl")]
    return [r for r in _refs(found) if r.id == session_id or r.path.stem == session_id]


def _resolve(path: str) -> Path | None:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _nested_repo_between(path: Path, root: Path) -> bool:
    """True if a directory strictly inside *root* (on the way to *path*) is its own git repo."""
    for d in (path, *path.parents):
        if d == root:
            return False
        try:
            if (d / ".git").exists():
                return True
        except OSError:
            return False
    return False


def matches(session_cwd: str, cwd: Path, root: Path | None) -> bool:
    """True if the session ran in *cwd*, or inside the git repo *root* (not a nested repo)."""
    sc = _resolve(session_cwd) if session_cwd else None
    if sc is None:
        return False
    if sc == cwd:
        return True
    if root is None:
        return False
    return sc == root or (root in sc.parents and not _nested_repo_between(sc, root))


def select_by_id(refs: list[SessionRef], session: str, *, exact: bool = False) -> SessionRef | None:
    """Exact id (or file stem) first, then a *unique* id prefix. Raises AmbiguousSession."""
    hits = [r for r in refs if r.id == session or r.path.stem == session]
    if hits:
        return hits[0]
    if exact:
        return None
    pref = [r for r in refs if r.id.startswith(session)]
    unique = list({r.path: r for r in pref}.values())
    if len(unique) > 1:
        raise AmbiguousSession(session, unique)
    return unique[0] if unique else None


def find_session(
    refs: list[SessionRef], cwd: Path, root: Path | None, session: str | None = None, *, exact: bool = False
) -> SessionRef | None:
    """Pick a session by explicit id/prefix, else the newest one matching cwd/repo root."""
    if session:
        return select_by_id(refs, session, exact=exact)
    return next((r for r in refs if matches(r.cwd, cwd, root)), None)

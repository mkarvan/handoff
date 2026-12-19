"""Locate session logs on disk and match them to a project directory."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.models import Session, ToolName

HEAD_LINES = 40  # enough to find cwd/session id without reading whole logs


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


def detect_tool(path: Path) -> ToolName:
    """Sniff a log file's format from its first parseable line."""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i >= HEAD_LINES:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                if "payload" in obj or obj.get("type") == "session_meta":
                    return "codex"
                if "sessionId" in obj or obj.get("type") in ("user", "assistant", "summary"):
                    return "claude"
    return "codex" if path.name.startswith("rollout-") else "claude"


def parse_session(path: Path, tool: ToolName | None = None) -> Session:
    tool = tool or detect_tool(path)
    return parse_claude(path) if tool == "claude" else parse_codex(path)


def _head(path: Path, tool: ToolName) -> tuple[str, str]:
    """Return (session_id, cwd) from the first lines of a log."""
    sid, cwd = "", ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= HEAD_LINES or (sid and cwd):
                    break
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if tool == "claude":
                    sid = sid or str(obj.get("sessionId") or "")
                    cwd = cwd or str(obj.get("cwd") or "")
                else:
                    p = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    p = p.get("meta", p) if obj.get("type") == "session_meta" else p
                    if obj.get("type") == "session_meta":
                        sid = sid or str(p.get("id") or "")
                    if obj.get("type") in ("session_meta", "turn_context"):
                        cwd = cwd or str(p.get("cwd") or "")
    except OSError:
        pass
    return sid or path.stem, cwd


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
    refs = []
    for t, p in found:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        sid, cwd = _head(p, t)
        refs.append(SessionRef(t, p, sid, cwd, mtime))
    return sorted(refs, key=lambda r: r.mtime, reverse=True)


def _resolve(path: str) -> Path | None:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def matches(session_cwd: str, cwd: Path, root: Path | None) -> bool:
    """True if the session ran in *cwd*, or anywhere inside the git repo *root*."""
    sc = _resolve(session_cwd) if session_cwd else None
    if sc is None:
        return False
    return sc == cwd or (root is not None and (sc == root or root in sc.parents))


def find_session(
    refs: list[SessionRef], cwd: Path, root: Path | None, session: str | None = None
) -> SessionRef | None:
    """Pick a session by explicit id/prefix, else the newest one matching cwd/repo root."""
    if session:
        for r in refs:
            if r.id == session or r.id.startswith(session) or session in r.path.name:
                return r
        return None
    return next((r for r in refs if matches(r.cwd, cwd, root)), None)

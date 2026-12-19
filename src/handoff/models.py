"""Tool-agnostic session model shared by the Claude and Codex parsers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal

ToolName = Literal["claude", "codex"]
CallKind = Literal["shell", "edit", "read", "todo", "other"]

# Strong signals are trusted anywhere (including plain assistant text).
STRONG_LIMIT_RE = re.compile(
    r"hit your (?:usage )?limit|usage limit (?:reached|exceeded)|"
    r"(?:5-hour|weekly|session|opus) limit reached|limit reached\s*[·|∙-]\s*resets|"
    r"rate_limit_exceeded|insufficient_quota|usage_limit_reached",
    re.IGNORECASE,
)
# Broad signals are only trusted in error/system/event payloads.
BROAD_LIMIT_RE = re.compile(
    r"rate[ _-]?limit|usage[ _-]?limit|quota|\b429\b|too many requests|hit your limit",
    re.IGNORECASE,
)


@dataclass
class ToolCall:
    id: str
    name: str
    kind: CallKind
    summary: str  # command line, path, or short description
    files: list[str] = field(default_factory=list)


@dataclass
class ToolResult:
    output: str
    exit_code: int | None = None
    is_error: bool = False

    @property
    def failed(self) -> bool:
        return self.is_error or (self.exit_code is not None and self.exit_code != 0)


@dataclass
class Todo:
    text: str
    status: str  # pending | in_progress | completed | ...

    @property
    def open(self) -> bool:
        return self.status not in ("completed", "done", "cancelled", "deleted")


@dataclass
class Session:
    tool: ToolName
    path: Path
    id: str = ""
    cwd: str = ""
    git_branch: str = ""
    version: str = ""
    user_prompts: list[str] = field(default_factory=list)
    assistant_texts: list[str] = field(default_factory=list)
    calls: list[ToolCall] = field(default_factory=list)
    results: dict[str, ToolResult] = field(default_factory=dict)
    todos: list[Todo] = field(default_factory=list)
    limit_evidence: list[str] = field(default_factory=list)
    malformed_lines: int = 0

    def note_limit(self, text: str, *, trusted: bool) -> None:
        """Record rate-limit evidence if *text* matches (broad regex only when trusted)."""
        pattern = BROAD_LIMIT_RE if trusted else STRONG_LIMIT_RE
        if text and pattern.search(text):
            snippet = clip(" ".join(text.split()), 200)
            if snippet not in self.limit_evidence:
                self.limit_evidence.append(snippet)


def iter_jsonl(path: Path, session: Session | None = None) -> Iterator[dict[str, Any]]:
    """Yield JSON objects from a JSONL file, skipping (and counting) malformed lines."""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict):
                yield obj
            elif session is not None:
                session.malformed_lines += 1


def clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def tail(text: str, lines: int = 6, chars: int = 500) -> str:
    kept = [ln for ln in text.strip().splitlines() if ln.strip()][-lines:]
    out = "\n".join(kept)
    return out if len(out) <= chars else "…" + out[-chars:]


def first_line(text: str, limit: int = 160) -> str:
    for ln in text.strip().splitlines():
        if ln.strip():
            return clip(ln, limit)
    return ""

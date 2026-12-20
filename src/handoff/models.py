"""Tool-agnostic session model shared by the Claude and Codex parsers."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Iterator, Literal

from handoff.rejection import is_rejection, refusal_reason

ToolName = Literal["claude", "codex"]
# shell: a command run in a shell; edit: a file-editing tool; read: a file read;
# search: a glob/grep-style lookup (patterns, not confirmed files); todo: plan tools.
CallKind = Literal["shell", "edit", "read", "search", "todo", "other"]
LimitSource = Literal["structured", "error", "assistant"]

# Bounds that keep memory flat on very large logs.
MAX_OUTPUT_CHARS = 4000  # tail of each tool output kept for failure excerpts
MAX_ASSISTANT_TEXTS = 20  # most recent assistant messages kept (all are counted)
MAX_ASSISTANT_CHARS = 8000
MAX_PROMPT_CHARS = 8000
MAX_PROMPTS = 200
MAX_LIMIT_EVIDENCE = 20
MAX_SUMMARY_CHARS = 2000
MAX_SUCCESS_OUTPUT_CHARS = 500  # successful output is only kept as a short excerpt
MAX_LINE_BYTES = 32 * 1024 * 1024  # longer JSONL lines are skipped without being buffered
DEADLINE_CHECK_EVERY = 256  # lines between deadline checks while reading a log

# Assistant text only counts when the *whole* message looks like a limit banner, so a long
# reply that quotes or discusses "usage limit reached" is not evidence.
ASSISTANT_LIMIT_RE = re.compile(
    r"^(?:api error:?\s*)?(?:you've|you have) hit your (?:usage |session |weekly )?limit\b.*$|"
    r"^(?:[\w-]+ )?(?:usage )?limit reached\s*[·|∙-]\s*resets\b.*$|"
    r"^(?:claude )?usage limit (?:reached|exceeded)\b[^`\"'\n]*$",
    re.IGNORECASE,
)
ASSISTANT_LIMIT_MAX_CHARS = 300
# Broad signals are only trusted in error/system/event payloads.
BROAD_LIMIT_RE = re.compile(
    r"rate[ _-]?limit|usage[ _-]?limit|quota|\b429\b|too many requests|hit your limit",
    re.IGNORECASE,
)


# ------------------------------------------------------------------ deadline


class DeadlineExceeded(Exception):
    """The overall time budget (hook mode) ran out."""


class Deadline:
    """Overall time budget shared by discovery, parsing and git subprocesses."""

    def __init__(self, seconds: float | None) -> None:
        self.end = None if seconds is None else time.monotonic() + seconds

    def remaining(self, cap: float) -> float:
        if self.end is None:
            return cap
        return max(0.0, min(cap, self.end - time.monotonic()))

    def timeout(self, cap: float = 15.0) -> float:
        return self.remaining(cap)

    def expired(self) -> bool:
        return self.end is not None and time.monotonic() >= self.end

    def check(self) -> None:
        if self.expired():
            raise DeadlineExceeded("time budget exhausted")


def check_deadline(deadline: Deadline | None) -> None:
    if deadline is not None:
        deadline.check()


# ------------------------------------------------------------- safe accessors


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def as_str(value: Any, default: str = "") -> str:
    """Strings pass through; numbers are stringified; everything else is *default*."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


def as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d{1,18}\s*", value):
            return int(value)
    except (OverflowError, ValueError):
        pass
    return None


def as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        f = float(value)
    except (OverflowError, ValueError):
        return None
    return f if math.isfinite(f) else None


def safe_path(path: str) -> Path:
    """``Path(path).expanduser()`` that tolerates unknown ``~user`` prefixes."""
    p = Path(path)
    try:
        return p.expanduser()
    except RuntimeError:
        return p


def safe_json(raw: str | bytes) -> Any:
    """json.loads that returns None instead of raising (malformed, too deep, huge ints)."""
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):  # JSONDecodeError is a ValueError
        return None


def bounded_tail(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    return text if len(text) <= limit else "…" + text[-limit:]


def bounded_head(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def identity(*parts: Any) -> str:
    """Stable, compact identity for a tool invocation (full content, not a clipped prefix)."""
    raw = json.dumps(parts, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:24]


# ------------------------------------------------------------------- records


@dataclass
class ToolCall:
    id: str
    name: str
    kind: CallKind
    summary: str  # command line, path, or short description (display only)
    files: list[str] = field(default_factory=list)  # files this call writes/edits
    reads: list[str] = field(default_factory=list)  # files this call reads
    searches: list[str] = field(default_factory=list)  # glob/grep patterns (not files)
    cwd: str = ""  # working directory recorded for this call, if any
    key: str = ""  # identity of the exact, unclipped invocation used for failure dedup
    inferred: list[str] = field(default_factory=list)  # files a shell command *may* write (conditional)
    # The summary as ``--redact`` shows it, when it was built from structured data that must be
    # masked before it became text (an argv list: credential items masked before shell joining).
    redacted_summary: str | None = None

    def __post_init__(self) -> None:
        if not self.key:  # computed from the full summary, before display clipping
            self.key = identity(self.name, self.kind, self.summary, self.cwd, self.files)
        self.summary = bounded_head(self.summary, MAX_SUMMARY_CHARS)
        if self.redacted_summary is not None:
            self.redacted_summary = bounded_head(self.redacted_summary, MAX_SUMMARY_CHARS)


# Result provenance, weakest to strongest. Stronger evidence decides status on merge.
RANK_TEXT = 0  # status sniffed from free-form output text
RANK_OUTPUT = 1  # tool output with explicit metadata (exit_code / is_error flag)
RANK_STRUCTURED = 2  # dedicated completion event (exec end, CommandExecution, patch end)


@dataclass
class ToolResult:
    output: str
    exit_code: int | None = None
    is_error: bool = False
    rank: int = RANK_OUTPUT
    files: list[str] = field(default_factory=list)  # files confirmed changed by result metadata
    # Refused by the user / permission system (not run, not applied). Decided from the *full*
    # output before it is clipped below (None = classify now); kept explicitly through merges
    # so neither clipping nor a longer, weaker excerpt can turn a refusal into a failure.
    rejected: bool | None = None
    reason: str = ""  # first sentence of the refusal message, when rejected

    def __post_init__(self) -> None:
        if self.rejected is None:
            self.rejected = is_rejection(self.output, self.failed)
        if self.rejected and not self.reason:
            self.reason = refusal_reason(self.output)
        self.output = bounded_tail(self.output)

    @property
    def failed(self) -> bool:
        return self.is_error or (self.exit_code is not None and self.exit_code != 0)


def merge_result(prev: ToolResult | None, new: ToolResult) -> ToolResult:
    """Combine two results for the same call id.

    Stronger evidence (higher rank) decides the status. At equal rank, failure evidence
    is sticky: a later plain success never erases an earlier recorded failure.
    """
    if prev is None:
        return new
    files = list(dict.fromkeys(prev.files + new.files))
    if new.rank > prev.rank:
        out = new.output or prev.output
        return ToolResult(out, new.exit_code, new.is_error, new.rank, files, bool(new.rejected), new.reason)
    if new.rank < prev.rank:
        out = prev.output or new.output
        if prev.failed and new.output and len(new.output) > len(prev.output):
            out = new.output  # keep the more useful excerpt, but not the weaker status
        return ToolResult(out, prev.exit_code, prev.is_error, prev.rank, files, bool(prev.rejected), prev.reason)
    # equal rank: failure and refusal evidence are both sticky
    rejected = bool(prev.rejected or new.rejected)
    reason = (prev.reason if prev.rejected else new.reason) if rejected else ""
    exit_code = new.exit_code if new.exit_code is not None else prev.exit_code
    if prev.exit_code not in (None, 0) and exit_code == 0:
        exit_code = prev.exit_code
    out = new.output if new.output else prev.output
    if prev.failed and not new.failed and prev.output:
        out = prev.output
    return ToolResult(out, exit_code, prev.is_error or new.is_error, new.rank, files, rejected, reason)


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
    cwd: str = ""  # first recorded working directory: the session's project identity
    last_cwd: str = ""  # most recent working directory seen in the log
    git_branch: str = ""
    version: str = ""
    recorded_ids: list[str] = field(default_factory=list)  # session ids written inside the log
    records: int = 0  # entries recognized as this tool's transcript records
    user_prompts: list[str] = field(default_factory=list)  # first prompt + most recent ones
    prompt_count: int = 0
    assistant_texts: list[str] = field(default_factory=list)  # most recent only
    assistant_count: int = 0
    calls: list[ToolCall] = field(default_factory=list)
    results: dict[str, ToolResult] = field(default_factory=dict)
    todos: list[Todo] = field(default_factory=list)
    unconfirmed_todos: list[Todo] = field(default_factory=list)  # plan updates with no result
    limit_evidence: list[str] = field(default_factory=list)
    limit_confirmed: bool = False  # structured/error evidence, not just assistant text
    malformed_lines: int = 0
    undecodable_lines: int = 0

    def set_cwd(self, cwd: Any) -> None:
        cwd = as_str(cwd)
        if cwd:
            self.cwd = self.cwd or cwd
            self.last_cwd = cwd

    def record_id(self, sid: Any) -> None:
        sid = as_str(sid)
        if sid and sid not in self.recorded_ids and len(self.recorded_ids) < 16:
            self.recorded_ids.append(sid)
        self.id = self.id or sid

    def add_prompt(self, text: str) -> None:
        """Keep the first prompt (the goal) plus a rolling buffer of the most recent ones."""
        self.prompt_count += 1
        self.user_prompts.append(bounded_head(text, MAX_PROMPT_CHARS))
        if len(self.user_prompts) > MAX_PROMPTS:
            del self.user_prompts[1]

    def add_assistant(self, text: str) -> None:
        self.assistant_count += 1
        self.assistant_texts.append(bounded_head(text, MAX_ASSISTANT_CHARS))
        if len(self.assistant_texts) > MAX_ASSISTANT_TEXTS:
            del self.assistant_texts[0]

    def add_result(self, cid: str, result: ToolResult) -> ToolResult:
        merged = merge_result(self.results.get(cid), result)
        if not merged.failed and len(merged.output) > MAX_SUCCESS_OUTPUT_CHARS:
            # successful output is never shown; keep a short excerpt (a copy: callers may
            # still read the full result they passed in)
            merged = dataclasses.replace(merged, output=bounded_tail(merged.output, MAX_SUCCESS_OUTPUT_CHARS))
        self.results[cid] = merged
        return merged

    def note_limit(self, text: str, *, source: LimitSource) -> None:
        """Record rate-limit evidence.

        structured: always recorded (caller already decided it is a limit event).
        error: recorded when the broad regex matches an error/system payload.
        assistant: recorded only when the whole short message looks like a limit banner.
        """
        if not text:
            return
        flat = " ".join(text.split())
        if source == "error" and not BROAD_LIMIT_RE.search(flat):
            return
        if source == "assistant" and (
            len(flat) > ASSISTANT_LIMIT_MAX_CHARS or not ASSISTANT_LIMIT_RE.match(flat)
        ):
            return
        if source != "assistant":
            self.limit_confirmed = True
        snippet = clip(flat, 200)
        if snippet not in self.limit_evidence:
            self.limit_evidence.append(snippet)
            del self.limit_evidence[:-MAX_LIMIT_EVIDENCE]


def iter_lines(fh: IO[bytes], limit: int | None = None) -> Iterator[bytes | None]:
    """Yield raw lines, reading at most *limit* bytes per line; oversized lines yield None."""
    limit = MAX_LINE_BYTES if limit is None else limit
    while True:
        raw = fh.readline(limit + 1)
        if not raw:
            return
        if len(raw) > limit and not raw.endswith(b"\n"):
            while True:  # discard the rest of the line in bounded chunks
                chunk = fh.readline(1 << 20)
                if not chunk or chunk.endswith(b"\n"):
                    break
            yield None
            continue
        yield raw


def iter_jsonl(
    path: Path, session: Session | None = None, deadline: Deadline | None = None
) -> Iterator[dict[str, Any]]:
    """Yield JSON objects from a JSONL file, skipping (and counting) malformed lines.

    Lines that are not valid UTF-8 are decoded with replacement characters and counted
    in ``session.undecodable_lines``; lines that are not JSON objects (or exceed
    ``MAX_LINE_BYTES``) are skipped and counted in ``session.malformed_lines``.
    """
    with path.open("rb") as fh:
        for n, raw in enumerate(iter_lines(fh)):
            if n % DEADLINE_CHECK_EVERY == 0:
                check_deadline(deadline)
            if raw is None:
                if session is not None:
                    session.malformed_lines += 1
                continue
            raw = raw.strip()
            if not raw:
                continue
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                line = raw.decode("utf-8", errors="replace")
                if session is not None:
                    session.undecodable_lines += 1
            obj = safe_json(line)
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

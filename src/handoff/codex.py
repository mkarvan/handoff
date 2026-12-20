"""Parser for Codex CLI rollouts (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl).

Supports both the legacy event schema (``event_msg.user_message``/``agent_message``,
``exec_command_end``, ``function_call`` shell tools) and the 0.170-era schema
(``event_msg.item_completed`` with ``UserMessage``/``AgentMessage``/``CommandExecution``
items, content provenance metadata, and the ``exec`` custom tool).
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from handoff.models import (
    MAX_ASSISTANT_CHARS,
    MAX_ASSISTANT_TEXTS,
    MAX_PROMPT_CHARS,
    MAX_PROMPTS,
    MAX_SUMMARY_CHARS,
    RANK_OUTPUT,
    RANK_STRUCTURED,
    RANK_TEXT,
    Deadline,
    Session,
    Todo,
    ToolCall,
    ToolResult,
    as_dict,
    as_float,
    as_int,
    as_list,
    as_str,
    bounded_head,
    identity,
    iter_jsonl,
    safe_json,
)
from handoff.redact import redact_argv
from handoff.rejection import (
    COMPLETED_STATUSES,
    FAILED_STATUSES,
    REFUSED_STATUSES,
    is_codex_text_refusal,
    structured_refusal_text,
)
from handoff.shell import SHELL_FLAG_RE, SHELLS, infer, patch_files

__all__ = ["parse_codex", "patch_files", "is_real_prompt"]

CONTEXT_PREFIXES = (
    "<environment_context>",
    "<user_instructions>",
    "<permissions instructions>",
    "<user_shell_command>",
    "<turn_aborted>",
    "<developer_instructions>",
    "# AGENTS.md instructions",
    "# Context from my IDE setup",
)
EXIT_TEXT_RE = re.compile(r"(?:Exit code:|Process exited with code)\s*(-?\d{1,9})\b")
PATCH_FAIL_RE = re.compile(r"^\s*(?:error|failed|apply_patch verification failed|invalid patch)", re.I)
SCRIPT_FAILED_RE = re.compile(r"^\s*Script (?:failed|error)\b", re.IGNORECASE)  # code-mode exec/wait wrapper
SCRIPT_HEADER_RE = re.compile(r"^\s*Script (?:completed|failed|error|running)\b", re.IGNORECASE)
OUTPUT_LINE_RE = re.compile(r"^Output:[ \t]*$", re.MULTILINE)  # ends a code-mode wrapper header
YIELD_RE = re.compile(r"^\s*Script running with cell ID (\S+)")  # exec yielded; finishes via wait
# Tools whose plain "rejected by user" output (no exit code, no error flag) is a Codex refusal.
REFUSABLE_TOOLS = {"shell", "exec_command", "shell_command", "local_shell_call", "container.exec",
                   "apply_patch", "exec"}
SHELL_TOOLS = {"shell", "exec_command", "shell_command", "local_shell_call", "container.exec"}
TEXT_BLOCKS = {"input_text", "output_text", "text", "Text"}
SESSION_ID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
RECORD_TYPES = {"session_meta", "turn_context", "event_msg", "response_item", "compacted"}
MAX_HARNESS_TEXTS = 1000


def filename_id(path: Path) -> str:
    m = SESSION_ID_RE.search(path.stem)
    return m.group(1) if m else ""


def is_real_prompt(text: str) -> bool:
    text = text.strip()
    return bool(text) and not text.startswith(CONTEXT_PREFIXES)


def _loads(raw: Any) -> Any:
    if isinstance(raw, str):
        data = safe_json(raw)
        return raw if data is None and raw.strip() != "null" else data
    return raw


def _block_text(b: Any) -> str:
    if isinstance(b, str):
        return b
    if isinstance(b, dict):
        btype = b.get("type")
        if "type" not in b or (isinstance(btype, str) and btype in TEXT_BLOCKS):
            t = b.get("text")
            return t if isinstance(t, str) else ""
    return ""


def _blocks_text(content: Any) -> str:
    """Join the text of content blocks (``input_text``/``output_text``/``text``)."""
    if isinstance(content, str):
        return content
    return "\n".join(p for p in (_block_text(b) for b in as_list(content)) if p)


def _command_of(cmd: Any, redact: bool = False) -> str:
    """Display/identity text for a command: an argv list or a string.

    ``[<shell>, "-lc", "<script>"]`` is unwrapped to the script only when argv[0] really is
    a known shell and the flag is a shell command flag; anything else is shell-joined. With
    *redact*, credential-bearing argv items are masked on the raw items *before* joining
    (shell quoting would otherwise split a value such as ``DB_PASSWORD=abc' def``); the
    result still needs the text-level pass (an unwrapped script is plain text).
    """
    if isinstance(cmd, list):
        argv = [as_str(c) for c in cmd]
        if (len(argv) == 3 and os.path.basename(argv[0]) in SHELLS
                and SHELL_FLAG_RE.fullmatch(argv[1])):
            return argv[2]
        return shlex.join(redact_argv(argv) if redact else argv)
    return as_str(cmd)


def _redacted_command(cmd: Any) -> str | None:
    """The ``--redact`` display of an argv command, or None when masking the joined text is
    enough (a string command, or an unwrapped shell script)."""
    if not isinstance(cmd, list):
        return None
    shown = _command_of(cmd, redact=True)
    return shown if shown != _command_of(cmd) else None


def _set_redacted(call: ToolCall, cmd: Any) -> None:
    """Record the argv-masked display of a shell call whose summary is the command itself."""
    if call.kind == "shell":
        shown = _redacted_command(cmd)
        call.redacted_summary = None if shown is None else bounded_head(shown, MAX_SUMMARY_CHARS)


@dataclass
class DecodedOutput:
    """A function/custom tool output, decoded without any length limit.

    ``text`` is the output text the summary has always used; ``full`` is the lossless form for
    the transcript: arbitrary JSON is kept as JSON, non-text blocks are kept, and envelope
    fields that are not otherwise shown (other than the output and the exit status) follow."""
    text: str
    exit_code: int | None
    failed: bool
    rank: int
    full: str
    succeeded: bool = False  # the envelope says ``success: true``
    code_from_text: bool = False  # exit_code was sniffed from the output text, not a field


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _blocks_full(blocks: list[Any]) -> str:
    """All blocks of an output array: text blocks as text, any other block as JSON."""
    parts: list[str] = []
    for b in blocks:
        text = _block_text(b)
        if text:
            parts.append(text)
            if isinstance(b, dict):  # other non-empty fields of a text block ({"text": .., "id": 42})
                extra = {k: v for k, v in b.items() if k not in ("type", "text") and v not in (None, "", [], {})}
                if extra:
                    parts.append(_dump(extra))
        elif isinstance(b, dict) and isinstance(b.get("type"), str) and b["type"] in TEXT_BLOCKS:
            continue  # an empty text block
        elif b not in (None, ""):
            parts.append(_dump(b))
    return "\n".join(parts)


# Envelope keys of Codex tool outputs ({"output": ..., "metadata": {"exit_code": ...}}).
ENVELOPE_KEYS = ("output", "content")
# Every key a recognizable envelope may carry; an object with any other key is application
# JSON and is kept whole in the lossless form.
ENVELOPE_SHAPE = frozenset({"output", "content", "metadata", "exit_code", "success"})


def decode_output(raw: Any) -> DecodedOutput:
    """Normalize a function/custom tool output: JSON string, dict, block array, or text."""
    data = _loads(raw)
    if isinstance(data, dict):
        meta = as_dict(data.get("metadata"))
        code = as_int(meta.get("exit_code", data.get("exit_code")))
        out = data.get("output", data.get("content", ""))
        text = out if isinstance(out, str) else _blocks_text(out)
        failed = data.get("success") is False
        rank = RANK_OUTPUT if code is not None or "success" in data else RANK_TEXT
        if not any(k in data for k in ENVELOPE_KEYS) or not set(data) <= ENVELOPE_SHAPE:
            full = _dump(data)  # not a recognizable output envelope: arbitrary JSON, kept whole
        else:
            used = "output" if "output" in data else "content"
            if isinstance(out, str):
                full = out
            elif isinstance(out, list):
                full = _blocks_full(out)
            else:
                full = "" if out is None else _dump(out)
            # exit_code / success are shown as the status only when they are well-formed
            consumed = {used, "metadata"}
            if isinstance(data.get("success"), bool):
                consumed.add("success")
            if "exit_code" not in data or as_int(data.get("exit_code")) is not None:
                consumed.add("exit_code")
            extra = {k: v for k, v in data.items() if k not in consumed}
            rest_meta = {k: v for k, v in meta.items() if k != "exit_code" or as_int(v) is None}
            if rest_meta:
                extra["metadata"] = rest_meta
            if "metadata" in data and not isinstance(data.get("metadata"), dict):
                extra["metadata"] = data["metadata"]
            if extra:
                full = (full + "\n\n" if full else "") + "[other fields of this result]\n" + _dump(extra)
        sniffed = False
        if code is None:
            m = EXIT_TEXT_RE.search(text[:300])
            code, sniffed = (int(m.group(1)), True) if m else (None, False)
        return DecodedOutput(text, code, failed, rank, full, data.get("success") is True, sniffed)
    if isinstance(data, list):
        text, full = _blocks_text(data), _blocks_full(data)
    else:
        text = as_str(data)
        full = raw if isinstance(raw, str) else ("" if raw is None else _dump(raw))
    m = EXIT_TEXT_RE.search(text[:300])
    return DecodedOutput(text, int(m.group(1)) if m else None, False, RANK_TEXT, full, False, m is not None)


def _script_header(name: str, d: DecodedOutput) -> str | None:
    """The wrapper header of a code-mode ``exec``/``wait`` output ("Script completed|failed|
    error|running ..." up to the ``Output:`` line), or None if *d* has none. What follows the
    header is the script's own printed output (a ``cat`` of a log, a test run), so an
    ``Exit code: N`` found there says nothing about the script's status."""
    if name not in ("exec", "wait") or not SCRIPT_HEADER_RE.match(d.text):
        return None
    return OUTPUT_LINE_RE.split(d.text, maxsplit=1)[0]


def _wrapper_code(name: str, d: DecodedOutput) -> int | None:
    """*d*'s exit code, except that for a code-mode wrapper a code sniffed from text counts only
    if it is in the wrapper header (``Script completed`` + a printed ``Exit code: 1`` is not a
    failure)."""
    if not d.code_from_text:
        return d.exit_code
    header = _script_header(name, d)
    if header is None:
        return d.exit_code
    m = EXIT_TEXT_RE.search(header)
    return int(m.group(1)) if m else None


def script_failed(name: str, d: DecodedOutput) -> bool:
    """A code-mode ``exec``/``wait`` whose wrapper reports ``Script failed``. An ``Exit code: 0``
    sniffed from text cannot turn the explicit failure into a success; a non-zero code already
    marks the result failed."""
    code = _wrapper_code(name, d)
    return (name in ("exec", "wait") and (code is None or (d.code_from_text and code == 0))
            and SCRIPT_FAILED_RE.match(d.text) is not None)


def output_exit_code(name: str, d: DecodedOutput) -> int | None:
    """Exit code to record: header-only for code-mode wrappers, and a ``0`` that contradicts an
    explicit script failure is dropped."""
    code = _wrapper_code(name, d)
    return None if code == 0 and script_failed(name, d) else code


def output_failed(name: str, d: DecodedOutput) -> bool:
    """Failure of a function/custom tool output, including wrapper statuses only its text
    carries: a failed ``apply_patch`` and a failed code-mode ``exec``/``wait`` script."""
    if d.failed:
        return True
    if name == "apply_patch" and d.exit_code is None and PATCH_FAIL_RE.match(d.text):
        return True
    return script_failed(name, d)


def _parse_output(raw: Any) -> ToolResult:
    """Summary form of a tool output (status only; text refusals are decided by the caller)."""
    d = decode_output(raw)
    return ToolResult(d.text, d.exit_code, d.failed, d.rank, rejected=False)


def output_rejected(name: str, d: DecodedOutput) -> bool:
    """Codex's plain-text refusal of a shell / patch / exec call (handoff.rejection rule 3)."""
    # An explicit success (``success: true``) or any exit code is stronger evidence than text.
    return (name in REFUSABLE_TOOLS and d.exit_code is None and not d.succeeded and not d.failed
            and is_codex_text_refusal(d.full))


# A message is a list of (text, provenance) blocks; provenance "" means unknown.
Blocks = list[tuple[str, str]]


class _Stream:
    """Bounded message stream: the first message plus a rolling buffer of recent ones."""

    def __init__(self, keep_first: bool, recent: int) -> None:
        self.keep_first = keep_first
        self.first: Blocks | None = None
        self.recent: deque[Blocks] = deque(maxlen=recent)
        self.count = 0

    def add(self, blocks: Blocks, limit: int) -> None:
        blocks = [(bounded_head(t, limit), p) for t, p in blocks if t]
        if not blocks:
            return
        self.count += 1
        if self.keep_first and self.first is None:
            self.first = blocks
        else:
            self.recent.append(blocks)

    def items(self) -> list[Blocks]:
        return ([self.first] if self.first is not None else []) + list(self.recent)


def _prompts() -> _Stream:
    return _Stream(True, MAX_PROMPTS - 1)


def _agents() -> _Stream:
    return _Stream(False, MAX_ASSISTANT_TEXTS)


@dataclass
class _State:
    item_user: _Stream = field(default_factory=_prompts)  # item_completed UserMessage
    ev_user: _Stream = field(default_factory=_prompts)  # legacy event_msg.user_message
    ri_user: _Stream = field(default_factory=_prompts)  # response_item user messages
    harness_texts: set[str] = field(default_factory=set)
    item_agent: _Stream = field(default_factory=_agents)
    ev_agent: _Stream = field(default_factory=_agents)
    ri_agent: _Stream = field(default_factory=_agents)
    plans: dict[str, list[Todo]] = field(default_factory=dict)  # update_plan calls awaiting a result
    calls: dict[str, ToolCall] = field(default_factory=dict)  # internal id -> call
    latest: dict[str, str] = field(default_factory=dict)  # raw call id -> newest internal id
    shell_ids: set[str] = field(default_factory=set)  # raw ids of function-call shell tools
    open_exec: list[str] = field(default_factory=list)  # internal ids of unfinished exec wrappers
    exec_children: dict[str, int] = field(default_factory=dict)
    running: dict[str, str] = field(default_factory=dict)  # yielded exec scripts: cell id -> internal id
    wait_cells: dict[str, str] = field(default_factory=dict)  # wait call internal id -> cell id
    seq: int = 0


class _Parser:
    def __init__(self, path: Path, deadline: Deadline | None = None) -> None:
        self.s = Session(tool="codex", path=path)
        self.st = _State()
        self.deadline = deadline

    # ------------------------------------------------------------ bookkeeping

    def _add_call(self, raw_id: str, call: ToolCall) -> ToolCall:
        """Register *call* under a unique internal id (raw ids may repeat across a log)."""
        self.st.seq += 1
        internal = raw_id if raw_id and raw_id not in self.st.calls else f"{raw_id or 'call'}#{self.st.seq}"
        call.id = internal
        self.st.calls[internal] = call
        if raw_id:
            self.st.latest[raw_id] = internal
        self.s.calls.append(call)
        return call

    def _resolve(self, raw_id: str) -> str:
        return self.st.latest.get(raw_id, raw_id)

    # ----------------------------------------------------------------- driver

    def parse(self) -> Session:
        s = self.s
        for entry in iter_jsonl(s.path, s, self.deadline):
            kind = entry.get("type")
            payload = as_dict(entry.get("payload"))
            if isinstance(kind, str) and kind in RECORD_TYPES and "payload" in entry:
                s.records += 1
            if kind == "session_meta":
                meta = as_dict(payload.get("meta")) or payload
                s.record_id(as_str(meta.get("id")) or as_str(meta.get("session_id")))
                s.set_cwd(meta.get("cwd"))
                s.version = as_str(meta.get("cli_version")) or s.version
                s.git_branch = as_str(as_dict(meta.get("git")).get("branch")) or s.git_branch
            elif kind == "turn_context":
                s.set_cwd(payload.get("cwd"))
            elif kind == "event_msg":
                self._event(payload)
            elif kind == "response_item":
                self._response_item(payload)
            elif kind in ("error", "turn_error"):
                s.note_limit(json.dumps(payload)[:2000], source="error")
        self._finish()
        return s

    def _user_text(self, blocks: Blocks) -> str:
        """Join the blocks of one user message, dropping harness/tool/model provenance and
        (when provenance is unknown) context injections and known harness texts."""
        kept = []
        for text, prov in blocks:
            text = text.strip()
            if prov == "user":
                kept.append(text)
            elif prov:
                continue
            else:
                for h in self.st.harness_texts:  # a flattened message may embed harness text
                    if h in text:
                        text = text.replace(h, "").strip()
                if is_real_prompt(text):
                    kept.append(text)
        return "\n".join(t for t in kept if t)

    def _finish(self) -> None:
        s, st = self.s, self.st
        # Completed items are the most precise record; legacy events and raw response
        # items are fallbacks for older rollouts.
        stream = next((x for x in (st.item_user, st.ev_user, st.ri_user) if x.count), st.ri_user)
        dropped = 0
        for blocks in stream.items():
            text = self._user_text(blocks)
            if text:
                s.add_prompt(text)
            else:
                dropped += 1
        s.prompt_count = max(len(s.user_prompts), stream.count - dropped)
        agents = next((x for x in (st.item_agent, st.ev_agent, st.ri_agent) if x.count), st.ri_agent)
        for blocks in agents.items():
            t = "\n".join(b for b, _ in blocks)
            s.add_assistant(t)
            s.note_limit(t, source="assistant")
        s.assistant_count = agents.count
        # Unanswered plan updates are intentions, not confirmed state.
        if st.plans:
            s.unconfirmed_todos = list(st.plans.values())[-1]
        if not s.id:
            s.id = filename_id(s.path) or s.path.stem

    # ------------------------------------------------------------ response items

    def _response_item(self, payload: dict[str, Any]) -> None:
        ptype = payload.get("type")
        if ptype == "message":
            self._message(payload)
        elif ptype in ("function_call", "local_shell_call"):
            self._function_call(payload)
        elif ptype == "custom_tool_call":
            self._custom_call(payload)
        elif ptype in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
            self._call_output(payload)

    def _message(self, payload: dict[str, Any]) -> None:
        role = payload.get("role")
        content = payload.get("content")
        if role == "assistant":
            text = _blocks_text(content).strip()
            if text:
                self.st.ri_agent.add([(text, "")], MAX_ASSISTANT_CHARS)
            return
        if role != "user":
            return
        meta = as_list(as_dict(payload.get("internal_chat_message_metadata_passthrough")).get("content_item_metadata"))
        self.st.ri_user.add(self._blocks(content, meta), MAX_PROMPT_CHARS)

    def _blocks(self, content: Any, meta: list[Any] | None = None) -> Blocks:
        """Per-block (text, provenance); non-user provenance texts are remembered as harness."""
        meta = meta or []
        blocks = content if isinstance(content, list) else [as_str(content)]
        out: Blocks = []
        for i, block in enumerate(blocks):
            text = _block_text(block).strip()
            if not text:
                continue
            prov_src = meta[i] if i < len(meta) else block
            prov = as_str(as_dict(as_dict(prov_src).get("provenance")).get("type"))
            if prov and prov != "user" and len(self.st.harness_texts) < MAX_HARNESS_TEXTS:
                self.st.harness_texts.add(bounded_head(text, MAX_PROMPT_CHARS))
            out.append((text, prov))
        return out

    def _function_call(self, payload: dict[str, Any]) -> None:
        s = self.s
        name = as_str(payload.get("name")) or as_str(payload.get("type"))
        raw_id = as_str(payload.get("call_id")) or as_str(payload.get("id"))
        args = _loads(payload.get("arguments", payload.get("action", {})))
        args = args if isinstance(args, dict) else {"input": args}
        cwd = as_str(args.get("workdir")) or as_str(args.get("working_directory")) or as_str(args.get("cwd")) \
            or s.last_cwd
        full_args = json.dumps(args, sort_keys=True, default=str)
        if name == "update_plan":
            plan = as_list(args.get("plan"))
            todos = [
                Todo(as_str(p.get("step")), as_str(p.get("status"), "pending") or "pending")
                for p in plan
                if isinstance(p, dict) and as_str(p.get("step"))
            ]
            call = self._add_call(raw_id, ToolCall(raw_id, name, "todo", "update_plan", cwd=cwd,
                                                   key=identity(name, full_args)))
            self.st.plans[call.id] = todos  # applied once a successful result arrives
        elif name == "apply_patch":
            patch = as_str(args.get("input")) or as_str(args.get("patch"))
            self._add_call(raw_id, ToolCall(raw_id, name, "edit", "apply_patch", patch_files(patch), cwd=cwd,
                                            key=identity(name, patch, cwd)))
        elif name in SHELL_TOOLS:
            raw_cmd = args.get("command", args.get("cmd", ""))
            command = _command_of(raw_cmd)
            self.st.shell_ids.add(raw_id)
            call = self._shell_call(raw_id, name, command, cwd, None)
            _set_redacted(call, raw_cmd)
            self._add_call(raw_id, call)
        elif name in ("write_file", "write"):
            path = as_str(args.get("path")) or as_str(args.get("file_path"))
            self._add_call(raw_id, ToolCall(raw_id, name, "edit", path, [path] if path else [], cwd=cwd,
                                            key=identity(name, full_args, cwd)))
        else:
            call = self._add_call(raw_id, ToolCall(raw_id, name, "other", "", cwd=cwd,
                                                   key=identity(name, full_args, cwd)))
            if name == "wait":
                self.st.wait_cells[call.id] = as_str(args.get("cell_id"))

    def _shell_call(self, raw_id: str, name: str, command: str, cwd: str, parsed: Any) -> ToolCall:
        key = identity("shell", command, cwd)  # exact command text: quoting matters
        reads: list[str] = []
        searches: list[str] = []
        edits: list[str] = []
        inferred: list[str] = []
        parsed_list = [p for p in as_list(parsed) if isinstance(p, dict)]
        unknown: list[str] = []
        if parsed_list:
            for p in parsed_list:
                ptype = as_str(p.get("type"))
                path = as_str(p.get("path")) or as_str(p.get("name"))
                if ptype == "read" and path:
                    reads.append(path)
                elif ptype == "search":
                    q = as_str(p.get("query"))
                    searches.append(q + (f" in {as_str(p.get('path'))}" if as_str(p.get("path")) else ""))
                elif ptype == "list_files":
                    searches.append(f"list {path or '.'}")
                else:
                    unknown.append(as_str(p.get("cmd")) or command)
        else:
            unknown.append(command)
        for cmd in unknown:
            found = infer(cmd)
            if found.patch:
                return ToolCall(raw_id, name, "edit", "apply_patch (via shell)", patch_files(command), cwd=cwd, key=key)
            edits += found.edits
            inferred += found.inferred
            reads += found.reads
        return ToolCall(raw_id, name, "shell", command, list(dict.fromkeys(edits)),
                        reads=list(dict.fromkeys(reads)), searches=[q for q in searches if q], cwd=cwd, key=key,
                        inferred=[f for f in dict.fromkeys(inferred) if f not in edits])

    def _custom_call(self, payload: dict[str, Any]) -> None:
        name = as_str(payload.get("name")) or "custom_tool_call"
        raw_id = as_str(payload.get("call_id")) or as_str(payload.get("id"))
        raw = as_str(payload.get("input"))
        cwd = self.s.last_cwd
        if name == "apply_patch":
            self._add_call(raw_id, ToolCall(raw_id, name, "edit", "apply_patch", patch_files(raw), cwd=cwd,
                                            key=identity(name, raw, cwd)))
            return
        first = raw.strip().splitlines()[0] if raw.strip() else ""
        call = self._add_call(raw_id, ToolCall(raw_id, name, "other", first, cwd=cwd, key=identity(name, raw, cwd)))
        if name == "exec":
            # A code-mode wrapper: the CommandExecution items it spawns are the real records.
            self.st.open_exec.append(call.id)
            self.st.exec_children[call.id] = 0
        elif name == "wait":
            self.st.wait_cells[call.id] = as_str(as_dict(_loads(raw)).get("cell_id"))

    def _call_output(self, payload: dict[str, Any]) -> None:
        st = self.st
        cid = self._resolve(as_str(payload.get("call_id")))
        call = st.calls.get(cid)
        name = call.name if call is not None else ""
        # Status is decided on the full decoded output, before ToolResult clips it.
        d = decode_output(payload.get("output"))
        failed = output_failed(name, d)
        rejected = output_rejected(name, d)
        failed = failed or rejected  # plain-text refusal ("exec command rejected by user"): not applied
        code = output_exit_code(name, d)
        res = ToolResult(d.text, code, failed, d.rank, rejected=rejected)
        if name == "wait":
            # A yielded exec script finishes through wait: its final status belongs to the script.
            script = st.running.get(st.wait_cells.get(cid, ""))
            if script is not None and not YIELD_RE.match(d.text):
                st.running.pop(st.wait_cells[cid])
                if failed:
                    self._exec_status(script, res)
                    res = ToolResult(d.text, code, False, d.rank, rejected=False)  # once, on the script
        if name == "exec" and cid in st.exec_children:
            if cid in st.open_exec:
                st.open_exec.remove(cid)
            m = YIELD_RE.match(d.text)
            if m:
                st.running[m.group(1)] = cid
            if st.exec_children[cid]:
                if failed:  # child CommandExecution records are authoritative, but the script failed
                    self._exec_status(cid, res)
                return
        merged = self.s.add_result(cid, res)
        plan = self.st.plans.pop(cid, None)
        if plan is not None and not merged.failed:
            self.s.todos = plan

    def _exec_status(self, cid: str, res: ToolResult) -> None:
        """Record a failed/refused code-mode script, showing its wrapper again if child
        commands had replaced it in the call list."""
        wcall = self.st.calls.get(cid)
        if wcall is not None and wcall not in self.s.calls:
            self.s.calls.append(wcall)
        self.s.add_result(cid, res)

    # ----------------------------------------------------------------- events

    def _event(self, payload: dict[str, Any]) -> None:
        s, st = self.s, self.st
        ptype = payload.get("type")
        if ptype == "user_message":
            text = as_str(payload.get("message")).strip()
            if text:
                st.ev_user.add([(text, "")], MAX_PROMPT_CHARS)
        elif ptype == "agent_message":
            text = as_str(payload.get("message")).strip()
            if text:
                st.ev_agent.add([(text, "")], MAX_ASSISTANT_CHARS)
        elif ptype == "item_completed":
            self._item(as_dict(payload.get("item")))
        elif ptype in ("error", "stream_error", "turn_aborted"):
            info = json.dumps(payload)[:2000]
            if "usage_limit" in as_str(payload.get("codex_error_info")) or "usage_limit_exceeded" in info:
                s.note_limit(info, source="structured")
            else:
                s.note_limit(info, source="error")
        elif ptype == "token_count":
            self._rate_limits(as_dict(payload.get("rate_limits")))
        elif ptype == "exec_command_end":
            cid = self._resolve(as_str(payload.get("call_id")))
            output = as_str(payload.get("aggregated_output")) or "\n".join(
                as_str(payload.get(k)) for k in ("stdout", "stderr") if as_str(payload.get(k))
            )
            code = as_int(payload.get("exit_code"))
            s.add_result(cid, ToolResult(output, code, rank=RANK_STRUCTURED if code is not None else RANK_TEXT,
                                         rejected=False))
        elif ptype == "patch_apply_end":
            cid = self._resolve(as_str(payload.get("call_id")))
            success = payload.get("success")
            if success is False:
                out = as_str(payload.get("stderr")) or as_str(payload.get("stdout")) or "patch failed"
                s.add_result(cid, ToolResult(out, is_error=True, rank=RANK_STRUCTURED, rejected=False))
            elif success is True:
                files = [as_str(k) for k in as_dict(payload.get("changes"))]
                s.add_result(cid, ToolResult(as_str(payload.get("stdout")), rank=RANK_STRUCTURED, files=files,
                                             rejected=False))

    def _item(self, item: dict[str, Any]) -> None:
        st = self.st
        itype = item.get("type")
        if itype == "UserMessage":
            st.item_user.add(self._blocks(item.get("content")), MAX_PROMPT_CHARS)
        elif itype == "AgentMessage":
            text = _blocks_text(item.get("content")).strip()
            if text:
                st.item_agent.add([(text, "")], MAX_ASSISTANT_CHARS)
        elif itype == "CommandExecution":
            self._command_execution(item)
        elif itype == "FileChange":
            self._file_change(item)

    def _file_change(self, item: dict[str, Any]) -> None:
        """A file change event. With the id of an ``apply_patch`` call it is that call's
        structured result; otherwise (a patch applied inside a code-mode ``exec`` script) it is
        an edit of its own, as the transcript shows it. Only an affirmative completion status
        confirms the edit; a missing, pending, in-progress or unknown status records no result,
        so the edit stays unconfirmed (attempted, outcome unknown)."""
        raw_id = as_str(item.get("id"))
        status = as_str(item.get("status"))
        files = [as_str(k) for k in as_dict(item.get("changes")) if as_str(k)]
        detail = "\n".join(as_str(item.get(k)) for k in ("stderr", "stdout") if as_str(item.get(k)).strip())
        res: ToolResult | None = None
        if status in REFUSED_STATUSES:  # refused by the user / permission system: not applied
            res = ToolResult(structured_refusal_text(status, detail), None, True, RANK_STRUCTURED, rejected=True)
        elif status in FAILED_STATUSES:
            res = ToolResult(detail or f"file change {status}", None, True, RANK_STRUCTURED, rejected=False)
        elif status in COMPLETED_STATUSES:
            res = ToolResult(detail, None, False, RANK_STRUCTURED, files=files, rejected=False)  # confirmed
        target = self.st.calls.get(self._resolve(raw_id)) if raw_id else None
        if target is not None and target.name == "apply_patch":  # the event describes that call
            if res is not None:
                self.s.add_result(target.id, res)
            return
        call = self._add_call(raw_id, ToolCall(raw_id, "apply_patch", "edit", "apply_patch (file change)", files,
                                               cwd=self.s.last_cwd, key=identity("FileChange", raw_id, files)))
        if res is not None:
            self.s.add_result(call.id, res)

    def _command_execution(self, item: dict[str, Any]) -> None:
        st = self.st
        raw_id = as_str(item.get("id"))
        status = as_str(item.get("status"))
        code = as_int(item.get("exit_code"))
        output = as_str(item.get("aggregated_output"))
        if status in REFUSED_STATUSES:
            res = ToolResult(structured_refusal_text(status, output), code, True, RANK_STRUCTURED, rejected=True)
        else:
            res = ToolResult(output, code, status in FAILED_STATUSES, RANK_STRUCTURED, rejected=False)
        if raw_id and raw_id in st.shell_ids:  # completion of a legacy function-call shell tool
            if status not in ("in_progress", "pending"):  # not a completion yet
                self.s.add_result(self._resolve(raw_id), res)
            return
        command = _command_of(item.get("command"))
        cwd = as_str(item.get("cwd")) or self.s.last_cwd
        shell_call = self._shell_call(raw_id, "exec_command", command, cwd, item.get("parsed_cmd"))
        _set_redacted(shell_call, item.get("command"))
        call = self._add_call(raw_id, shell_call)
        if st.open_exec:  # spawned by the innermost unfinished exec wrapper: hide the wrapper
            wrapper = st.open_exec[-1]
            st.exec_children[wrapper] += 1
            if st.exec_children[wrapper] == 1:
                wcall = st.calls.get(wrapper)
                if wcall in self.s.calls:
                    self.s.calls.remove(wcall)
        if status not in ("in_progress", "pending"):
            self.s.add_result(call.id, res)

    def _rate_limits(self, limits: dict[str, Any]) -> None:
        if not limits:
            return
        reached = limits.get("rate_limit_reached_type")
        if reached:
            self.s.note_limit(f"rate_limits.rate_limit_reached_type={as_str(reached) or json.dumps(reached)}"
                              " — usage limit reached", source="structured")
        spend = limits.get("spend_control_reached")
        if spend:
            self.s.note_limit(f"rate_limits.spend_control_reached={json.dumps(spend)[:100]} — spend limit reached",
                              source="structured")
        for window in ("primary", "secondary"):
            info = as_dict(limits.get(window))
            used = as_float(info.get("used_percent"))
            if used is not None and used >= 100:
                mins = as_str(info.get("window_minutes"), "?") or "?"
                self.s.note_limit(f"rate_limits.{window} used_percent={used} (window {mins} min) — usage limit reached",
                                  source="structured")


def parse_codex(path: Path, deadline: Deadline | None = None) -> Session:
    return _Parser(path, deadline).parse()

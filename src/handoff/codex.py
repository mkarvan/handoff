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
from handoff.shell import infer, patch_files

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
SHELL_TOOLS = {"shell", "exec_command", "shell_command", "local_shell_call", "container.exec"}
TEXT_BLOCKS = {"input_text", "output_text", "text", "Text"}
SESSION_ID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ash", "ksh"}
SHELL_FLAG_RE = re.compile(r"-[a-z]*c[a-z]*")  # -c, -lc, -ic, -lic, ...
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


def _command_of(cmd: Any) -> str:
    """Display/identity text for a command: an argv list or a string.

    ``[<shell>, "-lc", "<script>"]`` is unwrapped to the script only when argv[0] really is
    a known shell and the flag is a shell command flag; anything else is shell-joined.
    """
    if isinstance(cmd, list):
        argv = [as_str(c) for c in cmd]
        if (len(argv) == 3 and os.path.basename(argv[0]) in SHELLS
                and SHELL_FLAG_RE.fullmatch(argv[1])):
            return argv[2]
        return shlex.join(argv)
    return as_str(cmd)


def _parse_output(raw: Any) -> ToolResult:
    """Normalize a function/custom tool output: JSON string, dict, block array, or text."""
    data = _loads(raw)
    if isinstance(data, dict):
        meta = as_dict(data.get("metadata"))
        code = as_int(meta.get("exit_code", data.get("exit_code")))
        out = data.get("output", data.get("content", ""))
        text = out if isinstance(out, str) else _blocks_text(out)
        failed = data.get("success") is False
        rank = RANK_OUTPUT if code is not None or "success" in data else RANK_TEXT
        if code is None:
            m = EXIT_TEXT_RE.search(text[:300])
            code = int(m.group(1)) if m else None
        return ToolResult(text, code, failed, rank)
    text = _blocks_text(data) if isinstance(data, list) else as_str(data)
    m = EXIT_TEXT_RE.search(text[:300])
    return ToolResult(text, int(m.group(1)) if m else None, rank=RANK_TEXT)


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
        elif ptype in ("function_call_output", "custom_tool_call_output"):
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
            command = _command_of(args.get("command", args.get("cmd", "")))
            self.st.shell_ids.add(raw_id)
            self._add_call(raw_id, self._shell_call(raw_id, name, command, cwd, None))
        elif name in ("write_file", "write"):
            path = as_str(args.get("path")) or as_str(args.get("file_path"))
            self._add_call(raw_id, ToolCall(raw_id, name, "edit", path, [path] if path else [], cwd=cwd,
                                            key=identity(name, full_args, cwd)))
        else:
            self._add_call(raw_id, ToolCall(raw_id, name, "other", "", cwd=cwd, key=identity(name, full_args, cwd)))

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

    def _call_output(self, payload: dict[str, Any]) -> None:
        cid = self._resolve(as_str(payload.get("call_id")))
        call = self.st.calls.get(cid)
        if call is not None and call.name == "exec" and cid in self.st.exec_children:
            if cid in self.st.open_exec:
                self.st.open_exec.remove(cid)
            if self.st.exec_children[cid]:
                return  # child CommandExecution records are authoritative
        res = _parse_output(payload.get("output"))
        if call is not None and call.name == "apply_patch" and res.exit_code is None and PATCH_FAIL_RE.match(res.output):
            res.is_error = True
        merged = self.s.add_result(cid, res)
        plan = self.st.plans.pop(cid, None)
        if plan is not None and not merged.failed:
            self.s.todos = plan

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
            s.add_result(cid, ToolResult(output, code, rank=RANK_STRUCTURED if code is not None else RANK_TEXT))
        elif ptype == "patch_apply_end":
            cid = self._resolve(as_str(payload.get("call_id")))
            success = payload.get("success")
            if success is False:
                out = as_str(payload.get("stderr")) or as_str(payload.get("stdout")) or "patch failed"
                s.add_result(cid, ToolResult(out, is_error=True, rank=RANK_STRUCTURED))
            elif success is True:
                files = [as_str(k) for k in as_dict(payload.get("changes"))]
                s.add_result(cid, ToolResult(as_str(payload.get("stdout")), rank=RANK_STRUCTURED, files=files))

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

    def _command_execution(self, item: dict[str, Any]) -> None:
        st = self.st
        raw_id = as_str(item.get("id"))
        status = as_str(item.get("status"))
        code = as_int(item.get("exit_code"))
        output = as_str(item.get("aggregated_output"))
        if status in ("declined", "rejected"):
            res = ToolResult("Command was rejected (status: declined)", code, True, RANK_STRUCTURED)
        else:
            res = ToolResult(output, code, status == "failed", RANK_STRUCTURED)
        if raw_id and raw_id in st.shell_ids:  # completion of a legacy function-call shell tool
            self.s.add_result(self._resolve(raw_id), res)
            return
        command = _command_of(item.get("command"))
        cwd = as_str(item.get("cwd")) or self.s.last_cwd
        call = self._add_call(raw_id, self._shell_call(raw_id, "exec_command", command, cwd, item.get("parsed_cmd")))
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

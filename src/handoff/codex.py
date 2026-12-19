"""Parser for Codex CLI rollouts (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl).

Supports both the legacy event schema (``event_msg.user_message``/``agent_message``,
``exec_command_end``, ``function_call`` shell tools) and the 0.170-era schema
(``event_msg.item_completed`` with ``UserMessage``/``AgentMessage``/``CommandExecution``
items, content provenance metadata, and the ``exec`` custom tool).
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from handoff.models import (
    RANK_OUTPUT,
    RANK_STRUCTURED,
    RANK_TEXT,
    Session,
    Todo,
    ToolCall,
    ToolResult,
    as_dict,
    as_float,
    as_int,
    as_list,
    as_str,
    identity,
    iter_jsonl,
    normalize_command,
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
EXIT_TEXT_RE = re.compile(r"(?:Exit code:|Process exited with code)\s*(-?\d+)")
PATCH_FAIL_RE = re.compile(r"^\s*(?:error|failed|apply_patch verification failed|invalid patch)", re.I)
SHELL_TOOLS = {"shell", "exec_command", "shell_command", "local_shell_call", "container.exec"}
TEXT_BLOCKS = {"input_text", "output_text", "text", "Text"}
SESSION_ID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")


def is_real_prompt(text: str) -> bool:
    text = text.strip()
    return bool(text) and not text.startswith(CONTEXT_PREFIXES)


def _loads(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, RecursionError):
            return raw
    return raw


def _blocks_text(content: Any) -> str:
    """Join the text of content blocks (``input_text``/``output_text``/``text``)."""
    if isinstance(content, str):
        return content
    parts = []
    for b in as_list(content):
        if isinstance(b, str):
            parts.append(b)
        elif isinstance(b, dict) and (b.get("type") in TEXT_BLOCKS or "type" not in b):
            t = b.get("text")
            parts.append(t if isinstance(t, str) else "")
    return "\n".join(p for p in parts if p)


def _command_of(cmd: Any) -> str:
    if isinstance(cmd, list):
        argv = [as_str(c) for c in cmd]
        # ["bash", "-lc", "<script>"] -> "<script>"
        if len(argv) >= 3 and argv[-2] in ("-lc", "-c", "-ic", "-lic"):
            return argv[-1]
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


@dataclass
class _State:
    ev_user: list[str] = field(default_factory=list)  # legacy event_msg.user_message
    item_user: list[str] = field(default_factory=list)  # item_completed UserMessage
    ri_user: list[str] = field(default_factory=list)  # response_item user messages
    harness_texts: set[str] = field(default_factory=set)
    ev_agent: list[str] = field(default_factory=list)
    item_agent: list[str] = field(default_factory=list)
    ri_agent: list[str] = field(default_factory=list)
    calls: dict[str, ToolCall] = field(default_factory=dict)  # internal id -> call
    latest: dict[str, str] = field(default_factory=dict)  # raw call id -> newest internal id
    shell_ids: set[str] = field(default_factory=set)  # raw ids of function-call shell tools
    open_exec: list[str] = field(default_factory=list)  # internal ids of unfinished exec wrappers
    exec_children: dict[str, int] = field(default_factory=dict)
    seq: int = 0


class _Parser:
    def __init__(self, path: Path) -> None:
        self.s = Session(tool="codex", path=path)
        self.st = _State()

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
        for entry in iter_jsonl(s.path, s):
            kind = entry.get("type")
            payload = as_dict(entry.get("payload"))
            if kind == "session_meta":
                meta = as_dict(payload.get("meta")) or payload
                s.id = s.id or as_str(meta.get("id")) or as_str(meta.get("session_id"))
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

    def _finish(self) -> None:
        s, st = self.s, self.st
        prompts = st.ev_user or st.item_user or st.ri_user
        for p in prompts:
            if p not in st.harness_texts:
                s.add_prompt(p)
        for t in st.ev_agent or st.item_agent or st.ri_agent:
            s.add_assistant(t)
            s.note_limit(t, source="assistant")
        if not s.id:
            m = SESSION_ID_RE.search(s.path.stem)
            s.id = m.group(1) if m else s.path.stem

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
                self.st.ri_agent.append(text)
            return
        if role != "user":
            return
        meta = as_list(as_dict(payload.get("internal_chat_message_metadata_passthrough")).get("content_item_metadata"))
        blocks = content if isinstance(content, list) else [{"type": "input_text", "text": as_str(content)}]
        kept = []
        for i, block in enumerate(blocks):
            text = _blocks_text([block]).strip()
            if not text:
                continue
            prov = as_str(as_dict(as_dict(meta[i]).get("provenance")).get("type")) if i < len(meta) else ""
            if prov == "user":
                kept.append(text)
            elif prov:  # harness / tool / model provenance is never a user prompt
                self.st.harness_texts.add(text)
            elif is_real_prompt(text):  # no provenance: legacy prefix filtering
                kept.append(text)
        if kept:
            self.st.ri_user.append("\n".join(kept))

    def _function_call(self, payload: dict[str, Any]) -> None:
        s = self.s
        name = as_str(payload.get("name")) or as_str(payload.get("type"))
        raw_id = as_str(payload.get("call_id")) or as_str(payload.get("id"))
        args = _loads(payload.get("arguments", payload.get("action", {})))
        args = args if isinstance(args, dict) else {"input": args}
        if name == "update_plan":
            plan = as_list(args.get("plan"))
            s.todos = [
                Todo(as_str(p.get("step")), as_str(p.get("status"), "pending") or "pending")
                for p in plan
                if isinstance(p, dict) and as_str(p.get("step"))
            ]
            self._add_call(raw_id, ToolCall(raw_id, name, "todo", "update_plan"))
        elif name == "apply_patch":
            patch = as_str(args.get("input")) or as_str(args.get("patch"))
            self._add_call(raw_id, ToolCall(raw_id, name, "edit", "apply_patch", patch_files(patch),
                                            key=identity(name, patch)))
        elif name in SHELL_TOOLS:
            cwd = as_str(args.get("workdir")) or as_str(args.get("working_directory")) or self.s.last_cwd
            command = _command_of(args.get("command", args.get("cmd", "")))
            self.st.shell_ids.add(raw_id)
            self._add_call(raw_id, self._shell_call(raw_id, name, command, cwd, None))
        elif name in ("write_file", "write"):
            path = as_str(args.get("path")) or as_str(args.get("file_path"))
            self._add_call(raw_id, ToolCall(raw_id, name, "edit", path, [path] if path else []))
        else:
            self._add_call(raw_id, ToolCall(raw_id, name, "other", "",
                                            key=identity(name, json.dumps(args, sort_keys=True, default=str)[:20000])))

    def _shell_call(self, raw_id: str, name: str, command: str, cwd: str, parsed: Any) -> ToolCall:
        key = identity("shell", normalize_command(command), cwd)
        reads: list[str] = []
        searches: list[str] = []
        edits: list[str] = []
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
            reads += found.reads
        return ToolCall(raw_id, name, "shell", command, list(dict.fromkeys(edits)),
                        reads=list(dict.fromkeys(reads)), searches=[q for q in searches if q], cwd=cwd, key=key)

    def _custom_call(self, payload: dict[str, Any]) -> None:
        name = as_str(payload.get("name")) or "custom_tool_call"
        raw_id = as_str(payload.get("call_id")) or as_str(payload.get("id"))
        raw = as_str(payload.get("input"))
        if name == "apply_patch":
            self._add_call(raw_id, ToolCall(raw_id, name, "edit", "apply_patch", patch_files(raw), key=identity(name, raw)))
            return
        first = raw.strip().splitlines()[0] if raw.strip() else ""
        call = self._add_call(raw_id, ToolCall(raw_id, name, "other", first, key=identity(name, raw)))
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
        self.s.add_result(cid, res)

    # ----------------------------------------------------------------- events

    def _event(self, payload: dict[str, Any]) -> None:
        s, st = self.s, self.st
        ptype = payload.get("type")
        if ptype == "user_message":
            text = as_str(payload.get("message")).strip()
            if is_real_prompt(text):
                st.ev_user.append(text)
        elif ptype == "agent_message":
            text = as_str(payload.get("message")).strip()
            if text:
                st.ev_agent.append(text)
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
            text = _blocks_text(item.get("content")).strip()
            if is_real_prompt(text):
                st.item_user.append(text)
        elif itype == "AgentMessage":
            text = _blocks_text(item.get("content")).strip()
            if text:
                st.item_agent.append(text)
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
        argv = item.get("command")
        if isinstance(argv, list) and len(argv) == 3 and as_list(item.get("parsed_cmd")):
            command = as_str(argv[2])  # [shell, "-lc", script]: show the script
        else:
            command = _command_of(argv)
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


def parse_codex(path: Path) -> Session:
    return _Parser(path).parse()

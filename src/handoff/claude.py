"""Parser for Claude Code session transcripts (~/.claude/projects/<slug>/<session>.jsonl)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from handoff.models import (
    RANK_OUTPUT,
    Deadline,
    Session,
    Todo,
    ToolCall,
    ToolResult,
    as_dict,
    as_list,
    as_str,
    identity,
    iter_jsonl,
)

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "NotebookRead", "LS"}
SEARCH_TOOLS = {"Glob", "Grep"}
SHELL_TOOLS = {"Bash", "BashOutput", "PowerShell"}
TODO_TOOLS = {"TodoWrite", "TaskCreate", "TaskUpdate", "ExitPlanMode"}

META_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
    "<system-reminder>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<user-prompt-submit-hook>",
    "<task-notification>",
    "Caveat: The messages below were generated",
    "[Request interrupted",
    "This session is being continued from a previous conversation",
)
EXIT_RE = re.compile(r"^\s*Exit code:?\s*(-?\d{1,9})\b", re.MULTILINE)
RECORD_TYPES = {"user", "assistant", "system", "summary", "attachment", "progress"}
TASK_ID_RE = re.compile(r"\bTask #([A-Za-z0-9_-]+)")
CHECKBOX_RE = re.compile(r"\s*[-*]\s*\[( |x|X)\]\s*(.+)")


def is_real_prompt(text: str) -> bool:
    text = text.strip()
    return bool(text) and not text.startswith(META_PREFIXES)


def _text_of(content: Any) -> str:
    """Flatten a message/tool_result content field (str or list of blocks) to text."""
    if isinstance(content, str):
        return content
    parts = []
    for b in as_list(content):
        if isinstance(b, str):
            parts.append(b)
        elif isinstance(b, dict) and (b.get("type") is None or b.get("type") == "text"):
            t = b.get("text")
            parts.append(t if isinstance(t, str) else "")
    return "\n".join(p for p in parts if p)


def _call_from_tool_use(block: dict[str, Any], cwd: str) -> ToolCall:
    name = as_str(block.get("name"), "?") or "?"
    inp = as_dict(block.get("input"))
    cid = as_str(block.get("id"))
    path = as_str(inp.get("file_path")) or as_str(inp.get("notebook_path")) or as_str(inp.get("path"))
    full = json.dumps(inp, sort_keys=True, default=str)  # identity uses the complete arguments
    if name in EDIT_TOOLS:
        return ToolCall(cid, name, "edit", path, [path] if path else [], cwd=cwd, key=identity(name, full, cwd))
    if name in READ_TOOLS:
        return ToolCall(cid, name, "read", path, reads=[path] if path else [], cwd=cwd)
    if name in SEARCH_TOOLS:
        pattern = as_str(inp.get("pattern"))
        where = f" in {path}" if path else ""
        return ToolCall(cid, name, "search", pattern + where, searches=[pattern + where] if pattern else [], cwd=cwd)
    if name in SHELL_TOOLS:
        command = as_str(inp.get("command")) or as_str(inp.get("bash_id"))
        key = identity(name, "shell", command, cwd, as_str(inp.get("run_in_background")))
        return ToolCall(cid, name, "shell", command, cwd=cwd, key=key)
    if name in TODO_TOOLS:
        return ToolCall(cid, name, "todo", name, cwd=cwd)
    summary = as_str(inp.get("description")) or as_str(inp.get("prompt")) or as_str(inp.get("url"))
    key = identity(name, "other", full, cwd)
    return ToolCall(cid, name, "other", summary.splitlines()[0] if summary else "", cwd=cwd, key=key)


class _Tasks:
    """Correlates TaskCreate/TaskUpdate/TodoWrite calls with their results."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.pending: dict[str, tuple[str, dict[str, Any]]] = {}  # call id -> (tool, input)
        self.by_id: dict[str, Todo] = {}

    def call(self, cid: str, name: str, inp: dict[str, Any]) -> None:
        self.pending[cid] = (name, inp)

    def result(self, cid: str, res: ToolResult, extra: Any) -> None:
        item = self.pending.pop(cid, None)
        if item is None or res.failed:
            return  # failed or rejected mutations are not applied
        name, inp = item
        if name == "TaskCreate":
            todo = Todo(as_str(inp.get("subject")) or as_str(inp.get("description")), "pending")
            tid = _task_id(extra, res.output)
            if tid:
                self.by_id[tid] = todo
            self.session.todos.append(todo)
        elif name == "TaskUpdate":
            self._update(inp)
        else:
            self._apply_plan(name, inp)

    def finish(self) -> None:
        """Unanswered mutations are never applied; the last unanswered plan snapshot is kept
        separately as an unconfirmed intention."""
        plans = [(n, i) for n, i in self.pending.values() if n in ("TodoWrite", "ExitPlanMode")]
        if plans:
            confirmed = self.session.todos
            self.session.todos = []
            self._apply_plan(*plans[-1])
            self.session.unconfirmed_todos, self.session.todos = self.session.todos, confirmed
        self.pending.clear()

    def _update(self, inp: dict[str, Any]) -> None:
        tid = as_str(inp.get("taskId"))
        if not tid:
            return
        status = as_str(inp.get("status"))
        todo = self.by_id.get(tid)
        if todo is None:  # resumed session: task created before this log started
            todo = Todo(as_str(inp.get("subject")) or f"Task #{tid}", status or "pending")
            self.by_id[tid] = todo
            self.session.todos.append(todo)
        todo.status = status or todo.status
        todo.text = as_str(inp.get("subject")) or todo.text

    def _apply_plan(self, name: str, inp: dict[str, Any]) -> None:
        if name == "TodoWrite" and isinstance(inp.get("todos"), list):
            self.session.todos = [
                Todo(as_str(t.get("content")), as_str(t.get("status"), "pending") or "pending")
                for t in inp["todos"]
                if isinstance(t, dict) and as_str(t.get("content"))
            ]
            self.by_id.clear()
        elif name == "ExitPlanMode":
            for line in as_str(inp.get("plan")).splitlines():
                m = CHECKBOX_RE.match(line)
                if m:
                    self.session.todos.append(Todo(m.group(2), "completed" if m.group(1) != " " else "pending"))


def _task_id(extra: Any, output: str) -> str:
    extra = as_dict(extra)
    task = as_dict(extra.get("task"))
    tid = as_str(task.get("id")) or as_str(extra.get("taskId")) or as_str(extra.get("id"))
    if tid:
        return tid
    m = TASK_ID_RE.search(output)
    return m.group(1) if m else ""


def parse_claude(path: Path, deadline: Deadline | None = None) -> Session:
    session = Session(tool="claude", path=path)
    tasks = _Tasks(session)
    for entry in iter_jsonl(path, session, deadline):
        if entry.get("isSidechain") is True:
            continue
        kind = entry.get("type")
        if isinstance(kind, str) and kind in RECORD_TYPES and (
            "sessionId" in entry or "message" in entry or kind == "summary"
        ):
            session.records += 1
        session.record_id(entry.get("sessionId"))
        session.set_cwd(entry.get("cwd"))
        session.git_branch = as_str(entry.get("gitBranch")) or session.git_branch
        session.version = as_str(entry.get("version")) or session.version
        msg = as_dict(entry.get("message"))

        if kind == "user":
            _handle_user(session, entry, msg, tasks)
        elif kind == "assistant":
            _handle_assistant(session, entry, msg, tasks)
        elif kind == "system":
            session.note_limit(as_str(entry.get("content")), source="error")
    tasks.finish()
    session.id = session.id or path.stem  # filename only when the log records no id
    return session


def _handle_user(session: Session, entry: dict[str, Any], msg: dict[str, Any], tasks: _Tasks) -> None:
    content = msg.get("content")
    for block in as_list(content):
        if isinstance(block, dict) and block.get("type") == "tool_result":
            _record_result(session, entry, block, tasks)
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("toolUseResult") is not None:
        return
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return
    text = _text_of(content)
    if is_real_prompt(text):
        session.add_prompt(text.strip())


def _changed_files(extra: dict[str, Any]) -> list[str]:
    """Files a tool result says it changed (Write/Edit filePath, Bash bashEditDiff)."""
    files: list[str] = []
    diff = as_dict(extra.get("bashEditDiff"))
    for f in as_list(diff.get("files")):
        path = as_str(as_dict(f).get("filePath"))
        if path:
            files.append(path)
    files += [p for p in (as_str(x) for x in as_list(diff.get("changedFiles"))) if p]
    return list(dict.fromkeys(files))


def _record_result(session: Session, entry: dict[str, Any], block: dict[str, Any], tasks: _Tasks) -> None:
    cid = as_str(block.get("tool_use_id"))
    output = _text_of(block.get("content"))
    extra = entry.get("toolUseResult")
    if not output:
        if isinstance(extra, str):
            output = extra
        elif isinstance(extra, dict):
            output = "\n".join(as_str(extra.get(k)) for k in ("stdout", "stderr") if as_str(extra.get(k)))
    m = EXIT_RE.search(output[:500])
    res = ToolResult(
        output=output,
        exit_code=int(m.group(1)) if m else None,
        is_error=block.get("is_error") is True,
        rank=RANK_OUTPUT,
    )
    if isinstance(extra, dict):
        res.files = _changed_files(extra)
        fp = as_str(extra.get("filePath"))
        if fp and not res.failed:
            res.files.append(fp)
    session.add_result(cid, res)
    tasks.result(cid, res, extra)


def _handle_assistant(session: Session, entry: dict[str, Any], msg: dict[str, Any], tasks: _Tasks) -> None:
    content = msg.get("content")
    if entry.get("isApiErrorMessage") or entry.get("error"):
        err = as_str(entry.get("error"))
        text = _text_of(content)
        if err in ("rate_limit", "usage_limit", "quota_exceeded"):
            session.note_limit(f"{err} {text}".strip(), source="structured")
        else:
            session.note_limit(f"{err} {text}".strip(), source="error")
        return
    blocks = content if isinstance(content, list) else [{"type": "text", "text": _text_of(content)}]
    cwd = as_str(entry.get("cwd"))
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = as_str(block.get("text")).strip()
            if text:
                session.add_assistant(text)
                session.note_limit(text, source="assistant")
        elif block.get("type") == "tool_use":
            call = _call_from_tool_use(block, cwd)
            session.calls.append(call)
            if call.kind == "todo":
                tasks.call(call.id, call.name, as_dict(block.get("input")))

"""Parser for Claude Code session transcripts (~/.claude/projects/<slug>/<session>.jsonl)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from handoff.models import Session, Todo, ToolCall, ToolResult, iter_jsonl

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead"}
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
    "Caveat: The messages below were generated",
    "[Request interrupted",
    "This session is being continued from a previous conversation",
)
EXIT_RE = re.compile(r"^\s*Exit code:?\s*(-?\d+)", re.MULTILINE)


def is_real_prompt(text: str) -> bool:
    text = text.strip()
    return bool(text) and not text.startswith(META_PREFIXES)


def _text_of(content: Any) -> str:
    """Flatten a message/tool_result content field (str or list of blocks) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "") if isinstance(b, dict) else str(b)
            for b in content
            if not isinstance(b, dict) or b.get("type") in (None, "text")
        ]
        return "\n".join(p for p in parts if p)
    return ""


def _call_from_tool_use(block: dict[str, Any]) -> ToolCall:
    name = str(block.get("name", "?"))
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    cid = str(block.get("id", ""))
    path = str(inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or "")
    if name in EDIT_TOOLS:
        return ToolCall(cid, name, "edit", path, [path] if path else [])
    if name in READ_TOOLS:
        target = path or str(inp.get("pattern", ""))
        return ToolCall(cid, name, "read", target, [path] if name == "Read" and path else [])
    if name in SHELL_TOOLS:
        return ToolCall(cid, name, "shell", str(inp.get("command") or inp.get("bash_id") or ""))
    if name in TODO_TOOLS:
        return ToolCall(cid, name, "todo", name)
    summary = str(inp.get("description") or inp.get("prompt") or inp.get("url") or "")
    return ToolCall(cid, name, "other", summary.splitlines()[0] if summary else "")


def _apply_todo(session: Session, name: str, inp: dict[str, Any], tasks: dict[str, Todo]) -> None:
    if name == "TodoWrite" and isinstance(inp.get("todos"), list):
        session.todos = [
            Todo(str(t.get("content", "")), str(t.get("status", "pending")))
            for t in inp["todos"]
            if isinstance(t, dict) and t.get("content")
        ]
    elif name == "TaskCreate":
        todo = Todo(str(inp.get("subject") or inp.get("description") or ""), "pending")
        tasks[str(len(tasks) + 1)] = todo
        session.todos.append(todo)
    elif name == "TaskUpdate":
        todo = tasks.get(str(inp.get("taskId", "")))
        if todo:
            todo.status = str(inp.get("status") or todo.status)
            todo.text = str(inp.get("subject") or todo.text)
    elif name == "ExitPlanMode":
        for line in str(inp.get("plan", "")).splitlines():
            m = re.match(r"\s*[-*]\s*\[( |x|X)\]\s*(.+)", line)
            if m:
                session.todos.append(Todo(m.group(2), "completed" if m.group(1) != " " else "pending"))


def parse_claude(path: Path) -> Session:
    session = Session(tool="claude", path=path, id=path.stem)
    tasks: dict[str, Todo] = {}
    for entry in iter_jsonl(path, session):
        if entry.get("isSidechain"):
            continue
        session.id = str(entry.get("sessionId") or session.id)
        session.cwd = str(entry.get("cwd") or session.cwd)
        session.git_branch = str(entry.get("gitBranch") or session.git_branch)
        session.version = str(entry.get("version") or session.version)
        kind = entry.get("type")
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}

        if kind == "user":
            _handle_user(session, entry, msg)
        elif kind == "assistant":
            _handle_assistant(session, entry, msg, tasks)
        elif kind == "system":
            session.note_limit(str(entry.get("content", "")), trusted=True)
        elif kind == "attachment":
            session.note_limit(json.dumps(entry.get("attachment", ""))[:2000], trusted=False)
    return session


def _handle_user(session: Session, entry: dict[str, Any], msg: dict[str, Any]) -> None:
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                _record_result(session, entry, block)
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("toolUseResult") is not None:
        return
    text = _text_of(content)
    if is_real_prompt(text):
        session.user_prompts.append(text.strip())


def _record_result(session: Session, entry: dict[str, Any], block: dict[str, Any]) -> None:
    output = _text_of(block.get("content"))
    extra = entry.get("toolUseResult")
    if isinstance(extra, dict) and not output:
        output = "\n".join(str(extra.get(k, "")) for k in ("stdout", "stderr") if extra.get(k))
    m = EXIT_RE.search(output)
    session.results[str(block.get("tool_use_id", ""))] = ToolResult(
        output=output,
        exit_code=int(m.group(1)) if m else None,
        is_error=bool(block.get("is_error")),
    )


def _handle_assistant(
    session: Session, entry: dict[str, Any], msg: dict[str, Any], tasks: dict[str, Todo]
) -> None:
    content = msg.get("content")
    blocks = content if isinstance(content, list) else [{"type": "text", "text": _text_of(content)}]
    api_error = bool(entry.get("isApiErrorMessage") or entry.get("error"))
    if api_error:
        session.note_limit(f"{entry.get('error', '')} {_text_of(content)}", trusted=True)
        return
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and str(block.get("text", "")).strip():
            text = str(block["text"]).strip()
            session.assistant_texts.append(text)
            session.note_limit(text, trusted=False)
        elif block.get("type") == "tool_use":
            call = _call_from_tool_use(block)
            session.calls.append(call)
            if call.kind == "todo":
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                _apply_todo(session, call.name, inp, tasks)

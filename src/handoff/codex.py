"""Parser for Codex CLI rollouts (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl)."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

from handoff.models import Session, Todo, ToolCall, ToolResult, iter_jsonl

CONTEXT_PREFIXES = (
    "<environment_context>",
    "<user_instructions>",
    "<permissions instructions>",
    "<user_shell_command>",
    "<turn_aborted>",
    "# AGENTS.md instructions",
    "# Context from my IDE setup",
)
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.MULTILINE)
EXIT_TEXT_RE = re.compile(r"(?:Exit code:|Process exited with code)\s*(-?\d+)")
REDIRECT_RE = re.compile(r"(?:^|[^>2&])>>?\s*([^\s|;&>]+)|\btee\s+(?:-a\s+)?([^\s|;&]+)")
READ_CMDS = {"cat", "sed", "head", "tail", "nl", "less", "bat", "wc"}


def patch_files(patch: str) -> list[str]:
    return [a or b for a, b in PATCH_FILE_RE.findall(patch)]


def _loads(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


def _command_of(args: dict[str, Any]) -> str:
    cmd = args.get("command", args.get("cmd", ""))
    if isinstance(cmd, list):
        cmd = [str(c) for c in cmd]
        # ["bash", "-lc", "<script>"] -> "<script>"
        if len(cmd) >= 3 and cmd[1] in ("-lc", "-c") and cmd[0].endswith(("sh", "bash", "zsh")):
            return cmd[2]
        return shlex.join(cmd)
    return str(cmd)


def _shell_call(cid: str, name: str, command: str) -> ToolCall:
    if "apply_patch" in command or "*** Begin Patch" in command:
        return ToolCall(cid, name, "edit", "apply_patch (via shell)", patch_files(command))
    files = [
        f
        for f in (a or b for a, b in REDIRECT_RE.findall(command))
        if ("." in f or "/" in f) and not f.startswith("/dev/") and not f[0].isdigit()
    ]
    if files:
        return ToolCall(cid, name, "edit", command, files)
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    if words and words[0] in READ_CMDS:
        paths = [w for w in words[1:] if not w.startswith("-") and ("/" in w or "." in w)]
        return ToolCall(cid, name, "read", command, paths[-1:])
    return ToolCall(cid, name, "shell", command)


def _parse_output(raw: Any) -> ToolResult:
    data = _loads(raw)
    if isinstance(data, dict):
        output = str(data.get("output", ""))
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        code = meta.get("exit_code", data.get("exit_code"))
        return ToolResult(output, int(code) if isinstance(code, int) else None)
    text = str(data)
    m = EXIT_TEXT_RE.search(text[:300])
    return ToolResult(text, int(m.group(1)) if m else None)


def _message_text(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(c.get("text", "")) for c in content if isinstance(c, dict) and "text" in c
        )
    return ""


def is_real_prompt(text: str) -> bool:
    text = text.strip()
    return bool(text) and not text.startswith(CONTEXT_PREFIXES)


def parse_codex(path: Path) -> Session:
    session = Session(tool="codex", path=path)
    # event_msg user/agent messages are preferred; response_item messages are a fallback
    ev_user: list[str] = []
    ev_agent: list[str] = []
    ri_user: list[str] = []
    ri_agent: list[str] = []

    for entry in iter_jsonl(path, session):
        kind = entry.get("type")
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        ptype = payload.get("type")

        if kind == "session_meta":
            meta = payload.get("meta", payload)  # some versions nest under "meta"
            session.id = str(meta.get("id") or session.id)
            session.cwd = str(meta.get("cwd") or session.cwd)
            session.version = str(meta.get("cli_version") or session.version)
            git = meta.get("git") if isinstance(meta.get("git"), dict) else {}
            session.git_branch = str(git.get("branch") or session.git_branch)
        elif kind == "turn_context":
            session.cwd = str(payload.get("cwd") or session.cwd)
        elif kind == "event_msg":
            _handle_event(session, payload, ev_user, ev_agent)
        elif kind == "response_item":
            if ptype == "message":
                text = _message_text(payload).strip()
                role = payload.get("role")
                if role == "user" and is_real_prompt(text):
                    ri_user.append(text)
                elif role == "assistant" and text:
                    ri_agent.append(text)
            elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                _handle_call(session, payload)
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                cid = str(payload.get("call_id", ""))
                prev = session.results.get(cid)
                res = _parse_output(payload.get("output"))
                if prev and prev.exit_code is not None and res.exit_code is None:
                    res.exit_code = prev.exit_code
                session.results[cid] = res
        elif kind in ("error", "turn_error"):
            session.note_limit(json.dumps(payload), trusted=True)

    session.user_prompts = ev_user or ri_user
    session.assistant_texts = ev_agent or ri_agent
    for text in session.assistant_texts:
        session.note_limit(text, trusted=False)
    if not session.id:
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", path.stem)
        session.id = m.group(1) if m else path.stem
    return session


def _handle_event(
    session: Session, payload: dict[str, Any], ev_user: list[str], ev_agent: list[str]
) -> None:
    ptype = payload.get("type")
    if ptype == "user_message":
        text = str(payload.get("message", "")).strip()
        if is_real_prompt(text):
            ev_user.append(text)
    elif ptype == "agent_message":
        text = str(payload.get("message", "")).strip()
        if text:
            ev_agent.append(text)
    elif ptype in ("error", "stream_error", "turn_aborted"):
        session.note_limit(json.dumps(payload), trusted=True)
    elif ptype == "token_count":
        limits = payload.get("rate_limits")
        if isinstance(limits, dict):
            for window in ("primary", "secondary"):
                info = limits.get(window)
                if isinstance(info, dict) and float(info.get("used_percent") or 0) >= 100:
                    mins = info.get("window_minutes", "?")
                    session.note_limit(
                        f"rate_limits.{window} used_percent={info['used_percent']} "
                        f"(window {mins} min) — usage limit reached",
                        trusted=True,
                    )
    elif ptype == "exec_command_end":
        cid = str(payload.get("call_id", ""))
        code = payload.get("exit_code")
        output = str(payload.get("aggregated_output") or "") or "\n".join(
            str(payload.get(k) or "") for k in ("stdout", "stderr")
        )
        res = session.results.get(cid) or ToolResult(output)
        res.exit_code = int(code) if isinstance(code, int) else res.exit_code
        session.results[cid] = res
    elif ptype == "patch_apply_end" and payload.get("success") is False:
        cid = str(payload.get("call_id", ""))
        session.results[cid] = ToolResult(str(payload.get("stderr", "")), is_error=True)


def _handle_call(session: Session, payload: dict[str, Any]) -> None:
    name = str(payload.get("name") or payload.get("type"))
    cid = str(payload.get("call_id") or payload.get("id") or "")
    if payload.get("type") == "custom_tool_call":
        raw = str(payload.get("input", ""))
        if name == "apply_patch":
            session.calls.append(ToolCall(cid, name, "edit", "apply_patch", patch_files(raw)))
        else:
            session.calls.append(ToolCall(cid, name, "other", raw.splitlines()[0] if raw else ""))
        return
    args = _loads(payload.get("arguments", payload.get("action", {})))
    args = args if isinstance(args, dict) else {"input": args}
    if name == "update_plan":
        plan = args.get("plan") if isinstance(args.get("plan"), list) else []
        session.todos = [
            Todo(str(p.get("step", "")), str(p.get("status", "pending")))
            for p in plan
            if isinstance(p, dict) and p.get("step")
        ]
        session.calls.append(ToolCall(cid, name, "todo", "update_plan"))
    elif name == "apply_patch":
        patch = str(args.get("input") or args.get("patch") or "")
        session.calls.append(ToolCall(cid, name, "edit", "apply_patch", patch_files(patch)))
    elif name in ("shell", "exec_command", "shell_command", "local_shell_call", "container.exec"):
        session.calls.append(_shell_call(cid, name, _command_of(args)))
    elif name in ("write_file", "write"):
        path = str(args.get("path") or args.get("file_path") or "")
        session.calls.append(ToolCall(cid, name, "edit", path, [path] if path else []))
    else:
        session.calls.append(ToolCall(cid, name, "other", ""))

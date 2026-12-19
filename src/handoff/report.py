"""Deterministic HANDOFF.md rendering from a parsed Session and GitState."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from handoff.gitstate import GitState
from handoff.models import Session, Todo, clip, first_line, tail

TOOL_LABELS = {"claude": "Claude Code", "codex": "Codex"}
MAX_ASKS = 10
MAX_FAILURES = 8
MAX_LIST = 25
REJECTED_RE = re.compile(r"doesn't want to proceed|user rejected|was rejected", re.IGNORECASE)
TODO_LINE_RE = re.compile(r"^\s*(?:[-*]\s*\[ \]\s*|(?:[-*]\s*)?(?:TODO|FIXME)\b[:\s-]*)(.+)", re.I)
NEXT_HEADER_RE = re.compile(
    r"^\s*(?:#+\s*)?(?:\*\*)?(?:next steps?|remaining(?: work| tasks)?|still to do|to ?do|open items)"
    r"(?:\*\*)?\s*:?\s*(?:\*\*)?\s*$",
    re.IGNORECASE,
)
BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.+)")


@dataclass
class Failure:
    command: str
    error: str
    later_passed: bool = False


def _rel(path: str, root: Path | None) -> str:
    if root is None or not path:
        return path
    try:
        return str(Path(path).resolve().relative_to(root))
    except (ValueError, OSError):
        return path


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if i))


def failures(session: Session) -> list[Failure]:
    """Failed tool calls (non-zero exit / is_error), deduped by command, newest last."""
    by_cmd: dict[str, Failure] = {}
    for call in session.calls:
        res = session.results.get(call.id)
        if res is None:
            continue
        cmd = first_line(call.summary, 200) or call.name
        if call.kind != "shell":
            cmd = f"{call.name}: {cmd}" if cmd != call.name else cmd
        if res.failed and not REJECTED_RE.search(res.output):
            by_cmd.pop(cmd, None)  # re-insert so ordering reflects the latest failure
            code = f"exit {res.exit_code}" if res.exit_code not in (None, 0) else "error"
            by_cmd[cmd] = Failure(cmd, f"[{code}] {tail(res.output)}".rstrip())
        elif cmd in by_cmd and not res.failed:
            by_cmd[cmd].later_passed = True
    return list(by_cmd.values())[-MAX_FAILURES:]


def text_todos(texts: list[str], recent: int = 3) -> list[str]:
    """TODO-ish lines from the most recent assistant messages."""
    found: list[str] = []
    for text in texts[-recent:]:
        in_list = False
        for line in text.splitlines():
            m = TODO_LINE_RE.match(line)
            if m:
                found.append(clip(m.group(1), 200))
                continue
            if NEXT_HEADER_RE.match(line):
                in_list = True
                continue
            b = BULLET_RE.match(line)
            if in_list and b:
                found.append(clip(b.group(1), 200))
            elif line.strip():
                in_list = False
    return _unique(found)


def open_todos(session: Session) -> list[str]:
    plan = [f"[{t.status}] {t.text}" for t in session.todos if t.open]
    return _unique(plan + text_todos(session.assistant_texts))


def _bullets(items: list[str], empty: str = "_None._") -> str:
    if not items:
        return empty
    shown = items[:MAX_LIST]
    more = f"\n- …and {len(items) - MAX_LIST} more" if len(items) > MAX_LIST else ""
    return "\n".join(f"- {i}" for i in shown) + more


def _goal_section(session: Session) -> str:
    if not session.user_prompts:
        return "_No user prompt found in the session log._"
    goal = clip(session.user_prompts[0], 2000)
    out = "\n".join(f"> {ln}" if ln else ">" for ln in goal.splitlines())
    asks = [first_line(p, 200) for p in session.user_prompts[1:]]
    if asks:
        shown = asks[-MAX_ASKS:]
        prefix = f"(showing last {MAX_ASKS} of {len(asks)})\n" if len(asks) > MAX_ASKS else ""
        out += "\n\n**Follow-up asks:**\n" + prefix + _bullets(shown)
    return out


def _done_section(session: Session, root: Path | None) -> str:
    edited = _unique([_rel(f, root) for c in session.calls if c.kind == "edit" for f in c.files])
    read = _unique([_rel(c.files[0] if c.files else c.summary, root) for c in session.calls if c.kind == "read"])
    commands = _unique([first_line(c.summary, 160) for c in session.calls if c.kind == "shell"])
    counts: dict[str, int] = {}
    for c in session.calls:
        counts[c.name] = counts.get(c.name, 0) + 1
    tally = ", ".join(f"{n}×{k}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    parts = [
        f"- {len(session.user_prompts)} user prompt(s), {len(session.assistant_texts)} assistant "
        f"message(s), {len(session.calls)} tool call(s){f' ({tally})' if tally else ''}.",
        f"- Files edited ({len(edited)}): " + (", ".join(f"`{f}`" for f in edited[:MAX_LIST]) or "none"),
        f"- Files inspected ({len(read)}): " + (", ".join(f"`{f}`" for f in read[:15]) or "none")
        + (" …" if len(read) > 15 else ""),
    ]
    if commands:
        parts.append(f"- Recent commands ({len(commands)} unique):")
        parts += [f"  - `{c}`" for c in commands[-10:]]
    if session.assistant_texts:
        last = clip(session.assistant_texts[-1], 1200)
        parts.append("\n**Latest assistant summary:**\n\n" + "\n".join(f"> {ln}" if ln else ">" for ln in last.splitlines()))
    return "\n".join(parts)


def _files_section(session: Session, git: GitState | None, exclude: set[str]) -> str:
    out: list[str] = []
    if git is not None and git.root is not None:
        status = [(c, p) for c, p in git.status if p not in exclude]
        out.append("**Working tree (`git status --porcelain`):**\n")
        out.append("```\n" + "\n".join(f"{c} {p}" for c, p in status) + "\n```" if status else "_Clean._")
        if git.staged_stat:
            out.append("\n**Staged (`git diff --cached --stat`):**\n\n```\n" + git.staged_stat + "\n```")
        if git.diff_stat:
            out.append("\n**Unstaged (`git diff --stat`):**\n\n```\n" + git.diff_stat + "\n```")
    elif git is not None:
        out.append("_Not a git repository._")
    root = git.root if git else None
    logged = _unique([_rel(f, root) for c in session.calls if c.kind == "edit" for f in c.files])
    out.append("\n**Edited/written per session log:**\n\n" + _bullets([f"`{f}`" for f in logged]))
    return "\n".join(out).lstrip("\n")


def _failures_section(session: Session) -> str:
    fails = failures(session)
    if not fails:
        return "_No failing commands detected._"
    blocks = []
    for f in fails:
        note = " _(a later run of the same command succeeded)_" if f.later_passed else ""
        blocks.append(f"- `{f.command}`{note}\n\n  ```\n" + "\n".join(
            f"  {ln}" for ln in f.error.splitlines()) + "\n  ```")
    return "\n".join(blocks)


def _limit_section(session: Session) -> str:
    if not session.limit_evidence:
        return "No usage/rate-limit signal found in the log."
    return "**Detected.** Evidence:\n\n" + _bullets([f"`{e}`" for e in session.limit_evidence[-5:]])


def next_prompt(session: Session, n_todos: int, n_fail: int) -> str:
    goal = first_line(session.user_prompts[0], 160) if session.user_prompts else "the previous task"
    goal = goal.replace('"', "'")
    extras = []
    if n_fail:
        extras.append(f"fix the {n_fail} failing command(s)")
    if n_todos:
        extras.append(f"finish the {n_todos} open TODO(s)")
    todo = (", " + " and ".join(extras)) if extras else ""
    return (
        f"Read HANDOFF.md first — you are taking over a {TOOL_LABELS[session.tool]} session that "
        f'stopped mid-task. Goal: "{goal}". Verify the working tree against "Files Changed"{todo}, '
        f"then continue; don't redo completed work."
    )


def render(
    session: Session,
    git: GitState | None,
    *,
    output_name: str = "HANDOFF.md",
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(timezone.utc)
    root = git.root if git else None
    todos = open_todos(session)
    n_fail = sum(1 for f in failures(session) if not f.later_passed)
    limited = bool(session.limit_evidence)
    branch = (git.branch if git and git.branch else "") or session.git_branch or "unknown"
    header = [
        f"- **Tool:** {TOOL_LABELS[session.tool]}{f' {session.version}' if session.version else ''}",
        f"- **Session:** `{session.id}`",
        f"- **Log:** `{session.path}`",
        f"- **CWD:** `{session.cwd or 'unknown'}`",
        f"- **Git branch:** `{branch}`",
        f"- **Generated:** {now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"- **Usage/rate limit detected:** {'yes — ' + clip(session.limit_evidence[-1], 120) if limited else 'no'}",
    ]
    if session.malformed_lines:
        header.append(f"- **Malformed log lines skipped:** {session.malformed_lines}")
    sections = [
        ("Original Goal", _goal_section(session)),
        ("What's Done", _done_section(session, root)),
        ("Files Changed", _files_section(session, git, {output_name})),
        ("Failing Tests & Commands", _failures_section(session)),
        ("Open TODOs", _bullets(todos, "_No open TODOs found._")),
        ("Usage / Rate Limit", _limit_section(session)),
        ("Next-Agent Prompt", "```text\n" + next_prompt(session, len(todos), n_fail) + "\n```"),
    ]
    body = "\n\n".join(f"## {title}\n\n{text}" for title, text in sections)
    return "# HANDOFF\n\n" + "\n".join(header) + "\n\n" + body + "\n"

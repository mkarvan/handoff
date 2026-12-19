"""Idempotent, non-clobbering install/uninstall of handoff hooks.

Claude Code: adds command hooks under ``hooks.<Event>`` in settings.json using the
``[{"matcher"?: str, "hooks": [{"type": "command", "command": ...}]}]`` structure.
Codex: sets the top-level ``notify`` program in config.toml (Codex appends one JSON
argument describing the finished turn). An existing foreign ``notify`` is never replaced.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any

from handoff.discovery import claude_home, codex_home

DEFAULT_CLAUDE_EVENTS = ("Stop", "SessionEnd")
MARKER_RE = re.compile(r"\bhandoff\b.*--hook\b")
CODEX_MARK = "# managed-by: handoff"


class HookError(Exception):
    pass


def hook_argv(tool: str) -> list[str]:
    return [sys.executable, "-m", "handoff", "--hook", "--tool", tool]


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------- Claude Code


def claude_settings_path(scope: str, project_root: Path) -> Path:
    if scope == "project":
        return project_root / ".claude" / "settings.local.json"
    return claude_home() / "settings.json"


def _load_settings(path: Path) -> dict[str, Any]:
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HookError(f"{path} is not valid JSON ({exc}); refusing to modify it") from exc
    if not isinstance(data, dict):
        raise HookError(f"{path} does not contain a JSON object; refusing to modify it")
    return data


def _is_ours(hook: Any) -> bool:
    return isinstance(hook, dict) and bool(MARKER_RE.search(str(hook.get("command", ""))))


def install_claude(path: Path, events: tuple[str, ...] = DEFAULT_CLAUDE_EVENTS) -> list[str]:
    """Add handoff hooks for *events*; returns the events that were newly added."""
    settings = _load_settings(path)
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise HookError(f"{path}: 'hooks' is not an object; refusing to modify it")
    command = shlex.join(hook_argv("claude"))
    added = []
    for event in events:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise HookError(f"{path}: hooks.{event} is not a list; refusing to modify it")
        if any(_is_ours(h) for g in groups if isinstance(g, dict) for h in g.get("hooks", [])):
            continue
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 60}]})
        added.append(event)
    if added:
        _atomic_write(path, json.dumps(settings, indent=2) + "\n")
    return added


def uninstall_claude(path: Path) -> int:
    """Remove only handoff hooks; returns the number of hook entries removed."""
    if not path.exists():
        return 0
    settings = _load_settings(path)
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    removed = 0
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                kept = [h for h in group["hooks"] if not _is_ours(h)]
                removed += len(group["hooks"]) - len(kept)
                if not kept:
                    continue
                group = {**group, "hooks": kept}
            kept_groups.append(group)
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    if not hooks:
        del settings["hooks"]
    if removed:
        _atomic_write(path, json.dumps(settings, indent=2) + "\n")
    return removed


# ---------------------------------------------------------------------- Codex


def codex_config_path(scope: str, project_root: Path) -> Path:
    if scope == "project":
        return project_root / ".codex" / "config.toml"
    return codex_home() / "config.toml"


def _toml_array(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(i) for i in items) + "]"


def _top_level_notify(lines: list[str]) -> int | None:
    """Index of a top-level ``notify =`` line (before the first [table]), if any."""
    for i, line in enumerate(lines):
        if re.match(r"\s*\[", line):
            return None
        if re.match(r"\s*notify\s*=", line):
            return i
    return None


def install_codex(path: Path) -> bool:
    """Set ``notify`` to handoff; returns False if already installed. Never replaces a foreign notify."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    idx = _top_level_notify(lines)
    if idx is not None:
        if CODEX_MARK in lines[idx] or MARKER_RE.search(lines[idx]):
            return False
        raise HookError(
            f"{path} already sets notify = ...; refusing to replace it. "
            "Use the shell-wrapper fallback from the README, or chain handoff from your notify script."
        )
    line = f"notify = {_toml_array(hook_argv('codex'))}  {CODEX_MARK}"
    _atomic_write(path, line + "\n" + text)  # top-level keys must precede any [table]
    return True


def uninstall_codex(path: Path) -> bool:
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [ln for ln in lines if CODEX_MARK not in ln]
    if len(kept) == len(lines):
        return False
    _atomic_write(path, "".join(kept))
    return True

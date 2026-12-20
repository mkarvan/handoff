"""Idempotent, non-clobbering install/uninstall of handoff hooks.

Claude Code: adds command hooks under ``hooks.<Event>`` in settings.json using the
``[{"matcher"?: str, "hooks": [{"type": "command", "command": ...}]}]`` structure.
Codex: sets the top-level ``notify`` program in config.toml (Codex appends one JSON
argument describing the finished turn). An existing foreign ``notify`` is never replaced.

Ownership is exact: only hook entries whose command is precisely the argv this module
generates (``<python> -I -m handoff --hook --tool <tool>``, or the pre-0.2 form without
``-I``, where ``<python>`` has an interpreter basename like ``python3.12``) are treated as
handoff's. Unrelated commands, groups and comments are left alone. A recognized legacy
hook that cannot be upgraded safely is an error, never silently kept.

Config files that are symlinks are edited in place at their resolved target (so dotfile
managers keep working). Writes are atomic, serialized between handoff processes with an
advisory lock, and re-validated immediately before the rename; new files are ``0600``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from handoff.discovery import claude_home, codex_home

try:  # POSIX advisory locking for cooperating writers
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised on 3.10 only
    tomllib = None  # type: ignore[assignment]

DEFAULT_CLAUDE_EVENTS = ("Stop", "SessionEnd")
KNOWN_CLAUDE_EVENTS = (
    "Stop", "SessionEnd", "StopFailure", "SubagentStop", "PreCompact", "SessionStart",
    "UserPromptSubmit", "Notification", "PreToolUse", "PostToolUse",
)
CODEX_MARK = "# managed-by: handoff"
HOOK_ARGS = ["-I", "-m", "handoff", "--hook", "--tool"]
LEGACY_HOOK_ARGS = ["-m", "handoff", "--hook", "--tool"]
CODEX_LINE_RE = re.compile(r"^notify = (\[.*\])  " + re.escape(CODEX_MARK) + r"\r?\n?$")
# Exact interpreter basenames: python, python3, python3.12, python3.12.exe (not python-wrapper).
PYTHON_EXE_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", re.IGNORECASE)
NEW_FILE_MODE = 0o600  # config files we create may later hold credentials


class HookError(Exception):
    pass


def hook_argv(tool: str) -> list[str]:
    # -I: isolated mode. The hook runs inside arbitrary repositories; without it a
    # repo-local handoff.py / handoff/ on the CWD could shadow the installed package.
    return [sys.executable, *HOOK_ARGS, tool]


def is_our_argv(argv: Any, tool: str) -> bool:
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv) or len(argv) < 2:
        return False
    if not PYTHON_EXE_RE.fullmatch(os.path.basename(argv[0])):
        return False
    return argv[1:] in (HOOK_ARGS + [tool], LEGACY_HOOK_ARGS + [tool])


def _is_legacy(argv: list[str]) -> bool:
    return argv[1:2] != ["-I"]


@functools.lru_cache(maxsize=None)
def _isolated_import_ok(executable: str) -> bool:
    try:
        proc = subprocess.run(
            [executable, "-I", "-c", "import handoff"], cwd=tempfile.gettempdir(),
            capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _check_installable() -> None:
    if not _isolated_import_ok(sys.executable):
        raise HookError(
            f"`{sys.executable} -I -m handoff` cannot import handoff (is it only on PYTHONPATH?). "
            "Install it with `pipx install` or `pip install` into this interpreter first."
        )


# ------------------------------------------------------------------ file I/O


@dataclass
class _Loaded:
    path: Path  # resolved write target
    text: str | None  # None if the file does not exist


def _load(path: Path) -> _Loaded:
    try:
        target = path.resolve() if path.is_symlink() else path
        if target.exists() and not target.is_file():
            raise HookError(f"{path} is not a regular file; refusing to modify it")
        try:
            data = target.read_bytes()
        except FileNotFoundError:
            return _Loaded(target, None)
        return _Loaded(target, data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise HookError(f"{path} is not valid UTF-8 ({exc.reason}); refusing to modify it") from exc
    except (OSError, RuntimeError) as exc:
        raise HookError(f"cannot read {path}: {exc}") from exc


@contextlib.contextmanager
def _dir_lock(directory: Path) -> Iterator[None]:
    """Exclusive advisory lock (flock on the directory) serializing cooperating writers."""
    if fcntl is None:  # pragma: no cover - Windows
        yield
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        yield  # cannot open the directory for locking; the revalidation below still applies
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            pass  # filesystem without flock support
        yield
    finally:
        os.close(fd)  # releases the lock


def _snapshot(path: Path) -> tuple[os.stat_result | None, str | None]:
    try:
        st = path.stat()
        return st, path.read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        return None, None


def _same(a: os.stat_result | None, b: os.stat_result | None) -> bool:
    if a is None or b is None:
        return a is b
    return (a.st_ino, a.st_size, a.st_mtime_ns) == (b.st_ino, b.st_size, b.st_mtime_ns)


def _atomic_write(loaded: _Loaded, text: str) -> None:
    path = loaded.path
    changed = HookError(f"{path} changed while it was being edited; nothing written, try again")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _dir_lock(path.parent):
            before, current = _snapshot(path)
            if current != loaded.text:
                raise changed
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(text)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp, (before.st_mode & 0o777) if before is not None else NEW_FILE_MODE)
                after, current = _snapshot(path)  # revalidate immediately before the swap
                if not _same(before, after) or current != loaded.text:
                    raise changed
                os.replace(tmp, path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
    except OSError as exc:
        raise HookError(f"cannot write {path}: {exc}") from exc


# ---------------------------------------------------------------- Claude Code


def claude_settings_path(scope: str, project_root: Path) -> Path:
    if scope == "project":
        return project_root / ".claude" / "settings.local.json"
    return claude_home() / "settings.json"


def _parse_settings(path: Path, loaded: _Loaded) -> dict[str, Any]:
    if loaded.text is None or not loaded.text.strip():
        return {}
    try:
        data = json.loads(loaded.text)
    except (ValueError, RecursionError) as exc:
        raise HookError(f"{path} is not valid JSON ({exc}); refusing to modify it") from exc
    if not isinstance(data, dict):
        raise HookError(f"{path} does not contain a JSON object; refusing to modify it")
    return data


def _command_argv(hook: Any) -> list[str] | None:
    if not isinstance(hook, dict) or hook.get("type") != "command" or not isinstance(hook.get("command"), str):
        return None
    try:
        return shlex.split(hook["command"])
    except ValueError:
        return None


def _is_ours(hook: Any, tool: str = "claude") -> bool:
    return is_our_argv(_command_argv(hook), tool)


def _validate_groups(path: Path, event: str, groups: Any) -> list[Any]:
    if not isinstance(groups, list):
        raise HookError(f"{path}: hooks.{event} is not a list; refusing to modify it")
    for i, g in enumerate(groups):
        if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
            raise HookError(f"{path}: hooks.{event}[{i}] is not a {{'hooks': [...]}} group; refusing to modify it")
        if not all(isinstance(h, dict) for h in g["hooks"]):
            raise HookError(f"{path}: hooks.{event}[{i}].hooks contains a non-object; refusing to modify it")
    return groups


def install_claude(path: Path, events: tuple[str, ...] = DEFAULT_CLAUDE_EVENTS) -> list[str]:
    """Add handoff hooks for *events*; returns the events that were newly added (or upgraded)."""
    if not events:
        raise HookError("no hook events given")
    _check_installable()
    loaded = _load(path)
    settings = _parse_settings(path, loaded)
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise HookError(f"{path}: 'hooks' is not an object; refusing to modify it")
    for event in events:  # validate everything we may touch before mutating anything
        if event in hooks:
            _validate_groups(path, event, hooks[event])
    command = shlex.join(hook_argv("claude"))
    added = []
    for event in events:
        groups = hooks.setdefault(event, [])
        ours = [h for g in groups for h in g["hooks"] if _is_ours(h)]
        if ours:
            legacy = [h for h in ours if _is_legacy(_command_argv(h) or [])]
            for h in legacy:  # upgrade pre-isolation installs in place
                h["command"] = command
            if legacy:
                added.append(event)
            continue
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 60}]})
        added.append(event)
    if added:
        settings["hooks"] = hooks
        _atomic_write(loaded, json.dumps(settings, indent=2) + "\n")
    return added


def uninstall_claude(path: Path) -> int:
    """Remove only handoff hooks; returns the number of hook entries removed."""
    loaded = _load(path)
    if loaded.text is None:
        return 0
    settings = _parse_settings(path, loaded)
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    removed = 0
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        touched = False
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                kept = [h for h in group["hooks"] if not _is_ours(h)]
                n = len(group["hooks"]) - len(kept)
                if n:
                    removed += n
                    touched = True
                    if not kept:
                        continue  # drop only groups that we emptied
                    group = {**group, "hooks": kept}
            kept_groups.append(group)
        if not touched:
            continue
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    if removed and not hooks:
        del settings["hooks"]
    if removed:
        _atomic_write(loaded, json.dumps(settings, indent=2) + "\n")
    return removed


# ---------------------------------------------------------------------- Codex


def codex_config_path(scope: str, project_root: Path) -> Path:
    if scope == "project":
        return project_root / ".codex" / "config.toml"
    return codex_home() / "config.toml"


def _toml_array(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(i) for i in items) + "]"


def codex_line(argv: list[str] | None = None) -> str:
    return f"notify = {_toml_array(argv or hook_argv('codex'))}  {CODEX_MARK}"


class TomlAmbiguous(Exception):
    """The conservative scanner met a construct it does not fully understand."""


@dataclass
class TopLevelKey:
    key: tuple[str, ...]
    start_line: int
    end_line: int


_BARE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_SCALAR = re.compile(r"[A-Za-z0-9_:.+\-]+")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}$")


class _Scanner:
    """Conservative TOML lexer for the whole document.

    Collects top-level keys (those before the first table header) and every table header
    (``[a.b]`` / ``[[a.b]]``). It understands quoted/dotted keys, basic/literal/multiline
    strings, nested arrays, inline tables and comments, and raises TomlAmbiguous on
    anything else.
    """

    def __init__(self, text: str) -> None:
        self.t = text[1:] if text.startswith("﻿") else text
        self.i = 0
        self.tables: list[tuple[str, ...]] = []

    def peek(self, k: int = 1) -> str:
        return self.t[self.i:self.i + k]

    def line(self, pos: int) -> int:
        return self.t.count("\n", 0, pos)

    def ws(self, newlines: bool = False) -> None:
        chars = " \t\r\n" if newlines else " \t"
        while self.i < len(self.t):
            c = self.t[self.i]
            if c in chars:
                self.i += 1
            elif c == "#":
                while self.i < len(self.t) and self.t[self.i] != "\n":
                    self.i += 1
            elif c == "\r" and self.peek(2) == "\r\n":
                self.i += 1
            else:
                break

    def scan(self) -> tuple[list[TopLevelKey], int | None]:
        keys: list[TopLevelKey] = []
        first_table: int | None = None
        while True:
            self.ws(newlines=True)
            if self.i >= len(self.t):
                return keys, first_table
            if self.t[self.i] == "[":
                if first_table is None:
                    first_table = self.line(self.i)
                self.tables.append(self.header())
                continue
            start = self.i
            key = self.key()
            self.ws()
            if self.peek() != "=":
                raise TomlAmbiguous(f"expected '=' on line {self.line(self.i) + 1}")
            self.i += 1
            self.ws()
            self.value()
            self.ws()
            if self.i < len(self.t) and self.peek() not in ("\n", "\r"):
                raise TomlAmbiguous(f"trailing content on line {self.line(self.i) + 1}")
            if first_table is None:
                keys.append(TopLevelKey(key, self.line(start), self.line(self.i)))

    def header(self) -> tuple[str, ...]:
        array = self.peek(2) == "[["
        close = "]]" if array else "]"
        self.i += len(close)
        key = self.key()
        self.ws()
        if self.peek(len(close)) != close:
            raise TomlAmbiguous(f"malformed table header on line {self.line(self.i) + 1}")
        self.i += len(close)
        self.ws()
        if self.i < len(self.t) and self.peek() not in ("\n", "\r"):
            raise TomlAmbiguous(f"trailing content after table header on line {self.line(self.i) + 1}")
        return key

    def key(self) -> tuple[str, ...]:
        parts = []
        while True:
            self.ws()
            c = self.peek()
            if c == '"':
                parts.append(self.basic_string())
            elif c == "'":
                parts.append(self.literal_string())
            else:
                j = self.i
                while self.i < len(self.t) and self.t[self.i] in _BARE:
                    self.i += 1
                if self.i == j:
                    raise TomlAmbiguous(f"unexpected key syntax on line {self.line(j) + 1}")
                parts.append(self.t[j:self.i])
            self.ws()
            if self.peek() != ".":
                return tuple(parts)
            self.i += 1

    def basic_string(self) -> str:
        if self.peek(3) == '"""':
            self.i += 3
            while self.i < len(self.t):
                if self.t[self.i] == "\\":
                    self.i += 2
                    continue
                if self.peek(3) == '"""':
                    self.i += 3
                    while self.peek() == '"' and self.peek(3) != '"""':  # up to two quotes before the end
                        self.i += 1
                    return ""
                self.i += 1
            raise TomlAmbiguous("unterminated multiline string")
        self.i += 1
        j = self.i
        while self.i < len(self.t):
            c = self.t[self.i]
            if c == "\\":
                self.i += 2
                continue
            if c == '"':
                raw = self.t[j:self.i]
                self.i += 1
                try:
                    return json.loads(f'"{raw}"', strict=False)
                except json.JSONDecodeError as exc:
                    raise TomlAmbiguous("unsupported string escape") from exc
            if c == "\n":
                break
            self.i += 1
        raise TomlAmbiguous("unterminated string")

    def literal_string(self) -> str:
        if self.peek(3) == "'''":
            end = self.t.find("'''", self.i + 3)
            if end < 0:
                raise TomlAmbiguous("unterminated multiline literal string")
            self.i = end + 3
            while self.peek() == "'" and self.peek(3) != "'''":
                self.i += 1
            return ""
        end = self.t.find("'", self.i + 1)
        nl = self.t.find("\n", self.i + 1)
        if end < 0 or (0 <= nl < end):
            raise TomlAmbiguous("unterminated literal string")
        raw = self.t[self.i + 1:end]
        self.i = end + 1
        return raw

    def value(self) -> None:
        c = self.peek()
        if c == '"':
            self.basic_string()
        elif c == "'":
            self.literal_string()
        elif c == "[":
            self.i += 1
            while True:
                self.ws(newlines=True)
                if self.peek() == "]":
                    self.i += 1
                    return
                self.value()
                self.ws(newlines=True)
                if self.peek() == ",":
                    self.i += 1
                elif self.peek() != "]":
                    raise TomlAmbiguous(f"malformed array near line {self.line(self.i) + 1}")
        elif c == "{":
            self.i += 1
            self.ws()
            if self.peek() == "}":
                self.i += 1
                return
            while True:
                self.key()
                self.ws()
                if self.peek() != "=":
                    raise TomlAmbiguous("malformed inline table")
                self.i += 1
                self.ws()
                self.value()
                self.ws()
                if self.peek() == ",":
                    self.i += 1
                elif self.peek() == "}":
                    self.i += 1
                    return
                else:
                    raise TomlAmbiguous("malformed inline table")
        else:
            m = _SCALAR.match(self.t, self.i)
            if not m:
                raise TomlAmbiguous(f"unsupported value on line {self.line(self.i) + 1}")
            self.i = m.end()
            if _DATE.search(m.group()) and self.peek() == " " and self.t[self.i + 1:self.i + 2].isdigit():
                m2 = _SCALAR.match(self.t, self.i + 1)
                self.i = m2.end() if m2 else self.i


def scan_toml_top_level(text: str) -> tuple[list[TopLevelKey], int | None]:
    return _Scanner(text).scan()


def scan_toml(text: str) -> tuple[list[TopLevelKey], list[tuple[str, ...]]]:
    """(top-level keys, all table headers) for the whole document."""
    sc = _Scanner(text)
    keys, _ = sc.scan()
    return keys, sc.tables


def _toml_loads(path: Path, text: str) -> dict[str, Any] | None:
    """Full parse when tomllib exists (None on 3.10); HookError if the file is invalid."""
    if tomllib is None:
        return None
    try:
        return tomllib.loads(text.lstrip("\ufeff"))
    except tomllib.TOMLDecodeError as exc:
        raise HookError(f"{path} is not valid TOML ({exc}); refusing to modify it") from exc


def _top_level_notify(path: Path, text: str, data: dict[str, Any] | None) -> tuple[bool, Any]:
    """(present, value-if-known) for a top-level ``notify`` key."""
    if data is not None:
        return ("notify" in data, data.get("notify"))
    try:
        keys, tables = scan_toml(text)
    except TomlAmbiguous as exc:
        raise HookError(f"{path}: cannot safely analyse this TOML ({exc}); refusing to modify it. "
                        "Add the notify line from the README by hand.") from exc
    if any(t[0] == "notify" for t in tables):  # [notify] / [notify.x] / [[notify]] tables
        return True, None
    for k in keys:
        if k.key[0] == "notify":
            if k.key != ("notify",):
                return True, None
            lines = text.lstrip("\ufeff").splitlines(keepends=True)
            m = CODEX_LINE_RE.match(lines[k.start_line]) if k.start_line == k.end_line else None
            if not m:
                return True, None
            try:
                return True, json.loads(m.group(1))
            except (ValueError, RecursionError) as exc:
                raise HookError(f"{path}: cannot parse the notify value on line {k.start_line + 1}; "
                                "refusing to modify it") from exc
    return False, None


def _verify_codex(path: Path, old: str, new: str, want_notify: list[str] | None) -> None:
    """Check that *new* differs from *old* only in the top-level notify key."""
    if tomllib is not None:
        before = _toml_loads(path, old) or {}
        try:
            after = tomllib.loads(new.lstrip("\ufeff"))
        except tomllib.TOMLDecodeError as exc:
            raise HookError(f"{path}: edit would produce invalid TOML ({exc}); nothing written") from exc
        strip = lambda d: {k: v for k, v in d.items() if k != "notify"}  # noqa: E731
        ok = strip(before) == strip(after) and after.get("notify") == want_notify
        if want_notify is None:
            ok = ok and "notify" not in after
        if not ok:
            raise HookError(f"{path}: edit would change more than the notify key; nothing written")
        return
    try:
        keys, tables = scan_toml(new)
    except TomlAmbiguous as exc:
        raise HookError(f"{path}: edit could not be verified ({exc}); nothing written") from exc
    notify = [k for k in keys if k.key[0] == "notify"]
    if any(t[0] == "notify" for t in tables):
        raise HookError(f"{path}: edit would conflict with a [notify] table; nothing written")
    if (want_notify is None and notify) or (want_notify is not None and len(notify) != 1):
        raise HookError(f"{path}: edit could not be verified; nothing written")


def install_codex(path: Path) -> bool:
    """Set ``notify`` to handoff; returns False if already installed. Never replaces a foreign notify."""
    _check_installable()
    loaded = _load(path)
    text = loaded.text or ""
    data = _toml_loads(path, text)
    present, value = _top_level_notify(path, text, data)
    line = codex_line()
    if present:
        if is_our_argv(value, "codex"):
            if not _is_legacy(value):
                return False
            new = _replace_managed_line(path, text, line)
            if new is None:  # never leave the unsafe non-isolated legacy hook silently active
                raise HookError(
                    f"{path}: found a legacy handoff notify (without -I) that cannot be upgraded "
                    f"safely; replace it by hand with: {line}"
                )
            _verify_codex(path, text, new, hook_argv("codex"))
            _atomic_write(loaded, new)
            return True
        raise HookError(
            f"{path} already sets notify = ...; refusing to replace it. "
            "Call `handoff --hook --tool codex \"$1\"` from your notify script instead (see README)."
        )
    bom = "﻿" if text.startswith("﻿") else ""
    body = text[len(bom):]
    newline = "\r\n" if "\r\n" in body and "\n" not in body.replace("\r\n", "") else "\n"
    new = bom + line + newline + body  # a top-level key at the very top is always valid
    _verify_codex(path, text, new, hook_argv("codex"))
    _atomic_write(loaded, new)
    return True


def _managed_candidates(text: str) -> list[int]:
    out = []
    for i, ln in enumerate(text.splitlines(keepends=True)):
        m = CODEX_LINE_RE.match(ln.lstrip("﻿") if i == 0 else ln)
        if not m:
            continue
        try:
            argv = json.loads(m.group(1))
        except (ValueError, RecursionError):
            continue
        if is_our_argv(argv, "codex"):
            out.append(i)
    return out


def _without_line(text: str, idx: int, replacement: str | None = None) -> str:
    lines = text.splitlines(keepends=True)
    bom = "﻿" if idx == 0 and lines[0].startswith("﻿") else ""
    if replacement is None:
        lines[idx] = bom
    else:
        ending = "\r\n" if lines[idx].endswith("\r\n") else ("\n" if lines[idx].endswith("\n") else "")
        lines[idx] = bom + replacement + ending
    return "".join(lines)


def _top_level_line_ok(text: str, idx: int) -> bool:
    try:
        keys, tables = scan_toml(text)
    except TomlAmbiguous:
        return False
    if any(t[0] == "notify" for t in tables):
        return False
    return any(k.key == ("notify",) and k.start_line == k.end_line == idx for k in keys)


def _replace_managed_line(path: Path, text: str, replacement: str | None) -> str | None:
    for idx in _managed_candidates(text):
        new = _without_line(text, idx, replacement)
        if tomllib is None and not _top_level_line_ok(text, idx):
            continue
        try:
            _verify_codex(path, text, new, None if replacement is None else hook_argv("codex"))
        except HookError:
            continue
        return new
    return None


def uninstall_codex(path: Path) -> bool:
    loaded = _load(path)
    if loaded.text is None:
        return False
    text = loaded.text
    data = _toml_loads(path, text)
    present, value = _top_level_notify(path, text, data)
    if not present or not is_our_argv(value, "codex"):
        return False  # nothing of ours; unrelated lines (even with the marker) stay
    new = _replace_managed_line(path, text, None)
    if new is None:
        raise HookError(f"{path}: found handoff's notify but could not remove it safely; edit it by hand")
    _atomic_write(loaded, new)
    return True

"""Command-line entry point: ``handoff`` and ``handoff {install,uninstall}-hook``."""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from handoff import __version__
from handoff.discovery import (
    AmbiguousSession,
    SessionRef,
    detect_tool,
    discover,
    file_id,
    find_by_id,
    find_session,
    matches,
    parse_session,
    select_by_id,
)
from handoff.gitstate import Deadline, GitState, capture, find_root
from handoff.hooks import (
    DEFAULT_CLAUDE_EVENTS,
    KNOWN_CLAUDE_EVENTS,
    HookError,
    claude_settings_path,
    codex_config_path,
    install_claude,
    install_codex,
    uninstall_claude,
    uninstall_codex,
)
from handoff.models import DeadlineExceeded, Session, ToolName, as_str, safe_json, safe_path
from handoff.report import MARKER, render

HOOK_COMMANDS = {
    "install-hook": "install",
    "uninstall-hook": "uninstall",
    "install-hooks": "install",  # aliases kept for compatibility
    "uninstall-hooks": "uninstall",
}
DEFAULT_OUTPUT = "HANDOFF.md"
HOOK_DEADLINE = 45.0  # seconds; the installed Claude hook times out at 60
EVENT_RE = re.compile(r"[A-Z][A-Za-z]{1,63}")


class OutputError(Exception):
    pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="handoff",
        description="Write HANDOFF.md from the latest Claude Code / Codex session for this repo.",
        epilog="Hook management: handoff install-hook --help | handoff uninstall-hook --help",
    )
    p.add_argument("--tool", choices=("auto", "claude", "codex"), default="auto",
                   help="which agent's logs to read (default: auto = newest match)")
    p.add_argument("--session", metavar="ID|PATH", help="exact session id, unique id prefix, or path to a .jsonl log")
    p.add_argument("--cwd", type=Path, default=None, help="project directory (default: current dir)")
    p.add_argument("-o", "--output", default=DEFAULT_OUTPUT,
                   help="output file; relative paths resolve against the repo root (default: HANDOFF.md)")
    p.add_argument("--stdout", action="store_true", help="print the handoff instead of writing a file")
    p.add_argument("--no-git", action="store_true",
                   help="skip git status/diff collection (the repo root is still looked up for session matching)")
    p.add_argument("--list", action="store_true", help="list discovered sessions for this repo and exit")
    p.add_argument("--all", action="store_true", help="with --list: show sessions from every project")
    p.add_argument("--hook", action="store_true",
                   help="hook mode: read hook JSON (stdin or trailing arg), never fail, exit 0 on miss")
    p.add_argument("--redact", action="store_true",
                   help="mask common secrets (API keys, tokens, Bearer/AWS/GitHub/OpenAI/Anthropic credentials)")
    p.add_argument("payload", nargs="?", help=argparse.SUPPRESS)  # Codex notify appends JSON here
    p.add_argument("--version", action="version", version=f"handoff {__version__}")
    return p


def validate_args(p: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.payload is not None and not args.hook:
        p.error(f"unexpected argument: {args.payload!r}")
    if args.all and not args.list:
        p.error("--all only makes sense with --list")
    if args.list:
        for flag, bad in (("--session", args.session), ("--stdout", args.stdout),
                          ("-o/--output", args.output != DEFAULT_OUTPUT), ("--hook", args.hook)):
            if bad:
                p.error(f"--list cannot be combined with {flag}")
    if args.hook:
        for flag, bad in (("--session", args.session), ("--stdout", args.stdout), ("--cwd", args.cwd)):
            if bad:
                p.error(f"--hook cannot be combined with {flag} (identity comes from the hook payload)")


def build_hooks_parser(command: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=f"handoff {command}")
    p.add_argument("--target", "--tool", dest="target", choices=("all", "claude", "codex"), default="all",
                   help="which agent to configure (--tool is an alias)")
    p.add_argument("--scope", choices=("user", "project"), default="user",
                   help="user: ~/.claude/settings.json + ~/.codex/config.toml; "
                        "project: <repo>/.claude/settings.local.json + <repo>/.codex/config.toml")
    p.add_argument("--claude-settings", type=Path, help="explicit Claude settings.json path")
    p.add_argument("--codex-config", type=Path, help="explicit Codex config.toml path")
    if HOOK_COMMANDS[command] == "install":
        p.add_argument("--events", default=",".join(DEFAULT_CLAUDE_EVENTS),
                       help="comma-separated Claude Code hook events (default: %(default)s; "
                            f"known: {', '.join(KNOWN_CLAUDE_EVENTS)})")
        p.add_argument("--allow-unknown-events", action="store_true",
                       help="accept event names not in the known list (for newer Claude Code versions)")
    return p


def _read_hook_payload(arg: str | None) -> dict[str, Any] | None:
    """The hook JSON object, or None if it is missing, malformed, or not an object."""
    raw = arg
    if raw is None:
        try:
            raw = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read(10 * 1024 * 1024)
        except (OSError, ValueError):
            return None
    if not raw or not raw.strip():
        return None
    data = safe_json(raw)
    return data if isinstance(data, dict) else None


def _print_list(refs: list[SessionRef]) -> None:
    if not refs:
        print("No sessions found.")
        return
    for r in refs:
        print(f"{r.modified}  {r.tool:<6}  {r.id}  {r.cwd or '?'}\n    {r.path}")


def _output_target(output: str, root: Path, *, hook: bool) -> tuple[Path, str | None]:
    """(path, repo-relative name or None). In hook mode the file must stay inside *root*."""
    out = safe_path(output)
    if not out.is_absolute():
        out = root / out
    out = Path(os.path.normpath(out))
    try:
        rel: str | None = str(out.parent.resolve().relative_to(root.resolve()) / out.name)
        rel = rel[2:] if rel.startswith("./") else rel
    except ValueError:
        rel = None
    if hook and rel is None:
        raise OutputError(f"{out} is outside {root}")
    if out.is_symlink():
        raise OutputError(f"{out} is a symlink; refusing to replace it (use --stdout or another -o)")
    if out.exists() and not out.is_file():
        raise OutputError(f"{out} is not a regular file")
    return out, rel


def write_report(out: Path, text: str) -> None:
    """Atomically replace *out* (never following a symlink) with a 0600 file."""
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        if out.is_symlink():  # re-check right before the swap
            raise OutputError(f"{out} became a symlink; refusing to replace it")
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _generated_by_us(out: Path) -> bool:
    try:
        with out.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.readline().rstrip("\n") == MARKER
    except FileNotFoundError:
        return True
    except OSError:
        return False


def run(args: argparse.Namespace) -> int:
    if args.hook:
        return run_hook(args)
    cwd = safe_path(str(args.cwd or Path.cwd())).resolve()
    root, root_error = find_root(cwd)  # needed for session matching even with --no-git
    if root_error:
        print(f"handoff: warning: git repository detection failed ({root_error}); using {cwd}", file=sys.stderr)

    if args.list:  # no git status/diff collection needed
        refs = discover(args.tool)
        _print_list(refs if args.all else [r for r in refs if matches(r.cwd, cwd, root)])
        return 0

    path: Path | None = None
    tool: ToolName | None = None if args.tool == "auto" else args.tool
    explicit = bool(args.session)
    if args.session and safe_path(args.session).is_file():
        path = safe_path(args.session)
    else:
        try:
            if args.session:
                hits = find_by_id(args.session, args.tool)
                ref = hits[0] if hits else select_by_id(discover(args.tool), args.session)
            else:
                ref = find_session(discover(args.tool), cwd, root)
        except AmbiguousSession as exc:
            print(f"handoff: session prefix {exc.session!r} is ambiguous; candidates:", file=sys.stderr)
            for r in exc.candidates[:20]:
                print(f"  {r.tool:<6} {r.id}  {r.cwd or '?'}", file=sys.stderr)
            return 1
        if ref:
            path, tool = ref.path, ref.tool
    if path is None:
        what = f"session {args.session!r}" if args.session else f"a session for {root or cwd}"
        print(f"handoff: could not find {what} (try --list --all)", file=sys.stderr)
        return 1

    session = parse_session(path, tool)
    base = root or cwd
    notes = []
    if explicit and session.cwd and not matches(session.cwd, cwd, root):
        notes.append(f"this session ran in {session.cwd}, but git state and output are for {base}")
        print(f"handoff: warning: {notes[-1]}", file=sys.stderr)
    try:
        out, rel = (None, None) if args.stdout else _output_target(args.output, base, hook=False)
    except OutputError as exc:
        print(f"handoff: {exc}", file=sys.stderr)
        return 1
    rel = rel or (Path(args.output).name if args.stdout else None)
    git: GitState | None = None if args.no_git else capture(cwd, exclude=[rel] if rel else [])
    prompt_name = rel or (str(out) if out else DEFAULT_OUTPUT)  # outside the repo: keep the directory
    text = render(session, git, output_name=prompt_name, notes=notes, redact=args.redact)
    if out is None:
        sys.stdout.write(text)
        return 0
    try:
        write_report(out, text)
    except (OSError, OutputError) as exc:
        print(f"handoff: cannot write {out}: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {out} ({session.tool} session {session.id})")
    return 0


def identity_ok(session: Session, tool: ToolName, path: Path, sid: str) -> bool:
    """True if *path* is a real transcript of *tool* whose identity agrees with *sid*.

    The log must contain at least one recognizable record. Session ids recorded inside the
    log win over the file name: a file name that names a different session, or a payload id
    the log never recorded, is a conflict. The file name is only used when the log records
    no id at all.
    """
    if session.records == 0:
        return False
    fid = file_id(path, tool)
    if session.recorded_ids:
        if fid and fid not in session.recorded_ids:
            return False
        return not sid or sid in session.recorded_ids
    return not sid or sid == (fid or path.stem)


def run_hook(args: argparse.Namespace) -> int:
    """Hook mode: silent; exits 0 without writing unless the payload identifies a session."""
    payload = _read_hook_payload(args.payload)
    if payload is None:
        return 0
    try:
        return _run_hook(args, payload, Deadline(HOOK_DEADLINE))
    except DeadlineExceeded:
        return 0  # budget exhausted: leave the existing file untouched


def _run_hook(args: argparse.Namespace, payload: dict[str, Any], deadline: Deadline) -> int:
    transcript = as_str(payload.get("transcript_path"))
    sid = as_str(payload.get("session_id")) or as_str(payload.get("thread-id")) or as_str(payload.get("thread_id"))
    if not transcript and not sid:
        return 0
    tool: ToolName | None = None if args.tool == "auto" else args.tool
    path: Path | None = None
    if transcript:
        p = safe_path(transcript)
        if p.suffix == ".jsonl" and p.is_file():
            path = p
    if path is None and sid:
        hits = find_by_id(sid, args.tool, deadline) or [
            r for r in [select_by_id(discover(args.tool, deadline), sid, exact=True)] if r
        ]
        if hits:
            path, tool = hits[0].path, hits[0].tool
    if path is None:
        return 0
    tool = tool or detect_tool(path)
    session = parse_session(path, tool, deadline)
    if not identity_ok(session, tool, path, sid):
        return 0  # empty/foreign log, or its identity disagrees with the payload

    pcwd = as_str(payload.get("cwd"))
    cwd = safe_path(pcwd) if pcwd else Path.cwd()
    if not cwd.is_absolute() or not cwd.is_dir():
        return 0
    cwd = cwd.resolve()
    root, root_error = find_root(cwd, deadline)
    if root_error:
        return 0  # never guess the destination when git could not tell us the repo root
    if not matches(session.cwd, cwd, root):
        return 0  # the session belongs to another project
    base = root or cwd
    try:
        out, rel = _output_target(args.output, base, hook=True)
    except OutputError:
        return 0
    if not _generated_by_us(out):
        return 0  # never clobber a hand-written HANDOFF.md from a hook
    git = None if args.no_git else capture(cwd, exclude=[rel] if rel else [], deadline=deadline)
    if git is not None and git.root != root:
        return 0  # repository detection changed or failed mid-run
    text = render(session, git, output_name=rel or out.name, redact=args.redact)
    deadline.check()
    write_report(out, text)
    return 0


def run_hooks(command: str, argv: Sequence[str]) -> int:
    parser = build_hooks_parser(command)
    args = parser.parse_args(argv)
    install = HOOK_COMMANDS[command] == "install"
    events: tuple[str, ...] = ()
    if install:
        events = tuple(dict.fromkeys(e.strip() for e in args.events.split(",") if e.strip()))
        if not events:
            parser.error("--events must name at least one event")
        bad = [e for e in events if not EVENT_RE.fullmatch(e)]
        unknown = [e for e in events if e not in KNOWN_CLAUDE_EVENTS]
        if bad:
            parser.error(f"invalid event name(s): {', '.join(bad)}")
        if unknown and not args.allow_unknown_events:
            parser.error(f"unknown event(s): {', '.join(unknown)} (pass --allow-unknown-events to use them anyway)")
    root = find_root(Path.cwd())[0] or Path.cwd()
    status = 0
    if args.target in ("all", "claude"):
        path = args.claude_settings or claude_settings_path(args.scope, root)
        try:
            if install:
                added = install_claude(path, events)
                print(f"Claude Code: {'added ' + ', '.join(added) if added else 'already installed'} in {path}")
            else:
                n = uninstall_claude(path)
                print(f"Claude Code: removed {n} hook(s) from {path}")
        except HookError as exc:
            print(f"Claude Code: {exc}", file=sys.stderr)
            status = 1
    if args.target in ("all", "codex"):
        path = args.codex_config or codex_config_path(args.scope, root)
        try:
            if install:
                print(f"Codex: {'set notify' if install_codex(path) else 'already installed'} in {path}")
            else:
                print(f"Codex: {'removed notify' if uninstall_codex(path) else 'nothing to remove'} in {path}")
        except HookError as exc:
            print(f"Codex: {exc}", file=sys.stderr)
            status = 1
    return status


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in HOOK_COMMANDS:
        return run_hooks(argv[0], argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)
    if not args.hook:
        return run(args)
    try:  # hooks must never break the agent
        return run(args)
    except Exception:  # noqa: BLE001
        return 0


if __name__ == "__main__":
    sys.exit(main())

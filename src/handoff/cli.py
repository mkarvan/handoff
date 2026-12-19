"""Command-line entry point: ``handoff`` and ``handoff {install,uninstall}-hooks``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from handoff import __version__
from handoff.discovery import SessionRef, discover, find_session, matches, parse_session
from handoff.gitstate import GitState, capture, repo_root
from handoff.hooks import (
    DEFAULT_CLAUDE_EVENTS,
    HookError,
    claude_settings_path,
    codex_config_path,
    install_claude,
    install_codex,
    uninstall_claude,
    uninstall_codex,
)
from handoff.report import render

HOOK_COMMANDS = ("install-hooks", "uninstall-hooks")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="handoff",
        description="Write HANDOFF.md from the latest Claude Code / Codex session for this repo.",
        epilog="Hook management: handoff install-hooks --help | handoff uninstall-hooks --help",
    )
    p.add_argument("--tool", choices=("auto", "claude", "codex"), default="auto",
                   help="which agent's logs to read (default: auto = newest match)")
    p.add_argument("--session", metavar="ID|PATH", help="session id/prefix or path to a .jsonl log")
    p.add_argument("--cwd", type=Path, default=None, help="project directory (default: current dir)")
    p.add_argument("-o", "--output", default="HANDOFF.md",
                   help="output file; relative paths resolve against the repo root (default: HANDOFF.md)")
    p.add_argument("--stdout", action="store_true", help="print the handoff instead of writing a file")
    p.add_argument("--no-git", action="store_true", help="skip git status/diff collection")
    p.add_argument("--list", action="store_true", help="list discovered sessions for this repo and exit")
    p.add_argument("--all", action="store_true", help="with --list: show sessions from every project")
    p.add_argument("--hook", action="store_true",
                   help="hook mode: read hook JSON (stdin or trailing arg), never fail, exit 0 on miss")
    p.add_argument("payload", nargs="?", help=argparse.SUPPRESS)  # Codex notify appends JSON here
    p.add_argument("--version", action="version", version=f"handoff {__version__}")
    return p


def build_hooks_parser(command: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=f"handoff {command}")
    p.add_argument("--target", choices=("all", "claude", "codex"), default="all")
    p.add_argument("--scope", choices=("user", "project"), default="user",
                   help="user: ~/.claude/settings.json + ~/.codex/config.toml; "
                        "project: <repo>/.claude/settings.local.json + <repo>/.codex/config.toml")
    p.add_argument("--claude-settings", type=Path, help="explicit Claude settings.json path")
    p.add_argument("--codex-config", type=Path, help="explicit Codex config.toml path")
    if command == "install-hooks":
        p.add_argument("--events", default=",".join(DEFAULT_CLAUDE_EVENTS),
                       help="comma-separated Claude Code hook events (default: %(default)s)")
    return p


def _read_hook_payload(arg: str | None) -> dict[str, Any]:
    raw = arg
    if raw is None and not sys.stdin.isatty():
        raw = sys.stdin.read()
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _print_list(refs: list[SessionRef]) -> None:
    if not refs:
        print("No sessions found.")
        return
    for r in refs:
        print(f"{r.modified}  {r.tool:<6}  {r.id}  {r.cwd or '?'}\n    {r.path}")


def run(args: argparse.Namespace) -> int:
    payload = _read_hook_payload(args.payload) if args.hook else {}
    cwd = Path(payload.get("cwd") or args.cwd or Path.cwd()).expanduser().resolve()
    git: GitState | None = None if args.no_git else capture(cwd)
    repo = git.root if git else repo_root(cwd)  # used for session matching even with --no-git

    if args.list:
        refs = discover(args.tool)
        _print_list(refs if args.all else [r for r in refs if matches(r.cwd, cwd, repo)])
        return 0

    path: Path | None = None
    transcript = payload.get("transcript_path")
    session_id = args.session or payload.get("session_id") or payload.get("thread-id")
    tool = None if args.tool == "auto" else args.tool
    if transcript and Path(transcript).expanduser().is_file():
        path = Path(transcript).expanduser()
    elif session_id and Path(session_id).expanduser().is_file():
        path = Path(session_id).expanduser()
    else:
        ref = find_session(discover(args.tool), cwd, repo, session_id)
        if ref:
            path, tool = ref.path, ref.tool
    if path is None:
        if args.hook:
            return 0
        what = f"session {session_id!r}" if session_id else f"a session for {repo or cwd}"
        print(f"handoff: could not find {what} (try --list --all)", file=sys.stderr)
        return 1

    session = parse_session(path, tool)
    root = repo or cwd
    out =Path(args.output).expanduser()
    out = out if out.is_absolute() else root / out
    try:
        output_name = str(out.resolve().relative_to(root))
    except ValueError:
        output_name = out.name
    text = render(session, git, output_name=output_name)
    if args.stdout:
        sys.stdout.write(text)
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    if not args.hook:
        print(f"Wrote {out} ({session.tool} session {session.id})")
    return 0


def run_hooks(command: str, argv: Sequence[str]) -> int:
    args = build_hooks_parser(command).parse_args(argv)
    root = repo_root(Path.cwd()) or Path.cwd()
    install = command == "install-hooks"
    status = 0
    if args.target in ("all", "claude"):
        path = args.claude_settings or claude_settings_path(args.scope, root)
        try:
            if install:
                events = tuple(e.strip() for e in args.events.split(",") if e.strip())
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
    if args.payload is not None and not args.hook:
        parser.error(f"unexpected argument: {args.payload!r}")
    if not args.hook:
        return run(args)
    try:  # hooks must never break the agent
        return run(args)
    except Exception:  # noqa: BLE001
        return 0


if __name__ == "__main__":
    sys.exit(main())

"""Command-line entry point: ``handoff`` and ``handoff {install,uninstall}-hook``."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator, Sequence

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
from handoff.gitstate import GitState, capture, find_root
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
from handoff.models import Deadline, DeadlineExceeded, Session, ToolName, as_str, safe_json, safe_path
from handoff.report import MARKER, render
from handoff.transcript import DEFAULT_MAX_OUTPUT, render_transcript, scrub, transcript_path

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
    p.add_argument("--full", action="store_true",
                   help="also write a readable, chronological full transcript next to the output "
                        "(<name>-transcript.md, e.g. HANDOFF-transcript.md); not written in --hook mode")
    p.add_argument("--transcript-max-output", type=int, default=None, metavar="N",
                   help="with --full: max characters kept per tool output in the transcript; longer outputs "
                        f"keep head and tail (default: {DEFAULT_MAX_OUTPUT}; 0 = unlimited)")
    p.add_argument("payload", nargs="?", help=argparse.SUPPRESS)  # Codex notify appends JSON here
    p.add_argument("--version", action="version", version=f"handoff {__version__}")
    return p


def validate_args(p: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.payload is not None and not args.hook:
        p.error(f"unexpected argument: {args.payload!r}")
    if args.all and not args.list:
        p.error("--all only makes sense with --list")
    if args.transcript_max_output is not None:
        if not args.full:
            p.error("--transcript-max-output only makes sense with --full")
        if args.transcript_max_output < 0:
            p.error("--transcript-max-output must be >= 0 (0 = unlimited)")
    if args.full and args.stdout:
        p.error("--full cannot be combined with --stdout (the transcript is written to a file; use -o instead)")
    if args.list:
        for flag, bad in (("--session", args.session), ("--stdout", args.stdout), ("--full", args.full),
                          ("-o/--output", args.output != DEFAULT_OUTPUT), ("--hook", args.hook)):
            if bad:
                p.error(f"--list cannot be combined with {flag}")
    if args.hook:
        for flag, bad in (("--session", args.session), ("--stdout", args.stdout), ("--cwd", args.cwd)):
            if bad:
                p.error(f"--hook cannot be combined with {flag} (identity comes from the hook payload)")
        if args.full:
            print("handoff: warning: --full is ignored in --hook mode (hooks have a deadline); "
                  "run handoff --full manually to write the transcript", file=sys.stderr)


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


_DIR_FD_OK = (os.open in os.supports_dir_fd and os.rename in os.supports_dir_fd  # os.replace: same renameat
              and os.unlink in os.supports_dir_fd and os.stat in os.supports_dir_fd
              and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW") and hasattr(os, "fchmod"))
LOCK_POLL = 0.05  # seconds between non-blocking lock attempts in hook mode


def _open_dir(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))


class Destination:
    """One output directory, opened and validated once and then used for every step of an
    operation (target checks, locking, the generated-file check and each write).

    ``fd`` is the pinned directory descriptor, or None where the platform lacks
    descriptor-relative file operations (then each step falls back to path names)."""

    def __init__(self, directory: Path, fd: int | None) -> None:
        self.directory = directory
        self.fd = fd

    def path(self, name: str) -> Path:
        return self.directory / name


@contextlib.contextmanager
def open_destination(directory: Path, *, root: Path | None = None) -> Iterator[Destination]:
    """Create (if needed), open and validate *directory*, yielding a :class:`Destination`.

    Validation: the opened descriptor must be the directory that *directory* resolves to at
    that moment (same device and inode), so a parent swapped for a symlink between the path
    checks and the open is detected; with *root* (hook mode) that resolved directory must also
    lie inside *root*. Everything afterwards goes through the descriptor, so later swaps of the
    path cannot redirect the operation."""
    directory.mkdir(parents=True, exist_ok=True)
    if not _DIR_FD_OK:
        real = directory.resolve()
        if root is not None and not _inside(real, root):
            raise OutputError(f"{directory} is outside {root}")
        yield Destination(directory, None)
        return
    fd = _open_dir(directory)
    try:
        try:
            real = directory.resolve(strict=True)
            st = os.stat(real)
        except OSError as exc:
            raise OutputError(f"{directory} changed while it was being opened ({exc})") from exc
        fst = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
            raise OutputError(f"{directory} changed while it was being opened; refusing to write")
        if root is not None and not _inside(real, root):
            raise OutputError(f"{directory} is outside {root}")
        yield Destination(real, fd)
    finally:
        os.close(fd)


def _inside(real: Path, root: Path) -> bool:
    try:
        real.relative_to(root.resolve())
    except ValueError:
        return False
    return True


def lock_destination(dest: Destination, deadline: Deadline | None = None) -> bool:
    """Take the advisory writer lock (``flock`` on the pinned directory descriptor; no lock
    file is created). It is released when the descriptor is closed.

    Without *deadline* this blocks. With one (hook mode) it polls until the deadline and
    returns False if the lock could not be taken in time, so the caller can skip writing.
    Where locking is unsupported (Windows, filesystems without flock) it returns True and
    writers are not serialized."""
    try:
        import fcntl
    except ImportError:  # Windows
        return True
    if dest.fd is None:
        return True
    if deadline is None:
        try:
            fcntl.flock(dest.fd, fcntl.LOCK_EX)
        except OSError:
            pass  # e.g. a filesystem without flock support: write unserialized
        return True
    while True:
        try:
            fcntl.flock(dest.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        except OSError:
            return True  # flock unsupported here: nothing to wait for
        wait = deadline.remaining(LOCK_POLL)
        if wait <= 0:
            return False
        time.sleep(wait)


@contextlib.contextmanager
def output_lock(directory: Path) -> Iterator[None]:
    """Serialize handoff writers of one output directory (blocking). A no-op where unsupported."""
    with open_destination(directory) as dest:
        lock_destination(dest)
        yield


def _lstat_at(dest: Destination, name: str) -> os.stat_result | None:
    try:
        if dest.fd is None:
            return os.lstat(dest.path(name))
        return os.stat(name, dir_fd=dest.fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def check_target(dest: Destination, name: str) -> None:
    """Raise OutputError unless *name* in *dest* is absent or a regular file (not a symlink)."""
    st = _lstat_at(dest, name)
    if st is None:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OutputError(f"{dest.path(name)} is a symlink; refusing to replace it (use --stdout or another -o)")
    if not stat.S_ISREG(st.st_mode):
        raise OutputError(f"{dest.path(name)} is not a regular file")


def write_report(out: Path, text: str, dest: Destination | None = None) -> None:
    """Atomically replace *out* (never following a symlink) with a 0600 file.

    With *dest* (the pinned destination of *out*'s directory) every step goes through that
    descriptor; without it the directory is opened and validated just for this write."""
    if dest is None:
        with open_destination(out.parent) as d:
            _write_at(d, out.name, text)
        return
    _write_at(dest, out.name, text)


def _write_at(dest: Destination, name: str, text: str) -> None:
    data = scrub(text).encode("utf-8")  # lone surrogates from JSON escapes cannot be encoded as UTF-8
    out = dest.path(name)
    if dest.fd is None:
        fd, tmp = tempfile.mkstemp(dir=dest.directory, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            if out.is_symlink():  # re-check right before the swap
                raise OutputError(f"{out} became a symlink; refusing to replace it")
            os.replace(tmp, out)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return
    dfd = dest.fd
    if _is_symlink_at(name, dfd):
        raise OutputError(f"{out} is a symlink; refusing to replace it")
    tmp = ""
    fd = -1
    for _ in range(100):
        cand = f".{name}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                         | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=dfd)
        except FileExistsError:
            continue
        tmp = cand
        break
    if not tmp:
        raise OutputError(f"cannot create a temporary file next to {out}")
    try:
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        if _is_symlink_at(name, dfd):  # re-check right before the swap
            raise OutputError(f"{out} became a symlink; refusing to replace it")
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        raise


def _is_symlink_at(name: str, dfd: int) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return False


def _generated_by_us(dest: Destination, name: str) -> bool:
    """True if *name* in *dest* is absent or starts with handoff's marker line (read through
    the pinned descriptor, never following a symlink)."""
    try:
        if dest.fd is None:
            fh = open(dest.path(name), "rb")  # noqa: SIM115
        else:
            fh = os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                                   dir_fd=dest.fd), "rb")
        with fh:
            first = fh.readline(4096).decode("utf-8", "replace")
        return first.rstrip("\n").rstrip("\r") == MARKER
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
    tout: Path | None = None
    trel: str | None = None
    if args.full and out is not None:
        try:
            tout, trel = _output_target(str(transcript_path(out)), base, hook=False)
        except OutputError as exc:
            print(f"handoff: {exc}", file=sys.stderr)
            return 1
    exclude = [x for x in (rel, trel) if x]
    git: GitState | None = None if args.no_git else capture(cwd, exclude=exclude)
    prompt_name = rel or (str(out) if out else DEFAULT_OUTPUT)  # outside the repo: keep the directory
    transcript_name = (trel or str(tout)) if tout else None
    # One id for this run, written into both files, so a reader can tell whether HANDOFF.md and
    # the transcript next to it come from the same run (e.g. after a failed second write).
    generation = secrets.token_hex(6) if tout is not None else None
    text = render(session, git, output_name=prompt_name, notes=notes, redact=args.redact,
                  transcript_name=transcript_name, transcript_generation=generation)
    ttext: str | None = None
    if tout is not None:  # render before touching any file: a failure leaves both outputs as they were
        try:
            limit = DEFAULT_MAX_OUTPUT if args.transcript_max_output is None else args.transcript_max_output
            ttext = render_transcript(path, session.tool, max_output=limit, redact=args.redact,
                                      generation=generation)
        except Exception as exc:  # noqa: BLE001 - report, write nothing
            print(f"handoff: cannot render the full transcript ({type(exc).__name__}: {exc}); "
                  f"nothing was written", file=sys.stderr)
            return 1
    text = scrub(text)
    if out is None:
        sys.stdout.write(text)
        return 0
    try:
        # One validated directory descriptor for the whole operation: target checks, the lock
        # and both writes go through it, so swapping a parent directory cannot redirect them.
        with open_destination(out.parent) as dest:
            lock_destination(dest)  # concurrent handoff runs cannot interleave the two files
            check_target(dest, out.name)
            if tout is not None and ttext is not None:
                check_target(dest, tout.name)
                # The transcript goes first, so a new summary never points at a missing transcript.
                try:
                    write_report(tout, ttext, dest)
                except (OSError, OutputError) as exc:
                    print(f"handoff: cannot write {tout}: {exc}; {out} was not updated", file=sys.stderr)
                    return 1
            try:
                write_report(out, text, dest)
            except (OSError, OutputError) as exc:
                extra = (f"; {tout} was written (generation {generation}), but {out} still holds its previous "
                         f"content, so the two files do not match" if tout else "")
                print(f"handoff: cannot write {out}: {exc}{extra}", file=sys.stderr)
                return 1
    except (OSError, OutputError) as exc:
        print(f"handoff: cannot write {out}: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {out} ({session.tool} session {session.id})")
    if tout is not None:
        print(f"Wrote {tout} (full transcript)")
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
    try:
        # Pin and validate the destination once (it must resolve inside the repo); the
        # generated-file check, the lock and the write all go through this descriptor.
        with open_destination(out.parent, root=base) as dest:
            check_target(dest, out.name)
            if not _generated_by_us(dest, out.name):
                return 0  # never clobber a hand-written HANDOFF.md from a hook
            git = None if args.no_git else capture(cwd, exclude=[rel] if rel else [], deadline=deadline)
            if git is not None and git.root != root:
                return 0  # repository detection changed or failed mid-run
            text = render(session, git, output_name=rel or out.name, redact=args.redact)
            deadline.check()
            # Respect manual writers (and other hooks) without overrunning the hook deadline:
            # if the lock cannot be taken in time, skip rather than overwrite unserialized.
            if not lock_destination(dest, deadline):
                return 0
            deadline.check()
            if not _generated_by_us(dest, out.name):  # re-check under the lock
                return 0
            check_target(dest, out.name)
            write_report(out, text, dest)
    except (OSError, OutputError):
        return 0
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

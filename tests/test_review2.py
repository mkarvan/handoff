"""Regression tests for review round 2 (H1-H4, M1-M11, LOW notes). Synthetic fixtures only."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest

from conftest import (
    CLAUDE_SID,
    CODEX_SID,
    c_assistant,
    c_result,
    c_user,
    claude_slug,
    git,
    text,
    tool_use,
    write_jsonl,
    x_command,
    x_item,
    x_line,
    x_msg,
)

import handoff.cli as cli
import handoff.hooks as hooks
import handoff.models as models
from handoff.claude import parse_claude
from handoff.cli import main
from handoff.codex import _command_of, parse_codex
from handoff.discovery import discover
from handoff.gitstate import find_root
from handoff.hooks import HookError, codex_line, install_claude, install_codex, is_our_argv, scan_toml, uninstall_codex
from handoff.models import Deadline, DeadlineExceeded, Session, Todo, ToolCall, ToolResult, as_float, as_int
from handoff.report import _rel, failures, file_changes, render
from handoff.shell import infer

OTHER_SID = "99999999-8888-4777-8666-555555555555"


def hook(payload: dict, *extra: str) -> int:
    return main(["--hook", *extra, json.dumps(payload)])


def claude_log_at(homes, repo: Path, name: str, entries: list) -> Path:
    return write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{name}.jsonl", entries)


def simple_claude(cwd: str, **extra) -> list:
    return [c_user(cwd, "Do the thing", **extra), c_assistant(cwd, text("Done."), **extra)]


def codex_log(tmp_path: Path, entries: list, name: str = f"rollout-2026-12-19T10-00-00-{CODEX_SID}.jsonl") -> Path:
    meta = x_line("session_meta", {"id": CODEX_SID, "cwd": "/r", "cli_version": "0.170.0"})
    return write_jsonl(tmp_path / name, [meta, *entries])


# ------------------------------------------------------------------ H1


@pytest.mark.parametrize("content", ["", "not json\n{broken\n", '{"unrelated": true}\n[1, 2]\n'])
def test_h1_unrecognizable_transcript_never_writes(homes, repo: Path, content: str) -> None:
    path = homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(content)
    assert hook({"session_id": CLAUDE_SID, "transcript_path": str(path), "cwd": str(repo)}) == 0
    assert not (repo / "HANDOFF.md").exists()


def test_h1_wrong_tool_transcript_never_writes(codex_log, repo: Path) -> None:
    payload = {"session_id": CODEX_SID, "transcript_path": str(codex_log), "cwd": str(repo)}
    assert hook(payload, "--tool", "claude") == 0
    assert not (repo / "HANDOFF.md").exists()


def test_h1_conflicting_internal_id_beats_filename(homes, repo: Path) -> None:
    # File is named CLAUDE_SID, but every record says OTHER_SID.
    entries = [{**e, "sessionId": OTHER_SID} for e in simple_claude(str(repo))]
    path = claude_log_at(homes, repo, CLAUDE_SID, entries)
    for sid in (CLAUDE_SID, OTHER_SID):
        assert hook({"session_id": sid, "transcript_path": str(path), "cwd": str(repo)}) == 0
        assert not (repo / "HANDOFF.md").exists()


def test_h1_filename_fallback_only_without_recorded_id(homes, repo: Path) -> None:
    entries = simple_claude(str(repo))
    for e in entries:
        del e["sessionId"]
    path = claude_log_at(homes, repo, CLAUDE_SID, entries)
    assert hook({"session_id": OTHER_SID, "transcript_path": str(path), "cwd": str(repo)}) == 0
    assert not (repo / "HANDOFF.md").exists()
    assert hook({"session_id": CLAUDE_SID, "transcript_path": str(path), "cwd": str(repo)}) == 0
    assert CLAUDE_SID in (repo / "HANDOFF.md").read_text()


def test_h1_session_cwd_must_match_target_repo(homes, repo: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    path = claude_log_at(homes, repo, CLAUDE_SID, simple_claude(str(elsewhere)))
    assert hook({"session_id": CLAUDE_SID, "transcript_path": str(path), "cwd": str(repo)}) == 0
    assert not (repo / "HANDOFF.md").exists()
    # The same transcript run from a subdirectory of the repo is accepted.
    path = claude_log_at(homes, repo, CLAUDE_SID, simple_claude(str(repo / "src")))
    assert hook({"session_id": CLAUDE_SID, "transcript_path": str(path), "cwd": str(repo)}) == 0
    assert (repo / "HANDOFF.md").exists()


# ------------------------------------------------------------------ H2


def test_h2_repo_root_keeps_trailing_whitespace(tmp_path: Path) -> None:
    (tmp_path / "demo").mkdir()
    spaced = tmp_path / "demo "
    spaced.mkdir()
    git(spaced, "init", "-q")
    root, err = find_root(spaced)
    assert err is None and root == spaced.resolve() and str(root).endswith("demo ")


def test_h2_hook_aborts_on_root_detection_error(claude_log, repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "find_root", lambda cwd, deadline=None: (None, "git exploded"))
    assert hook({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)}) == 0
    assert not (repo / "HANDOFF.md").exists()


# ------------------------------------------------------------------ H3


@pytest.mark.parametrize("cfg", [
    'model = "m"\n[notify]\nprogram = "x"\n',
    '[notify.child]\nx = 1\n',
    '[[notify]]\nx = 1\n',
    '[a]\nb = 1\n[profiles.p]\nc = 2\n[notify]\nd = 3\n',  # header after other tables
    '[ "notify" . sub ]\nx = 1\n',
])
@pytest.mark.parametrize("mode", ["tomllib", "scanner"])
def test_h3_notify_tables_are_never_overridden(tmp_path: Path, monkeypatch, cfg: str, mode: str) -> None:
    if mode == "scanner":
        monkeypatch.setattr(hooks, "tomllib", None)
    path = tmp_path / "config.toml"
    path.write_text(cfg)
    with pytest.raises(HookError):
        install_codex(path)
    assert path.read_text() == cfg


def test_h3_scanner_reads_headers_through_whole_document() -> None:
    keys, tables = scan_toml('a = 1\n[t]\nx = "[notify]"\n[[arr.t]]\ny = 2\n[\'q\'.r]\n')
    assert [k.key for k in keys] == [("a",)]
    assert tables == [("t",), ("arr", "t"), ("q", "r")]


def test_h3_non_json_marker_array_is_a_hook_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(hooks, "tomllib", None)
    path = tmp_path / "config.toml"
    cfg = "notify = ['python3', '-m', 'handoff']  # managed-by: handoff\n"
    path.write_text(cfg)
    for fn in (install_codex, uninstall_codex):
        with pytest.raises(HookError):
            fn(path)
    assert path.read_text() == cfg


# ------------------------------------------------------------------ H4


def test_h4_interpreter_basename_must_be_exact() -> None:
    args = ["-I", "-m", "handoff", "--hook", "--tool", "claude"]
    for exe in ("python", "python3", "/usr/bin/python3.12", "C:/Py/python.exe", "PYTHON3"):
        assert is_our_argv([exe, *args], "claude"), exe
    for exe in ("python-wrapper", "/opt/pythonista", "mypython3", "python3-evil", "python3.x"):
        assert not is_our_argv([exe, *args], "claude"), exe


@pytest.mark.parametrize("mode", ["tomllib", "scanner"])
def test_h4_unupgradable_legacy_notify_raises(tmp_path: Path, monkeypatch, mode: str) -> None:
    if mode == "scanner":
        monkeypatch.setattr(hooks, "tomllib", None)
    legacy = json.dumps([sys.executable, "-m", "handoff", "--hook", "--tool", "codex"])
    cfg = f"notify = {legacy}\nmodel = \"m\"\n"  # recognized legacy hook, but no managed marker
    path = tmp_path / "config.toml"
    path.write_text(cfg)
    with pytest.raises(HookError):
        install_codex(path)
    assert path.read_text() == cfg


def test_h4_marked_legacy_notify_still_upgrades(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(codex_line([sys.executable, "-m", "handoff", "--hook", "--tool", "codex"]) + "\n")
    assert install_codex(path) is True
    assert path.read_text() == codex_line() + "\n"


# ------------------------------------------------------------------ M1


def test_m1_only_real_shell_wrappers_are_unwrapped(tmp_path: Path) -> None:
    assert _command_of(["git", "status", "--short"]) == "git status --short"
    assert _command_of(["/bin/bash", "-lc", "ls -la"]) == "ls -la"
    assert _command_of(["zsh", "-c", "echo hi"]) == "echo hi"
    assert _command_of(["python3", "-c", "print(1)"]) == "python3 -c 'print(1)'"
    assert _command_of(["bash", "script.sh", "arg"]) == "bash script.sh arg"
    s = parse_codex(codex_log(tmp_path, [x_item({
        "type": "CommandExecution", "id": "i1", "command": ["git", "status", "--short"], "cwd": "/r",
        "parsed_cmd": [{"type": "unknown", "cmd": "git status --short"}], "status": "completed",
        "aggregated_output": "", "exit_code": 0})]))
    assert [c.summary for c in s.calls] == ["git status --short"]


# ------------------------------------------------------------------ M2


def test_m2_provenance_is_filtered_per_block(tmp_path: Path) -> None:
    harness = "Harness: automated environment notice"
    s = parse_codex(codex_log(tmp_path, [
        x_msg("user", harness, "Fix the bug", provenance=["harness", "user"]),
    ]))
    assert s.user_prompts == ["Fix the bug"]


def test_m2_completed_messages_win_and_drop_embedded_harness_text(tmp_path: Path) -> None:
    harness = "Harness: automated environment notice"
    s = parse_codex(codex_log(tmp_path, [
        x_msg("user", harness, provenance=["harness"]),
        x_line("event_msg", {"type": "user_message", "message": f"{harness}\nlegacy copy"}),
        x_item({"type": "UserMessage", "id": "u", "content": [
            {"type": "text", "text": harness}, {"type": "text", "text": "Real goal"}]}),
    ]))
    assert s.user_prompts == ["Real goal"] and s.prompt_count == 1


# ------------------------------------------------------------------ M3


@pytest.mark.parametrize("cmd", ["echo '>' README", 'echo ">" README', "true # > README", "echo \\> README",
                                 "printf '%s' 'a > b' README"])
def test_m3_quoted_or_commented_redirects_are_not_edits(cmd: str) -> None:
    found = infer(cmd)
    assert found.edits == [] and found.inferred == []


def test_m3_hash_inside_word_is_not_a_comment() -> None:
    assert infer("echo a#b > out.txt").edits == ["out.txt"]


@pytest.mark.parametrize("cmd", ["test -f x || echo hi > log.txt", "if false; then echo hi > log.txt; fi",
                                 "for f in a; do echo > log.txt; done"])
def test_m3_conditional_redirects_are_never_confirmed(tmp_path: Path, cmd: str) -> None:
    assert infer(cmd).edits == [] and infer(cmd).inferred == ["log.txt"]
    s = parse_codex(codex_log(tmp_path, [x_command("i1", cmd, "/r")]))
    changes = file_changes(s, Path("/r"))
    assert changes.confirmed == [] and changes.inferred == ["log.txt"]
    md = render(s, None)
    assert "Files edited (0)" in md and "may not have run" in md


# ------------------------------------------------------------------ M4


def test_m4_direct_patch_and_write_use_recorded_cwd(tmp_path: Path) -> None:
    patch = "*** Begin Patch\n*** Update File: x.py\n@@\n-a\n+b\n*** End Patch"
    s = parse_codex(codex_log(tmp_path, [
        x_line("turn_context", {"cwd": "/r/sub"}),
        x_line("response_item", {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch", "input": patch}),
        x_line("response_item", {"type": "custom_tool_call_output", "call_id": "p1", "output": "Success"}),
        x_line("response_item", {"type": "function_call", "name": "write_file", "call_id": "w1",
                                 "arguments": json.dumps({"path": "y.txt", "workdir": "/r/other"})}),
        x_line("response_item", {"type": "function_call_output", "call_id": "w1", "output": "ok"}),
        x_line("response_item", {"type": "function_call", "name": "apply_patch", "call_id": "p2",
                                 "arguments": json.dumps({"input": patch.replace("x.py", "z.py")})}),
        x_line("response_item", {"type": "function_call_output", "call_id": "p2", "output": "Success"}),
    ]))
    assert file_changes(s, Path("/r")).confirmed == ["sub/x.py", "other/y.txt", "sub/z.py"]


# ------------------------------------------------------------------ M5


def test_m5_malformed_records_do_not_crash(tmp_path: Path) -> None:
    huge = "9" * 5000
    path = codex_log(tmp_path, [
        x_line("response_item", {"type": "message", "role": "user",
                                 "content": [{"type": ["input_text"], "text": "x"}, {"type": {}, "text": "y"}]}),
        x_line("event_msg", {"type": "token_count", "rate_limits": {"primary": {"used_percent": 10 ** 400}}}),
    ])
    with path.open("a") as fh:
        fh.write('{"type": "event_msg", "payload": {"type": "token_count", "n": ' + huge + "}}\n")
    s = parse_codex(path)
    assert s.malformed_lines == 1 and s.limit_evidence == []
    assert as_float(10 ** 400) is None and as_int(1e300) == int(1e300) and as_int("1" * 40) is None


def test_m5_unknown_user_home_paths_do_not_crash(tmp_path: Path) -> None:
    assert _rel("~no_such_user_zz9/x.py", tmp_path) == "~no_such_user_zz9/x.py"
    s = Session("claude", tmp_path / "s.jsonl", calls=[ToolCall("1", "Edit", "edit", "~no_such_user_zz9/a",
                                                                ["~no_such_user_zz9/a"])])
    s.results["1"] = ToolResult("ok")
    assert "~no_such_user_zz9/a" in render(s, None)
    assert hook({"transcript_path": "~no_such_user_zz9/x.jsonl", "cwd": "~no_such_user_zz9"}) == 0


def test_m5_huge_ints_in_hook_payload_are_ignored(repo: Path) -> None:
    assert main(["--hook", '{"session_id": ' + "1" * 5000 + "}"]) == 0


# ------------------------------------------------------------------ M6


def test_m6_oversized_lines_are_skipped_without_buffering(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(models, "MAX_LINE_BYTES", 600)
    cwd = "/w"
    path = write_jsonl(tmp_path / "s.jsonl", [c_user(cwd, "x" * 1000), c_user(cwd, "short goal")])
    s = parse_claude(path)
    assert s.malformed_lines == 1 and s.user_prompts == ["short goal"]


def test_m6_rolling_prompt_buffer_keeps_goal_and_latest() -> None:
    s = Session("claude", Path("x"))
    for i in range(250):
        s.add_prompt(f"p{i}")
    assert s.prompt_count == 250 and len(s.user_prompts) == models.MAX_PROMPTS
    assert s.user_prompts[0] == "p0" and s.user_prompts[-1] == "p249" and "p30" not in s.user_prompts
    md = render(s, None)
    asks = md.split("**Follow-up asks:**")[1].split("\n## ")[0]
    assert "(showing last 10 of 249)" in asks and "`p249`" in asks and "`p240`" in asks and "`p199`" not in asks


def test_m6_codex_streams_are_bounded_during_ingestion(tmp_path: Path) -> None:
    entries = [x_line("event_msg", {"type": "user_message", "message": f"prompt {i}"}) for i in range(300)]
    entries += [x_line("event_msg", {"type": "agent_message", "message": f"reply {i}"}) for i in range(300)]
    s = parse_codex(codex_log(tmp_path, entries))
    assert s.prompt_count == 300 and s.user_prompts[0] == "prompt 0" and s.user_prompts[-1] == "prompt 299"
    assert s.assistant_count == 300 and len(s.assistant_texts) == models.MAX_ASSISTANT_TEXTS
    assert s.assistant_texts[-1] == "reply 299"


# ------------------------------------------------------------------ M7


def test_m7_failure_identity_uses_exact_args_and_cwd(tmp_path: Path) -> None:
    cwd = "/w"
    long_a, long_b = "q" * 30000 + "A", "q" * 30000 + "B"
    entries = []
    for i, (name, inp) in enumerate([
        ("Bash", {"command": 'echo "a  b"'}), ("Bash", {"command": 'echo "a b"'}),
        ("Edit", {"file_path": "/w/f.py", "old_string": "x", "new_string": "y"}),
        ("Edit", {"file_path": "/w/f.py", "old_string": "x", "new_string": "z"}),
        ("WebFetch", {"url": "u", "prompt": long_a}), ("WebFetch", {"url": "u", "prompt": long_b}),
    ]):
        entries += [c_assistant(cwd, tool_use(f"t{i}", name, **inp)), c_result(cwd, f"t{i}", "boom", is_error=True)]
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", entries))
    assert len(failures(s)) == 6
    a = ToolCall("1", "exec_command", "shell", "make", cwd="/a")
    b = ToolCall("2", "exec_command", "shell", "make", cwd="/b")
    assert a.key != b.key
    clipped = ToolCall("3", "x", "other", "z" * 5000)
    assert len(clipped.summary) <= models.MAX_SUMMARY_CHARS and clipped.key != ToolCall("4", "x", "other", "z" * 4999).key


# ------------------------------------------------------------------ M8


def _plan(call_id: str, step: str):
    return x_line("response_item", {"type": "function_call", "name": "update_plan", "call_id": call_id,
                                    "arguments": json.dumps({"plan": [{"step": step, "status": "pending"}]})})


def test_m8_codex_plan_applies_only_on_success(tmp_path: Path) -> None:
    s = parse_codex(codex_log(tmp_path, [
        _plan("c1", "confirmed step"),
        x_line("response_item", {"type": "function_call_output", "call_id": "c1", "output": "Plan updated"}),
        _plan("c2", "failed step"),
        x_line("response_item", {"type": "function_call_output", "call_id": "c2",
                                 "output": json.dumps({"output": "invalid plan", "success": False})}),
        _plan("c3", "unanswered step"),
    ]))
    assert [t.text for t in s.todos] == ["confirmed step"]
    assert [t.text for t in s.unconfirmed_todos] == ["unanswered step"]
    md = render(s, None)
    assert "failed step" not in md and "unconfirmed" in md and "unanswered step" in md
    assert "finish the 1 open TODO(s)" in md


def test_m8_claude_unanswered_plan_is_separate(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("a", "TodoWrite", todos=[{"content": "kept", "status": "pending"}])),
        c_result(cwd, "a", "ok"),
        c_assistant(cwd, tool_use("b", "TodoWrite", todos=[{"content": "proposed", "status": "pending"}])),
    ]))
    assert [t.text for t in s.todos] == ["kept"] and [t.text for t in s.unconfirmed_todos] == ["proposed"]


# ------------------------------------------------------------------ M9


def test_m9_hook_deadline_covers_parsing(claude_log, repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "HOOK_DEADLINE", 0.0)
    assert hook({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)}) == 0
    assert not (repo / "HANDOFF.md").exists()


def test_m9_deadline_reaches_discovery_and_parsing(claude_log) -> None:
    with pytest.raises(DeadlineExceeded):
        discover("auto", Deadline(0.0))
    with pytest.raises(DeadlineExceeded):
        parse_claude(claude_log, Deadline(0.0))
    assert discover("auto", Deadline(60.0))  # a live budget still works


# ------------------------------------------------------------------ M10


def test_m10_new_config_files_are_private(tmp_path: Path) -> None:
    for path, fn in ((tmp_path / "a" / "settings.json", install_claude), (tmp_path / "b" / "config.toml", install_codex)):
        fn(path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_m10_existing_mode_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{}")
    path.chmod(0o640)
    install_claude(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_m10_change_after_temp_write_is_detected(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{}")
    real_fsync = os.fsync

    def racing_fsync(fd):
        real_fsync(fd)
        path.write_text('{"late": true}')  # lands after the first check, before os.replace

    monkeypatch.setattr(hooks.os, "fsync", racing_fsync)
    with pytest.raises(HookError, match="changed while"):
        install_claude(path)
    assert json.loads(path.read_text()) == {"late": True}
    assert [p.name for p in tmp_path.iterdir()] == ["settings.json"]


@pytest.mark.skipif(hooks.fcntl is None, reason="POSIX only")
def test_m10_writes_hold_an_exclusive_lock(tmp_path: Path, monkeypatch) -> None:
    calls = []
    real = hooks.fcntl.flock
    monkeypatch.setattr(hooks.fcntl, "flock", lambda fd, op: (calls.append(op), real(fd, op)))
    install_claude(tmp_path / "settings.json")
    assert hooks.fcntl.LOCK_EX in calls


# ------------------------------------------------------------------ M11

SECRETS = ["sk-ant-api03-AAAABBBBCCCCDDDD", "ghp_abcdefghijklmnopqrstuvwxyz012345", "AKIAABCDEFGHIJKLMNOP",
           "sk-proj-abcdefghijklmnopqrstuvwx"]


def test_m11_redact_flag_masks_common_secrets(homes, repo: Path, capsys) -> None:
    cwd = str(repo)
    claude_log_at(homes, repo, CLAUDE_SID, [
        c_user(cwd, f"Use key {SECRETS[0]} for the API"),
        c_assistant(cwd, tool_use("t1", "Bash", command=f"GITHUB_TOKEN={SECRETS[1]} gh api /user")),
        c_result(cwd, "t1", f"Exit code 1\nAuthorization: Bearer abcdefghijkl123\naws {SECRETS[2]}", is_error=True),
        c_assistant(cwd, text(f"Set OPENAI_API_KEY={SECRETS[3]} then retry. password: hunter2hunter2")),
    ])
    assert main(["--cwd", cwd, "--stdout", "--no-git"]) == 0
    plain = capsys.readouterr().out
    assert all(sec in plain for sec in SECRETS)
    assert main(["--cwd", cwd, "--stdout", "--no-git", "--redact"]) == 0
    red = capsys.readouterr().out
    assert not any(sec in red for sec in SECRETS)
    assert "abcdefghijkl123" not in red and "hunter2hunter2" not in red
    assert "[REDACTED]" in red and "gh api /user" in red


def test_m11_transcript_fields_are_escaped(tmp_path: Path) -> None:
    s = Session("codex", tmp_path / "s.jsonl", version="1.0 <!-- hide", user_prompts=["<!-- goal"], prompt_count=1,
                assistant_texts=["Next steps:\n- <img src=x onerror=alert(1)> [x](javascript:alert(1))"],
                todos=[Todo("**bold** <b>tag</b>", "](evil)")],
                calls=[ToolCall("1", "weird`\n## name", "other", "")])
    md = render(s, None, notes=["ran in /tmp/<!--\n## Injected"])
    assert "**Tool:** Codex `1.0 <!-- hide`" in md  # inside a code span HTML is inert
    assert "> \\<!-- goal" in md and "/tmp/\\<\\!-- \\#\\# Injected" in md
    assert "\n## name" not in md and "\n## Injected" not in md
    unescaped = lambda frag: re.search(r"(?<!\\)" + re.escape(frag), md)  # noqa: E731
    assert not any(unescaped(f) for f in ("<img", "<b>", "[x](javascript", "](evil)"))


def test_m11_readme_documents_redaction() -> None:
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    assert "--redact" in readme


# ------------------------------------------------------------------ LOW


def test_low_unanswered_reads_are_not_inspected(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("r1", "Read", file_path="/w/answered.py")), c_result(cwd, "r1", "ok"),
        c_assistant(cwd, tool_use("r2", "Read", file_path="/w/unanswered.py")),
    ]))
    md = render(s, None)
    assert "Files inspected (1)" in md and "unanswered.py" not in md


def test_low_output_outside_repo_keeps_directory_in_prompt(claude_log, repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "elsewhere" / "H.md"
    assert main(["--cwd", str(repo), "-o", str(dest)]) == 0
    assert f"Read {dest} first" in dest.read_text()


def test_m6_success_trimming_does_not_mutate_callers_result(tmp_path: Path) -> None:
    cwd = "/w"
    out = "Task #42 created successfully\n" + "x" * 2000
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t", "TaskCreate", subject="Write docs")),
        c_user(cwd, [{"tool_use_id": "t", "type": "tool_result", "content": out}], toolUseResult={}),
        c_assistant(cwd, tool_use("u", "TaskUpdate", taskId="42", status="completed")),
        c_result(cwd, "u", "Updated task #42"),
    ]))
    assert [(t.text, t.status) for t in s.todos] == [("Write docs", "completed")]
    assert len(s.results["t"].output) <= models.MAX_SUCCESS_OUTPUT_CHARS + 1

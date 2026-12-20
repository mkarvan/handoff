"""Regression tests for the fourth review of 0.3.0 (codex-findings-4.md)."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from conftest import (
    CLAUDE_SID,
    c_assistant,
    c_result,
    c_user,
    claude_slug,
    tool_use,
    write_jsonl,
    x_exec_call,
    x_exec_output,
    x_item,
    x_line,
)

from handoff import cli
from handoff.claude import parse_claude
from handoff.cli import main, output_lock
from handoff.codex import decode_output, parse_codex
from handoff.redact import redact, redact_obj
from handoff.report import MARKER, failures, rejections, render
from handoff.transcript import render_transcript
from test_transcript import claude_session

META = x_line("session_meta", {"id": "s", "cwd": "/w"})


def _fn_call(cid: str, name: str, args: dict) -> dict:
    return x_line("response_item", {"type": "function_call", "call_id": cid, "name": name,
                                    "arguments": json.dumps(args)})


def _fn_out(cid: str, output, ptype: str = "function_call_output") -> dict:
    return x_line("response_item", {"type": ptype, "call_id": cid, "output": output})


def _codex(tmp_path: Path, entries: list) -> Path:
    return write_jsonl(tmp_path / "rollout-r.jsonl", [META] + entries)


def _body(tx: str) -> str:
    return tx.split("## Transcript", 1)[1]


# ------------------------------------------------- 1 (High): quoted passwords with separators


@pytest.mark.parametrize("text", [
    'password="abc defghijk"',
    'password="secret,word123"',
    'password="semi;colon value"',
    "db_password='two words here'",
    '{"password": "abc def ghi", "user": "bob"}',
    '"{\\"client_secret\\": \\"x y,z;w 12345\\"}"',  # JSON-escaped inside a JSON string
])
def test_redact_masks_whole_quoted_value(text: str) -> None:
    out = redact(text)
    for word in ("abc", "def", "ghi", "word123", "colon", "two words", "x y", "12345"):
        assert word not in out, out
    assert "[REDACTED]" in out
    if "bob" in text:
        assert '"user": "bob"' in out  # neighbouring fields are untouched


def test_redact_quoted_value_keeps_neighbours_and_unquoted_behaviour() -> None:
    assert redact('client_secret="a b;c,d 12345", other="keep this"') == \
        'client_secret="[REDACTED]", other="keep this"'
    assert redact("password=hunter2xyz more text") == "password=[REDACTED] more text"  # unchanged
    assert redact('password="abc"') == 'password="abc"'  # short values: unchanged
    assert redact("max_tokens: 1000000 and the tokens field") == "max_tokens: 1000000 and the tokens field"
    assert redact("Set a strong password for the account.") == "Set a strong password for the account."


def test_redact_obj_masks_values_of_credential_keys() -> None:
    value = {"password": "a b", "nested": {"DB_PASSWORD": "x"}, "api_key": "", "max_tokens": "1 2 3 4 5 6",
             "token_count": "123456 7", "note": "fine"}
    assert redact_obj(value) == {"password": "[REDACTED]", "nested": {"DB_PASSWORD": "[REDACTED]"},
                                 "api_key": "", "max_tokens": "1 2 3 4 5 6", "token_count": "123456 7",
                                 "note": "fine"}


def test_redacted_report_and_transcript_hide_spaced_password(tmp_path: Path) -> None:
    cwd = "/w"
    log = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user(cwd, "connect"),
        c_assistant(cwd, tool_use("m1", "mcp__db__connect", password="abc defghijk", dsn="x")),
        c_result(cwd, "m1", 'failed: password="hunter two,three" rejected', is_error=True),
    ])
    md = render(parse_claude(log), None, redact=True)
    tx = render_transcript(log, "claude", redact=True)
    for doc in (md, tx):
        assert "defghijk" not in doc and "hunter two" not in doc and "three" not in doc


# ------------------------------------------------------- 2 / 13: one pinned destination


@pytest.mark.skipif(not cli._DIR_FD_OK, reason="needs dir_fd support")
def test_parent_swapped_between_the_two_writes(repo: Path, homes, tmp_path: Path, monkeypatch) -> None:
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))
    outdir, moved, evil = tmp_path / "out", tmp_path / "out-moved", tmp_path / "evil"
    outdir.mkdir()
    evil.mkdir()
    real = cli.write_report

    def swapping(out: Path, text: str, *a) -> None:
        real(out, text, *a)
        if out.name == "HANDOFF-transcript.md":  # after the first write, before the second
            outdir.rename(moved)
            outdir.symlink_to(evil, target_is_directory=True)
    monkeypatch.setattr(cli, "write_report", swapping)
    assert main(["--cwd", str(repo), "--full", "--no-git", "-o", str(outdir / "HANDOFF.md")]) == 0
    assert not any(evil.iterdir())
    assert sorted(p.name for p in moved.iterdir()) == ["HANDOFF-transcript.md", "HANDOFF.md"]


@pytest.mark.skipif(not cli._DIR_FD_OK, reason="needs dir_fd support")
def test_parent_swapped_while_opening_is_refused(tmp_path: Path, monkeypatch) -> None:
    outdir, evil, moved = tmp_path / "out", tmp_path / "evil", tmp_path / "out-moved"
    outdir.mkdir()
    evil.mkdir()
    real_open = cli._open_dir

    def racing(path: Path) -> int:  # the open follows a symlink planted just before it...
        outdir.rename(moved)
        outdir.symlink_to(evil, target_is_directory=True)
        try:
            return real_open(path)
        finally:  # ...which is gone again by the time the path is validated
            outdir.unlink()
            moved.rename(outdir)
    monkeypatch.setattr(cli, "_open_dir", racing)
    with pytest.raises(cli.OutputError, match="changed"):
        cli.write_report(outdir / "HANDOFF.md", "x\n")
    assert not any(evil.iterdir()) and not any(outdir.iterdir())


@pytest.mark.skipif(not cli._DIR_FD_OK, reason="needs dir_fd support")
def test_hook_rejects_directory_resolving_outside_repo_at_open(claude_log: Path, repo: Path, tmp_path: Path,
                                                               monkeypatch) -> None:
    sub, evil = repo / "docs", tmp_path / "evil"
    sub.mkdir()
    evil.mkdir()
    real_open = cli._open_dir

    def racing(path: Path) -> int:  # the containment check passed on the path; now it is a symlink
        if Path(path) == sub:
            sub.rmdir()
            sub.symlink_to(evil, target_is_directory=True)
        return real_open(path)
    monkeypatch.setattr(cli, "_open_dir", racing)
    payload = json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)})
    assert main(["--hook", "--no-git", "-o", "docs/HANDOFF.md", payload]) == 0
    assert not any(evil.iterdir())


# ------------------------------------------------------------ 7: hooks respect the lock


def _hook_args(claude_log: Path, repo: Path) -> list[str]:
    payload = json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)})
    return ["--hook", "--no-git", payload]


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_hook_skips_when_lock_is_busy_past_its_deadline(claude_log: Path, repo: Path, monkeypatch) -> None:
    old = f"{MARKER}\nold generated content\n"
    (repo / "HANDOFF.md").write_text(old)
    monkeypatch.setattr(cli, "HOOK_DEADLINE", 0.6)
    with output_lock(repo):  # a manual run is writing
        start = time.monotonic()
        assert main(_hook_args(claude_log, repo)) == 0
        took = time.monotonic() - start
    assert took < 5
    assert (repo / "HANDOFF.md").read_text() == old  # skipped rather than overwritten
    assert main(_hook_args(claude_log, repo)) == 0  # lock free: the hook writes
    assert CLAUDE_SID in (repo / "HANDOFF.md").read_text()


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_hook_waits_for_lock_and_rechecks_under_it(claude_log: Path, repo: Path) -> None:
    (repo / "HANDOFF.md").write_text(f"{MARKER}\nold\n")
    result: list[int] = []
    hold = threading.Event()
    with output_lock(repo):
        th = threading.Thread(target=lambda: result.append(main(_hook_args(claude_log, repo))))
        th.start()
        time.sleep(0.5)  # the hook is now waiting for the lock
        assert (repo / "HANDOFF.md").read_text() == f"{MARKER}\nold\n"
        # while the lock is held, the user replaces the file with hand-written notes
        (repo / "HANDOFF.md").write_text("# my notes\n")
        hold.set()
    th.join(10)
    assert result == [0]
    assert (repo / "HANDOFF.md").read_text() == "# my notes\n"  # re-checked under the lock


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_hook_writes_after_lock_is_released(claude_log: Path, repo: Path) -> None:
    (repo / "HANDOFF.md").write_text(f"{MARKER}\nold\n")
    result: list[int] = []
    with output_lock(repo):
        th = threading.Thread(target=lambda: result.append(main(_hook_args(claude_log, repo))))
        th.start()
        time.sleep(0.3)
    th.join(10)
    assert result == [0] and CLAUDE_SID in (repo / "HANDOFF.md").read_text()


# ------------------------------------------------- 3: denial must not contradict success


def test_explicit_success_is_never_a_refusal(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": ["bash", "-lc", "ls"]}),
                            _fn_out("c1", json.dumps({"success": True, "output": "rejected by user"}))])
    s = parse_codex(log)
    assert not rejections(s) and not failures(s)
    assert "REJECTED/DENIED" not in _body(render_transcript(log, "codex"))


@pytest.mark.parametrize("order", ["end-first", "output-first"])
def test_structured_exit_zero_beats_text_refusal_in_both_outputs(tmp_path: Path, order: str) -> None:
    end = x_line("event_msg", {"type": "exec_command_end", "call_id": "c1", "exit_code": 0,
                               "aggregated_output": "rejected by user"})
    out = _fn_out("c1", "rejected by user")
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": ["bash", "-lc", "echo rejected by user"]})]
                 + ([end, out] if order == "end-first" else [out, end]))
    s = parse_codex(log)
    assert not rejections(s) and not failures(s)
    assert "REJECTED/DENIED" not in _body(render_transcript(log, "codex"))


def test_patch_apply_end_success_beats_text_refusal(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        _fn_call("p1", "apply_patch", {"input": "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch"}),
        _fn_out("p1", "patch rejected by user"),
        x_line("event_msg", {"type": "patch_apply_end", "call_id": "p1", "success": True,
                             "changes": {"a.txt": {}}, "stdout": "ok"}),
    ])
    assert not rejections(parse_codex(log))
    assert "REJECTED/DENIED" not in _body(render_transcript(log, "codex"))


def test_local_shell_call_output_is_handled_by_the_summary(tmp_path: Path) -> None:
    call = x_line("response_item", {"type": "local_shell_call", "call_id": "l1", "status": "completed",
                                    "action": {"type": "exec", "command": ["rm", "-rf", "build"]}})
    log = _codex(tmp_path, [call, _fn_out("l1", "exec command rejected by user", "local_shell_call_output")])
    s = parse_codex(log)
    assert len(rejections(s)) == 1 and not failures(s)
    assert "REJECTED/DENIED" in _body(render_transcript(log, "codex"))


@pytest.mark.parametrize("text", ["HTTP 403: denied by user policy", "Request denied by user-agent check",
                                  "Error: rejected by user quota limits"])
def test_application_errors_mentioning_user_stay_failures(tmp_path: Path, text: str) -> None:
    cwd = "/w"
    log = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user(cwd, "go"), c_assistant(cwd, tool_use("b1", "Bash", command="curl api")),
        c_result(cwd, "b1", text, is_error=True)])
    s = parse_claude(log)
    assert not rejections(s) and len(failures(s)) == 1
    assert "REJECTED/DENIED" not in _body(render_transcript(log, "claude"))


def test_genuine_user_refusals_still_recognized(tmp_path: Path) -> None:
    cwd = "/w"
    log = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user(cwd, "go"),
        c_assistant(cwd, tool_use("b1", "Bash", command="rm x")),
        c_result(cwd, "b1", "exec command rejected by user", is_error=True),
        c_assistant(cwd, tool_use("b2", "Bash", command="rm y")),
        c_result(cwd, "b2", "<tool_use_error>Tool call denied by user.</tool_use_error>", is_error=True),
    ])
    assert len(rejections(parse_claude(log))) == 2


# ------------------------------------------------------ 4: explicit Script failed wins


def test_script_failed_with_embedded_exit_code_zero_is_a_failure(tmp_path: Path) -> None:
    log = _codex(tmp_path, [x_exec_call("e1", "await shell('make')"),
                            x_exec_output("e1", "Script failed\nOutput:\nExit code: 0")])
    s = parse_codex(log)
    assert len(failures(s)) == 1
    tx = _body(render_transcript(log, "codex"))
    assert "FAILED" in tx and ": OK" not in tx


# ------------------------------------- 5: structured command exit code decides transcript


def test_command_execution_exit_code_without_status_is_failed(tmp_path: Path) -> None:
    item = {"type": "CommandExecution", "id": "x1", "command": ["/bin/bash", "-lc", "false"], "cwd": "/w",
            "aggregated_output": "boom", "exit_code": 1}
    log = _codex(tmp_path, [x_item(item)])
    assert len(failures(parse_codex(log))) == 1
    tx = _body(render_transcript(log, "codex"))
    assert "FAILED (exit 1)" in tx and "OK (exit 1)" not in tx


# --------------------------------------------- 6: unlimited JSON output keeps every field


def test_text_block_extra_fields_are_kept() -> None:
    d = decode_output(json.dumps([{"type": "text", "text": "abc", "id": 42}]))
    assert d.text == "abc" and "abc" in d.full and '"id": 42' in d.full


def test_unrecognized_envelope_is_kept_whole() -> None:
    raw = {"output": "done", "success": True, "exit_code": 0, "request_id": "r-9", "app": {"ok": 1}}
    d = decode_output(json.dumps(raw))
    assert d.text == "done"
    for field in ('"success": true', '"exit_code": 0', '"request_id": "r-9"', '"app"'):
        assert field in d.full


def test_malformed_status_fields_are_kept() -> None:
    d = decode_output(json.dumps({"output": "done", "success": "yes", "exit_code": "n/a"}))
    assert '"success": "yes"' in d.full and '"exit_code": "n/a"' in d.full
    d = decode_output(json.dumps({"output": "done", "metadata": {"exit_code": 0, "duration_seconds": 1}}))
    assert d.full.startswith("done") and "duration_seconds" in d.full and d.exit_code == 0

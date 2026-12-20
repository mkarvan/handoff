"""Regression tests for the third review of 0.3.0 (codex-findings-3.md)."""

from __future__ import annotations

import json
import os
import re
import stat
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
    x_command,
    x_exec_call,
    x_exec_output,
    x_item,
    x_line,
)

from handoff import cli
from handoff.claude import parse_claude
from handoff.cli import main, output_lock, write_report
from handoff.codex import parse_codex
from handoff.models import RANK_STRUCTURED, RANK_TEXT, ToolResult, merge_result
from handoff.rejection import is_rejection
from handoff.report import failures, file_changes, rejections, render
from handoff.transcript import render_transcript
from test_transcript import claude_session

META = x_line("session_meta", {"id": "s", "cwd": "/w"})


def _fn_call(cid: str, name: str, args: dict) -> dict:
    return x_line("response_item", {"type": "function_call", "call_id": cid, "name": name,
                                    "arguments": json.dumps(args)})


def _fn_out(cid: str, output) -> dict:
    return x_line("response_item", {"type": "function_call_output", "call_id": cid, "output": output})


def _codex(tmp_path: Path, entries: list, name: str = "rollout-r.jsonl") -> Path:
    return write_jsonl(tmp_path / name, [META] + entries)


# ------------------------------------------------- 1: lossless Codex output in the transcript


def _marked(n: int = 12000) -> str:
    body = ["x"] * n
    text = "".join(body)
    return "HEAD-MARK" + text[9:6000] + "MIDDLE-MARK" + text[6011:n - 9] + "TAIL-MARK"


@pytest.mark.parametrize("shape", ["blocks", "envelope"])
def test_codex_transcript_output_is_not_pre_truncated(tmp_path: Path, shape: str) -> None:
    out = _marked()
    if shape == "blocks":
        entries = [x_exec_call("e1", "await shell('cat big')"), x_exec_output("e1", out)]
    else:
        entries = [_fn_call("c1", "shell", {"command": ["bash", "-lc", "cat big"]}),
                   _fn_out("c1", json.dumps({"output": out, "metadata": {"exit_code": 0}}))]
    log = _codex(tmp_path, entries)
    full = render_transcript(log, "codex", max_output=0)
    assert "HEAD-MARK" in full and "MIDDLE-MARK" in full and "TAIL-MARK" in full and out in full
    for limit in (4000, 10000):
        md = render_transcript(log, "codex", max_output=limit)
        assert "HEAD-MARK" in md and "TAIL-MARK" in md and "MIDDLE-MARK" not in md
        assert f"of {len(out):,})" in md  # the omitted marker counts the real length


# ----------------------------------------------- 2: structured Codex refusals in HANDOFF.md


def _refusals(tmp_path: Path) -> Path:
    return _codex(tmp_path, [
        x_command("i1", "rm -rf build", "/w", exit_code=0, status="denied"),
        x_exec_call("f1", "await tools.apply_patch('...')"),
        x_item({"type": "FileChange", "id": "exec-f1", "status": "declined", "stdout": "", "stderr": "",
                "changes": {"/w/a.py": {"type": "update", "unified_diff": "-a\n+b\n", "move_path": None}}}),
        x_exec_output("f1", "Script completed", "{}"),
        x_command("i2", "make test", "/w", exit_code=2, output="1 failed"),
    ])


def test_codex_denied_command_and_declined_file_change_in_summary(tmp_path: Path) -> None:
    log = _refusals(tmp_path)
    s = parse_codex(log)
    assert [f.command for f in failures(s)] == ["make test"]
    rej = rejections(s, Path("/w"))
    assert [r.action for r in rej] == ["rm -rf build", "apply_patch: a.py"]
    assert all("status:" in r.reason for r in rej)
    ch = file_changes(s, Path("/w"))
    assert ch.rejected == ["a.py"] and ch.confirmed == []
    md = render(s, None)
    assert "2 action(s) were rejected or denied" in md
    # the transcript of the same log agrees
    tx = render_transcript(log, "codex")
    assert "[1] Nested command (structured event, no enclosing call): REJECTED/DENIED" in tx
    assert "File change in [2]: REJECTED/DENIED" in tx and "Tool result for [2]: REJECTED/DENIED" in tx
    assert "FAILED (exit 2)" in tx


# ------------------------------------------------------ 3: conservative refusal classifier


@pytest.mark.parametrize("output", [
    "Exit code 1\nAssertionError: deployment requires approval",
    "Exit code 1\nHTTP 403: request denied by policy",
    "Exit code 1\nThis command requires approval",  # program output, not the harness message
    "Error: tests reported: 'Permission for this tool use was denied'",
    "Traceback (most recent call last):\n  ...\nPermissionError: blocked by policy",
    "fatal: rejected by remote",
])
def test_application_errors_mentioning_approval_are_failures(output: str) -> None:
    assert not is_rejection(output, failed=True)


@pytest.mark.parametrize("output", [
    "<tool_use_error>The user doesn't want to proceed with this tool use.</tool_use_error>",
    "Error: Permission for this tool use was denied. It requires approval.",
    "Permission to use Bash with command rm -rf / has been denied.",
    "Claude requested permissions to write to /w/a.py, but you haven't granted it yet.",
    "This Bash command contains multiple operations. The following part requires approval: pip install -e .",
    "ls in '/workspace' was blocked. For security, Claude Code may only list files in the allowed working "
    "directories for this session: '/workspace/handoff'.",
    "exec command rejected by user",
])
def test_harness_refusals_still_recognized(output: str) -> None:
    assert is_rejection(output, failed=True)


def test_successful_claude_output_saying_rejected_by_user_is_ok(tmp_path: Path) -> None:
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_user("/w", "print it"),
        c_assistant("/w", tool_use("b1", "Bash", command="echo 'rejected by user'")),
        c_result("/w", "b1", "rejected by user"),
    ]))
    assert rejections(s) == [] and failures(s) == []
    body = render_transcript(tmp_path / "s.jsonl", "claude").split("## Transcript")[1]
    assert "REJECTED" not in body.split("## Summary counts")[0]


def test_codex_unflagged_exception_is_narrow(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        # exit code 0 recorded: a successful command whose output happens to say it
        _fn_call("c1", "shell", {"command": ["bash", "-lc", "echo rejected by user"]}),
        _fn_out("c1", json.dumps({"output": "rejected by user", "metadata": {"exit_code": 0}})),
        # an unrelated tool (not shell / apply_patch / exec)
        _fn_call("c2", "web__run", {"q": "x"}),
        _fn_out("c2", "rejected by user"),
        # the real Codex refusal shape
        _fn_call("c3", "shell", {"command": ["bash", "-lc", "rm -rf /"]}),
        _fn_out("c3", "exec command rejected by user"),
    ])
    s = parse_codex(log)
    assert [r.action for r in rejections(s)] == ["rm -rf /"]
    assert failures(s) == []
    tx = render_transcript(log, "codex")
    assert tx.count(": REJECTED/DENIED") == 1


def test_codex_raw_program_output_is_never_text_classified(tmp_path: Path) -> None:
    # Codex command output is the program's own text: a failing program that prints a
    # Claude-style refusal phrase first is still a failure, in both files
    log = _codex(tmp_path, [
        x_command("i1", "./deploy", "/w", exit_code=1, output="This command requires approval from ops\n"),
        x_command("i2", "./auth", "/w", exit_code=3, output="Request denied by user policy\n"),
        _fn_call("c1", "shell", {"command": ["bash", "-lc", "./deploy"]}),
        _fn_out("c1", json.dumps({"output": "Permission for this tool use was denied", "metadata": {"exit_code": 1}})),
        _fn_call("c2", "shell", {"command": ["bash", "-lc", "./x"]}),
        x_line("event_msg", {"type": "exec_command_end", "call_id": "c2", "stdout": "",
                             "stderr": "rejected by user", "exit_code": 1}),
    ])
    s = parse_codex(log)
    assert rejections(s) == [] and {f.command for f in failures(s)} == {"./deploy", "./auth", "./x"}
    tx = render_transcript(log, "codex")
    assert "REJECTED/DENIED" not in tx.split("## Transcript")[1]


# ------------------------------------------- 4: refusal state survives clipping and merging


def test_long_refusal_is_classified_before_clipping(tmp_path: Path) -> None:
    long = ("Permission for this tool use was denied. It requires approval. What required approval: "
            "This command requires approval. " + "detail " * 2000)
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_user("/w", "go"),
        c_assistant("/w", tool_use("b1", "Bash", command="deploy")),
        c_result("/w", "b1", long, is_error=True),
    ]))
    res = s.results["b1"]
    assert len(res.output) < len(long) and not res.output.startswith("Permission")  # clipped tail
    assert failures(s) == []
    [r] = rejections(s)
    assert r.reason.startswith("Permission for this tool use was denied.")


def test_structured_refusal_survives_a_longer_weaker_result() -> None:
    refused = ToolResult("Rejected (status: declined)", None, True, RANK_STRUCTURED, rejected=True)
    weaker = ToolResult("error: " + "x" * 6000, None, True, RANK_TEXT)
    for merged in (merge_result(refused, weaker), merge_result(weaker, refused)):
        assert merged.rejected and merged.failed
    same_rank = merge_result(refused, ToolResult("y" * 5000, None, True, RANK_STRUCTURED))
    assert same_rank.rejected and same_rank.reason


# --------------------------------------------------------------- 5: redaction inside JSON


def test_redact_quoted_assignments_inside_json_inputs(tmp_path: Path) -> None:
    log = write_jsonl(tmp_path / "s.jsonl", [
        c_user("/w", "go"),
        c_assistant("/w", tool_use("t1", "Task", description='use password="sensitiveValue" here',
                                   nested={"args": ['token="abcdef123456"', {"k": "secret='qwertyuiop'"}]})),
        c_result("/w", "t1", "done"),
    ])
    md = render_transcript(log, "claude", redact=True)
    for secret in ("sensitiveValue", "abcdef123456", "qwertyuiop"):
        assert secret not in md
    assert "[REDACTED]" in md
    xlog = _codex(tmp_path, [x_exec_call("e1"),
                             x_item({"type": "Other", "id": "o1", "data": {"cfg": 'api_key="zzzzzzzz9"'}}),
                             x_exec_output("e1", "ok")], name="rollout-x.jsonl")
    assert "zzzzzzzz9" not in render_transcript(xlog, "codex", redact=True)


def test_redact_keeps_working_on_backslashes() -> None:
    from handoff.redact import redact
    assert redact('{"d": "password=\\"sensitiveValue\\" x"}') == '{"d": "password=\\"[REDACTED]\\" x"}'
    assert "def123" not in redact("token=abc\\\\def123")
    assert "yyyyyy" not in redact("secret=C:\\x\\yyyyyy")


# -------------------------------------------------------------- 6: arbitrary JSON results


def test_codex_json_results_keep_all_fields(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        _fn_call("c1", "calc", {}), _fn_out("c1", json.dumps({"answer": 42})),
        _fn_call("c2", "shell", {"command": "ls"}),
        _fn_out("c2", json.dumps({"output": "file.txt", "metadata": {"exit_code": 0, "duration_seconds": 1.5},
                                  "extra": "keepme"})),
    ])
    md = render_transcript(log, "codex")
    assert '"answer": 42' in md and "(empty output)" not in md
    assert "file.txt" in md and "keepme" in md and "duration_seconds" in md


# ---------------------------------------------------------- 7: legacy completion events


def test_legacy_completion_events_in_transcript(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        _fn_call("c1", "shell", {"command": ["bash", "-lc", "echo hi"]}),
        x_line("event_msg", {"type": "exec_command_end", "call_id": "c1", "stdout": "LEGACY OUT\n", "stderr": "",
                             "exit_code": 0}),
        _fn_call("c2", "shell", {"command": ["bash", "-lc", "false"]}),
        x_line("event_msg", {"type": "exec_command_end", "call_id": "c2", "stdout": "", "stderr": "nope",
                             "exit_code": 2}),
        _fn_call("p1", "apply_patch", {"input": "*** Begin Patch\n*** Add File: n.py\n+x\n*** End Patch\n"}),
        x_line("event_msg", {"type": "patch_apply_end", "call_id": "p1", "success": True,
                             "stdout": "Success. Updated the following files:\nA n.py\n", "stderr": "",
                             "changes": {"/w/n.py": {"add": {"content": "x\n"}}}}),
    ])
    md = render_transcript(log, "codex")
    assert "NO RESULT RECORDED" not in md.split("## Transcript")[1]
    assert "LEGACY OUT" in md and "Tool result for [1]: OK" in md
    assert "Tool result for [3]: FAILED (exit 2)" in md and "nope" in md
    assert "Tool result for [5]: OK" in md and "files: /w/n.py" in md
    s = parse_codex(log)  # the summary already used these events; both agree
    assert [f.command for f in failures(s)] == ["false"]


# ------------------------------------------------------------------ 8: failed exec scripts


def test_script_failed_without_nested_commands(tmp_path: Path) -> None:
    long = "Script failed\nWall time 0.9 seconds\nOutput:\n" + "TypeError: x\n" + "trace line\n" * 800
    log = _codex(tmp_path, [x_exec_call("e1", "text(await tools.web__run({}))"), x_exec_output("e1", long)])
    s = parse_codex(log)
    assert [f.command for f in failures(s)] == ["exec: text(await tools.web__run({}))"]
    assert "Tool result for [1]: FAILED" in render_transcript(log, "codex")


def test_script_failed_with_nested_commands(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        x_exec_call("e1", "await shell('ls'); throw new Error('boom')"),
        x_command("exec-1", "ls", "/w", output="a.py"),
        x_exec_output("e1", "Script failed\nOutput:\nError: boom"),
    ])
    s = parse_codex(log)
    assert [f.command for f in failures(s)] == ["exec: await shell('ls'); throw new Error('boom')"]
    assert "Tool result for [1]: FAILED" in render_transcript(log, "codex")


def test_script_failed_through_wait(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        x_exec_call("e1", "await longJob()"),
        x_exec_output("e1", "Script running with cell ID 8\nWall time 1.0 seconds\nOutput:\n"),
        _fn_call("w1", "wait", {"cell_id": "8", "yield_time_ms": 1000}),
        _fn_out("w1", [{"type": "input_text", "text": "Script failed\nOutput:\nError: late"}]),
    ])
    s = parse_codex(log)
    assert [f.command for f in failures(s)] == ["exec: await longJob()"]  # attributed to the script, once
    md = render_transcript(log, "codex")
    assert "Tool result for [1]: FAILED" in md and "script finished through wait" in md


def test_successful_script_through_wait_stays_ok(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        x_exec_call("e1", "await longJob()"),
        x_exec_output("e1", "Script running with cell ID 8\nOutput:\n"),
        _fn_call("w1", "wait", {"cell_id": "8"}),
        _fn_out("w1", [{"type": "input_text", "text": "Script completed\nOutput:\ndone"}]),
    ])
    assert failures(parse_codex(log)) == []
    assert ": FAILED" not in render_transcript(log, "codex")


# ------------------------------------------------- 9: no guessing between concurrent scripts


def test_event_with_two_candidate_scripts_is_not_attributed(tmp_path: Path) -> None:
    log = _codex(tmp_path, [
        x_exec_call("a", "await scriptA()"),
        x_exec_call("b", "await scriptB()"),
        x_item({"type": "CommandExecution", "id": "exec-zz", "command": "rm -rf x", "cwd": "/w",
                "status": "declined", "aggregated_output": "", "exit_code": None}),
        x_exec_output("a", "Script completed\nOutput:\nA"),
        x_exec_output("b", "Script completed\nOutput:\nB"),
    ])
    md = render_transcript(log, "codex")
    assert "Nested command (structured event, no enclosing call): REJECTED/DENIED" in md
    assert "Tool result for [1]: OK" in md and "Tool result for [3]: OK" in md
    assert "Nested command in [" not in md


# ------------------------------------------------------ 10: patch notes respect the limit


def test_patch_failure_diagnostics_are_bounded(tmp_path: Path) -> None:
    stderr = "error: patch failed\n" + "".join(f"context line {i}\n" for i in range(2000)) + "UNIQUE-END"
    log = _codex(tmp_path, [
        _fn_call("p1", "apply_patch", {"input": "*** Begin Patch\n*** Update File: a.py\n@@\n-a\n+b\n*** End Patch"}),
        x_line("event_msg", {"type": "patch_apply_end", "call_id": "p1", "success": False, "stdout": "",
                             "stderr": stderr, "changes": {}}),
    ])
    md = render_transcript(log, "codex", max_output=4000)
    assert "context line 1000\n" not in md  # the middle is omitted once, not repeated in a note
    assert md.count("UNIQUE-END") == 1
    note = next(ln for ln in md.splitlines() if ln.startswith("- Note: patch\\_apply\\_end"))
    assert len(note) < 260
    assert "Tool result for [1]: FAILED" in md


# --------------------------------------------- 11: generation id, second-write failure, lock


def _setup(repo: Path, homes) -> None:
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))


def _generation(text: str) -> str:
    m = re.search(r"generation `([0-9a-f]+)`", text, re.I)
    return m.group(1) if m else ""


def test_both_files_name_the_same_generation(repo: Path, homes) -> None:
    _setup(repo, homes)
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 0
    summary = (repo / "HANDOFF.md").read_text()
    transcript = (repo / "HANDOFF-transcript.md").read_text()
    gen = _generation(summary)
    assert gen and re.search(rf"\*\*Generation:\*\* `{gen}`", transcript)
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 0  # a new run gets a new generation
    assert _generation((repo / "HANDOFF.md").read_text()) != gen


def test_second_write_failure_is_detectable(repo: Path, homes, capsys, monkeypatch) -> None:
    _setup(repo, homes)
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 0
    old_summary = (repo / "HANDOFF.md").read_text()
    real = cli.write_report

    def flaky(out: Path, text: str, *a) -> None:
        if out.name == "HANDOFF.md":
            raise OSError("disk full")
        real(out, text, *a)
    monkeypatch.setattr(cli, "write_report", flaky)
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 1
    err = capsys.readouterr().err
    assert "still holds its previous content" in err and "do not match" in err
    assert (repo / "HANDOFF.md").read_text() == old_summary
    new_tx = (repo / "HANDOFF-transcript.md").read_text()
    assert _generation(old_summary) and _generation(old_summary) not in new_tx


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_output_lock_serializes_writers(tmp_path: Path) -> None:
    entered = threading.Event()

    def other() -> None:
        with output_lock(tmp_path):
            entered.set()

    with output_lock(tmp_path):
        th = threading.Thread(target=other)
        th.start()
        assert not entered.wait(0.3)  # blocked while the first writer holds the lock
    th.join(5)
    assert entered.is_set()
    assert sorted(os.listdir(tmp_path)) == []  # no lock file left behind


# -------------------------------------------------------------- 12: transcript is ignored


def test_repository_ignores_the_transcript() -> None:
    gitignore = Path(__file__).resolve().parents[1] / ".gitignore"
    assert "HANDOFF-transcript.md" in gitignore.read_text().splitlines()


# ----------------------------------------------------- 13: parent directory swapped mid-write


@pytest.mark.skipif(not cli._DIR_FD_OK, reason="needs dir_fd support")
def test_parent_directory_swapped_mid_write(tmp_path: Path, monkeypatch) -> None:
    target_dir = tmp_path / "out"
    target_dir.mkdir()
    evil = tmp_path / "evil"
    evil.mkdir()
    moved = tmp_path / "out-moved"
    real_fsync = os.fsync

    def swap(fd: int) -> None:
        real_fsync(fd)
        target_dir.rename(moved)  # the checked directory goes away...
        target_dir.symlink_to(evil, target_is_directory=True)  # ...and a symlink takes its place
    monkeypatch.setattr(cli.os, "fsync", swap)
    write_report(target_dir / "HANDOFF.md", "content\n")
    monkeypatch.setattr(cli.os, "fsync", real_fsync)
    assert not any(evil.iterdir())  # nothing was redirected into the symlink target
    written = moved / "HANDOFF.md"
    assert written.read_text() == "content\n"
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert [p.name for p in moved.iterdir()] == ["HANDOFF.md"]  # no temp file left


def test_write_report_refuses_final_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.md"
    real.write_text("keep")
    link = tmp_path / "HANDOFF.md"
    link.symlink_to(real)
    with pytest.raises(cli.OutputError):
        write_report(link, "new")
    assert real.read_text() == "keep" and link.is_symlink()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["HANDOFF.md", "real.md"]  # no temp file left


# --------------------------------------------------- 14: exact patches, recorded shell argv


def test_codex_patch_is_exact_and_argv_is_kept(tmp_path: Path) -> None:
    patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-a\r\n+b\n*** End Patch\n"
    log = _codex(tmp_path, [
        x_line("response_item", {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch", "input": patch}),
        x_line("response_item", {"type": "custom_tool_call_output", "call_id": "p1", "output": "Success."}),
        _fn_call("c1", "shell", {"command": ["zsh", "-lc", "echo hi"]}),
        _fn_out("c1", json.dumps({"output": "hi", "metadata": {"exit_code": 0}})),
    ])
    md = render_transcript(log, "codex")
    assert "ends with a newline; contains CR" in md and "-a\r\n" in md
    assert 'Run as: `["zsh", "-lc", <the script above>]`' in md

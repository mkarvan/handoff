"""Regression tests for the sixth review of 0.3.0 (codex-findings-6.md)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from conftest import write_jsonl, x_exec_call, x_exec_output, x_item, x_line

from handoff.codex import parse_codex
from handoff.redact import MASK, redact_argv, redact_obj
from handoff.report import failures, file_changes, render
from handoff.transcript import render_transcript

META = x_line("session_meta", {"id": "s", "cwd": "/w"})
NO_RESULT = "NO RESULT RECORDED"
SECRET = "defghijk"


def _fn_call(cid: str, name: str, args: dict) -> dict:
    return x_line("response_item", {"type": "function_call", "call_id": cid, "name": name,
                                    "arguments": json.dumps(args)})


def _fn_out(cid: str, output) -> dict:
    return x_line("response_item", {"type": "function_call_output", "call_id": cid, "output": output})


def _patch_call(cid: str, path: str = "x.py") -> dict:
    return x_line("response_item", {"type": "custom_tool_call", "call_id": cid, "name": "apply_patch",
                                    "input": f"*** Begin Patch\n*** Add File: {path}\n+hi\n*** End Patch"})


def _cmd_item(cid: str, argv: list, status: str = "completed", exit_code: int = 0) -> dict:
    return x_item({"type": "CommandExecution", "id": cid, "command": argv, "cwd": "/w", "status": status,
                   "aggregated_output": "", "exit_code": exit_code})


def _codex(tmp_path: Path, entries: list) -> Path:
    return write_jsonl(tmp_path / "rollout-r.jsonl", [META] + entries)


def _both(log: Path) -> tuple[str, str]:
    return render(parse_codex(log), None, redact=True), render_transcript(log, "codex", redact=True)


def _body(tx: str) -> str:
    return tx.split("## Transcript", 1)[1]


def _headers(tx: str) -> list[str]:
    return [line for line in _body(tx).splitlines() if line.startswith("### ")]


# ------------------------- release blocker: credential argv items masked before shell joining

LEAKY_ARGV = [
    ["env", "DB_PASSWORD=abc' defghijk", "make"],  # the reported case: apostrophe + whitespace
    ["env", "DB_PASSWORD=abc'  defghijk'", "make"],
    ["env", 'DB_PASSWORD=abc" defghijk', "make"],  # double quote + whitespace
    ["env", "DB_PASSWORD=a'b\"c d e defghijk", "make"],  # both quotes
    ["env", "DB_PASSWORD='abc' defghijk", "make"],  # value starts with a quote
    ["env", "DB_PASSWORD=abc\\' defghijk", "make"],  # backslash before the apostrophe
    ["env", "DB_PASSWORD=abc\tdefghijk", "make"],  # tab
    ["env", "DB_PASSWORD=abc\ndefghijk", "make"],  # newline
    ["env", "API_TOKEN=abc', 'defghijk", "make"],  # looks like a list separator
    ["tool", "--api-key=abc' defghijk", "run"],
    ["tool", "--password", "abc' defghijk", "run"],  # value in the next item
    ["tool", "--client-secret", "abc defghijk", "run"],
    ["tool", "--token", "defghijk", "run"],
    ["env", "secret_key=abc' defghijk", "aws_secret=x' defghijk", "make"],
]


def _rest_kept(argv: list[str], text: str) -> None:
    assert argv[0] in text and argv[-1] in text  # the rest of the command is kept


@pytest.mark.parametrize("argv", LEAKY_ARGV)
def test_function_call_argv_masked_in_both_files(tmp_path: Path, argv: list[str]) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": argv}), _fn_out("c1", "ok")])
    for text in _both(log):
        assert SECRET not in text and MASK in text
        _rest_kept(argv, text)


@pytest.mark.parametrize("argv", LEAKY_ARGV)
def test_command_execution_argv_masked_in_both_files(tmp_path: Path, argv: list[str]) -> None:
    log = _codex(tmp_path, [_cmd_item("exec-1", argv, "failed", 1)])  # failing: listed in HANDOFF.md
    summary, transcript = _both(log)
    assert len(failures(parse_codex(log))) == 1
    for text in (summary, transcript):
        assert SECRET not in text and MASK in text
        _rest_kept(argv, text)


@pytest.mark.parametrize("argv", LEAKY_ARGV[:3])
def test_nested_command_note_masked(tmp_path: Path, argv: list[str]) -> None:
    # A failing nested command inside an exec script is quoted in the script result's note.
    log = _codex(tmp_path, [x_exec_call("e1", "await shell('...')"),
                            _cmd_item("exec-2", argv, "declined"),
                            x_exec_output("e1", "Script completed\nOutput:\n", "done")])
    summary, transcript = _both(log)
    assert "- Note: nested command declined" in transcript
    for text in (summary, transcript):
        assert SECRET not in text


def test_json_argv_in_other_input_fields_masked(tmp_path: Path) -> None:
    # An argv list anywhere in a tool's JSON input (not only "command") is masked item by item.
    args = {"argv": ["env", "DB_PASSWORD=abc' defghijk", "make"], "opts": {"env": ["TOKEN=x\" defghijk"]},
            "flags": ["--password", "abc' defghijk"]}
    log = _codex(tmp_path, [_fn_call("c1", "custom_runner", args), _fn_out("c1", "ok")])
    _, transcript = _both(log)
    assert SECRET not in transcript and transcript.count(MASK) >= 3
    assert '"make"' in transcript and '"--password"' in transcript


def test_function_call_with_raw_json_argv_string(tmp_path: Path) -> None:
    # Arguments exactly as Codex writes them: a JSON string, with escaped quotes inside.
    raw = '{"command":["env","DB_PASSWORD=abc\' defghijk","make"],"workdir":"/w"}'
    entry = x_line("response_item", {"type": "function_call", "call_id": "c1", "name": "shell", "arguments": raw})
    log = _codex(tmp_path, [entry, _fn_out("c1", "ok")])
    for text in _both(log):
        assert SECRET not in text and "'DB_PASSWORD=[REDACTED]'" in text


def test_without_redact_the_argv_is_exact(tmp_path: Path) -> None:
    argv = ["env", "DB_PASSWORD=abc' defghijk", "make"]
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": argv}), _fn_out("c1", "ok")])
    assert shlex.join(argv) in render_transcript(log, "codex")
    assert shlex.join(argv) in render(parse_codex(log), None)
    assert parse_codex(log).calls[0].summary == shlex.join(argv)  # identity/dedup uses the raw command


def test_shell_c_script_keeps_text_redaction(tmp_path: Path) -> None:
    # The script after sh -c is shell text: masked by the text patterns, not swallowed whole.
    argv = ["sh", "-x", "-c", "DB_PASSWORD='abc defghijk' make && echo done"]
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": argv}), _fn_out("c1", "ok")])
    for text in _both(log):
        assert SECRET not in text and "echo done" in text


@pytest.mark.parametrize("argv, expected", [
    (["env", "DB_PASSWORD=abc' defghijk", "make"], ["env", "DB_PASSWORD=" + MASK, "make"]),
    (["tool", "--password", "abc' def", "run"], ["tool", "--password", MASK, "run"]),
    (["tool", "--api-key=abc' defghijk"], ["tool", "--api-key=" + MASK]),
    (["tool", "--no-password", "keep-me"], ["tool", "--no-password", "keep-me"]),
    (["tool", "--token-file", "path/to/file"], ["tool", "--token-file", "path/to/file"]),
    (["env", "PASSWORD=abc", "make"], ["env", "PASSWORD=abc", "make"]),  # short: left alone, as in text
    (["bash", "-lc", "export API_TOKEN=abcdefghij; run"], ["bash", "-lc", "export API_TOKEN=[REDACTED]; run"]),
    (["git", "status"], ["git", "status"]),
])
def test_redact_argv(argv: list[str], expected: list[str]) -> None:
    assert redact_argv(argv) == expected


def test_redact_obj_lists_use_argv_rules() -> None:
    assert redact_obj({"cmd": ["mysql", "--password", "hunter2!x"]}) == {"cmd": ["mysql", "--password", MASK]}


# ----------------------- minor follow-up: only affirmative completion confirms a FileChange


def _file_change(cid: str, status: str | None, path: str = "x.py") -> dict:
    item = {"type": "FileChange", "id": cid, "changes": {path: {"type": "add"}}}
    if status is not None:
        item["status"] = status
    return x_item(item)


@pytest.mark.parametrize("status", [None, "", "pending", "in_progress", "queued"])
def test_unfinished_file_change_of_patch_call_is_not_confirmed(tmp_path: Path, status: str | None) -> None:
    log = _codex(tmp_path, [_patch_call("p1"), _file_change("p1", status)])
    s = parse_codex(log)
    ch = file_changes(s, Path("/w"))
    assert ch.confirmed == [] and ch.unconfirmed == ["x.py"] and failures(s) == []
    heads = _headers(render_transcript(log, "codex"))
    assert not any(": OK" in h for h in heads)
    assert any("File change in [1]: NOT CONFIRMED" in h for h in heads)
    assert NO_RESULT in heads[-1]


@pytest.mark.parametrize("status", [None, "pending"])
def test_unfinished_nested_file_change_is_unconfirmed(tmp_path: Path, status: str | None) -> None:
    log = _codex(tmp_path, [x_exec_call("e1", "await tools.apply_patch('...')"),
                            _file_change("exec-1", status, "/w/add.go"),
                            x_exec_output("e1", "Script completed\nOutput:\n", "ok")])
    s = parse_codex(log)
    ch = file_changes(s, Path("/w"))
    assert ch.confirmed == [] and ch.unconfirmed == ["add.go"]
    tx = render_transcript(log, "codex")
    assert any("File change in [1]: NOT CONFIRMED" in h for h in _headers(tx))
    assert "not confirmed" in tx.lower()
    assert _headers(tx)[-1].endswith("Tool result for [1]: OK")  # the script itself still finished


def test_pending_then_completed_file_change_is_confirmed(tmp_path: Path) -> None:
    log = _codex(tmp_path, [x_exec_call("e1", "await tools.apply_patch('...')"),
                            _file_change("exec-1", "pending", "/w/add.go"),
                            _file_change("exec-1", "completed", "/w/add.go"),
                            x_exec_output("e1", "Script completed\nOutput:\n", "ok")])
    ch = file_changes(parse_codex(log), Path("/w"))
    assert ch.confirmed == ["add.go"] and ch.unconfirmed == []


def test_unfinished_file_change_then_patch_success_output(tmp_path: Path) -> None:
    out = x_line("response_item", {"type": "custom_tool_call_output", "call_id": "p1",
                                   "output": json.dumps({"output": "Success. Updated the following files:\nA x.py\n",
                                                         "metadata": {"exit_code": 0}})})
    log = _codex(tmp_path, [_patch_call("p1"), _file_change("p1", None), out])
    ch = file_changes(parse_codex(log), Path("/w"))
    assert ch.confirmed == ["x.py"]
    assert _headers(render_transcript(log, "codex"))[-1].endswith(": OK")


def test_completed_file_change_still_confirmed(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_patch_call("p1"), _file_change("p1", "completed")])
    assert file_changes(parse_codex(log), Path("/w")).confirmed == ["x.py"]
    assert any("File change in [1]: OK" in h for h in _headers(render_transcript(log, "codex")))

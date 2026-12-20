"""Regression tests for the fifth review of 0.3.0 (codex-findings-5.md)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from conftest import write_jsonl, x_command, x_exec_call, x_exec_output, x_item, x_line

from handoff.codex import parse_codex
from handoff.redact import redact, redact_obj
from handoff.report import failures, file_changes, rejections, render
from handoff.transcript import render_transcript

META = x_line("session_meta", {"id": "s", "cwd": "/w"})
NO_RESULT = "NO RESULT RECORDED"


def _fn_call(cid: str, name: str, args: dict) -> dict:
    return x_line("response_item", {"type": "function_call", "call_id": cid, "name": name,
                                    "arguments": json.dumps(args)})


def _fn_out(cid: str, output) -> dict:
    return x_line("response_item", {"type": "function_call_output", "call_id": cid, "output": output})


def _patch_call(cid: str, path: str = "x.py") -> dict:
    return x_line("response_item", {"type": "custom_tool_call", "call_id": cid, "name": "apply_patch",
                                    "input": f"*** Begin Patch\n*** Add File: {path}\n+hi\n*** End Patch"})


def _codex(tmp_path: Path, entries: list) -> Path:
    return write_jsonl(tmp_path / "rollout-r.jsonl", [META] + entries)


def _body(tx: str) -> str:
    return tx.split("## Transcript", 1)[1]


def _headers(tx: str) -> list[str]:
    return [line for line in _body(tx).splitlines() if line.startswith("### ")]


# ---------------------------------------- 1 (High): credential assignments inside shell quoting


@pytest.mark.parametrize("argv", [
    ["env", "DB_PASSWORD=abc defghijk", "make"],  # the reported case: shlex.join single-quotes it
    ["env", "DB_PASSWORD=it's abc defghijk", "make"],  # embedded quote: '...'"'"'...'
    ["tool", "--api-key=abc defghijk", "run"],
    ["sh", "-x", "-c", "DB_PASSWORD='abc defghijk' make"],  # not unwrapped: nested quoting
    ["env", 'DB_PASSWORD="abc defghijk"', "make"],
])
def test_redact_codex_argv_assignment_in_both_files(tmp_path: Path, argv: list[str]) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": argv}), _fn_out("c1", "ok")])
    summary = render(parse_codex(log), None, redact=True)
    transcript = render_transcript(log, "codex", redact=True)
    for text in (summary, transcript):
        assert "defghijk" not in text and "abc" not in text
        assert "[REDACTED]" in text
        assert "make" in text or "run" in text  # the rest of the command is kept


@pytest.mark.parametrize("text, expected", [
    # the whole assignment is quoted (shell), with spaces in the value
    ("env 'DB_PASSWORD=abc defghijk' make", "env 'DB_PASSWORD=[REDACTED]' make"),
    ('env "DB_PASSWORD=abc defghijk" make', 'env "DB_PASSWORD=[REDACTED]" make'),
    ("x 'DB_PASSWORD=it'\"'\"'s a secret' y", "x 'DB_PASSWORD=[REDACTED]' y"),
    ("run '--api-key=abc def ghi' now", "run '--api-key=[REDACTED]' now"),
    # ... inside serialized JSON
    ('{"cmd": "env \\"DB_PASSWORD=abc defghijk\\" make"}', '{"cmd": "env \\"DB_PASSWORD=[REDACTED]\\" make"}'),
    ('{"cmd": "DB_PASSWORD=abcdefgh"}', '{"cmd": "DB_PASSWORD=[REDACTED]"}'),
    # only the value is quoted, or parts of it are (one shell word)
    ("export DB_PASSWORD='abc def'", "export DB_PASSWORD='[REDACTED]'"),
    ('API_TOKEN="ghi jkl mno"; echo done', 'API_TOKEN="[REDACTED]"; echo done'),
    ("DB_PASSWORD=abc'def ghijk' make", "DB_PASSWORD=[REDACTED] make"),
    ("DB_PASSWORD=abc\\ defghijk make", "DB_PASSWORD=[REDACTED] make"),
    # unquoted: unchanged behaviour
    ("password=hunter2xyz more text", "password=[REDACTED] more text"),
])
def test_redact_assignment_values_quoted_or_not(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    '"Password: at least 8 characters"',  # quoted prose: ":" is not an assignment here
    "don't set 'token' here",
    "the 'secret' is 'safe words'",
    'echo "token=" + t',  # empty value
    "'password=abc'",  # short values stay, as for password="abc"
    'password="abc"',
    "it's fine, 'api' and 'key' are words",
])
def test_redact_leaves_ordinary_text_alone(text: str) -> None:
    assert redact(text) == text


def test_redact_quoted_wrap_stops_at_closing_quote() -> None:
    assert redact("password=abcdef', 'next': 'value'") == "password=[REDACTED]', 'next': 'value'"
    assert redact('x="password=abcdefgh"}') == 'x="password=[REDACTED]"}'
    # a quoted value inside a JSON string is still handled by the quoted-value rule
    assert redact('{"d": "password=\\"sensitiveValue\\" x"}') == '{"d": "password=\\"[REDACTED]\\" x"}'


def test_redact_obj_argv_items_with_spaces() -> None:
    out = redact_obj({"command": ["env", "DB_PASSWORD=abc defghijk", "--token=x y z w q", "hello world"],
                      "short": ["DB_PASSWORD=abc"], "prose": ["password is good"]})
    assert out == {"command": ["env", "DB_PASSWORD=[REDACTED]", "--token=[REDACTED]", "hello world"],
                   "short": ["DB_PASSWORD=abc"], "prose": ["password is good"]}


def test_redact_shlex_join_round_trip() -> None:
    for value in ("abc defghijk", "it's a secret", 'q "w" e r', "a;b,c d|e"):
        joined = shlex.join(["env", f"DB_PASSWORD={value}", "make"])
        out = redact(joined)
        assert out.startswith("env ") and out.endswith(" make"), out
        for word in value.replace('"', " ").replace("'", " ").replace(";", " ").replace(",", " ").split():
            if len(word) > 1:
                assert word not in out.replace("DB_PASSWORD", "").replace("env", "").replace("make", ""), out


# --------------------------- 2: structured completion without an exit code beats text refusal


def _completed(cid: str, status: str = "completed") -> dict:
    return x_item({"type": "CommandExecution", "id": cid, "status": status, "command": ["rm", "x"],
                   "aggregated_output": "rejected by user"})


@pytest.mark.parametrize("order", ["output-first", "event-first"])
def test_completed_event_without_exit_code_beats_text_refusal(tmp_path: Path, order: str) -> None:
    call, out, ev = _fn_call("c1", "shell", {"command": ["rm", "x"]}), _fn_out("c1", "rejected by user"), _completed("c1")
    log = _codex(tmp_path, [call, out, ev] if order == "output-first" else [call, ev, out])
    s = parse_codex(log)
    assert rejections(s) == [] and failures(s) == []
    heads = _headers(render_transcript(log, "codex"))
    assert heads[-1].endswith(": OK") and not any("REJECTED" in h for h in heads)


def test_failed_event_without_exit_code_is_failed_in_both(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": ["rm", "x"]}), _fn_out("c1", "rejected by user"),
                            _completed("c1", "failed")])
    s = parse_codex(log)
    assert len(failures(s)) == 1 and rejections(s) == []
    assert "FAILED" in _headers(render_transcript(log, "codex"))[-1]


def test_in_progress_event_does_not_override_text_refusal(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": ["rm", "x"]}), _completed("c1", "in_progress"),
                            _fn_out("c1", "rejected by user")])
    s = parse_codex(log)
    assert len(rejections(s)) == 1
    assert "REJECTED/DENIED" in _headers(render_transcript(log, "codex"))[-1]


# ------------------------------ 3: "Exit code: N" printed by a completed script is not a status


@pytest.mark.parametrize("texts", [
    ("Script completed\nOutput:\nExit code: 1",),
    ("Script completed\nWall time 0.1 seconds\nOutput:\n", "build log...\nExit code: 1\n"),
    ("Script running with cell ID 7\nOutput:\nProcess exited with code 2",),
])
def test_completed_script_printing_exit_code_is_not_failed(tmp_path: Path, texts: tuple[str, ...]) -> None:
    log = _codex(tmp_path, [x_exec_call("e1", "await shell('cat log')"), x_exec_output("e1", *texts)])
    assert failures(parse_codex(log)) == []
    tx = render_transcript(log, "codex")
    assert "FAILED" not in "\n".join(_headers(tx))


@pytest.mark.parametrize("texts", [
    ("Script failed\nOutput:\nExit code: 1",),
    ("Script failed\nOutput:\nExit code: 0",),
    ("Script failed", "Exit code: 2"),  # no Output: line, the code is in the wrapper header
])
def test_failed_script_still_failed(tmp_path: Path, texts: tuple[str, ...]) -> None:
    log = _codex(tmp_path, [x_exec_call("e1", "await shell('make')"), x_exec_output("e1", *texts)])
    assert len(failures(parse_codex(log))) == 1
    assert "FAILED" in _headers(render_transcript(log, "codex"))[-1]


def test_shell_wrapper_exit_code_still_sniffed(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": ["make"]}),
                            _fn_out("c1", "Exit code: 2\nWall time: 1 seconds\nOutput:\nerror")])
    assert len(failures(parse_codex(log))) == 1
    assert "FAILED (exit 2)" in _headers(render_transcript(log, "codex"))[-1]


# --------------------- 4: a FileChange event is its apply_patch call's result (no NO RESULT)


def _file_change(cid: str, status: str, path: str = "x.py") -> dict:
    return x_item({"type": "FileChange", "id": cid, "status": status, "changes": {path: {"type": "add"}}})


def test_matching_completed_file_change_is_the_result(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_patch_call("p1"), _file_change("p1", "completed")])
    s = parse_codex(log)
    ch = file_changes(s, Path("/w"))
    assert ch.confirmed == ["x.py"] and ch.unconfirmed == [] and failures(s) == []
    tx = render_transcript(log, "codex")
    heads = _headers(tx)
    assert NO_RESULT not in "\n".join(heads)
    assert any("File change in [1]: OK" in h for h in heads) and heads[-1].endswith("Tool result for [1]: OK")


def test_matching_failed_file_change_fails_in_both(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_patch_call("p1"), _file_change("p1", "failed")])
    s = parse_codex(log)
    assert len(failures(s)) == 1 and file_changes(s, Path("/w")).failed == ["x.py"]
    heads = _headers(render_transcript(log, "codex"))
    assert NO_RESULT not in "\n".join(heads) and "FAILED" in heads[-1]


def test_file_change_beats_text_refusal_of_the_same_patch(tmp_path: Path) -> None:
    out = x_line("response_item", {"type": "custom_tool_call_output", "call_id": "p1", "output": "patch rejected by user"})
    log = _codex(tmp_path, [_patch_call("p1"), out, _file_change("p1", "completed")])
    s = parse_codex(log)
    assert rejections(s) == [] and file_changes(s, Path("/w")).confirmed == ["x.py"]
    assert _headers(render_transcript(log, "codex"))[-1].endswith(": OK")


def test_nested_completed_file_change_is_a_confirmed_edit(tmp_path: Path) -> None:
    # Real Codex 0.1xx shape: apply_patch called from a code-mode exec script; the FileChange
    # has its own id. The edit used to be missing from HANDOFF.md.
    log = _codex(tmp_path, [x_exec_call("e1", "await tools.apply_patch('...')"),
                            _file_change("exec-1", "completed", "/w/add.go"),
                            x_command("exec-2", "go test ./...", "/w"),
                            x_exec_output("e1", "Script completed\nWall time 0.2 seconds\nOutput:\n", "ok")])
    s = parse_codex(log)
    assert file_changes(s, Path("/w")).confirmed == ["add.go"] and failures(s) == []
    heads = _headers(render_transcript(log, "codex"))
    assert NO_RESULT not in "\n".join(heads)


def test_refused_file_change_still_rejected(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_patch_call("p1"), _file_change("p1", "declined")])
    s = parse_codex(log)
    assert len(rejections(s)) == 1 and file_changes(s, Path("/w")).rejected == ["x.py"]
    assert "REJECTED/DENIED" in _headers(render_transcript(log, "codex"))[-1]

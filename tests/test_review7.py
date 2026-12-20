"""Regression tests for the seventh review of 0.3.0 (codex-findings-7.md)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from conftest import (CLAUDE_SID, c_assistant, c_result, c_user, tool_use, write_jsonl, x_command, x_exec_call,
                      x_exec_output, x_item, x_line)

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.redact import MASK, redact, redact_argv, redact_obj
from handoff.report import failures, render
from handoff.transcript import render_transcript

META = x_line("session_meta", {"id": "s", "cwd": "/w"})
SECRET = "defghijk"

# ------------------------- release blocker: credentials inside shell scripts (shell-word pass)

# Shell scripts as Codex stores them ([bash, -lc, SCRIPT]) and as Claude Bash commands are.
LEAKY_SCRIPTS = [
    """env 'DB_PASSWORD=abc'"'"' defghijk' make""",  # reproducer 1: apostrophe via '"'"'
    "env DB_PASSWORD=abc,defghijk make",  # reproducer 2: comma
    "env 'DB_PASSWORD=abc'\\'' defghijk' make",  # apostrophe via '\''
    """env 'DB_PASSWORD=abc'"'"', defghijk' make""",  # apostrophe + comma
    "env DB_PASSWORD='abc;defghijk' make",  # quoted semicolon
    'env "DB_PASSWORD=abc; defghijk" make',  # semicolon + space in double quotes
    "env DB_PASSWORD=abc\\;defghijk make",  # escaped semicolon
    "export API_TOKEN=abc,defghijk && make",
    "cd /w; DB_PASSWORD=abc,defghijk make | tee log",
    "x=$(env DB_PASSWORD=abc,defghijk make)",
    "mysql --password 'abc defghijk' -h db && make",  # value after a credential flag
    "make --api-key=abc,defghijk",
    "bash -lc 'env DB_PASSWORD=abc,defghijk make'",  # nested shell script
    """bash -lc 'env '"'"'DB_PASSWORD=abc'"'"'"'"'"'"'"'"' defghijk'"'"' make'""",
    'bash -lc "env DB_PASSWORD=abc,defghijk make"',
    "echo start\nenv DB_PASSWORD=abc,defghijk make\necho done",  # multi-line script
    "cat <<EOF > .env\nDB_PASSWORD=abc,defghijk\nEOF\nmake",  # heredoc body
]


def _codex(tmp_path: Path, entries: list) -> Path:
    return write_jsonl(tmp_path / "rollout-r.jsonl", [META] + entries)


def _fn_call(cid: str, name: str, args: dict | str) -> dict:
    return x_line("response_item", {"type": "function_call", "call_id": cid, "name": name,
                                    "arguments": args if isinstance(args, str) else json.dumps(args)})


def _fn_out(cid: str, output) -> dict:
    return x_line("response_item", {"type": "function_call_output", "call_id": cid, "output": output})


def _codex_both(log: Path, redact_: bool = True) -> tuple[str, str]:
    return render(parse_codex(log), None, redact=redact_), render_transcript(log, "codex", redact=redact_)


def _claude_log(tmp_path: Path, command: str, output: str = "boom") -> Path:
    cwd = "/w"
    return write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user(cwd, "build it"),
        c_assistant(cwd, tool_use("b1", "Bash", command=command)),
        c_result(cwd, "b1", output, is_error=True),  # failing: the command is listed in HANDOFF.md
    ])


def _claude_both(log: Path, redact_: bool = True) -> tuple[str, str]:
    return render(parse_claude(log), None, redact=redact_), render_transcript(log, "claude", redact=redact_)


def _masked(text: str, script: str = "") -> None:
    assert SECRET not in text
    if SECRET in script.split("\n", 1)[0] or "## Transcript" in text:
        # HANDOFF.md lists a multi-line command by its first line only
        assert MASK in text and "make" in text  # the rest of the command is kept


@pytest.mark.parametrize("script", LEAKY_SCRIPTS)
def test_codex_command_execution_script_masked_in_both_files(tmp_path: Path, script: str) -> None:
    log = _codex(tmp_path, [x_command("exec-1", script, "/w", exit_code=1, output="boom")])
    assert len(failures(parse_codex(log))) == 1
    for text in _codex_both(log):
        _masked(text, script)


@pytest.mark.parametrize("script", LEAKY_SCRIPTS)
def test_codex_function_call_bash_lc_masked_in_both_files(tmp_path: Path, script: str) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": ["bash", "-lc", script]}),
                            _fn_out("c1", json.dumps({"output": "boom", "metadata": {"exit_code": 1}}))])
    for text in _codex_both(log):
        _masked(text, script)


@pytest.mark.parametrize("script", LEAKY_SCRIPTS[:4])
def test_codex_raw_json_arguments_with_command_string(tmp_path: Path, script: str) -> None:
    # arguments exactly as Codex writes them: a JSON string with a string "cmd"/"command" field
    for key, name in (("cmd", "exec_command"), ("command", "shell")):
        raw = json.dumps({key: script, "workdir": "/w"}, separators=(",", ":"))
        log = _codex(tmp_path, [_fn_call("c1", name, raw), _fn_out("c1", "Process exited with code 1\nboom")])
        for text in _codex_both(log):
            _masked(text)


@pytest.mark.parametrize("script", LEAKY_SCRIPTS)
def test_claude_bash_command_masked_in_both_files(tmp_path: Path, script: str) -> None:
    log = _claude_log(tmp_path, script)
    for text in _claude_both(log):
        _masked(text, script)


@pytest.mark.parametrize("script", LEAKY_SCRIPTS[:6])
def test_claude_bash_lc_wrapper_masked_in_both_files(tmp_path: Path, script: str) -> None:
    log = _claude_log(tmp_path, f"bash -lc {shlex.quote(script)}")
    for text in _claude_both(log):
        _masked(text, script)


@pytest.mark.parametrize("script", LEAKY_SCRIPTS[:6])
def test_command_echoed_in_output_masked(tmp_path: Path, script: str) -> None:
    echoed = f"+ {script}\nmake: *** [all] Error 1"
    claude = _claude_log(tmp_path, "make -x", output=echoed)
    codex = _codex(tmp_path, [x_command("exec-1", "make -x", "/w", exit_code=1, output=echoed)])
    for text in _claude_both(claude) + _codex_both(codex):
        assert SECRET not in text and MASK in text


@pytest.mark.parametrize("script", LEAKY_SCRIPTS)
def test_without_redact_scripts_are_unchanged(tmp_path: Path, script: str) -> None:
    claude = _claude_log(tmp_path, script)
    codex = _codex(tmp_path, [x_command("exec-1", script, "/w", exit_code=1, output="boom")])
    for log, both in ((claude, _claude_both), (codex, _codex_both)):
        summary, transcript = both(log, False)
        assert script in transcript and MASK not in transcript
        assert MASK not in summary
        if SECRET in script.split("\n", 1)[0]:
            assert SECRET in summary


@pytest.mark.parametrize("text, expected", [
    ("""env 'DB_PASSWORD=abc'"'"' defghijk' make""", "env 'DB_PASSWORD=[REDACTED]' make"),
    ("env 'DB_PASSWORD=abc'\\'' defghijk' make", "env 'DB_PASSWORD=[REDACTED]' make"),
    ("env DB_PASSWORD=abc,defghijk make", "env DB_PASSWORD=[REDACTED] make"),
    ("env DB_PASSWORD='abc;defghijk' make", "env DB_PASSWORD='[REDACTED]' make"),
    ("export API_TOKEN=abc,defghijk && make; echo ok", "export API_TOKEN=[REDACTED] && make; echo ok"),
    ("x=$(env DB_PASSWORD=abc,defghijk make)", "x=$(env DB_PASSWORD=[REDACTED] make)"),
    ("mysql --password 'abc defghijk' -h db", "mysql --password '[REDACTED]' -h db"),
    ("mysql --password hunter2xyz -h db", "mysql --password [REDACTED] -h db"),
    ('bash -lc "env DB_PASSWORD=abc,defghijk make"', 'bash -lc "env DB_PASSWORD=[REDACTED] make"'),
    ("don't set DB_PASSWORD=abc,defghijk please", "don't set DB_PASSWORD=[REDACTED] please"),
    ('["env", "DB_PASSWORD=abc\' defghijk", "make"],', '["env", "DB_PASSWORD=[REDACTED]", "make"],'),
    ("echo a\nenv DB_PASSWORD=abc,defghijk make\necho b", "echo a\nenv DB_PASSWORD=[REDACTED] make\necho b"),
    # code and JSON seen in real logs: a value stops at its closing quote / list punctuation
    ("for t in ['API_KEY=abcdefgh','password=short']:", "for t in ['API_KEY=[REDACTED]','password=short']:"),
    ("""('{"cmd": "DB_PASSWORD=abcdefgh"}', 'x'),""", """('{"cmd": "DB_PASSWORD=[REDACTED]"}', 'x'),"""),
    ("for t in ['export ANTHROPIC_API_KEY=abcdefghij', 'curl x']:",
     "for t in ['export ANTHROPIC_API_KEY=[REDACTED]', 'curl x']:"),
    ("""nested={"args": ['token=abcdefgh', {"k": "secret='abc def'"}]})),""",
     """nested={"args": ['token=[REDACTED]', {"k": "secret='[REDACTED]'"}]})),"""),
    ("f(password=abcdefgh, user=u)", "f(password=[REDACTED], user=u)"),
    ("""text(f"Set OPENAI_API_KEY={KEYS['openai']} then retry")""", 'text(f"Set OPENAI_API_KEY=[REDACTED] then retry")'),
    ("""x = redact('{"d": "password=\\\\"sensitiveValue\\\\" x"}')""",
     """x = redact('{"d": "password=[REDACTED]"\\\\" x"}')"""),  # as before this round
])
def test_redact_shell_words(text: str, expected: str) -> None:
    assert redact(text) == expected
    assert redact(expected) == expected  # idempotent: redaction runs more than once


@pytest.mark.parametrize("text", [
    "Use the `--password VALUE` flag (--api-key VALUE, -token VALUE).",  # placeholders: short
    "the --password is read from the environment",
    "the user's password is stored hashed; don't log it",
    '{"password": "abc", "user": "x"}',
    "PASSWORD=abc make",  # short value: MIN_VALUE, as before
    "env DB_PASSWORD_FILE=/run/secrets/db make",  # not a credential key
    "password = get(), token = None",
    "it's 'quoted' prose with a 'token' word",
    'grep -n "password" src/*.py | head',
    "--token-file path/to/file --no-password keep-me",
])
def test_redact_shell_pass_leaves_ordinary_text_alone(text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize("text", [
    "env 'DB_PASSWORD=abc defghijk",  # unclosed single quote
    'env "DB_PASSWORD=abc defghijk',  # unclosed double quote
    "env DB_PASSWORD=abc\\",  # trailing backslash
    "echo 'unbalanced\nenv DB_PASSWORD=abc,defghijk make",  # quote opened on an earlier line
    "a' && env DB_PASSWORD=abc,defghijk make",  # closes a quote begun on an earlier line
    "'\"'\"'\\'\\\\\"''\"",
])
def test_redact_unbalanced_quotes_do_not_crash_or_leak(text: str) -> None:
    out = redact(text)
    assert SECRET not in out
    assert redact(out) == out


def test_redact_argv_bash_lc_script_masked() -> None:
    script = """env 'DB_PASSWORD=abc'"'"' defghijk' make"""
    assert redact_argv(["bash", "-lc", script]) == ["bash", "-lc", "env 'DB_PASSWORD=[REDACTED]' make"]
    assert redact_obj({"cmd": "env DB_PASSWORD=abc,defghijk make"}) == {"cmd": "env DB_PASSWORD=[REDACTED] make"}


# --------------- minor follow-up: a pending CommandExecution is not shown as an OK result


def _cmd(cid: str, status: str | None, exit_code=None, with_code: bool = False) -> dict:
    item = {"type": "CommandExecution", "id": cid, "command": ["ls"], "cwd": "/w", "aggregated_output": "partial"}
    if status is not None:
        item["status"] = status
    if with_code:
        item["exit_code"] = exit_code
    return x_item(item)


def _headers(tx: str) -> list[str]:
    return [line for line in tx.split("## Transcript", 1)[1].splitlines() if line.startswith("### ")]


@pytest.mark.parametrize("status", ["pending", "in_progress"])
@pytest.mark.parametrize("with_code", [False, True])
def test_pending_command_execution_has_no_ok_result(tmp_path: Path, status: str, with_code: bool) -> None:
    log = _codex(tmp_path, [_cmd("exec-1", status, None, with_code)])
    s = parse_codex(log)
    assert [c.id in s.results for c in s.calls] == [False]  # the summary records no result
    tx = render_transcript(log, "codex")
    heads = _headers(tx)
    assert not any(": OK" in h for h in heads)
    assert "NO RESULT RECORDED" in heads[0] and "not confirmed" in heads[0]
    assert "partial" in tx  # the event's output is still shown
    assert "without a completion (no result recorded): 1" in tx


def test_pending_command_of_a_shell_call_records_no_result(tmp_path: Path) -> None:
    log = _codex(tmp_path, [_fn_call("c1", "shell", {"command": ["ls"]}), _cmd("c1", "pending")])
    s = parse_codex(log)
    assert s.calls and not any(c.id in s.results for c in s.calls)
    heads = _headers(render_transcript(log, "codex"))
    assert not any(": OK" in h for h in heads)
    assert heads[-1].endswith("Tool result for [1]: NO RESULT RECORDED (session stopped here?)")


def test_pending_nested_command_is_not_ok(tmp_path: Path) -> None:
    log = _codex(tmp_path, [x_exec_call("e1", "await shell('ls')"), _cmd("exec-2", "pending"),
                            x_exec_output("e1", "Script completed\nOutput:\n", "done")])
    heads = _headers(render_transcript(log, "codex"))
    assert "Nested command in [1]: NO RESULT RECORDED" in heads[1]
    assert heads[-1].endswith("Tool result for [1]: OK")  # the script itself finished


@pytest.mark.parametrize("status", ["completed", None])
def test_completed_command_execution_still_ok(tmp_path: Path, status: str | None) -> None:
    log = _codex(tmp_path, [_cmd("exec-1", status, 0, True)])
    s = parse_codex(log)
    assert [c.id in s.results for c in s.calls] == [True]
    assert _headers(render_transcript(log, "codex"))[0].endswith(": OK")

"""Regression tests for fix round 10 of 0.3.0: --redact and backslash-escaped shell quotes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import CLAUDE_SID, c_assistant, c_result, c_user, tool_use, write_jsonl, x_command, x_line

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.redact import MASK, redact, redact_obj
from handoff.report import render
from handoff.transcript import render_transcript

META = x_line("session_meta", {"id": "s", "cwd": "/w"})
SECRET = "defghijk"

# A command shown in Python repr / escaped form, as seen in a real Codex log (test output):
# the raw text is  env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make
ESCAPED = [
    r"""env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make""",
    r"""['env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make']""",
    r"""['  - `env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make`']""",
    r"""['env \'DB_PASSWORD=abc\'"\'"\',defghijk\' make']""",
    r"""x = 'env \'API_KEY=abc defghijk\' make' + 'other\'s'""",
    json.dumps(r"""['env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make']"""),  # escaped twice (JSON)
    json.dumps(json.dumps("""env 'DB_PASSWORD=abc'"'"' defghijk' make""")),
]


def _codex(tmp_path: Path, output: str) -> Path:
    return write_jsonl(tmp_path / "rollout-r.jsonl",
                       [META, x_command("exec-1", "pytest -q", "/w", exit_code=1, output=output)])


def _claude(tmp_path: Path, output: str) -> Path:
    cwd = "/w"
    return write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user(cwd, "test it"),
        c_assistant(cwd, tool_use("b1", "Bash", command="pytest -q")),
        c_result(cwd, "b1", output, is_error=True),
    ])


def _all(tmp_path: Path, output: str, redact_: bool) -> list[str]:
    cx, cl = _codex(tmp_path, output), _claude(tmp_path, output)
    return [render(parse_codex(cx), None, redact=redact_), render_transcript(cx, "codex", redact=redact_),
            render(parse_claude(cl), None, redact=redact_), render_transcript(cl, "claude", redact=redact_)]


@pytest.mark.parametrize("line", ESCAPED)
def test_escaped_quotes_in_tool_output_masked_in_both_files(tmp_path: Path, line: str) -> None:
    output = f"FAILED test_x\n{line}\nmake: *** Error 1"
    for text in _all(tmp_path, output, True):
        assert SECRET not in text and MASK in text
        assert "make" in text


@pytest.mark.parametrize("line", ESCAPED)
def test_escaped_quotes_unchanged_without_redact(tmp_path: Path, line: str) -> None:
    output = f"FAILED test_x\n{line}\nmake: *** Error 1"
    summary, transcript, c_summary, c_transcript = _all(tmp_path, output, False)
    for text in (summary, transcript, c_summary, c_transcript):
        assert MASK not in text
    assert line in transcript and line in c_transcript


@pytest.mark.parametrize("text, expected", [
    (r"""env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make""", r"""env \'DB_PASSWORD=[REDACTED]\' make"""),
    (r"""['env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make']""", r"""['env \'DB_PASSWORD=[REDACTED]\' make']"""),
    (r"""['  - `env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make`']""",
     r"""['  - `env \'DB_PASSWORD=[REDACTED]\' make`']"""),
    # the closing quote and the rest are no longer swallowed
    (r"""['env \'DB_PASSWORD=abc\'"\'"\',defghijk\' make']""", r"""['env \'DB_PASSWORD=[REDACTED]\' make']"""),
    (r"""x = 'env \'API_KEY=abc defghijk\' make' + 'other\'s'""",
     r"""x = 'env \'API_KEY=[REDACTED]\' make' + 'other\'s'"""),
    # JSON-escaped text still works
    (r"""{"cmd": "env DB_PASSWORD=\"abc defghijk\" make"}""", r"""{"cmd": "env DB_PASSWORD=\"[REDACTED]\" make"}"""),
    (r"""payload = "{\"password\":\"abcdefghijk\", \"x\": 1}\"""",
     r"""payload = "{\"password\":\"[REDACTED]\", \"x\": 1}\""""),
    (r"""echo password=\"abc defghijk\" next""", r"""echo password=\"[REDACTED]\" next"""),
    # a quote that is content of a double-quoted string is read in step (no leak)
    ("""    "env 'DB_PASSWORD=abc'\\\\'' defghijk' make",  # apostrophe via '\\''""",
     """    "env 'DB_PASSWORD=[REDACTED]' make",  # apostrophe via '\\''"""),
    # an apostrophe earlier in prose no longer makes the value swallow the rest of the line
    ("""# hide a value's extent: env 'DB_PASSWORD=abc'"'"' defghijk' make is one word""",
     """# hide a value's extent: env 'DB_PASSWORD=[REDACTED]' make is one word"""),
    ("the user's 'password=abcdefgh' isn't shown", "the user's 'password=[REDACTED]' isn't shown"),
    # an unquoted value whose apostrophe opens a quote never closed: the tail is masked too
    ("DB_PASSWORD=abc' defghijk", "DB_PASSWORD=[REDACTED]"),
    ("An item like `DB_PASSWORD=abc' defghijk` keeps the key", "An item like `DB_PASSWORD=[REDACTED]` keeps the key"),
])
def test_redact_escaped_and_desynced_quotes(text: str, expected: str) -> None:
    assert redact(text) == expected
    assert redact(expected) == expected


@pytest.mark.parametrize("text", [
    r"print('it\'s fine: token=abc def')",  # short value
    r'grep -n \"password\" src/*.py',
    r"echo \'hello\' && grep token= file",
    r"""don't use \"password\" in it's place""",
    r"""'can\'t' and "a \"token\" word" """,
])
def test_redact_escaped_quotes_leave_ordinary_text_alone(text: str) -> None:
    assert redact(text) == text


def test_redact_json_building_code_left_to_text_patterns_as_before() -> None:
    # round 9 deliberately leaves password=\\"x\\" (code that builds JSON) to the text patterns
    text = """x = redact('{"d": "password=\\\\"sensitiveValue\\\\" x"}')"""
    assert redact(text) == """x = redact('{"d": "password=[REDACTED]"\\\\" x"}')"""


def test_redact_obj_escaped_command_string() -> None:
    out = redact_obj({"output": r"""['env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make']"""})
    assert out == {"output": r"""['env \'DB_PASSWORD=[REDACTED]\' make']"""}

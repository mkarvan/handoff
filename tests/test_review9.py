"""Regression tests for fix rounds 11 and 12 of 0.3.0: --redact leaks in config/diff lines (values with
"," or ";") and in credential values on the line after a backslash continuation."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from conftest import CLAUDE_SID, c_assistant, c_result, c_user, tool_use, write_jsonl, x_command, x_line

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.redact import MASK, redact, redact_argv, redact_obj
from handoff.report import render
from handoff.transcript import render_transcript

META = x_line("session_meta", {"id": "s", "cwd": "/w"})
SECRET = "Lemon7!xQ"

CONFIG_LINES = [
    "+DB_PASSWORD=R9v,Lemon7!xQ",
    "DB_PASSWORD=R9v;Lemon7!xQ",
    "+DB_PASSWORD=R9v;Lemon7!xQ",
    "-DB_PASSWORD=R9v;Lemon7!xQ",
    "export DB_PASSWORD=R9v;Lemon7!xQ",
    "+  db_password: R9v;Lemon7!xQ",
]
CONTINUED = [
    "docker login --username demo --password \\\n  R9vLemon7!xQ db",
    "docker login --username demo --password \\   \n  R9vLemon7!xQ db",  # blanks after the backslash
    "docker login --username demo --password \\\r\n  R9vLemon7!xQ db",  # CRLF
    "export DB_PASSWORD=\\\n  R9vLemon7!xQ",
]


def _codex(tmp_path: Path, script: str, output: str) -> Path:
    return write_jsonl(tmp_path / "rollout-r.jsonl",
                       [META, x_command("exec-1", script, "/w", exit_code=1, output=output)])


def _claude(tmp_path: Path, script: str, output: str) -> Path:
    cwd = "/w"
    return write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user(cwd, "deploy it"),
        c_assistant(cwd, tool_use("b1", "Bash", command=script)),
        c_result(cwd, "b1", output, is_error=True),
    ])


def _all(tmp_path: Path, script: str, output: str, redact_: bool) -> list[str]:
    cx, cl = _codex(tmp_path, script, output), _claude(tmp_path, script, output)
    return [render(parse_codex(cx), None, redact=redact_), render_transcript(cx, "codex", redact=redact_),
            render(parse_claude(cl), None, redact=redact_), render_transcript(cl, "claude", redact=redact_)]


# ------------------------------------------------------------------ blocker 1: config / diff lines


@pytest.mark.parametrize("line", CONFIG_LINES)
def test_config_line_masked_in_both_files(tmp_path: Path, line: str) -> None:
    output = f"diff --git a/.env b/.env\n@@ -1 +1 @@\n{line}\nmake: *** Error 1"
    for text in _all(tmp_path, "git diff .env; false", output, True):
        assert SECRET not in text and "R9v" not in text and MASK in text
        assert "make: *** Error 1" in text


@pytest.mark.parametrize("line", CONFIG_LINES)
def test_config_line_unchanged_without_redact(tmp_path: Path, line: str) -> None:
    output = f"diff --git a/.env b/.env\n{line}\nmake: *** Error 1"
    texts = _all(tmp_path, "git diff .env; false", output, False)
    for text in texts:
        assert MASK not in text
    assert line in texts[1] and line in texts[3]


def test_config_line_in_written_file_masked(tmp_path: Path) -> None:
    cwd = "/w"
    path = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user(cwd, "add env"),
        c_assistant(cwd, tool_use("w1", "Write", file_path="/w/.env", content="DB_USER=app\nDB_PASSWORD=R9v;Lemon7!xQ\n")),
        c_result(cwd, "w1", "File created"),
    ])
    out = render_transcript(path, "claude", redact=True)
    assert SECRET not in out and "DB_PASSWORD=" + MASK in out and "DB_USER=app" in out


@pytest.mark.parametrize("text, expected", [
    ("+DB_PASSWORD=R9v,Lemon7!xQ", "+DB_PASSWORD=" + MASK),
    ("DB_PASSWORD=R9v;Lemon7!xQ", "DB_PASSWORD=" + MASK),
    ("+DB_PASSWORD=R9v;Lemon7!xQ", "+DB_PASSWORD=" + MASK),
    ("export DB_PASSWORD=R9v;Lemon7!xQ", "export DB_PASSWORD=" + MASK),
    ("  password: R9v;Lemon7!xQ", "  password: " + MASK),
    ("password = R9v;Lemon7!xQ", "password = " + MASK),
    ("DB_PASSWORD=R9v;Lemon7!xQ # prod", "DB_PASSWORD=" + MASK + " # prod"),
    ("DB_PASSWORD=R9v;Lemon7!xQ\r", "DB_PASSWORD=" + MASK + "\r"),
    ("A=1\nDB_PASSWORD=R9v;Lemon7!xQ\nB=2", "A=1\nDB_PASSWORD=" + MASK + "\nB=2"),
    # lines inside serialized text, delimited by a literal \n
    ("A=1\\n+API_TOKEN=a,b;cdefg\\nB=2", "A=1\\n+API_TOKEN=" + MASK + "\\nB=2"),
    # already masked by the previous rule set: unchanged
    ("DB_PASSWORD=R9v,Lemon7!xQ", "DB_PASSWORD=" + MASK),
    ('+password = "R9v;Lemon7 xQ"', '+password = "' + MASK + '"'),
    # a diff-marked assignment inside a line (a diff or a list shown inline)
    ("+API_KEY=abc,defghijk => +API_KEY=abc,defghijk", "+API_KEY=" + MASK + " => +API_KEY=" + MASK),
    ("for s in ['+DB_PASSWORD=abc,defghijk','x']:", "for s in ['+DB_PASSWORD=" + MASK + "','x']:"),
    ('x = "+DB_PASSWORD=abc,defghijk"', 'x = "+DB_PASSWORD=' + MASK + '"'),
    # shell context: ";" with a blank after it ends the command
    ("DB_PASSWORD=secret123; make test", "DB_PASSWORD=" + MASK + "; make test"),
    ("DB_PASSWORD=secret123 && make test", "DB_PASSWORD=" + MASK + " && make test"),
    ("env DB_PASSWORD=secret123;make test", "env DB_PASSWORD=" + MASK + ";make test"),
])
def test_redact_config_lines(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "password: see the docs; it is required",
    "  token: true",
    "The token=abc;",
    "DB_PASSWORD=",
    "token_count=12345;",  # not a credential key
    "+tokens: 12;34",
    "DB_HOST=db.example.com;port=5432",
    "c++ -O2 +5 x=+token",
    "'+password=ab'",
])
def test_redact_config_rule_leaves_ordinary_text_alone(text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize("text, expected", [
    # list / prose text keeps the existing (unchanged) behaviour
    ("password=optional, token=abcdefgh", "password=" + MASK + ", token=" + MASK),
    ("password: required, min 8 chars", "password: " + MASK + ", min 8 chars"),
])
def test_redact_list_text_unchanged_from_previous_rules(text: str, expected: str) -> None:
    assert redact(text) == expected


# ------------------------------------------------------------------ blocker 2: continuations


@pytest.mark.parametrize("script", CONTINUED)
def test_continued_flag_value_masked_in_both_files(tmp_path: Path, script: str) -> None:
    output = f"+ {script}\nError: login failed"
    for text in _all(tmp_path, script, output, True):
        assert "R9vLemon7" not in text and MASK in text
        assert "Error: login failed" in text


@pytest.mark.parametrize("script", CONTINUED)
def test_continued_flag_value_unchanged_without_redact(tmp_path: Path, script: str) -> None:
    output = f"+ {script}\nError: login failed"
    texts = _all(tmp_path, script, output, False)
    for text in texts:
        assert MASK not in text
        assert "R9vLemon7!xQ" in text


@pytest.mark.parametrize("text, expected", [
    ("docker login --username demo --password \\\n  R9vLemon7!xQ db",
     "docker login --username demo --password \\\n  " + MASK + " db"),
    ("x --token \\  \n  abcdefghij", "x --token \\  \n  " + MASK),
    ("x --password \\\r\n  R9vLemon7!xQ db", "x --password \\\r\n  " + MASK + " db"),
    ("x --password \\\n  'R9v Lemon7' db", "x --password \\\n  '" + MASK + "' db"),
    ("export DB_PASSWORD=\\\n  abcdefgh make", "export DB_PASSWORD=\\\n  " + MASK + " make"),
    ("x --password \\\n\\\n  R9vLemon7!xQ", "x --password \\\n\\\n  " + MASK),
    # a continued command inside a quoted script (shlex-joined Codex argv)
    ("bash -lc 'docker login --password \\\n  R9vLemon7!xQ db'", "bash -lc 'docker login --password \\\n  " + MASK + " db'"),
    # serialized: an escaped backslash followed by an escaped newline
    (json.dumps("docker login --password \\\n  R9vLemon7!xQ db"),
     '"docker login --password \\\\\\n  ' + MASK + ' db"'),
    # shown on one line (HANDOFF.md inline code joins lines with " ⏎ ")
    ("docker login --password \\ ⏎   R9vLemon7!xQ db", "docker login --password \\ ⏎   " + MASK + " db"),
])
def test_redact_continuations(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "docker login --password \\\\\n  notavalue1 db",  # escaped backslash: no continuation
    "echo --password\n  notavalue2 x",  # no backslash: unrelated next line
    "docker login --password\\nnotavalue3",  # literal \n alone (one line)
    "make test \\\n  notavalue4",  # no credential flag
    "x --password \\\n  --other-flag notavalue7",  # the next word is an option
    "x --password \\\n | grep notavalue8",  # an operator
    "x --password \\\n\n  notavalue5",  # an empty line ends the command
    "x --password=abcdefgh \\\n  notavalue6",  # the flag already had its value
])
def test_redact_continuation_does_not_join_unrelated_lines(text: str) -> None:
    word = re.search(r"notavalue\d", text).group()
    assert word in redact(text)


def test_redact_argv_and_obj_continuations() -> None:
    assert redact_argv(["bash", "-lc", "docker login --password \\\n  R9vLemon7!xQ db"]) == \
        ["bash", "-lc", "docker login --password \\\n  " + MASK + " db"]
    assert redact_obj({"cmd": "x --password \\\r\n  R9vLemon7!xQ"}) == {"cmd": "x --password \\\r\n  " + MASK}


# ------------------------------------------------------------------ minor: linear key search


@pytest.mark.parametrize("make", [lambda n: "a" * n, lambda n: "a-" * (n // 2), lambda n: "a." * (n // 2) + "password"])
def test_redact_long_unbroken_strings_are_fast(make) -> None:
    text = make(20000)
    t = time.perf_counter()
    redact(text)
    assert time.perf_counter() - t < 1.0  # was ~2 min at 20k characters (quadratic)


# Round 12: exercise the command summary, raw tool output and both transcripts.
@pytest.mark.parametrize("case, secret", [
    (r"DB_PASSWORD=abcdef\new-strong-password", r"abcdef\new-strong-password"),
    (r"DB_PASSWORD=abcdef\rotate-password", r"abcdef\rotate-password"),
    ("+docker login --password \\\n+  R9vLemon7!xQ db", "R9vLemon7!xQ"),
    ("-docker login --password \\\n-  R9vLemon7!xQ db", "R9vLemon7!xQ"),
    (r'{"content":"A=1\n+DB_PASSWORD=R9v;Lemon7!xQ"}', "R9v;Lemon7!xQ"),
    (r"A=1\n+DB_PASSWORD=R9v;Lemon7!xQ", "R9v;Lemon7!xQ"),
    (r'{"cmd":"docker login --password \\\n  \"R9vLemon7!xQ\" db"}', "R9vLemon7!xQ"),
    (json.dumps('+docker login --password \\\n+  "R9vLemon7!xQ" db'), "R9vLemon7!xQ"),
    (json.dumps("docker login --password \\\n  \"R9v'Lemon7!xQ\" db"), "R9v'Lemon7!xQ"),
    (json.dumps(json.dumps('docker login --password \\\n  "R9vLemon7!xQ" db')), "R9vLemon7!xQ"),
    (json.dumps(json.dumps('+password = "abcdefghi"')), "abcdefghi"),
])
def test_review9_rendering(tmp_path: Path, case: str, secret: str) -> None:
    assert redact(case) == case.replace(secret, MASK)
    script = case if case.startswith(("+", "-")) else "cat output; false"
    output = case + "\nError: login failed"
    for text in _all(tmp_path, script, output, True):
        assert MASK in text and "Error: login failed" in text
        assert "abcdef" not in text and "R9v" not in text
        assert "Lemon7" not in text and "strong-password" not in text and "rotate-password" not in text
    for text in _all(tmp_path, script, output, False):
        assert secret in text and MASK not in text


def test_trailing_punctuation_does_not_count_toward_minimum() -> None:
    assert redact("token: false,") == "token: false,"

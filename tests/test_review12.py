"""Regression tests for fix round 14 of 0.3.0 (Codex review 11): YAML-style password lines with
short words or digits separated by ";" / "," (a round-13 regression), serialized indented-diff
continuations with a serialized tab after the marker or a marker glued to the value, and a final
literal \\n in a quoted assignment."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import CLAUDE_SID, c_assistant, c_result, c_user, tool_use, write_jsonl, x_command, x_line

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.redact import MASK, redact
from handoff.report import render
from handoff.transcript import render_transcript

META = x_line("session_meta", {"id": "s", "cwd": "/w"})


def _all(tmp_path: Path, script: str, output: str, redact_: bool) -> list[str]:
    """HANDOFF.md and HANDOFF-transcript.md, for a Codex and a Claude Code log."""
    cx = write_jsonl(tmp_path / "rollout-r.jsonl", [META, x_command("exec-1", script, "/w", exit_code=1, output=output)])
    cl = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user("/w", "deploy it"),
        c_assistant("/w", tool_use("b1", "Bash", command=script)),
        c_result("/w", "b1", output, is_error=True),
    ])
    return [render(parse_codex(cx), None, redact=redact_), render_transcript(cx, "codex", redact=redact_),
            render(parse_claude(cl), None, redact=redact_), render_transcript(cl, "claude", redact=redact_)]


def _check(tmp_path: Path, script: str, output: str, secret: str, pieces: list[str]) -> None:
    """Redacted: every piece of the secret is gone from all four renders. Unredacted: the
    secret is shown verbatim and nothing is masked."""
    for text in _all(tmp_path, script, output, True):
        assert MASK in text and "Error: login failed" in text
        for piece in pieces:
            assert piece not in text, (piece, text)
    for text in _all(tmp_path, script, output, False):
        assert secret in text and MASK not in text


# ------------------------------------------------------------------ 1: YAML password lines

PASSWORD_LINES = [
    ("DB_PASSWORD: apple;pie", "apple;pie"),
    ("password: apple;pie", "apple;pie"),
    ("password: short;pw", "short;pw"),
    ("password: 12345,67890", "12345,67890"),
    ("DB_PASSWORD: abcd,1234", "abcd,1234"),
    ("+  password: red;blue", "red;blue"),
    ("  db_password: red;blue", "red;blue"),
    ("-passwd: abc,def", "abc,def"),
    ("client_secret: ab;cd;e", "ab;cd;e"),
    ("secret_key: 123,456", "123,456"),
]


@pytest.mark.parametrize("line, value", PASSWORD_LINES)
def test_redact_yaml_password_short_list(line: str, value: str) -> None:
    expected = line.replace(value, MASK)
    assert redact(line) == expected
    # quoted, serialized and inside a JSON document
    assert redact(f'"{line}"') == f'"{expected}"'
    assert redact(json.dumps(f"A=1\n{line}\nB=2")) == json.dumps(f"A=1\n{expected}\nB=2")
    assert value not in redact(json.dumps({"content": f"{line}\nB=2"}))


@pytest.mark.parametrize("text, expected", [
    ('password: "apple;pie"', 'password: "' + MASK + '"'),
    ("password: 'red;blue'", "password: '" + MASK + "'"),
    ('"password": "12345,67890"', '"password": "' + MASK + '"'),
    ("{'DB_PASSWORD': 'apple;pie'}", "{'DB_PASSWORD': '" + MASK + "'}"),
    # a whole config line in a single-quoted literal (a list of test inputs in a script)
    ("for s in ['password: apple;pie','DB_PASSWORD: abcd,1234']:",
     "for s in ['password: " + MASK + "','DB_PASSWORD: " + MASK + "']:"),
    ("x = 'DB_PASSWORD=R9v;Lemon7'", "x = 'DB_PASSWORD=" + MASK + "'"),
    ("x = 'token: one,two'", "x = 'token: one,two'"),
])
def test_redact_quoted_yaml_password_short_list(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "token: one,two", "token: 1,2,3,4", "token: false,", "token: false;", '"token: one,two"',
    json.dumps("A=1\ntoken: one,two\nB=2"),
])  # (api_key: one,two is masked since round 15: only a bare "token" key keeps a short list)
def test_short_list_still_kept_for_other_keys(text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize("line, value", PASSWORD_LINES[:6])
def test_yaml_password_short_list_rendering(tmp_path: Path, line: str, value: str) -> None:
    _check(tmp_path, "cat cfg.yml; false", f"cat cfg.yml\n{line}\nError: login failed", value, [value])
    serialized = json.dumps(f"A=1\n{line}\nB=2")
    _check(tmp_path, "cat cfg.json; false", f"{serialized}\nError: login failed", value, [value])


@pytest.mark.parametrize("line, value", PASSWORD_LINES[:6])
def test_yaml_password_short_list_in_command_rendering(tmp_path: Path, line: str, value: str) -> None:
    script = f'printf "%s\\n" "{line}" > cfg.yml; false'
    _check(tmp_path, script, "Error: login failed", value, [value])


def test_short_list_kept_in_rendering(tmp_path: Path) -> None:
    for text in _all(tmp_path, "cat cfg.yml; false", "token: one,two\ntoken: 1,2,3,4\nError: login failed", True):
        assert "token: one,two" in text and "token: 1,2,3,4" in text


# ------------------------------------------------------------------ 2: serialized diff continuations

SERIALIZED_DIFF = [
    json.dumps("  +docker login --password \\\n  +\tLemon7!xQ db"),
    json.dumps("  -docker login --password \\\n  -Lemon7!xQ db"),
    json.dumps("  +docker login --password \\\n  +Lemon7!xQ db"),
    json.dumps("-docker login --password \\\n-Lemon7!xQ db"),
    json.dumps("\t-docker login --password \\\n\t-\tLemon7!xQ db"),
    json.dumps({"content": "  -docker login --password \\\n  -Lemon7!xQ db"}),
    json.dumps(json.dumps("  +docker login --password \\\n  +\tLemon7!xQ db")),
    json.dumps(json.dumps("  -docker login --password \\\n  -Lemon7!xQ db")),
    # the same text as Python source (a single-quoted literal)
    "json.dumps('  -docker login --password \\\\\\n  -Lemon7!xQ db')",
    # round-13 forms are kept
    json.dumps("  +docker login --password \\\n  +  Lemon7!xQ db"),
    json.dumps("  -docker login --password \\\n  -  Lemon7!xQ db"),
]


@pytest.mark.parametrize("text", SERIALIZED_DIFF)
def test_redact_serialized_diff_continuation(text: str) -> None:
    assert redact(text) == text.replace("Lemon7!xQ", MASK)


@pytest.mark.parametrize("text", SERIALIZED_DIFF)
def test_serialized_diff_continuation_rendering(tmp_path: Path, text: str) -> None:
    _check(tmp_path, "git diff deploy.sh; false", text + "\nError: login failed", "Lemon7!xQ", ["Lemon7"])


@pytest.mark.parametrize("text", [
    json.dumps("docker login --password \\\n-Lemon7!xQ db"),
    json.dumps("+docker login --password \\\n-Lemon7!xQ db"),
    json.dumps("docker login --password \\\n+Lemon7!xQ db"),
])
def test_serialized_marker_without_diff_still_masked(text: str) -> None:
    assert "Lemon7" not in redact(text)


@pytest.mark.parametrize("text", [
    json.dumps("  +x --password \\\n  +\t--other notavalue2"),
    json.dumps("  -x --password \\\n  --other notavalue2"),
])
def test_serialized_diff_continuation_option_not_masked(text: str) -> None:
    assert "notavalue2" in redact(text)


# ------------------------------------------------------------------ 3: final literal \n in a quoted assignment


@pytest.mark.parametrize("text, expected", [
    (r'env "DB_PASSWORD=abcdef\n" make', 'env "DB_PASSWORD=' + MASK + '" make'),
    (r'env "DB_PASSWORD=abcdef\r\n" make', 'env "DB_PASSWORD=' + MASK + '" make'),
    # a following line stays readable
    (r'x := "TOKEN=x\n"', r'x := "TOKEN=x\n"'),
    (r'"cat <<EOF\nDB_PASSWORD=abcdefgh\nEOF\nmake"', r'"cat <<EOF\nDB_PASSWORD=' + MASK + r'\nEOF\nmake"'),
    (r'"A=1\nDB_PASSWORD=abcdefgh\nB=2"', r'"A=1\nDB_PASSWORD=' + MASK + r'\nB=2"'),
    (r'"A=1\nDB_PASSWORD=abcdefgh\n"', r'"A=1\nDB_PASSWORD=' + MASK + r'\n"'),
])
def test_redact_final_literal_newline(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_final_literal_newline_rendering(tmp_path: Path) -> None:
    script = r'env "DB_PASSWORD=abcdef\n" make; false'
    for text in _all(tmp_path, script, "Error: login failed", True):
        assert 'env "DB_PASSWORD=' + MASK + '" make' in text and "abcdef" not in text
    for text in _all(tmp_path, script, "Error: login failed", False):
        assert r'"DB_PASSWORD=abcdef\n"' in text and MASK not in text


# ------------------------------------------------------------------ single-quoted config lines vs shell concatenation


@pytest.mark.parametrize("text", [
    "env 'DB_PASSWORD=abc'\"'\"' defghijk' make",
    "['env \\'DB_PASSWORD=abc\\'\"\\'\"\\' defghijk\\' make']",
    "['env \\\\'DB_PASSWORD=abc\\\\'\"\\\\'\"\\\\' defghijk\\\\' make']",
    "t=r'''# In  ['env \\\\\\\\'DB_PASSWORD=abc\\\\\\\\'\"\\\\\\\\'\"\\\\\\\\' defghijk\\\\\\\\' make']  the scanner'''",
])
def test_single_quoted_config_line_does_not_split_shell_concatenation(text: str) -> None:
    out = redact(text)
    assert "defghijk" not in out and "abc" not in out and MASK in out

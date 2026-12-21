"""Regression tests for fix round 15 of 0.3.0 (Codex review 12): serialized indented-diff
continuations whose value starts with "-", "[" or a quoted piece (a round-14 regression), YAML
credential keys with short lists or a trailing "," / ";" (a round-13 regression), and password
aliases (pwd, pass, passphrase, passcode, credentials, a quoted YAML key) as credential keys."""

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


def _kept(tmp_path: Path, output: str, keep: str) -> None:
    for redact_ in (True, False):
        for text in _all(tmp_path, "cat cfg.yml; false", output + "\nError: login failed", redact_):
            assert keep in text, (keep, text)


# ------------------------------------------------------------------ 1: serialized diff continuations

SERIALIZED = [
    # (serialized text, its value as shown in the raw log)
    (json.dumps("  +docker login --password \\\n  +-Lemon7!xQ db"), "-Lemon7!xQ"),
    (json.dumps("  +docker login --password \\\n  +[Lemon7!xQ] db"), "[Lemon7!xQ]"),
    (json.dumps('  +docker login --password \\\n  +"abc"Lemon7!xQ db'), '\\"abc\\"Lemon7!xQ'),
    # variants: "-" marker, tab indentation, single quotes, no marker, serialized twice, in JSON
    (json.dumps("  -docker login --password \\\n  --Lemon7!xQ db"), "-Lemon7!xQ"),
    (json.dumps("  -docker login --password \\\n  -[Lemon7!xQ] db"), "[Lemon7!xQ]"),
    (json.dumps("\t+docker login --password \\\n\t+-Lemon7!xQ db"), "-Lemon7!xQ"),
    (json.dumps("  +docker login --password \\\n  +'abc'Lemon7!xQ db"), "'abc'Lemon7!xQ"),
    (json.dumps('  -docker login --password \\\n  -"abc"Lemon7!xQ db'), '\\"abc\\"Lemon7!xQ'),
    (json.dumps('docker login --password \\\n  "abc"Lemon7!xQ db'), '\\"abc\\"Lemon7!xQ'),
    (json.dumps(json.dumps("  +docker login --password \\\n  +-Lemon7!xQ db")), "-Lemon7!xQ"),
    (json.dumps({"content": "x\n  +docker login --password \\\n  +-Lemon7!xQ db"}), "-Lemon7!xQ"),
]


@pytest.mark.parametrize("text, value", SERIALIZED)
def test_redact_serialized_diff_value_with_dash_bracket_or_quote(text: str, value: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and "abc" not in out and MASK in out
    assert out.endswith(' db"') or out.endswith(' db\\""') or out.endswith(' db"}')


@pytest.mark.parametrize("text", [s for s, _ in SERIALIZED[:3]])
def test_redact_serialized_diff_keeps_marker(text: str) -> None:
    assert redact(text).count("+docker login --password") == 1
    assert "\\n  +" in redact(text)


@pytest.mark.parametrize("text, value", SERIALIZED)
def test_serialized_diff_value_rendering(tmp_path: Path, text: str, value: str) -> None:
    _check(tmp_path, "git diff deploy.sh; false", text + "\nError: login failed", "Lemon7!xQ", ["Lemon7"])


@pytest.mark.parametrize("text", [
    json.dumps("docker login --password \\\n  --username demo"),
    json.dumps("  -x --password \\\n  --other notavalue2"),
    json.dumps("  +x --password \\\n  +\t--other notavalue2"),
])
def test_serialized_continuation_option_still_kept(text: str) -> None:
    out = redact(text)
    assert ("--username demo" in out) or ("notavalue2" in out)


def test_serialized_continuation_already_masked_not_doubled() -> None:
    once = redact(json.dumps("  +docker login --password \\\n  +[Lemon7!xQ] db"))
    assert redact(once) == once


# ------------------------------------------------------------------ 2: YAML credential keys

CREDENTIAL_LINES = [
    ("API_KEY: apple;pie", "apple;pie"),
    ("ACCESS_TOKEN: 12345,67890", "12345,67890"),
    ("DB_PASSWORD: abcde;", "abcde;"),
    ("password: abcde,", "abcde,"),
    ("api_key: one,two", "one,two"),
    ("auth_token: abc;def", "abc;def"),
    ("private_key: abc,def", "abc,def"),
    ("client_secret: abc;def", "abc;def"),
    ("secret_key: 1,2,3,4", "1,2,3,4"),
    ("GITHUB_TOKEN: abcd,1234", "abcd,1234"),
    ("API_KEY: abcde;", "abcde;"),
    ("+  API_KEY: apple;pie", "apple;pie"),
]


@pytest.mark.parametrize("line, value", CREDENTIAL_LINES)
def test_redact_yaml_credential_key_short_list(line: str, value: str) -> None:
    expected = line.replace(value, MASK)
    assert redact(line) == expected
    assert redact(f'"{line}"') == f'"{expected}"'
    assert redact(json.dumps(f"A=1\n{line}\nB=2")) == json.dumps(f"A=1\n{expected}\nB=2")


@pytest.mark.parametrize("line, value", CREDENTIAL_LINES[:4])
def test_yaml_credential_key_rendering(tmp_path: Path, line: str, value: str) -> None:
    piece = value.rstrip(",;")
    _check(tmp_path, "cat cfg.yml; false", f"cat cfg.yml\n{line}\nError: login failed", value, [piece])
    serialized = json.dumps(f"A=1\n{line}\nB=2")
    _check(tmp_path, "cat cfg.json; false", f"{serialized}\nError: login failed", value, [piece])


@pytest.mark.parametrize("text", [
    "token: one,two", "token: 1,2,3,4", "token: false,", "token: false;", '"token: one,two"',
    '  "token": false,', "password: none,", "DB_PASSWORD=secret123; make test",
])
def test_readable_lines_kept(text: str) -> None:
    out = redact(text)
    if "secret123" in text:
        assert out == "DB_PASSWORD=" + MASK + "; make test"
    else:
        assert out == text


def test_token_list_and_false_kept_in_rendering(tmp_path: Path) -> None:
    for keep in ("token: one,two", "token: 1,2,3,4", "token: false,"):
        _kept(tmp_path, "token: one,two\ntoken: 1,2,3,4\ntoken: false,", keep)


# ------------------------------------------------------------------ 3: password aliases

ALIAS_LINES = [
    ("pwd: apple;pie", "apple;pie"),
    ("mysql_pwd: apple;pie", "apple;pie"),
    ("pass: apple;pie", "apple;pie"),
    ("passphrase: apple;pie", "apple;pie"),
    ("passcode: apple;pie", "apple;pie"),
    ("credentials: apple;pie", "apple;pie"),
    ('"password": apple;pie', "apple;pie"),
    ("'api_key': apple;pie", "apple;pie"),
    ("DB_PASS=Lemon7;xQ", "Lemon7;xQ"),
    ("  db_pass: apple;pie", "apple;pie"),
]


@pytest.mark.parametrize("line, value", ALIAS_LINES)
def test_redact_password_alias(line: str, value: str) -> None:
    assert redact(line) == line.replace(value, MASK)


@pytest.mark.parametrize("line, value", ALIAS_LINES)
def test_password_alias_rendering(tmp_path: Path, line: str, value: str) -> None:
    _check(tmp_path, "cat cfg.yml; false", f"cat cfg.yml\n{line}\nError: login failed", value, [value])


@pytest.mark.parametrize("text, expected", [
    ("MYSQL_PWD=Lemon7xQ mysql -u root", "MYSQL_PWD=" + MASK + " mysql -u root"),
    ("gpg --batch --passphrase Lemon7xQ -d f.gpg", "gpg --batch --passphrase " + MASK + " -d f.gpg"),
    ('{"passphrase": "Lemon7xQ"}', '{"passphrase": "' + MASK + '"}'),
])
def test_redact_password_alias_in_commands(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_password_alias_command_rendering(tmp_path: Path) -> None:
    _check(tmp_path, "MYSQL_PWD=Lemon7xQ mysql -u root; false", "Error: login failed", "Lemon7xQ", ["Lemon7"])


@pytest.mark.parametrize("text", [
    "PWD=/home/box/project", "OLDPWD=/home/box/old", "passport: AB1234567", "passenger_name: Johnson",
    "bypass: enabled-always", "compass=northwest", "pass_through: enabled", "gpg --passphrase-file /tmp/pp.txt",
    "--- PASS: TestLogin (0.00s)", "PASS: test-suite.sh", "First pass: removed duplicates",
    "$ pwd\n/home/box/project", "cd $PWD && make", "surpass: everything",
])
def test_ordinary_words_not_masked(text: str) -> None:
    assert redact(text) == text


def test_ordinary_words_kept_in_rendering(tmp_path: Path) -> None:
    lines = "PWD=/home/box/project\npassport: AB1234567\n--- PASS: TestLogin (0.00s)\nPASS: test-suite.sh"
    _kept(tmp_path, lines, "PASS: TestLogin")
    _kept(tmp_path, lines, "PWD=/home/box/project")
    _kept(tmp_path, lines, "passport: AB1234567")


@pytest.mark.parametrize("text", [
    # a line starting with an arrow ("->") is no diff line: the long option is kept
    "    -> 'run --password \\\\\\n  --other-flag x'",
    # a quoted piece starting with a blank (Python code) is not glued to what follows it
    "for t in ['--password \\\\\\\\\\\\n  ' + '\\\\'*20000, 'x']:",
    "'  pw => --password \\\\\\n  ' [-'longword'-]",
])
def test_serialized_continuation_code_not_overmasked(text: str) -> None:
    assert redact(text) == text

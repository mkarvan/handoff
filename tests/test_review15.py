"""Regression tests for fix round 17 of 0.3.0 (Codex review 14): serialized diff continuations
where the serialized shell-word scanner stopped early (a JSON unicode escape, a quoted piece
after "[REDACTED]", an escaped space, a glued quoted piece with blanks), spaced assignments
ending in a literal and a separator ("DB_PASSWORD = false,"), and the older gaps listed for
0.3.0 (bare "pass:" with a quoted value, "PASS: apple;pie", signing/session keys, a YAML value
going on after a blank, serialized continuations with a blank after the diff marker, short
literals with a separator, a quoted key inside a quoted string)."""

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
J = json.dumps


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


def _check(tmp_path: Path, output: str, secret: str, pieces: list[str]) -> None:
    """Redacted: every piece of the secret is gone from all four renders. Unredacted: the
    secret is shown verbatim."""
    for text in _all(tmp_path, "git diff deploy.sh; false", output + "\nError: login failed", True):
        assert MASK in text and "Error: login failed" in text
        for piece in pieces:
            assert piece not in text, (piece, text)
    for text in _all(tmp_path, "git diff deploy.sh; false", output + "\nError: login failed", False):
        assert secret in text


def _kept(tmp_path: Path, output: str, keep: str) -> None:
    for redact_ in (True, False):
        for text in _all(tmp_path, "cat cfg.yml; false", output + "\nError: login failed", redact_):
            assert keep in text, (keep, text)


# ------------------------------------------------------------------ A1: serialized continuation words

VALUES = {
    "unicode": MASK + "éLemon7!xQ db",  # [REDACTED] then a JSON unicode escape
    "qcolon": MASK + '":Lemon7!xQ" db',  # [REDACTED] then a quoted piece starting with ":"
    "escaped-space": "prefix\\ Lemon7!xQ db",
    "glued-quote": 'prefix"foo Lemon7!xQ" db',  # a glued quoted piece with a blank inside
}


def _shapes(value: str) -> list[str]:
    out = []
    for mk in "+-":
        out += [
            J(f"{mk}docker login --password \\\n{mk}{value}"),
            J(f"  {mk}docker login --password \\\n  {mk}{value}"),
            J(f"\t{mk}docker login --password \\\n\t{mk}{value}"),
            J(J(f"{mk}docker login --password \\\n{mk}{value}")),
            J({"content": f"x\n{mk}docker login --password \\\n{mk}{value}"}),
        ]
    return out + [J(f"docker login --password \\\n  {value}"), J(J(f"docker login --password \\\n  {value}"))]


SERIALIZED = [(name, text) for name, value in VALUES.items() for text in _shapes(value)]


@pytest.mark.parametrize("name, text", SERIALIZED)
def test_redact_serialized_continuation_whole_word(name: str, text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and "foo" not in out and "prefix" not in out and MASK in out
    assert out.endswith((' db"', ' db\\""', ' db"}'))
    assert redact(out) == out


@pytest.mark.parametrize("name, text", [s for s in SERIALIZED if s[1].startswith('"+')] + SERIALIZED[1::4])
def test_serialized_continuation_whole_word_rendering(tmp_path: Path, name: str, text: str) -> None:
    _check(tmp_path, text, "Lemon7!xQ", ["Lemon7"])


# ------------------------------------------------------------------ B: serialized, blank after the marker

BLANK_AFTER_MARKER = [
    J("  +docker login --password \\\n  + -Lemon7!xQ db"),
    J("  +docker login --password \\\n  + [Lemon7!xQ] db"),
    J('  +docker login --password \\\n  +"abc "Lemon7!xQ db'),
    J("  -docker login --password \\\n  --Lemon7xQ db"),  # indented removed line: marker + "-"
    J("  +docker login --password \\\n  + --Lemon7xQ db"),
    J("  -docker login --password \\\n  - -Lemon7!xQ db"),
    J("  -docker login --password \\\n  - [Lemon7!xQ] db"),
    J(J("  +docker login --password \\\n  + -Lemon7!xQ db")),
    J('docker login --password \\\n  "abc "Lemon7!xQ db'),
    J("docker login --password \\\n  'abc 'Lemon7!xQ db"),
]


@pytest.mark.parametrize("text", BLANK_AFTER_MARKER)
def test_redact_serialized_value_after_marker_and_blank(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and MASK in out
    assert out.endswith((' db"', ' db\\""'))
    assert redact(out) == out


@pytest.mark.parametrize("text", BLANK_AFTER_MARKER)
def test_serialized_value_after_marker_and_blank_rendering(tmp_path: Path, text: str) -> None:
    _check(tmp_path, text, "Lemon7", ["Lemon7"])


@pytest.mark.parametrize("text", [
    J("-docker login --password \\\n  --other-flag x"),
    J("  +docker login --password \\\n  + -u admin"),
    J("  +docker login --password \\\n  + --other-flag x"),
    J("  -docker login --password \\\n  --other-flag x"),
    "    -> 'run --password \\\\\\n  --other-flag x'",
    "['--password \\\\\\n  abcdefgh', 'next item']",
])
def test_serialized_options_and_code_kept(text: str) -> None:
    out = redact(text)
    assert ("--other-flag x" in out or "-u admin" in out or "'next item'" in out), out


def test_serialized_options_kept_in_rendering(tmp_path: Path) -> None:
    text = J("  +docker login --password \\\n  + --other-flag x")
    _kept(tmp_path, text, "--other-flag x")


# ------------------------------------------------------------------ A2 / B: literals with a separator

LITERALS = [
    # A2: blanks around "=" and a trailing comma
    "DB_PASSWORD = false,", "DB_PASSWORD= false,", "DB_PASSWORD =false,", "API_KEY = false,",
    "ACCESS_TOKEN = false,", "client_secret = false,", "DB_PASSWORD = false,,",
    "DB_PASSWORD = true;", "DB_PASSWORD =null;", "API_KEY = none,", "+DB_PASSWORD = false,",
    "export DB_PASSWORD = false,",
    # B: five-character literal values
    "DB_PASSWORD=true;", "DB_PASSWORD=null;", "password: true,", "API_KEY: true;", "client_secret: null;",
]


def _expected(line: str) -> str:
    sep = min(i for i in (line.find("="), line.find(":")) if i >= 0)
    rest = line[sep + 1:]
    return line[: sep + 1] + rest[: len(rest) - len(rest.lstrip())] + MASK


@pytest.mark.parametrize("line", LITERALS)
def test_redact_literal_with_separator(line: str) -> None:
    assert redact(line) == _expected(line)
    assert redact(J(f"A=1\n{line}\nB=2")) == J(f"A=1\n{_expected(line)}\nB=2")


@pytest.mark.parametrize("line", LITERALS)
def test_literal_with_separator_rendering(tmp_path: Path, line: str) -> None:
    value = line[min(i for i in (line.find("="), line.find(":")) if i >= 0) + 1:].strip()
    _check(tmp_path, f"cat .env\n{line}", line, [value])
    _check(tmp_path, J(f"A=1\n{line}\nB=2"), value, [value])


# ------------------------------------------------------------------ B: other older gaps

OLDER = [
    ('pass: "Lemon7!xQ"', 'pass: "' + MASK + '"', "Lemon7"),
    ("  pass: 'Lemon7!xQ'", "  pass: '" + MASK + "'", "Lemon7"),
    ("PASS: apple;pie", "PASS: " + MASK, "apple;pie"),
    ("PASS: apple,pie", "PASS: " + MASK, "apple,pie"),
    ("signing_key: one,two", "signing_key: " + MASK, "one,two"),
    ("session_key: one,two", "session_key: " + MASK, "one,two"),
    ("SESSION_KEY=one,two", "SESSION_KEY=" + MASK, "one,two"),
    ("sign --signing-key Lemon7xQ file", "sign --signing-key " + MASK + " file", "Lemon7"),
    ("password: apple;pie extra", "password: " + MASK + " extra", "apple;pie"),
    ("+  password: apple;pie extra", "+  password: " + MASK + " extra", "apple;pie"),
    ("DB_PASSWORD: abc,def more", "DB_PASSWORD: " + MASK + " more", "abc,def"),
    ("'\"password\": apple;pie'", "'\"password\": " + MASK + "'", "apple;pie"),
    (J('"password": apple;pie'), J('"password": ' + MASK), "apple;pie"),
    ("x = '\"api_key\": abc;defg'", "x = '\"api_key\": " + MASK + "'", "abc;defg"),
]


@pytest.mark.parametrize("text, expected, secret", OLDER)
def test_redact_older_gaps(text: str, expected: str, secret: str) -> None:
    assert redact(text) == expected
    assert redact(expected) == expected


@pytest.mark.parametrize("text, expected, secret", OLDER)
def test_older_gaps_rendering(tmp_path: Path, text: str, expected: str, secret: str) -> None:
    _check(tmp_path, f"cat cfg.yml\n{text}", secret, [secret])


def test_serialized_pass_with_quoted_value() -> None:
    assert redact(J('x\npass: "Lemon7!xQ"\ny')) == J('x\npass: "' + MASK + '"\ny')


# ------------------------------------------------------------------ readable text that stays readable

KEPT = [
    "token: one,two", "token: 1,2,3,4", "token: false,", "token: false;", '"token": false,',
    "DB_PASSWORD=false", "password: false", "token=false", "DB_PASSWORD = false", "password: none,",
    "    password=None,", "PWD=/home/box/project", "passport: AB1234567", "--- PASS: TestLogin (0.00s)",
    "PASS: test-suite.sh", "First pass: removed duplicates", 'First pass: "removed duplicates"',
    'PASS: "suite one"', 'pass: "abc"', "Password: at least 8 characters, see docs", "token: one,two extra",
    "{'password': 'abcdefgh', 'user': 'alice'}",
]


@pytest.mark.parametrize("text", KEPT)
def test_readable_text_kept(text: str) -> None:
    out = redact(text)
    if text.startswith("{"):
        assert "'user': 'alice'" in out and "abcdefgh" not in out
    else:
        assert out == text


def test_make_test_after_secret_kept() -> None:
    assert redact("DB_PASSWORD=secret123; make test") == "DB_PASSWORD=" + MASK + "; make test"


@pytest.mark.parametrize("group", [KEPT[i:i + 3] for i in range(0, len(KEPT) - 1, 3)])
def test_readable_text_kept_in_rendering(tmp_path: Path, group: list[str]) -> None:
    # (three lines at a time: HANDOFF.md shows only the tail of a long output)
    for keep in group:
        _kept(tmp_path, "\n".join(group), keep.strip())


# ------------------------------------------------------------------ found in the real-log comparison

@pytest.mark.parametrize("text", [
    # Python source: the shell quotes inside a single-quoted literal are not escaped
    "    json.dumps('docker login --password \\\\\\n  abcdef\"NewLemon7\" db'),",
    "    json.dumps(\"docker login --password \\\\\\n  abcdef'NewLemon7' db\"),",
    # a Python repr of a JSON string: the quotes are escaped one level less than the backslashes
    "'\"docker login --password \\\\\\\\\\\\n  abcdef\\\\\"NewLemon7\\\\\" db\"'",
])
def test_serialized_continuation_unescaped_shell_quotes(text: str) -> None:
    out = redact(text)
    assert "NewLemon7" not in out and "abcdef" not in out and " db" in out
    assert redact(out) == out


@pytest.mark.parametrize("text", [
    J({"c": "x\n+docker login --password \\\n+abcdefgh"}),
    J({"c": "x\n+docker login --password \\\n+abcdefgh", "d": "kept"}),
])
def test_serialized_continuation_ends_with_json_string(text: str) -> None:
    out = redact(text)
    assert "abcdefgh" not in out and out.endswith(('+' + MASK + '"}', '"d": "kept"}'))


@pytest.mark.parametrize("line", ["DB_PASSWORD: NONE;;", "DB_PASSWORD=none;;", "password: nil;;;"])
def test_redact_none_with_two_separators(line: str) -> None:
    assert MASK in redact(line) and "none" not in redact(line).lower().split(":", 1)[-1]


@pytest.mark.parametrize("line", ["password: none,", "password: none;", "password: nil,"])
def test_none_alone_kept(line: str) -> None:
    assert redact(line) == line


@pytest.mark.parametrize("text", [
    "json.dumps('+docker login --password \\\\\\n+" + MASK + "\":Lemon7!xQ\" db')",
    "json.dumps(\"+docker login --password \\\\\\n+" + MASK + "':Lemon7!xQ' db\")",
])
def test_serialized_continuation_mask_then_unescaped_quote_colon(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and out.endswith(MASK + " db')") or out.endswith(MASK + ' db")')


# a value that already starts with the mask but goes on is not "already masked" (round 14 skipped
# it): here in a shell command that runs a Python one-liner, escaped three times
TRIPLE = (r'''python t.py "'json.dumps(\\'+docker login --password \\\\\\\\\\\\n+[REDACTED]\":Lemon7!xQ\" db\\')'" '''
          r'''"'json.dumps(\"+docker login --password \\\\\\\\\\\\n+[REDACTED]\\':Lemon7!xQ\\' db\")'"''')


def test_flag_value_starting_with_mask_masked_whole() -> None:
    out = redact(TRIPLE)
    assert "Lemon7" not in out and out.count(" db") == 2
    assert redact(out) == out


def test_flag_value_starting_with_mask_rendering(tmp_path: Path) -> None:
    _check(tmp_path, TRIPLE, "Lemon7!xQ", ["Lemon7"])


@pytest.mark.parametrize("text, expected", [
    # a config line in a single-quoted (raw) string ends at the quote, like one in a double-quoted
    # string: the literal "\n" inside the value stays part of it (d465cde masked it whole)
    (r"    r'A=1\nDB_PASSWORD=abcdef\new-strong-password',", r"    r'A=1\nDB_PASSWORD=" + MASK + "',"),
    (r"['A=1\nDB_PASSWORD=abcdef', 'next']", r"['A=1\nDB_PASSWORD=" + MASK + "', 'next']"),
    (r"'A=1\nDB_PASSWORD=abc;def\nB=2'", r"'A=1\nDB_PASSWORD=" + MASK + r"\nB=2'"),
])
def test_serialized_config_line_in_single_quotes(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_serialized_config_line_in_single_quotes_rendering(tmp_path: Path) -> None:
    text = r"    r'A=1\nDB_PASSWORD=abcdef\new-strong-password',"
    _check(tmp_path, text, "new-strong-password", ["abcdef", "new-strong"])


def test_serialized_config_line_in_code_span() -> None:
    text = r"So `A=1\nDB_PASSWORD=abcdef\new-strong-password` masks the whole value."
    assert redact(text) == r"So `A=1\nDB_PASSWORD=" + MASK + "` masks the whole value."

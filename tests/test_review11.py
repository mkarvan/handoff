"""Regression tests for fix round 13 of 0.3.0 (Codex review 10): a double-quoted assignment whose
value contains a literal \\n or \\r, escaped interior quotes in serialized continuations, indented
diff continuations, and the trailing ";" / short-list minor findings."""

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
    cx = write_jsonl(tmp_path / "rollout-r.jsonl", [META, x_command("exec-1", script, "/w", exit_code=1, output=output)])
    cl = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user("/w", "deploy it"),
        c_assistant("/w", tool_use("b1", "Bash", command=script)),
        c_result("/w", "b1", output, is_error=True),
    ])
    return [render(parse_codex(cx), None, redact=redact_), render_transcript(cx, "codex", redact=redact_),
            render(parse_claude(cl), None, redact=redact_), render_transcript(cl, "claude", redact=redact_)]


def _check(tmp_path: Path, script: str, output: str, secret: str, pieces: list[str]) -> None:
    """Redacted: every piece of the secret (prefix and suffix) is gone from all four renders.
    Unredacted: the secret is shown verbatim and nothing is masked."""
    for text in _all(tmp_path, script, output, True):
        assert MASK in text and "Error: login failed" in text
        for piece in pieces:
            assert piece not in text, (piece, text)
    for text in _all(tmp_path, script, output, False):
        assert secret in text and MASK not in text


# ------------------------------------------------------------------ 1: quoted assignment, literal \n / \r

QUOTED = [
    (r'"DB_PASSWORD=abcdef\new-strong-password"', '"DB_PASSWORD=' + MASK + '"'),
    (r'(r"DB_PASSWORD=abcdef\new-strong-password", x)', '(r"DB_PASSWORD=' + MASK + '", x)'),
    (r'env "DB_PASSWORD=abcdef\new-strong-password" make', 'env "DB_PASSWORD=' + MASK + '" make'),
    (r'"DB_PASSWORD=abcdef\rotate-password"', '"DB_PASSWORD=' + MASK + '"'),
    (r'(r"DB_PASSWORD=abcdef\rotate-password", x)', '(r"DB_PASSWORD=' + MASK + '", x)'),
    (r'env "DB_PASSWORD=abcdef\rotate-password" make', 'env "DB_PASSWORD=' + MASK + '" make'),
    (r"env 'DB_PASSWORD=abcdef\new-strong-password' make", "env 'DB_PASSWORD=" + MASK + "' make"),
    # a literal \n that does not start another serialized line stays in the value
    (r'printf "A=1\nDB_PASSWORD=abcdef\new-strong-password\nB=2"', 'printf "A=1\\nDB_PASSWORD=' + MASK + '\\nB=2"'),
    (r"A=1\nDB_PASSWORD=abcdef\rotate-password", "A=1\\nDB_PASSWORD=" + MASK),
]


@pytest.mark.parametrize("text, expected", QUOTED)
def test_redact_quoted_assignment_with_literal_newline(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [q for q, _ in QUOTED])
def test_quoted_assignment_with_literal_newline_rendering(tmp_path: Path, text: str) -> None:
    secret = "abcdef\\new-strong-password" if "new-strong" in text else "abcdef\\rotate-password"
    _check(tmp_path, text, text + "\nError: login failed", secret,
           ["abcdef", "strong-password", "rotate-password", "ew-strong", "otate"])


@pytest.mark.parametrize("text, expected", [
    # review-9 serialized forms are kept
    (r'{"content":"A=1\n+DB_PASSWORD=R9v;Lemon7!xQ"}', r'{"content":"A=1\n+DB_PASSWORD=' + MASK + '"}'),
    (r"A=1\n+API_TOKEN=a,b;cdefg\nB=2", r"A=1\n+API_TOKEN=" + MASK + r"\nB=2"),
    (r"A=1\nDB_PASSWORD=R9v;Lemon7\r\nB=2", r"A=1\nDB_PASSWORD=" + MASK + r"\r\nB=2"),
    (r"A=1\nDB_PASSWORD=R9v;Lemon7\n\nB=2", r"A=1\nDB_PASSWORD=" + MASK + r"\n\nB=2"),
    (r"A=1\nDB_PASSWORD=R9v;Lemon7\n# note", r"A=1\nDB_PASSWORD=" + MASK + r"\n# note"),
    (r"A=1\nDB_PASSWORD=R9v;Lemon7\nmake: *** Error 1", r"A=1\nDB_PASSWORD=" + MASK + r"\nmake: *** Error 1"),
    # a following prose line: the value never leaks (one prose word may be masked with it)
    (r'{"c":"A=1\nDB_PASSWORD=R9v;Lemon7\nnext line"}', r'{"c":"A=1\nDB_PASSWORD=' + MASK + ' line"}'),
    # starting right after an opening quote: masked through the closing quote
    (r'{"c":"DB_PASSWORD=R9v;Lemon7\nB=2"}', r'{"c":"DB_PASSWORD=' + MASK + '"}'),
    # a config line inside a quoted literal (a test fixture or code shown in output)
    ('    "export DB_PASSWORD=R9v;Lemon7!xQ",', '    "export DB_PASSWORD=' + MASK + '",'),
    ('    "+  db_password: R9v;Lemon7!xQ",', '    "+  db_password: ' + MASK + '",'),
    ('("  password: R9v;Lemon7!xQ", "x")', '("  password: ' + MASK + '", "x")'),
    ('{"a":"DB_PASSWORD=R9v;Lemon7","b":"c"}', '{"a":"DB_PASSWORD=' + MASK + '","b":"c"}'),
    (r'\"DB_PASSWORD=R9v;Lemon7\" x', r'\"DB_PASSWORD=' + MASK + r'\" x'),
    # a heredoc end is kept; a final line break right before the closing quote of a string that
    # is one assignment goes with the value (round 14: it may be part of the password)
    (r'writeFile(t, ".env", "TOKEN=abcdefgh\n")', r'writeFile(t, ".env", "TOKEN=' + MASK + r'")'),
    (r'"cat <<EOF > .env\nDB_PASSWORD=abcdefgh\nEOF\nmake"', r'"cat <<EOF > .env\nDB_PASSWORD=' + MASK + r'\nEOF\nmake"'),
    (r'x "DB_PASSWORD=abcdef\new-strong-password\n" y', r'x "DB_PASSWORD=' + MASK + r'" y'),
])
def test_redact_serialized_lines_still_masked(text: str, expected: str) -> None:
    assert redact(text) == expected


# ------------------------------------------------------------------ 2: escaped interior quote

ESCAPED_QUOTE = [
    json.dumps('docker login --password \\\n  "abcdef\\"Lemon7!xQ" db'),
    json.dumps('+docker login --password \\\n+  "abcdef\\"Lemon7!xQ" db'),
    json.dumps(json.dumps('docker login --password \\\n  "abcdef\\"Lemon7!xQ" db')),
    'docker login --password \\\n  "abcdef\\"Lemon7!xQ" db',
]


@pytest.mark.parametrize("text", ESCAPED_QUOTE)
def test_redact_escaped_interior_quote(text: str) -> None:
    out = redact(text)
    assert "abcdef" not in out and "Lemon7" not in out and MASK in out
    assert out.rstrip('"\\').endswith(" db")


@pytest.mark.parametrize("text, expected", [
    # an escaped backslash before the closing quote (shell value abcdef\) ends the value there
    (json.dumps('docker login --password \\\n  "abcdef\\\\" db'),
     '"docker login --password \\\\\\n  \\"' + MASK + '\\" db"'),
    # an unquoted continued value with an escaped backslash
    (json.dumps("docker login --password \\\n  abc\\def-Lemon7 db"),
     '"docker login --password \\\\\\n  ' + MASK + ' db"'),
])
def test_redact_escaped_continuation_backslashes(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    # quoted pieces glued to the continued shell word (abcdef"Lemon7" is one word)
    json.dumps('docker login --password \\\n  abcdef"NewLemon7" db'),
    json.dumps('docker login --password \\\n  "abcdef"NewLemon7 db'),
    json.dumps("docker login --password \\\n  abcdef'NewLemon7' db"),
    json.dumps(json.dumps('docker login --password \\\n  abcdef"NewLemon7" db')),
])
def test_redact_glued_quoted_pieces_in_serialized_continuation(text: str) -> None:
    out = redact(text)
    assert "abcdef" not in out and "NewLemon7" not in out and MASK in out and " db" in out


@pytest.mark.parametrize("text", ESCAPED_QUOTE)
def test_escaped_interior_quote_rendering(tmp_path: Path, text: str) -> None:
    script = 'docker login --password \\\n  "abcdef\\"Lemon7!xQ" db'
    _check(tmp_path, script, text + "\nError: login failed", "Lemon7!xQ", ["abcdef", "Lemon7"])


# ------------------------------------------------------------------ 3: indented diff continuations

INDENTED = [
    "  +docker login --password \\\n  +  R9vLemon7!xQ db",
    "    -docker login --password \\\n    -  R9vLemon7!xQ db",
    "\t+docker login --password \\\n\t+  R9vLemon7!xQ db",
    "  + docker login --password \\\n  +   R9vLemon7!xQ db",
    "  +docker login --password \\ ⏎   +  R9vLemon7!xQ db",
    "  -docker login --password \\ ⏎   -  R9vLemon7!xQ db",
    json.dumps("  +docker login --password \\\n  +  R9vLemon7!xQ db"),
]


@pytest.mark.parametrize("text", INDENTED)
def test_redact_indented_diff_continuation(text: str) -> None:
    assert redact(text) == text.replace("R9vLemon7!xQ", MASK)


@pytest.mark.parametrize("text", INDENTED)
def test_indented_diff_continuation_rendering(tmp_path: Path, text: str) -> None:
    _check(tmp_path, "git diff deploy.sh; false", "diff --git a/deploy.sh b/deploy.sh\n" + text
           + "\nError: login failed", "R9vLemon7!xQ", ["R9v", "Lemon7"])


@pytest.mark.parametrize("text", [
    "  +docker login --password \\\n  -  notavalue1 db",  # a different marker: not the same diff line
    "  +x --password \\\n  +  --other notavalue2",  # the next word is an option
])
def test_indented_diff_continuation_does_not_join_unrelated_lines(text: str) -> None:
    assert redact(text) == text


# ------------------------------------------------------------------ 4: minor


@pytest.mark.parametrize("text, expected", [
    ("DB_PASSWORD=abcde;", "DB_PASSWORD=" + MASK),
    ("+DB_PASSWORD=abcde;", "+DB_PASSWORD=" + MASK),
    ("token: false,", "token: false,"),
    ("token: false;", "token: false;"),
    ("token: one,two", "token: one,two"),
    ("token: 1,2,3,4", "token: 1,2,3,4"),
    ('"token: one,two"', '"token: one,two"'),
    ('"token: 1,2,3,4"', '"token: 1,2,3,4"'),
    ("token: R9v,Lem", "token: " + MASK),  # not a list of plain words or numbers
    ("DB_PASSWORD=one,two", "DB_PASSWORD=" + MASK),  # KEY=VALUE lines keep the round-11 rule
])
def test_redact_minor_findings(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("line", ["DB_PASSWORD=abcde;", "+DB_PASSWORD=abcde;"])
def test_trailing_semicolon_rendering(tmp_path: Path, line: str) -> None:
    output = f"cat .env\n{line}\nError: login failed"
    _check(tmp_path, "cat .env; false", output, line, ["abcde;"])


@pytest.mark.parametrize("line", ["token: one,two", "token: 1,2,3,4"])
def test_short_list_kept_in_rendering(tmp_path: Path, line: str) -> None:
    for text in _all(tmp_path, "cat cfg.yml; false", f"{line}\nError: login failed", True):
        assert line in text

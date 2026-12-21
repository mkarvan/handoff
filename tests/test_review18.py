"""Regression tests for fix round 20 of 0.3.0 (Codex review 17).

B1: in serialized continuations a glued quoted piece holding only list or operator punctuation
(prefix','Lemon7!xQ db, prefix' + 'Lemon7!xQ db) ended the word, which leaked the rest of the value.
Such a piece is now the gap between two strings in code only when the same quote comes again later
in the string the text is in (abcdef', 'next item'): the end of the next string.

B2: an apostrophe inside a double-quoted string earlier on the flag's line (echo "don't"; ...)
counted as an open single quote and switched off masking of a blank-only single-quoted piece. The
line is now read with shell quoting; an apostrophe between two letters in prose (it's) opens nothing,
and an escaped backslash before an "n" (printf '%s\\n') is no serialized line break.

B3: an initially quoted value that is empty (''Lemon7!xQ, ""Lemon7!xQ) or starts with a blank
(' 'Lemon7!xQ, " "Lemon7!xQ, ' x'Lemon7!xQ) only counted its own characters, not the shell word glued
to it.

Older gaps: a continued serialized value starting with any backslash escape (\\Lemon7!xQ, \\ Lemon7,
\\'Lemon7, three backslashes)."""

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
S = "Lemon7!xQ"


def _all(tmp_path: Path, output: str, redact_: bool) -> list[str]:
    """HANDOFF.md and HANDOFF-transcript.md, for a Codex and a Claude Code log."""
    script = "git diff deploy.sh; false"
    cx = write_jsonl(tmp_path / "rollout-r.jsonl", [META, x_command("exec-1", script, "/w", exit_code=1, output=output)])
    cl = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user("/w", "deploy it"),
        c_assistant("/w", tool_use("b1", "Bash", command=script)),
        c_result("/w", "b1", output, is_error=True),
    ])
    return [render(parse_codex(cx), None, redact=redact_), render_transcript(cx, "codex", redact=redact_),
            render(parse_claude(cl), None, redact=redact_), render_transcript(cl, "claude", redact=redact_)]


def _check(tmp_path: Path, output: str, piece: str = "Lemon7") -> None:
    """Redacted: the secret is gone from all four renders. Unredacted: it is shown."""
    for text in _all(tmp_path, output + "\nError: login failed", True):
        assert MASK in text and "Error: login failed" in text
        assert piece not in text, (piece, text)
    for text in _all(tmp_path, output + "\nError: login failed", False):
        assert piece in text


def _kept(tmp_path: Path, output: str, keep: str) -> None:
    for redact_ in (True, False):
        for text in _all(tmp_path, output + "\nError: login failed", redact_):
            assert keep in text, (keep, text)


def _heads(prefix: str = "") -> list[tuple[str, str | None]]:
    """(head, None) for a plain serialized string, (head, "json") for a JSON object member."""
    out: list[tuple[str, str | None]] = []
    for mk in "+-":
        for ind, sp in (("", ""), ("  ", ""), ("\t", ""), ("", " ")):
            out.append((f"{ind}{mk}{prefix}docker login --password \\\n{ind}{mk}{sp}", None))
        out.append((f"x\n{mk}{prefix}docker login --password \\\n{mk}", "json"))
    out += [(f"{prefix}docker login --password \\\n  ", None), (f"{prefix}docker login --password \\\n\t", None)]
    return out


def _serialized(head: str, kind: str | None, value: str) -> list[str]:
    if kind == "json":
        return [J({"content": head + value}), J(J({"content": head + value}))]
    return [J(head + value), J(J(head + value))]


def _cases(values: list[str], prefix: str = "") -> list[str]:
    return [t for v in values for h, k in _heads(prefix) for t in _serialized(h, k, v)]


# ------------------------------------------------------------------ B1: punctuation-only pieces

B1_REPORTED = ["prefix','Lemon7!xQ db", 'prefix","Lemon7!xQ db', "prefix';'Lemon7!xQ db",
               "prefix')'Lemon7!xQ db", "prefix' + 'Lemon7!xQ db", "prefix' -> 'Lemon7!xQ db"]
B1_VARIANTS = [f"{start}{q}{gap}{q}{S} db" for q in "'\"" for start in ("prefix", MASK)
               for gap in (",", ";", ")", " + ", " -> ", ", ", "; ", " . ", " || ", "), (", ": ", "=>", "] [", " = ")]


@pytest.mark.parametrize("text", _cases(B1_VARIANTS))
def test_b1_punctuation_piece_masked(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and "prefix" not in out and MASK in out, out
    assert " db" in out
    assert redact(out) == out


def test_b1_reported_exactly() -> None:
    for mk in "+-":
        p = f"{mk}docker login --password \\\n{mk}"
        for value in B1_REPORTED:
            assert redact(J(p + value)) == J(p + MASK + " db")
            assert redact(J(J(p + value))) == J(J(p + MASK + " db"))


@pytest.mark.parametrize("value", B1_REPORTED)
@pytest.mark.parametrize("mk", "+-")
@pytest.mark.parametrize("twice", [False, True])
def test_b1_rendering(tmp_path: Path, value: str, mk: str, twice: bool) -> None:
    text = J(f"{mk}docker login --password \\\n{mk}{value}")
    _check(tmp_path, J(text) if twice else text)


# ------------------------------------------------------------------ B2: a quote earlier on the line

B2_PREFIXES = ['echo "don\'t"; ', "echo \"it's\" && ", "printf '%s\\n' \"a'b\"; ", "it's x "]
B2_VALUES = [f"prefix{q}{piece}{q}{S} db" for q in "'\"" for piece in (" ", "  ", ",", " + ")]


@pytest.mark.parametrize("text", [t for pre in B2_PREFIXES for t in _cases(B2_VALUES, pre)])
def test_b2_quote_earlier_on_line(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and MASK in out, out
    assert redact(out) == out


def test_b2_reported_exactly() -> None:
    for mk in "+-":
        t = f'{mk}echo "don\'t"; docker login --password \\\n{mk}'
        assert redact(J(t + f"prefix' '{S} db")) == J(t + MASK + " db")
        assert redact(J(J(t + f"prefix' '{S} db"))) == J(J(t + MASK + " db"))


@pytest.mark.parametrize("mk", "+-")
@pytest.mark.parametrize("twice", [False, True])
def test_b2_rendering(tmp_path: Path, mk: str, twice: bool) -> None:
    text = J(f'{mk}echo "don\'t"; docker login --password \\\n{mk}prefix\' \'{S} db')
    _check(tmp_path, J(text) if twice else text)


def test_b2_prose_apostrophe_with_plus_marker(tmp_path: Path) -> None:
    text = J(f"it's x +docker login --password \\\n+prefix' '{S} db")
    assert "Lemon7" not in redact(text) and "Lemon7" not in redact(J(text))
    _check(tmp_path, text)


# ------------------------------------------------------------------ B3: an initially quoted piece

B3_VALUES = [f"{q}{piece}{q}{S} db" for q in "'\"" for piece in ("", " ", "\t", " x", "x ", ",", " ,", "  ")]


@pytest.mark.parametrize("text", _cases(B3_VALUES))
def test_b3_initial_quoted_piece(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and MASK in out, out
    assert " db" in out
    assert redact(out) == out


def test_b3_reported_exactly() -> None:
    p = "docker login --password \\\n  "
    for value in ("''", '""', "' '", '" "', "' x'"):
        assert redact(J(p + value + S + " db")) == J(p + MASK + " db")
        assert redact(J(J(p + value + S + " db"))) == J(J(p + MASK + " db"))


@pytest.mark.parametrize("value", ["''", '""', "' '", '" "', "' x'"])
@pytest.mark.parametrize("twice", [False, True])
def test_b3_rendering(tmp_path: Path, value: str, twice: bool) -> None:
    text = J(f"docker login --password \\\n  {value}{S} db")
    _check(tmp_path, J(text) if twice else text)


# ------------------------------------------------------------------ older gaps: leading backslash escapes

@pytest.mark.parametrize("value", ["\\Lemon7!xQ", "\\\\\\Lemon7!xQ", "\\ Lemon7!xQ", "\\'Lemon7!xQ", "\\\\Lemon7!xQ"])
def test_leading_backslash_escapes(tmp_path: Path, value: str) -> None:
    t = f"docker login --password \\\n  {value} db"
    for text in (J(t), J(J(t))):
        out = redact(text)
        assert "Lemon7" not in out and out.endswith((' db"', ' db\\""')), out
        assert redact(out) == out
    _check(tmp_path, J(t))


# ------------------------------------------------------------------ guards: code stays readable

GUARDS = [f"abcdefgh{q}{gap}{q}next item{q}" for q in "'\""
          for gap in (", ", " + ", " -> ", "), (", ": ", " || ", " . ", ",")]


@pytest.mark.parametrize("text", _cases(GUARDS))
def test_next_string_in_code_kept(text: str) -> None:
    out = redact(text)
    assert "abcdefgh" not in out and "next item" in out, out


@pytest.mark.parametrize("text", _cases([f"abcdefgh{q}: {q}next{q}, {q}other{q}" for q in "'\""]))
def test_dict_after_value_kept(text: str) -> None:
    out = redact(text)
    assert "abcdefgh" not in out and "next" in out and "other" in out, out


@pytest.mark.parametrize("text, expected", [
    (J("+docker login --password \\\n+abcdef', 'next item'"), J("+docker login --password \\\n+" + MASK + "', 'next item'")),
    (J("--password \\\n  abcdef': 'value'"), J("--password \\\n  " + MASK + "': 'value'")),
    (J(J("--password \\\n  abcdef\": \"value\"")), J(J("--password \\\n  " + MASK + "\": \"value\""))),
    (J("--password \\\n  ' + 'next'"), J("--password \\\n  ' + 'next'")),
    # an option and a plain continued word
    ("    -> 'run --password \\\\\\n  --other-flag x'", "    -> 'run --password \\\\\\n  --other-flag x'"),
    (J('echo "don\'t"; docker login --password \\\n  --other-flag x'), J('echo "don\'t"; docker login --password \\\n  --other-flag x')),
    # two quoted shell arguments: the blank between them
    ("$P t.py 'export DB_PASSWORD=\\\\\\n  abcdefgh' 'export DB_PASSWORD=\\\\\\n  abcdefgh'",
     "$P t.py 'export DB_PASSWORD=\\\\\\n  " + MASK + "' 'export DB_PASSWORD=\\\\\\n  " + MASK + "'"),
])
def test_code_kept_exactly(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_code_kept_in_rendering(tmp_path: Path) -> None:
    _kept(tmp_path, J("+docker login --password \\\n+abcdef', 'next item'"), "next item")
    _kept(tmp_path, J("+docker login --password \\\n+abcdef': 'next item'"), "next item")
    _kept(tmp_path, J('echo "don\'t"; docker login --password \\\n  --other-flag x'), "--other-flag x")


@pytest.mark.parametrize("text", [
    # deliberate readable trade-offs and ordinary text, unchanged
    "token: one,two", "token: 1,2,3,4", "token: false,", "DB_PASSWORD=false", "password: none,", "password: nil,",
    "password=None,", "PASS: TestLogin", 'PASS: "suite one"', "First pass: a;b", "it's fine: don't 'quote' me",
])
def test_ordinary_text_kept(text: str) -> None:
    assert redact(text) == text

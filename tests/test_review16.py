"""Regression tests for fix round 18 of 0.3.0 (Codex review 15): in serialized diff continuations
a quote glued to the value and followed by a blank, a comma, a semicolon or a closing bracket
(prefix" Lemon7!xQ", prefix",Lemon7!xQ", prefix' Lemon7!xQ') was taken for the end of the word,
which leaked the quoted rest of the value, once or twice serialized. Such a quote opens a quoted
piece when the same quote closes it later with a word inside; list separators in code
(abcdef', 'next') and the end of a JSON string still end the word."""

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
        for text in _all(tmp_path, "git diff deploy.sh; false", output + "\nError: login failed", redact_):
            assert keep in text, (keep, text)


# ------------------------------------------------------------------ B1: glued opening quote + blank / punctuation

VALUES = {
    "space": 'prefix" Lemon7!xQ" db',
    "comma": 'prefix",Lemon7!xQ" db',
    "semicolon": 'prefix";Lemon7!xQ" db',
    "tab": 'prefix"\tLemon7!xQ" db',
    "paren": 'prefix")Lemon7!xQ" db',
    "sq-space": "prefix' Lemon7!xQ' db",
    "sq-comma": "prefix',Lemon7!xQ' db",
    "sq-semicolon": "prefix';Lemon7!xQ' db",
}


def _shapes(value: str) -> list[str]:
    out = []
    for mk in "+-":
        for head in (f"{mk}docker login --password \\\n{mk}", f"  {mk}docker login --password \\\n  {mk}",
                     f"\t{mk}docker login --password \\\n\t{mk}", f"{mk}docker login --password \\\n{mk} "):
            out += [J(head + value), J(J(head + value))]
        out.append(J({"content": f"x\n{mk}docker login --password \\\n{mk}{value}"}))
    return out + [J(f"docker login --password \\\n  {value}"), J(J(f"docker login --password \\\n  {value}"))]


SERIALIZED = [(name, text) for name, value in VALUES.items() for text in _shapes(value)]


@pytest.mark.parametrize("name, text", SERIALIZED)
def test_redact_serialized_glued_opening_quote(name: str, text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and "prefix" not in out and MASK in out
    assert out.endswith((' db"', ' db\\""', ' db"}'))
    assert redact(out) == out


# the reported reproducers (both diff markers, serialized once and twice) plus a sample of the rest
REPORTED = [s for s in SERIALIZED if s[0] in ("space", "comma", "semicolon", "sq-space")
            and s[1].startswith(('"+docker', '"-docker', '"\\"+docker', '"\\"-docker'))]


@pytest.mark.parametrize("name, text", REPORTED + SERIALIZED[5::7])
def test_serialized_glued_opening_quote_rendering(tmp_path: Path, name: str, text: str) -> None:
    _check(tmp_path, text, "Lemon7!xQ", ["Lemon7"])


def test_reported_reproducers_exactly() -> None:
    p = "+docker login --password \\\n+"
    for v in ('prefix" Lemon7!xQ" db', 'prefix",Lemon7!xQ" db', 'prefix";Lemon7!xQ" db', "prefix' Lemon7!xQ' db"):
        for text in (J(p + v), J(J(p + v)), J(p.replace("+", "-") + v), J(J(p.replace("+", "-") + v))):
            assert "Lemon7" not in redact(text), text
    assert redact(J(J(p + 'prefix",Lemon7!xQ" db'))) == J(J(p + MASK + " db"))


# ------------------------------------------------------------------ guards: closing quotes stay closing

@pytest.mark.parametrize("text, expected", [
    # a list or dict separator after the value: the quoted piece holds no word
    (J("+docker login --password \\\n+abcdef', 'next item'"), J("+docker login --password \\\n+" + MASK + "', 'next item'")),
    (J("--password \\\n  abcdef', 'next': 'value'"), J("--password \\\n  " + MASK + "', 'next': 'value'")),
    (J(J("--password \\\n  abcdef', 'next': 'value'")), J(J("--password \\\n  " + MASK + "', 'next': 'value'"))),
    (J('--password \\\n  Lemon7xQ", "next": "value 12345"'), J('--password \\\n  ' + MASK + '", "next": "value 12345"')),
    # the end of a JSON string
    (J({"cmd": "--password \\\n  abcdefgh"}), J({"cmd": "--password \\\n  " + MASK})),
])
def test_closing_quote_ends_the_word(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "['--password \\\\\\n  abc' + 'defg', 'x']",  # an operator between quotes: no word inside
    "for t in ['--password \\\\\\\\\\\\n  ' + '\\\\'*20000, 'x']:",
    "'  pw => --password \\\\\\n  ' [-'longword'-]",
    J("x = ['--password \\\\\n  ', 'abc' ]"),
])
def test_code_not_overmasked(text: str) -> None:
    assert redact(text) == text


def test_list_separator_kept_in_rendering(tmp_path: Path) -> None:
    _kept(tmp_path, J("+docker login --password \\\n+abcdef', 'next item'"), "next item")


def test_already_masked_code_not_swallowed() -> None:
    # an earlier mask followed by Python code: the quote after it closes a string, not a piece
    text = J("json.dumps(\"docker login --password \\\\\\n  " + MASK + "' db\"), '{\"cmd\":\"x\",\"y\":1}',")
    assert redact(text) == text


@pytest.mark.parametrize("text", [
    J("+docker login --password \\\n+prefix' Lem\"on7' db"),  # masked by d465cde
    J(J("+docker login --password \\\n+prefix' Lem\"on7' db")),
    J("docker login --password \\\n  prefix' Lem\"on7' db"),
])
def test_single_quoted_piece_with_double_quote(text: str) -> None:
    out = redact(text)
    assert "Lem" not in out and "on7" not in out and MASK in out

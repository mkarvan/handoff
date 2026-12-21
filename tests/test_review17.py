"""Regression tests for fix round 19 of 0.3.0 (Codex review 16).

B1: in serialized diff continuations (+docker login --password \\ / +VALUE) a quoted piece glued
to the value ended the word when it was blank only (prefix" "Lemon7!xQ), empty (prefix''Lemon7),
punctuation only (prefix" !!!@#$%"), a single-quoted piece starting with a backslash or a double
quote (prefix'\\Lemon7!xQ', prefix'"Lemon7!xQ"'), or a single-quoted piece after a mask holding a
double quote ([REDACTED]' Lem"on7'), which leaked the rest of the value. The serialized value is
now read with shell quoting on its decoded characters; only a piece made of list or operator
punctuation (abcdef', 'next'; abc' + 'def) or a quote at the end of the string ends the word.

Older gaps: pass: "abcdef\\"Lemon7!xQ", PASS: "Lemon7!xQ", password: true, extra, short values
with a separator on config lines (+DB_PASSWORD=a;b, password: a;b more), serialized escaped
quotes inside quoted values, and a continued value starting with an escaped backslash."""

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


# ------------------------------------------------------------------ B1: glued quoted pieces

REPORTED = {
    "blank-piece": ('prefix" "Lemon7!xQ db', "Lemon7"),
    "empty-sq": ("prefix''Lemon7!xQ db", "Lemon7"),
    "sq-backslash": ("prefix'\\\\Lemon7!xQ' db", "Lemon7"),
    "sq-dq": ("prefix'\"Lemon7!xQ\"' db", "Lemon7"),
    "punct-piece": ('prefix" !!!@#$%" db', "!!!@#$"),
    "mask-sq-dq": ("[REDACTED]' Lem\"on7' db", "on7"),
}
# same cause: empty / punctuation / blank pieces in either quote, other escapes in single quotes
VARIANTS = {
    "empty-dq": ('prefix""Lemon7!xQ db', "Lemon7"),
    "punct-dq-glued": ('prefix"!!!"Lemon7!xQ db', "Lemon7"),
    "blank-sq": ("prefix' 'Lemon7!xQ db", "Lemon7"),
    "sq-tab-escape": ("prefix'\\tLemon7!xQ' db", "Lemon7"),
    "sq-dollar-escape": ("prefix'\\$Lemon7!xQ' db", "Lemon7"),
    "tab-piece": ('prefix"\t"Lemon7!xQ db', "Lemon7"),
    "punct-sq": ("prefix' !!!@#$%' db", "!!!@#$"),
    "sq-dq-after-blank": ("prefix' \"Lemon7!xQ' db", "Lemon7"),
}


def _shapes(value: str) -> list[str]:
    out = []
    for mk in "+-":
        for head in (f"{mk}docker login --password \\\n{mk}", f"  {mk}docker login --password \\\n  {mk}",
                     f"\t{mk}docker login --password \\\n\t{mk}", f"{mk}docker login --password \\\n{mk} "):
            out += [J(head + value), J(J(head + value))]
        out += [J({"content": f"x\n{mk}docker login --password \\\n{mk}{value}"}),
                J(J({"content": f"x\n{mk}docker login --password \\\n{mk}{value}"}))]
    return out + [J(f"docker login --password \\\n  {value}"), J(J(f"docker login --password \\\n  {value}"))]


SERIALIZED = [(name, text, piece) for name, (value, piece) in {**REPORTED, **VARIANTS}.items()
              for text in _shapes(value)]


@pytest.mark.parametrize("name, text, piece", SERIALIZED)
def test_redact_serialized_glued_piece(name: str, text: str, piece: str) -> None:
    out = redact(text)
    assert piece not in out and "prefix" not in out and MASK in out, out
    assert out.endswith((' db"', ' db\\""', ' db"}', ' db\\"}"')), out
    assert redact(out) == out


def test_reported_reproducers_exactly() -> None:
    for mk in "+-":
        p = f"{mk}docker login --password \\\n{mk}"
        for value, piece in REPORTED.values():
            assert redact(J(p + value)) == J(p + MASK + " db")
            assert redact(J(J(p + value))) == J(J(p + MASK + " db"))
            assert piece not in redact(J(J(p + value)))


# every reported reproducer, both markers and depths, in all four renders; a sample of the variants
RENDERED = [(n, t, pc) for n, t, pc in SERIALIZED
            if n in REPORTED and t.startswith(('"+docker', '"-docker', '"\\"+docker', '"\\"-docker'))]


@pytest.mark.parametrize("name, text, piece", RENDERED + [s for s in SERIALIZED if s[0] in VARIANTS][3::11])
def test_serialized_glued_piece_rendering(tmp_path: Path, name: str, text: str, piece: str) -> None:
    secret = piece if piece != "on7" else "Lem"
    _check(tmp_path, text, secret, [piece])


@pytest.mark.parametrize("value", [v for v, _ in REPORTED.values()] + [v for v, _ in VARIANTS.values()])
def test_unserialized_continuation(value: str) -> None:
    # the same values in real shell text, including a mask with more of the word glued to it
    for text in (f"+docker login --password \\\n+{value}", f"docker login --password \\\n  {value}"):
        out = redact(text.replace("\\\\", "\\"))
        assert "Lemon7" not in out and "!!!@#$" not in out and "on7'" not in out, out
        assert out.endswith(" db")


@pytest.mark.parametrize("value", ['[REDACTED]"(Lemon7!xQ" db', "[REDACTED]'x:Lemon7!xQ' db"])
def test_unserialized_mask_glued(tmp_path: Path, value: str) -> None:
    text = "+docker login --password \\\n+" + value
    assert redact(text) == "+docker login --password \\\n+" + MASK + " db"
    for out in _all(tmp_path, "git diff deploy.sh; false", text, True):
        assert "Lemon7" not in out


# ------------------------------------------------------------------ guards kept

@pytest.mark.parametrize("text, expected", [
    # list / operator punctuation between two strings in code: the end of the word
    (J("+docker login --password \\\n+abcdef', 'next item'"), J("+docker login --password \\\n+" + MASK + "', 'next item'")),
    (J("--password \\\n  abcdef' + 'next'"), J("--password \\\n  " + MASK + "' + 'next'")),
    (J("--password \\\n  abcdef\" || \"next\""), J("--password \\\n  " + MASK + "\" || \"next\"")),
    (J("--password \\\n  abcdef'), ('next'"), J("--password \\\n  " + MASK + "'), ('next'")),
    (J(J("--password \\\n  abcdef', 'next': 'value'")), J(J("--password \\\n  " + MASK + "', 'next': 'value'"))),
    # an arrow between two reprs (before -> after), as in a probe script's output
    ("'DB_PASSWORD= \\\\\\n abcdefgh' -> 'DB_PASSWORD= \\\\\\n abcdefgh'",
     "'DB_PASSWORD=" + MASK + "' -> 'DB_PASSWORD=" + MASK + "'"),
    (J("--password \\\n  abcdef' . 'next'"), J("--password \\\n  " + MASK + "' . 'next'")),
    # the end of a JSON string
    (J({"cmd": "--password \\\n  abcdefgh"}), J({"cmd": "--password \\\n  " + MASK})),
    # an option on the continued line stays readable
    ("    -> 'run --password \\\\\\n  --other-flag x'", "    -> 'run --password \\\\\\n  --other-flag x'"),
])
def test_code_boundaries_kept(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    # two quoted shell arguments (a single quote open before the flag): the blank between them
    "$P t.py 'export DB_PASSWORD=\\\\\\n  abcdefgh' 'export DB_PASSWORD=\\\\\\n  abcdefgh'",
    # Python building the test text: a double quote ending the string, then a quote
    "s=J(i+m+'docker login --password \\\\\\n'+i+m+sep+a+'Lemon7!xQ'+('\"' if '\"' in a else '')+' db')",
])
def test_real_log_lines_not_overmasked(text: str) -> None:
    out = redact(text)
    assert out.count("export DB_PASSWORD=") == text.count("export DB_PASSWORD=")
    assert "if '\"' in a else" in out or "export" in out
    assert "Lemon7" not in out and "abcdefgh" not in out


def test_blank_piece_without_open_quote_still_masked() -> None:
    for text in (J("+docker login --password \\\n+prefix' 'Lemon7!xQ db"),
                 J("don't: docker login --password \\\n  prefix\" \"Lemon7!xQ db")):
        assert "Lemon7" not in redact(text), text


def test_code_boundary_kept_in_rendering(tmp_path: Path) -> None:
    _kept(tmp_path, J("+docker login --password \\\n+abcdef' + 'next item'"), "next item")


def test_code_after_mask_not_swallowed() -> None:
    text = J("json.dumps(\"docker login --password \\\\\\n  " + MASK + "' db\"), '{\"cmd\":\"x\",\"y\":1}',")
    assert redact(text) == text


# ------------------------------------------------------------------ older gaps

@pytest.mark.parametrize("text, expected", [
    ('pass: "abcdef\\"Lemon7!xQ"', 'pass: "' + MASK + '"'),
    (J('pass: "abcdef\\"Lemon7!xQ" x'), J('pass: "' + MASK + '" x')),
    (J('password: "abcdef\\"Lemon7!xQ" x'), J('password: "' + MASK + '" x')),
    (J(J('password: "abcdef\\"Lemon7!xQ" x')), J(J('password: "' + MASK + '" x'))),
    (J('api_key = "abcdef\\\\" x'), J('api_key = "' + MASK + '" x')),
    ('PASS: "Lemon7!xQ"', 'PASS: "' + MASK + '"'),
    (J(J('pass: "Lemon7!xQ"')), J(J('pass: "' + MASK + '"'))),
    (J(J('PASS: "Lemon7!xQ"')), J(J('PASS: "' + MASK + '"'))),
    (J(J('x\npass: "abcdef\\"Lemon7!xQ" y')), J(J('x\npass: "' + MASK + '" y'))),
    ("PASS: 'Lemon7!xQ'", "PASS: '" + MASK + "'"),
    (J('x\nPASS: "Lemon7!xQ"'), J('x\nPASS: "' + MASK + '"')),
    ("password: true, extra", "password: " + MASK + " extra"),
    ("password: FALSE; more", "password: " + MASK + " more"),
    ("password: a;b more", "password: " + MASK + " more"),
    ("PASS: a;b", "PASS: " + MASK),
    ("+DB_PASSWORD=a;b", "+DB_PASSWORD=" + MASK),
    ("export API_TOKEN=a;b", "export API_TOKEN=" + MASK),
    ('"password": a;b', '"password": ' + MASK),
    ("password: a;b", "password: " + MASK),
    (J("A=1\nDB_PASSWORD=a,b\nB=2"), J("A=1\nDB_PASSWORD=" + MASK + "\nB=2")),
    (J("docker login --password \\\n  \\\\lemon7xq db"), J("docker login --password \\\n  " + MASK + " db")),
    (J("docker login --password \\\n  \\\\nLemon7!xQ db"), J("docker login --password \\\n  " + MASK + " db")),
    (J(J("docker login --password \\\n  \\\\lemon7xq db")), J(J("docker login --password \\\n  " + MASK + " db"))),
])
def test_older_gaps(text: str, expected: str) -> None:
    assert redact(text) == expected
    assert redact(expected) == expected


@pytest.mark.parametrize("text, secret", [
    ('pass: "abcdef\\"Lemon7!xQ"', "Lemon7"),
    ('PASS: "Lemon7!xQ"', "Lemon7"),
    ("password: true, extra", "true,"),
    ("+DB_PASSWORD=a;b", "a;b"),
    ("password: a;b more", "a;b"),
    (J("docker login --password \\\n  \\\\lemon7xq db"), "lemon7xq"),
])
def test_older_gaps_rendering(tmp_path: Path, text: str, secret: str) -> None:
    _check(tmp_path, text, secret, [secret])


@pytest.mark.parametrize("text", [
    # ordinary short text and the deliberate readable trade-offs
    "password: a; b", "password: abc", "password: true", "password: yes, please", "note: a;b",
    "First pass: a;b", "token: a,b", "token: one,two", "token: 1,2,3,4", "token: false,", "token: none, x",
    "DB_PASSWORD=false", "password: none,", "password: nil,", "password=None,", "password: nil; x",
    "PASS: TestLogin", "PASS: test-suite.sh", "--- PASS: TestLogin (0.00s)", 'PASS: "suite one"', "PASS: a b",
    "if password: a;b", "cfg['password'] = 'a;b'",
    J(J('PASS: "suite one"')), J(J('First pass: "removed duplicates"')),
])
def test_ordinary_text_kept(text: str) -> None:
    assert redact(text) == text


def test_ordinary_text_kept_in_rendering(tmp_path: Path) -> None:
    for keep in ("token: one,two", 'PASS: "suite one"', "password: a; b"):
        _kept(tmp_path, keep, keep)

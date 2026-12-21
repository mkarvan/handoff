"""Regression tests for fix round 21 of 0.3.0 (Codex review 18).

B1: round 20 read a glued punctuation-only quoted piece (prefix','Lemon7!xQ db) as the gap between
two strings in code whenever the same quote came again anywhere later in the string, so an unrelated
later quote (a comment "# don't", a later command "&& echo 'ok'", a later argument " 'z'", even a
quote on a later decoded line) exposed the password suffix. The later quote now counts only when it
plausibly closes the next string in code: on the same decoded line, not glued to a word, with no
comment or "&&" / "||" command before it, and followed by code punctuation or the end of the string
(or a blank, after a gap holding blanks: abcdef', 'next' and).

B2 (older gap): an apostrophe in prose before the command. A trailing possessive (users' docker ...)
counted as an open single quote, which made a blank-only piece the gap between two quoted arguments;
and with a "-" before the command mid-line (it's x -docker ... \\\\\\n-prefix' 'Lemon7) the glued "-"
on the next line was taken for an option rather than the start of the value."""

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


# ------------------------------------------------------------------ B1: an unrelated later quote

B1_REPORTED = ["prefix','Lemon7!xQ db # don't", "prefix':'Lemon7!xQ db # don't", "prefix'='Lemon7!xQ db # don't",
               'prefix","Lemon7!xQ db && echo "ok"', "prefix','Lemon7!xQ db\necho 'ok'"]
TAILS = [" # don't", " # it's fine", " && echo 'ok'", ' && echo "ok"', " || echo 'no'", "\necho 'ok'",
         '\necho "ok"', " 'z'", ' "z"', " x'y"]
B1_VARIANTS = [f"{start}{q}{gap}{q}{S} db{tail}" for q in "'\"" for start in ("prefix", MASK)
               for gap in (",", ":", "=", ";", ")", " + ", " -> ", "||")
               for tail in TAILS]


@pytest.mark.parametrize("text", _cases(B1_VARIANTS))
def test_b1_later_quote_masked(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and "prefix" not in out and MASK in out, out
    assert " db" in out
    assert redact(out) == out


def test_b1_reported_exactly() -> None:
    for mk in "+-":
        p = f"{mk}docker login --password \\\n{mk}"
        for value in B1_REPORTED:
            rest = value[value.index(" db"):]
            assert redact(J(p + value)) == J(p + MASK + rest)
            assert redact(J(J(p + value))) == J(J(p + MASK + rest))


def test_b1_after_earlier_mask() -> None:
    t = f"token=[REDACTED] +docker login --password \\\n+prefix','{S} db # don't"
    for text in (J(t), J(J(t))):
        assert "Lemon7" not in redact(text)


@pytest.mark.parametrize("value", B1_REPORTED + ["prefix' + 'Lemon7!xQ db 'z'", 'prefix")("Lemon7!xQ db # don\'t'])
@pytest.mark.parametrize("mk", "+-")
@pytest.mark.parametrize("twice", [False, True])
def test_b1_rendering(tmp_path: Path, value: str, mk: str, twice: bool) -> None:
    text = J(f"{mk}docker login --password \\\n{mk}{value}")
    _check(tmp_path, J(text) if twice else text)


@pytest.mark.parametrize("twice", [False, True])
def test_b1_rendering_unmarked_object(tmp_path: Path, twice: bool) -> None:
    text = J({"content": f"x\ndocker login --password \\\n  prefix'='{S} db # don't"})
    _check(tmp_path, J(text) if twice else text)


# ------------------------------------------------------------------ B2: an apostrophe in prose before the command

B2_PREFIXES = ["it's x ", "don't ", "users' ", "the users' ", "it's "]
B2_VALUES = [f"prefix{piece}{S} db" for piece in ("' '", "'abc def'", "''", '" "', "','")]


def _b2_cases() -> list[str]:
    out = []
    for pre in B2_PREFIXES:
        for mk in ("+", "-", ""):
            head = f"{pre}{mk}docker login --password \\\n{mk}" if mk else f"{pre}docker login --password \\\n  "
            for v in B2_VALUES:
                out += [J(head + v), J(J(head + v)), J({"content": "x\n" + head + v})]
    return out


@pytest.mark.parametrize("text", _b2_cases())
def test_b2_prose_apostrophe(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and MASK in out, out
    assert " db" in out
    assert redact(out) == out


def test_b2_reported_exactly() -> None:
    t = f"it's x -docker login --password \\\n-prefix' '{S} db"
    assert redact(J(t)) == J("it's x -docker login --password \\\n" + MASK + " db")
    assert redact(J(J(t))) == J(J("it's x -docker login --password \\\n" + MASK + " db"))
    t = f"users' docker login --password \\\n  prefix' '{S} db"
    assert redact(J(t)) == J("users' docker login --password \\\n  " + MASK + " db")


@pytest.mark.parametrize("pre", ["it's x -", "don't -", "users' -", "users' +", "users' "])
@pytest.mark.parametrize("piece", ["' '", "'abc def'"])
@pytest.mark.parametrize("twice", [False, True])
def test_b2_rendering(tmp_path: Path, pre: str, piece: str, twice: bool) -> None:
    mk = pre[-1] if pre[-1] in "+-" else "  "
    text = J(f"{pre}docker login --password \\\n{mk}prefix{piece}{S} db")
    _check(tmp_path, J(text) if twice else text)


# ------------------------------------------------------------------ guards: code and arguments stay readable

# (round 22: a next string holding a blank whose quote is followed by a closing bracket that no
# bracket opened before it closes, abcdefgh','next item'], reads the same as a password suffix
# followed by a later argument, prefix','Lemon7!xQ db'], and loses its first word; see
# test_review20.py::test_multiword_string_before_unopened_bracket)
GUARDS = [f"abcdefgh{q}{gap}{q}next item{q}{end}" for q in "'\""
          for gap in (", ", ",", ": ", ":", " + ", " -> ", "), (", " || ", " = ")
          for end in ("", ")", "]", ", 'x'", " and more") if gap.strip() != gap or end != " and more"
          if end not in (")", "]") or gap == "), (" and end == ")"]


@pytest.mark.parametrize("text", _cases(GUARDS))
def test_next_string_in_code_kept(text: str) -> None:
    out = redact(text)
    assert "abcdefgh" not in out and "next item" in out, out


@pytest.mark.parametrize("text, expected", [
    (J("+docker login --password \\\n+abcdef','next']"), J("+docker login --password \\\n+" + MASK + "','next']")),
    (J("+docker login --password \\\n+abcdef':'next'}"), J("+docker login --password \\\n+" + MASK + "':'next'}")),
    (J("+docker login --password \\\n+abcdef', 'next' and"), J("+docker login --password \\\n+" + MASK + "', 'next' and")),
    (J("+docker login --password \\\n+abcdefgh db # don't"), J("+docker login --password \\\n+" + MASK + " db # don't")),
    (J("+docker login --password \\\n+abcdefgh db && echo 'ok'"),
     J("+docker login --password \\\n+" + MASK + " db && echo 'ok'")),
    ("for t in ['--password \\\\\\\\\\\\n  ' + '\\\\'*20000, 'x']:",
     "for t in ['--password \\\\\\\\\\\\n  ' + '\\\\'*20000, 'x']:"),
])
def test_code_kept_exactly(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_code_kept_in_rendering(tmp_path: Path) -> None:
    _kept(tmp_path, J("+docker login --password \\\n+abcdef','next item', 'x']"), "next item")
    _kept(tmp_path, J("+docker login --password \\\n+abcdefgh db && echo 'ok'"), "echo 'ok'")
    _kept(tmp_path, J("users' docker login --password \\\n  abcdefgh db # don't"), "# don't")


@pytest.mark.parametrize("text", [
    "token: one,two", "token: 1,2,3,4", "token: false,", "DB_PASSWORD=false", "password: none,", "password: nil,",
    "password=None,", "it's fine: don't 'quote' me", "the users' guide", J("the users' guide, it's 'ok'"),
])
def test_ordinary_text_kept(text: str) -> None:
    assert redact(text) == text

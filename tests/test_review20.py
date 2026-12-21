"""Regression tests for fix round 22 of 0.3.0 (Codex review 19).

B1 (regression since round 14): a glued punctuation-only quoted piece (prefix','Lemon7!xQ db) is
read as the gap between two strings in code when a later quote plausibly closes the next string.
Round 21 still accepted a later quote that opens a later shell argument or command (db; echo
'/tmp', db | grep '.*', db '--help'), one that follows more of the value (db]', db,', db)'), one
followed by a closing bracket nothing opened (db'], db')), and one that ends an enclosing
single-quoted string ('... prefix','Lemon7!xQ db'). None of these closes a following code string
now: a next string must not end in a blank or closing punctuation, and one holding a blank must
not be followed by a closing bracket no bracket before it opened (on the line, before the flag
included: ['--password \\\\\\n  abcdef', 'next item'] keeps), by list punctuation other than before
another string, or (with a single quote open before the flag) by the end of the text.

B2 (older gap): a possessive apostrophe followed by punctuation and a blank (users': docker ...,
users', docker ...) counted as an open single quote, which made a blank-only piece the gap between
two quoted arguments."""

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


def _heads(pre: str = "") -> list[tuple[str, str | None]]:
    """(head, None) for a plain serialized string, (head, "json") for a JSON object member; *pre*
    goes before the command (an enclosing quote, prose)."""
    out: list[tuple[str, str | None]] = []
    for mk in "+-":
        for ind, sp in (("", ""), ("  ", ""), ("\t", ""), ("", " ")):
            out.append((f"{pre}{ind}{mk}docker login --password \\\n{ind}{mk}{sp}", None))
        out.append((f"x\n{pre}{mk}docker login --password \\\n{mk}", "json"))
    out += [(f"{pre}docker login --password \\\n  ", None), (f"{pre}docker login --password \\\n\t", None)]
    return out


def _serialized(head: str, kind: str | None, value: str) -> list[str]:
    if kind == "json":
        return [J({"content": head + value}), J(J({"content": head + value}))]
    return [J(head + value), J(J(head + value))]


def _cases(values: list[str], pre: str = "") -> list[str]:
    return [t for v in values for h, k in _heads(pre) for t in _serialized(h, k, v)]


# ------------------------------------------------------------------ B1: a later quote that closes no code string

GAPS = (",", ";", ")", ":", "=", " + ", ", ", "||")
B1_REPORTED = ["prefix','Lemon7!xQ db]'", "prefix','Lemon7!xQ db,'", "prefix','Lemon7!xQ db']",
               "prefix';'Lemon7!xQ db)'", "prefix','Lemon7!xQ db; echo '/tmp'", "prefix','Lemon7!xQ db | grep '.*'",
               "prefix','Lemon7!xQ db '--help'", "prefix'='Lemon7!xQ db; echo '/tmp'"]
# what follows the password suffix: more of the value before the quote, a closing bracket nothing
# opened after it, a later command or argument that starts with a quote
TAILS = ["]{q}", ",{q}", "){q}", "}}{q}", ";{q}", "{q}]", "{q})", "{q}}}", "{q}]]", "{q})]",
         "; echo {q}/tmp{q}", " | grep {q}.*{q}", " {q}--help{q}", " {q}x y{q}", "; cat {q}a b{q}"]
B1_VARIANTS = [f"{start}{q}{gap}{q}{S} db{tail.format(q=q)}" for q in "'\"" for start in ("prefix", MASK)
               for gap in GAPS for tail in TAILS]


@pytest.mark.parametrize("text", _cases(B1_VARIANTS))
def test_b1_later_quote_masked(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and "prefix" not in out and MASK in out, out
    assert " db" in out
    assert redact(out) == out


# the string ends after the suffix: a string holding a blank follows only a list or dict gap
# ("," / ":") or a gap with blanks, so a compact "=", ";", ")" or "||" gap is shell quoting
B1_COMPACT_END = [f"{start}{q}{gap}{q}{S} {db}{q}" for q in "'\"" for start in ("prefix", MASK)
                  for gap in ("=", ";", ")", "||", "+") for db in ("db", "dbdb")]


@pytest.mark.parametrize("text", _cases(B1_COMPACT_END))
def test_b1_compact_gap_string_end_masked(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and "prefix" not in out and MASK in out, out
    assert redact(out) == out


# an enclosing single-quoted string ends after the suffix ('... prefix','Lemon7!xQ db')
B1_ENCLOSED = [f"{start}'{gap}'{S} db{end}" for start in ("prefix", MASK) for gap in GAPS for end in ("'", " x'")]


@pytest.mark.parametrize("text", _cases(B1_ENCLOSED, "'"))
def test_b1_enclosing_quote_masked(text: str) -> None:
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
        t = f"'{p}prefix','{S} db'"
        assert redact(J(t)) == J(f"'{p}{MASK} db'")
        assert redact(J(J(t))) == J(J(f"'{p}{MASK} db'"))


def test_b1_after_earlier_mask() -> None:
    for value in B1_REPORTED:
        t = f"token=[REDACTED] +docker login --password \\\n+{value}"
        for text in (J(t), J(J(t)), J({"content": t})):
            assert "Lemon7" not in redact(text)


@pytest.mark.parametrize("value", B1_REPORTED + ['prefix","Lemon7!xQ db"]', "prefix' + 'Lemon7!xQ db | grep 'x'"])
@pytest.mark.parametrize("mk", ["+", "-", ""])
@pytest.mark.parametrize("twice", [False, True])
def test_b1_rendering(tmp_path: Path, value: str, mk: str, twice: bool) -> None:
    text = J(f"{mk}docker login --password \\\n{mk or '  '}{value}")
    _check(tmp_path, J(text) if twice else text)


@pytest.mark.parametrize("twice", [False, True])
@pytest.mark.parametrize("mk", ["+", "-", ""])
def test_b1_rendering_enclosing_quote(tmp_path: Path, mk: str, twice: bool) -> None:
    text = J(f"'{mk}docker login --password \\\n{mk or '  '}prefix','{S} db'")
    _check(tmp_path, J(text) if twice else text)


@pytest.mark.parametrize("twice", [False, True])
def test_b1_rendering_object(tmp_path: Path, twice: bool) -> None:
    text = J({"content": f"x\ndocker login --password \\\n  prefix','{S} db; echo '/tmp'"})
    _check(tmp_path, J(text) if twice else text)


# ------------------------------------------------------------------ B2: possessive apostrophe and punctuation

B2_PREFIXES = ["users': ", "users', ", "the users'. ", "users'; "]
B2_VALUES = [f"prefix{piece}{S} db" for piece in ("' '", "'abc def'", "''", "','")]


@pytest.mark.parametrize("text", [t for pre in B2_PREFIXES for t in _cases(B2_VALUES, pre)])
def test_b2_possessive_punctuation(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and MASK in out, out
    assert " db" in out
    assert redact(out) == out


@pytest.mark.parametrize("pre", B2_PREFIXES)
@pytest.mark.parametrize("twice", [False, True])
def test_b2_rendering(tmp_path: Path, pre: str, twice: bool) -> None:
    text = J(f"{pre}docker login --password \\\n  prefix' '{S} db")
    _check(tmp_path, J(text) if twice else text)


# ------------------------------------------------------------------ guards: code and arguments stay readable

GUARDS = [f"abcdefgh{q}{gap}{q}next item{q}{end}" for q in "'\""
          for gap in (", ", ",", ": ", ":", " + ", " -> ", " || ", " = ")
          for end in ("", ", 'x'", ", 'x')", ", 'x']")]
GUARDS += [f"abcdefgh{q}), ({q}next item{q}{end}" for q in "'\"" for end in (")", "), ('x')", ")]")]
GUARDS += [f"abcdefgh{q}, {q}next item{q} and more" for q in "'\""]


@pytest.mark.parametrize("text", _cases(GUARDS))
def test_next_string_in_code_kept(text: str) -> None:
    out = redact(text)
    assert "abcdefgh" not in out and "next item" in out, out


@pytest.mark.parametrize("text", _cases([f"abcdefgh{q}{gap}{q}next{q}{end}" for q in "'\"" for gap in (",", ", ", ": ")
                                         for end in ("", "]", ")", "}", ", 'x']")]))
def test_single_word_next_string_kept(text: str) -> None:
    out = redact(text)
    assert "abcdefgh" not in out and "next" in out, out


LATER = [("abcdefgh db; echo '/tmp'", "echo '/tmp'"), ("abcdefgh | grep '.*'", "grep '.*'"),
         ("abcdefgh '--help'", "'--help'"), ("abcdefgh db && echo 'ok'", "echo 'ok'"),
         ("abcdefgh 'next argument'", "'next argument'")]


@pytest.mark.parametrize("text, keep", [(t, k) for v, k in LATER for t in _cases([v])])
def test_later_command_kept(text: str, keep: str) -> None:
    out = redact(text)
    assert "abcdefgh" not in out and MASK in out, out
    assert keep in out.replace('\\"', '"'), out


@pytest.mark.parametrize("text, expected", [
    # an argv list in code: the bracket before the flag is open
    ("['--password \\\\\\n  abcdefgh', 'next item']", "['--password \\\\\\n  " + MASK + "', 'next item']"),
    (J("x = ['--password \\\n  abcdefgh', 'next item']"), J("x = ['--password \\\n  " + MASK + "', 'next item']")),
    (J("+docker login --password \\\n+abcdef'), ('next item')"),
     J("+docker login --password \\\n+" + MASK + "'), ('next item')")),
    (J("+docker login --password \\\n+abcdef','next item', 'x'"),
     J("+docker login --password \\\n+" + MASK + "','next item', 'x'")),
    (J("+docker login --password \\\n+abcdef','next']"), J("+docker login --password \\\n+" + MASK + "','next']")),
    (J("+docker login --password \\\n+abcdef':'next'}"), J("+docker login --password \\\n+" + MASK + "':'next'}")),
    (J("+docker login --password \\\n+abcdefgh db; echo '/tmp'"),
     J("+docker login --password \\\n+" + MASK + " db; echo '/tmp'")),
    (J("+docker login --password \\\n+abcdefgh | grep '.*'"), J("+docker login --password \\\n+" + MASK + " | grep '.*'")),
])
def test_code_kept_exactly(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_multiword_string_before_unopened_bracket() -> None:
    """Accepted trade-off: a next string holding a blank followed by a closing bracket that nothing
    opened (abcdef','next item']) reads exactly like a password suffix and a later argument
    (prefix','Lemon7!xQ db']): its first word is masked with the value, the rest stays."""
    for q in "'\"":
        for end in ("]", ")"):
            t = J(f"+docker login --password \\\n+abcdef{q},{q}next item{q}{end}")
            assert redact(t) == J(f"+docker login --password \\\n+{MASK} item{q}{end}")


@pytest.mark.parametrize("text", [
    "the users', guide", "users': fine", "it's fine: don't 'quote' me", J("the users', guide, it's 'ok'"),
    "token: one,two", "password: none,",
])
def test_ordinary_text_kept(text: str) -> None:
    assert redact(text) == text


def test_code_kept_in_rendering(tmp_path: Path) -> None:
    _kept(tmp_path, J("+docker login --password \\\n+abcdef','next item', 'x']"), "next item")
    _kept(tmp_path, J("+docker login --password \\\n+abcdefgh db; echo '/tmp'"), "echo '/tmp'")
    _kept(tmp_path, J("users', docker login --password \\\n  abcdefgh db | grep '.*'"), "grep '.*'")

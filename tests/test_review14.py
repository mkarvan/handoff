"""Regression tests for fix round 16 of 0.3.0 (Codex review 13): a serialized diff continuation
whose value starts with a literal "[REDACTED]" followed by more of the secret (a round-14
regression), and the literal-value exemption ("false", "true", "none", ... with a trailing
"," / ";") that round 15 applied to credential assignments and keys (a round-15 regression)."""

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
    secret is shown verbatim."""
    for text in _all(tmp_path, script, output, True):
        assert MASK in text and "Error: login failed" in text
        for piece in pieces:
            assert piece not in text, (piece, text)
    for text in _all(tmp_path, script, output, False):
        assert secret in text


def _kept(tmp_path: Path, output: str, keep: str) -> None:
    for redact_ in (True, False):
        for text in _all(tmp_path, "cat cfg.yml; false", output + "\nError: login failed", redact_):
            assert keep in text, (keep, text)


# ------------------------------------------------------------------ 1: value starting with [REDACTED]

J = json.dumps
PREFIXED = [
    J("+docker login --password \\\n+" + MASK + "-Lemon7!xQ db"),
    J("-docker login --password \\\n-" + MASK + "-Lemon7!xQ db"),
    # same cause: indentation, tab, serialized twice, inside a JSON object, no dash after the mask
    J("  +docker login --password \\\n  +" + MASK + "-Lemon7!xQ db"),
    J("  -docker login --password \\\n  -" + MASK + "-Lemon7!xQ db"),
    J("\t+docker login --password \\\n\t+" + MASK + "-Lemon7!xQ db"),
    J(J("+docker login --password \\\n+" + MASK + "-Lemon7!xQ db")),
    J({"content": "x\n+docker login --password \\\n+" + MASK + "-Lemon7!xQ db"}),
    J("+docker login --password \\\n+" + MASK + "Lemon7!xQ db"),
]


@pytest.mark.parametrize("text", PREFIXED)
def test_redact_serialized_value_with_mask_prefix(text: str) -> None:
    out = redact(text)
    assert "Lemon7" not in out and MASK in out
    assert out.endswith(' db"') or out.endswith(' db\\""') or out.endswith(' db"}')
    assert redact(out) == out


@pytest.mark.parametrize("text", PREFIXED)
def test_serialized_value_with_mask_prefix_rendering(tmp_path: Path, text: str) -> None:
    _check(tmp_path, "git diff deploy.sh; false", text + "\nError: login failed", "Lemon7!xQ", ["Lemon7"])


@pytest.mark.parametrize("text", [
    J("+docker login --password \\\n+" + MASK + " db"),
    J("  +docker login --password \\\n  +" + MASK + " db"),
    J("+docker login --password \\\n+" + MASK),
    J({"content": "+docker login --password \\\n+" + MASK + "\nnext"}),
])
def test_serialized_whole_mask_value_idempotent(text: str) -> None:
    assert redact(text) == text


def test_serialized_plain_value_still_masked() -> None:
    out = redact(J("+docker login --password \\\n+Lemon7!xQ db"))
    assert "Lemon7" not in out and out.endswith("+" + MASK + ' db"')


# ------------------------------------------------------------------ 2: literals with a trailing separator

LITERAL_LINES = [
    "DB_PASSWORD=false;", "DB_PASSWORD=false;;", "DB_PASSWORD=true;;", "DB_PASSWORD: false;",
    "API_KEY: false,", "DB_PASSWORD=none;;", "+DB_PASSWORD=false;", "export DB_PASSWORD=false;",
    "DB_PASSWORD: false;;", "ACCESS_TOKEN: false,", "pwd: false;", "api_key: false,",
]


@pytest.mark.parametrize("line", LITERAL_LINES)
def test_redact_credential_literal_with_separator(line: str) -> None:
    key = line[: max(line.find("="), line.find(":")) + 1]
    expected = key + (" " if line[len(key):].startswith(" ") else "") + MASK
    assert redact(line) == expected
    assert redact(J(f"A=1\n{line}\nB=2")) == J(f"A=1\n{expected}\nB=2")


@pytest.mark.parametrize("line", LITERAL_LINES[:6])
def test_credential_literal_with_separator_rendering(tmp_path: Path, line: str) -> None:
    value = line.split("=", 1)[1] if "=" in line else line.split(": ", 1)[1]
    _check(tmp_path, "cat .env; false", f"cat .env\n{line}\nError: login failed", line, [value])
    serialized = J(f"A=1\n{line}\nB=2")
    _check(tmp_path, "cat cfg.json; false", f"{serialized}\nError: login failed", value, [value])


KEPT = ["token: false,", "token: false;", '  "token": false,', "token: one,two", "token: 1,2,3,4",
        "DB_PASSWORD=false", "password: false", "token=false", "TOKEN: true,"]


@pytest.mark.parametrize("text", KEPT)
def test_readable_literals_kept(text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize("group", [KEPT[i:i + 3] for i in range(0, len(KEPT), 3)])
def test_readable_literals_kept_in_rendering(tmp_path: Path, group: list[str]) -> None:
    # (three lines at a time: HANDOFF.md shows only the tail of a long output)
    for keep in group:
        _kept(tmp_path, "\n".join(group), keep.strip())

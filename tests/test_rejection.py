"""Rejected/denied tool calls are not failures (HANDOFF.md and --full agree)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import c_assistant, c_result, c_user, tool_use, write_jsonl, x_command, x_line

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.rejection import is_codex_text_refusal, is_rejection
from handoff.report import failures, file_changes, rejections, render
from handoff.transcript import render_transcript

# Verbatim shape of Claude Code 2.1.326's refusal in a non-interactive run.
DENIED_2_1_326 = (
    "Permission for this tool use was denied. It requires approval, and this session has no approval "
    "surface — nobody can answer a permission prompt here — so it was denied automatically. The action "
    "was NOT performed; do not claim it succeeded, and do not retry it: this action, and anything else "
    "that requires approval, will be denied the same way for the rest of this session. Tell the user what "
    "was blocked and why you needed it, then continue with the parts of the task that do not require "
    "approval. What required approval: {what}"
)
WRITE_DENIED = DENIED_2_1_326.format(
    what="Claude requested permissions to write to /w/calc.py, but you haven't granted it yet.")
BASH_DENIED = DENIED_2_1_326.format(what="This command requires approval")


@pytest.mark.parametrize("output", [
    WRITE_DENIED,
    BASH_DENIED,
    "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
    "the new_string was NOT written to the file). STOP what you are doing.",
    "The user doesn't want to take this action right now. STOP what you are doing.",
    "This command requires approval",
    "This Bash command contains multiple operations. The following parts require approval: rm -rf x",
    "find in '/' was blocked. For security, Claude Code may only search files in the allowed working "
    "directories for this session: '/w'.",
    "Dangerous rm operation detected: the target is the output of a command substitution (`$(...)` or "
    "backticks) and cannot be checked before the command runs. This requires explicit approval and cannot "
    "be auto-allowed by permission rules.",
    "Error: Operation blocked by hook: no writes to prod",
])
def test_known_denial_wordings(output: str) -> None:
    assert is_rejection(output, failed=True)


@pytest.mark.parametrize("output", [
    "bash: ./run.sh: Permission denied",
    " ! [rejected]        main -> main (fetch first)\nerror: failed to push some refs",
    "patch rejected: context mismatch",
    "FAILED test_x.py::test_a - AssertionError\n" + "x" * 400 + " requires approval",  # far from the start
    "Exit code 1\nconnection declined by peer",
])
def test_real_failures_are_not_denials(output: str) -> None:
    assert not is_rejection(output, failed=True)


def test_successful_output_mentioning_denial_is_not_a_denial() -> None:
    assert not is_rejection("ls in '/x' was blocked. For security, ... (quoted from docs)", failed=False)
    assert not is_rejection("This command requires approval", failed=False)
    # Codex plain-text refusal (no error flag) is a separate, Codex-only rule
    assert not is_rejection("exec command rejected by user", failed=False)
    assert is_codex_text_refusal("exec command rejected by user")
    assert not is_codex_text_refusal("Exit code 1\nexec command rejected by user")


def _denied_session(cwd: str) -> list[dict]:
    return [
        c_user(cwd, "Fix add() in calc.py and run the tests"),
        c_assistant(cwd, tool_use("e1", "Edit", file_path=f"{cwd}/calc.py",
                                  old_string="return a - b", new_string="return a + b")),
        c_user(cwd, [{"tool_use_id": "e1", "type": "tool_result", "content": WRITE_DENIED, "is_error": True}],
               toolUseResult="Error: " + WRITE_DENIED),
        c_assistant(cwd, tool_use("b1", "Bash", command="python3 -m pytest -q")),
        c_result(cwd, "b1", BASH_DENIED, is_error=True),
        c_assistant(cwd, tool_use("b2", "Bash", command="make lint")),
        c_result(cwd, "b2", "Exit code 2\nlint: 3 errors", is_error=True),
    ]


def test_claude_2_1_326_denials_are_not_failures(tmp_path: Path) -> None:
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", _denied_session("/w")))
    assert [f.command for f in failures(s)] == ["make lint"]
    rej = rejections(s, Path("/w"))
    assert [r.action for r in rej] == ["Edit: calc.py", "python3 -m pytest -q"]
    assert "write to /w/calc.py" in rej[0].reason and "This command requires approval" in rej[1].reason
    ch = file_changes(s, Path("/w"))
    assert ch.failed == ["calc.py"] and ch.rejected == ["calc.py"] and ch.confirmed == []

    md = render(s, None)
    failing = md.split("## Failing Tests & Commands")[1].split("## Open TODOs")[0]
    listed, denied = failing.split("**Rejected or denied by the user / permission system")
    assert "make lint" in listed and "pytest" not in listed and "calc.py" not in listed
    assert "`Edit: /w/calc.py`" in denied  # no git root: paths stay absolute
    assert "`python3 -m pytest -q`" in denied
    assert "`/w/calc.py` (rejected/denied; not applied)" in md
    prompt = md.split("## Next-Agent Prompt")[1]
    assert "fix the 1 failing command(s)" in prompt
    assert "2 action(s) were rejected or denied" in prompt and "do not retry them without the user's approval" in prompt


def test_only_denials_prompt_never_says_fix(tmp_path: Path) -> None:
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", _denied_session("/w")[:5]))
    md = render(s, None)
    assert "_No failing commands detected._" in md
    prompt = md.split("## Next-Agent Prompt")[1]
    assert "fix the" not in prompt and "2 action(s) were rejected or denied" in prompt


def test_no_denials_no_denial_text(tmp_path: Path) -> None:
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", _denied_session("/w")[:1] + _denied_session("/w")[5:]))
    md = render(s, None)
    assert "Rejected or denied" not in md and "rejected or denied" not in md


def test_transcript_agrees_with_summary(tmp_path: Path) -> None:
    log = write_jsonl(tmp_path / "s.jsonl", _denied_session("/w"))
    md = render_transcript(log, "claude")
    assert md.count(": REJECTED/DENIED") == 2 and md.count(": FAILED") == 1
    assert "- Rejected/denied: 2" in md and "- Failed: 1" in md


def test_codex_declined_and_plain_text_refusal(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-r.jsonl", [
        x_command("i1", "rm -rf build", "/w", exit_code=0, status="declined"),
        x_line("response_item", {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch",
                                 "input": "*** Begin Patch\n*** Update File: a.py\n@@\n-a\n+b\n*** End Patch"}),
        x_line("response_item", {"type": "custom_tool_call_output", "call_id": "p1",
                                 "output": "patch rejected by user"}),
        x_line("response_item", {"type": "function_call", "call_id": "c2", "name": "shell",
                                 "arguments": json.dumps({"command": ["bash", "-lc", "false"]})}),
        x_line("response_item", {"type": "function_call_output", "call_id": "c2",
                                 "output": json.dumps({"output": "", "metadata": {"exit_code": 1}})}),
    ]))
    assert [f.command for f in failures(s)] == ["false"]
    assert {r.action for r in rejections(s)} == {"rm -rf build", "apply_patch: a.py"}
    ch = file_changes(s, None)
    assert ch.confirmed == [] and ch.rejected == ["a.py"]

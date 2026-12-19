from datetime import datetime, timezone
from pathlib import Path

from conftest import c_assistant, c_result, c_user, text, tool_use, write_jsonl

from handoff.claude import parse_claude
from handoff.codex import parse_codex
from handoff.gitstate import capture
from handoff.report import failures, render, text_todos

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
SECTIONS = ["## Original Goal", "## What's Done", "## Files Changed", "## Failing Tests & Commands",
            "## Open TODOs", "## Usage / Rate Limit", "## Next-Agent Prompt"]


def test_claude_report(claude_log: Path, repo: Path) -> None:
    (repo / "src" / "login.py").write_text("x\n")
    (repo / "HANDOFF.md").write_text("old\n")
    md = render(parse_claude(claude_log), capture(repo), now=NOW)
    for s in SECTIONS:
        assert s in md
    assert md.index("## Original Goal") < md.index("## Next-Agent Prompt")
    assert "- **Generated:** 2026-12-19T12:00:00Z" in md
    assert "- **Git branch:** `feature/login`" in md
    assert "- **Usage/rate limit detected:** yes" in md
    assert "> Add a login form with validation to the app" in md
    assert "- also make the button blue" in md
    assert "Files edited (2): `src/app.py`, `src/login.py`" in md
    assert "?? src/login.py" in md and "HANDOFF.md" not in md.split("## Files Changed")[1].split("##")[0]
    assert "`pytest -q tests/test_login.py`" in md and "[exit 1]" in md and "1 failed, 3 passed" in md
    assert "[in_progress] Fix empty-password validation" in md and "[pending] Add CSRF token" in md
    assert "Create login form" not in md.split("## Open TODOs")[1]
    assert "- Fix the empty password check" in md and "- wire the blue button style" in md


def test_codex_report_without_git(codex_log: Path) -> None:
    md = render(parse_codex(codex_log), None, now=NOW)
    assert "git status" not in md and "Git branch:** `main`" in md
    assert "`src/api.py`" in md and "`src/new.py`" in md
    assert "No module named 'tenacity'" in md and "[exit 2]" in md
    assert "used_percent=100.0" in md


def test_next_prompt_is_single_line(claude_log: Path) -> None:
    md = render(parse_claude(claude_log), None, now=NOW)
    block = md.split("## Next-Agent Prompt")[1].split("```text\n")[1].split("\n```")[0]
    assert "\n" not in block
    assert block.startswith("Read HANDOFF.md") and "Add a login form" in block
    assert "1 failing command(s)" in block and "open TODO(s)" in block


def test_failures_dedup_and_later_pass(tmp_path: Path) -> None:
    cwd = "/w"
    entries = []
    for i, (out, err) in enumerate([("Exit code 1\nboom 1", True), ("Exit code 1\nboom 2", True),
                                    ("ok", False)]):
        entries += [c_assistant(cwd, tool_use(f"t{i}", "Bash", command="make test")),
                    c_result(cwd, f"t{i}", out, is_error=err)]
    entries += [c_assistant(cwd, tool_use("e", "Edit", file_path="/w/a.py")),
                c_result(cwd, "e", "<tool_use_error>String to replace not found</tool_use_error>", is_error=True),
                c_assistant(cwd, tool_use("r", "Bash", command="rm -rf /")),
                c_result(cwd, "r", "The user doesn't want to proceed with this tool use.", is_error=True)]
    fails = failures(parse_claude(write_jsonl(tmp_path / "s.jsonl", entries)))
    assert [(f.command, f.later_passed) for f in fails] == [("make test", True), ("Edit: /w/a.py", False)]
    assert "boom 2" in fails[0].error and "boom 1" not in fails[0].error


def test_text_todos() -> None:
    msg = ("Done with step one.\n- [ ] write docs\nTODO: bump version\n\n## Next steps\n"
           "1. Run the linter\n2. Open a PR\n\nThanks!\n- not a todo")
    assert text_todos(["old - [ ] stale", msg]) == ["write docs", "bump version", "Run the linter", "Open a PR"]


def test_empty_session(tmp_path: Path) -> None:
    md = render(parse_claude(write_jsonl(tmp_path / "s.jsonl", [c_user("/w", "<command-name>/x</command-name>")])), None, now=NOW)
    assert "_No user prompt found" in md and "_No open TODOs found._" in md
    assert "No usage/rate-limit signal" in md and "Usage/rate limit detected:** no" in md


def test_long_goal_is_clipped(tmp_path: Path) -> None:
    md = render(parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_user("/w", "x" * 5000), c_assistant("/w", text("ok"))])), None, now=NOW)
    assert "x" * 2100 not in md and "…" in md

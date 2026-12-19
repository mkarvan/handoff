from pathlib import Path

from conftest import CLAUDE_SID, c_assistant, c_result, c_user, claude_entries, text, tool_use, write_jsonl

from handoff.claude import parse_claude


def test_parses_metadata_and_prompts(claude_log: Path, repo: Path) -> None:
    s = parse_claude(claude_log)
    assert (s.tool, s.id, s.cwd, s.version, s.git_branch) == (
        "claude", CLAUDE_SID, str(repo), "2.1.326", "feature/login")
    # slash-command / caveat / tool_result entries are not prompts
    assert s.user_prompts == ["Add a login form with validation to the app", "also make the button blue"]


def test_tool_calls_and_results(claude_log: Path, repo: Path) -> None:
    s = parse_claude(claude_log)
    kinds = {c.name: c.kind for c in s.calls}
    assert kinds == {"Read": "read", "Edit": "edit", "Write": "edit", "Bash": "shell", "TodoWrite": "todo"}
    edited = [f for c in s.calls if c.kind == "edit" for f in c.files]
    assert edited == [f"{repo}/src/app.py", f"{repo}/src/login.py"]
    bash = s.results["toolu_4"]
    assert bash.failed and bash.exit_code == 1 and "AssertionError" in bash.output
    assert not s.results["toolu_2"].failed


def test_todos_and_rate_limit(claude_log: Path) -> None:
    s = parse_claude(claude_log)
    assert [(t.text, t.open) for t in s.todos] == [
        ("Create login form", False), ("Fix empty-password validation", True), ("Add CSRF token", True)]
    assert any("hit your limit" in e for e in s.limit_evidence)
    # the API error message must not count as an assistant summary
    assert not any("hit your limit" in t for t in s.assistant_texts)


def test_task_tools_and_plan(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_user(cwd, "go"),
        c_assistant(cwd, tool_use("t1", "TaskCreate", subject="Write parser", description="d")),
        c_assistant(cwd, tool_use("t2", "TaskCreate", subject="Write tests", description="d")),
        c_assistant(cwd, tool_use("t3", "TaskUpdate", taskId="1", status="completed")),
        c_assistant(cwd, tool_use("t4", "ExitPlanMode", plan="# Plan\n- [ ] Ship it\n- [x] Design")),
    ]))
    assert [(t.text, t.status) for t in s.todos] == [
        ("Write parser", "completed"), ("Write tests", "pending"), ("Ship it", "pending"), ("Design", "completed")]


def test_malformed_lines_and_sidechains_skipped(tmp_path: Path) -> None:
    cwd = "/w"
    entries = claude_entries(cwd) + [c_user(cwd, "subagent prompt", isSidechain=True)]
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", entries, ['{"broken": ', "not json", "[1,2]"]))
    assert s.malformed_lines == 3
    assert "subagent prompt" not in s.user_prompts
    assert s.user_prompts[0].startswith("Add a login form")


def test_plain_assistant_discussion_of_rate_limits_is_not_evidence(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_user(cwd, "add rate limit handling for 429 responses"),
        c_assistant(cwd, text("Added a retry on HTTP 429 with a rate limit backoff and quota check.")),
        c_assistant(cwd, tool_use("t", "Bash", command="grep -r 'usage limit' .")),
        c_result(cwd, "t", "src/x.py: raise UsageLimitError('usage limit reached')"),
    ]))
    assert s.limit_evidence == []


def test_string_and_list_tool_result_content(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t", "Bash", command="make")),
        c_user(cwd, [{"tool_use_id": "t", "type": "tool_result", "is_error": True,
                      "content": [{"type": "text", "text": "Exit code 2\nmake: *** [all] Error 2"}]}],
               toolUseResult="Error: Exit code 2"),
    ]))
    assert s.results["t"].exit_code == 2 and s.results["t"].failed

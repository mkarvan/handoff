from pathlib import Path

from conftest import CLAUDE_SID, c_assistant, c_result, c_user, claude_entries, text, tool_use, write_jsonl

from handoff.claude import parse_claude
from handoff.report import failures, file_changes, render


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
    assert any("hit your limit" in e for e in s.limit_evidence) and s.limit_confirmed
    # the API error message must not count as an assistant summary
    assert not any("hit your limit" in t for t in s.assistant_texts)


def test_task_tools_and_plan_use_result_ids(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_user(cwd, "go"),
        c_assistant(cwd, tool_use("t1", "TaskCreate", subject="Write parser", description="d")),
        c_result(cwd, "t1", "Task #7 created successfully: Write parser", task={"id": "7", "subject": "Write parser"}),
        c_assistant(cwd, tool_use("t2", "TaskCreate", subject="Write tests", description="d")),
        c_result(cwd, "t2", "Task #12 created successfully: Write tests"),
        c_assistant(cwd, tool_use("t3", "TaskUpdate", taskId="7", status="completed")),
        c_result(cwd, "t3", "Updated task #7 status"),
        c_assistant(cwd, tool_use("t4", "ExitPlanMode", plan="# Plan\n- [ ] Ship it\n- [x] Design")),
        c_result(cwd, "t4", "User has approved your plan."),
    ]))
    assert [(t.text, t.status) for t in s.todos] == [
        ("Write parser", "completed"), ("Write tests", "pending"), ("Ship it", "pending"), ("Design", "completed")]


def test_task_ids_are_not_invented_sequentially(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t1", "TaskCreate", subject="A")),
        c_result(cwd, "t1", "Task #5 created successfully: A"),
        # an update for "1" must not hit task A just because A was the first created
        c_assistant(cwd, tool_use("t2", "TaskUpdate", taskId="1", status="completed")),
        c_result(cwd, "t2", "Updated task #1 status"),
    ]))
    assert ("A", "pending") in [(t.text, t.status) for t in s.todos]
    assert ("Task #1", "completed") in [(t.text, t.status) for t in s.todos]  # resumed-session task


def test_failed_task_mutations_are_not_applied(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t1", "TaskCreate", subject="Keep me")),
        c_result(cwd, "t1", "Task #1 created successfully: Keep me"),
        c_assistant(cwd, tool_use("t2", "TaskUpdate", taskId="1", status="completed")),
        c_result(cwd, "t2", "<tool_use_error>Task not found</tool_use_error>", is_error=True),
        c_assistant(cwd, tool_use("t3", "TaskCreate", subject="Never created")),
        c_result(cwd, "t3", "<tool_use_error>Invalid input</tool_use_error>", is_error=True),
        c_assistant(cwd, tool_use("t4", "ExitPlanMode", plan="- [ ] rejected plan item")),
        c_result(cwd, "t4", "The user doesn't want to proceed with this tool use.", is_error=True),
        c_assistant(cwd, tool_use("t5", "TaskCreate", subject="No result yet")),
    ]))
    assert [(t.text, t.status) for t in s.todos] == [("Keep me", "pending")]


def test_resumed_session_update_for_unknown_task(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t1", "TaskUpdate", taskId="3", status="in_progress", subject="Carry on")),
        c_result(cwd, "t1", "Updated task #3"),
    ]))
    assert [(t.text, t.status) for t in s.todos] == [("Carry on", "in_progress")]


def test_unanswered_todowrite_is_kept_as_unconfirmed(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t", "TodoWrite", todos=[{"content": "x", "status": "pending"}]))]))
    assert s.todos == []
    assert [(t.text, t.status) for t in s.unconfirmed_todos] == [("x", "pending")]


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
        c_assistant(cwd, text("When the server replies `usage limit reached` the client now waits. "
                              "I also documented that \"You've hit your limit\" banners are retried.")),
        c_assistant(cwd, tool_use("t", "Bash", command="grep -r 'usage limit' .")),
        c_result(cwd, "t", "src/x.py: raise UsageLimitError('usage limit reached')"),
    ]))
    assert s.limit_evidence == []


def test_short_limit_banner_in_assistant_text_is_possible_evidence(tmp_path: Path) -> None:
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant("/w", text("You've hit your limit · resets 3pm (Europe/Berlin)"))]))
    assert s.limit_evidence and not s.limit_confirmed


def test_string_and_list_tool_result_content(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t", "Bash", command="make")),
        c_user(cwd, [{"tool_use_id": "t", "type": "tool_result", "is_error": True,
                      "content": [{"type": "text", "text": "Exit code 2\nmake: *** [all] Error 2"}]}],
               toolUseResult="Error: Exit code 2"),
    ]))
    assert s.results["t"].exit_code == 2 and s.results["t"].failed


def test_string_tool_use_result_with_empty_content(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("t", "Bash", command="make")),
        c_user(cwd, [{"tool_use_id": "t", "type": "tool_result", "is_error": True, "content": ""}],
               toolUseResult="Exit code 4\nboom"),
    ]))
    assert s.results["t"].exit_code == 4 and "boom" in s.results["t"].output


# ------------------------------------------------------ bashEditDiff (#9)


def test_bash_edit_diff_files_are_confirmed_edits(tmp_path: Path) -> None:
    cwd = "/w"
    diff = {"files": [
        {"filePath": "/w/scripts/gen.sh", "hunks": [{"oldStart": 1, "oldLines": 0, "newStart": 1, "newLines": 3,
                                                      "lines": ["+a", "+b", "+c"]}], "created": True},
        {"filePath": "notes/plan.md", "hunks": [], "created": False},
        {"filePath": None}, "junk",
    ], "moreFiles": 0, "changedFiles": ["/w/scripts/gen.sh", "notes/plan.md"]}
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("b1", "Bash", command="./generate.sh")),
        c_result(cwd, "b1", "", stdout="", stderr="", interrupted=False, isImage=False,
                 noOutputExpected=False, bashEditDiff=diff),
        c_assistant(cwd, tool_use("b2", "Bash", command="ls")),
        c_result(cwd, "b2", "x", bashEditDiff="not a dict"),
    ]))
    (call, _) = s.calls
    assert call.kind == "shell" and s.results["b1"].files == ["/w/scripts/gen.sh", "notes/plan.md"]
    assert file_changes(s, Path("/w")).confirmed == ["scripts/gen.sh", "notes/plan.md"]
    md = render(s, None)
    assert "`./generate.sh`" in md and "/w/scripts/gen.sh" in md


# --------------------------------------------------- edit status (#12)


def test_failed_and_rejected_edits_are_not_reported_as_done(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("e1", "Edit", file_path="/w/ok.py", old_string="a", new_string="b")),
        c_result(cwd, "e1", "The file has been updated.", filePath="/w/ok.py"),
        c_assistant(cwd, tool_use("e2", "Edit", file_path="/w/bad.py", old_string="a", new_string="b")),
        c_result(cwd, "e2", "<tool_use_error>String to replace not found</tool_use_error>", is_error=True),
        c_assistant(cwd, tool_use("e3", "Write", file_path="/w/rejected.py", content="x")),
        c_result(cwd, "e3", "The user doesn't want to proceed with this tool use.", is_error=True),
        c_assistant(cwd, tool_use("e4", "Write", file_path="/w/pending.py", content="x")),
    ]))
    ch = file_changes(s, Path("/w"))
    assert ch.confirmed == ["ok.py"]
    assert ch.failed == ["bad.py", "rejected.py"]
    assert ch.unconfirmed == ["pending.py"]
    md = render(s, None)
    assert "Files edited (1): `/w/ok.py`" in md
    assert "Edits that failed or were rejected (2)" in md and "Edits with no recorded result (1)" in md


def test_glob_and_grep_patterns_are_searches_not_files(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        c_assistant(cwd, tool_use("g1", "Glob", pattern="**/*.py")),
        c_result(cwd, "g1", "/w/a.py"),
        c_assistant(cwd, tool_use("g2", "Grep", pattern="TODO", path="/w/src")),
        c_result(cwd, "g2", "/w/src/x.py"),
        c_assistant(cwd, tool_use("r1", "Read", file_path="/w/a.py")),
        c_result(cwd, "r1", "1\tx"),
    ]))
    assert [c.kind for c in s.calls] == ["search", "search", "read"]
    md = render(s, None)
    assert "Files inspected (1): `/w/a.py`" in md
    assert "Searches (2): `**/*.py`, `TODO in /w/src`" in md


# ---------------------------------------------- malformed shapes (#17)


def test_malformed_nested_types_do_not_crash(tmp_path: Path) -> None:
    cwd = "/w"
    s = parse_claude(write_jsonl(tmp_path / "s.jsonl", [
        {"type": "user", "sessionId": 12, "cwd": None, "message": {"content": [{"type": "text", "text": 5}]}},
        {"type": "user", "message": "not a dict"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": ["x"]},
                                                      {"type": "tool_use", "id": None, "name": None, "input": "s"}]}},
        {"type": "assistant", "message": {"content": "plain string reply"}},
        c_user(cwd, [{"type": "tool_result", "tool_use_id": 3, "content": {"weird": True}}], toolUseResult=["list"]),
        c_assistant(cwd, tool_use("t", "TodoWrite", todos="nope")),
        c_assistant(cwd, tool_use("t2", "TaskUpdate", taskId=None)),
        {"type": "system", "content": None},
        c_user(cwd, "real prompt"),
    ]))
    assert s.user_prompts == ["real prompt"]
    assert "plain string reply" in s.assistant_texts


def test_invalid_utf8_lines_are_counted(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "s.jsonl", [c_user("/w", "hello")])
    with path.open("ab") as fh:
        fh.write(b'{"type": "user", "message": {"role": "user", "content": "caf\xe9 \xff"}}\n')
    s = parse_claude(path)
    assert s.undecodable_lines == 1 and s.malformed_lines == 0
    assert len(s.user_prompts) == 2 and "�" in s.user_prompts[1]
    assert "invalid UTF-8" in render(s, None)


def test_failure_dedup_uses_full_command_identity(tmp_path: Path) -> None:
    cwd = "/w"
    entries = [
        c_assistant(cwd, tool_use("a", "Bash", command="cd pkg\nmake test")),
        c_result(cwd, "a", "Exit code 1\nboom", is_error=True),
        c_assistant(cwd, tool_use("b", "Bash", command="cd pkg\nmake lint")),
        c_result(cwd, "b", "ok"),
    ]
    fails = failures(parse_claude(write_jsonl(tmp_path / "s.jsonl", entries)))
    # same first line, different command: the lint success must not resolve the test failure
    assert len(fails) == 1 and not fails[0].later_passed
    assert fails[0].command == "cd pkg (+1 more line(s))"

import json
from pathlib import Path

from conftest import (
    CODEX170_SID,
    CODEX_SID,
    GOAL_170,
    HARNESS_TEXT,
    TS,
    codex170_entries,
    codex_entries,
    write_jsonl,
    x_command,
    x_exec_call,
    x_exec_output,
    x_item,
    x_line,
    x_msg,
    x_token_count,
)

from handoff.codex import _parse_output, parse_codex, patch_files
from handoff.models import MAX_OUTPUT_CHARS
from handoff.report import failures, file_changes, render


def _line(kind: str, payload: dict) -> dict:
    return {"timestamp": TS, "type": kind, "payload": payload}


# ----------------------------------------------------------- legacy schema


def test_parses_metadata_and_prompts(codex_log: Path, repo: Path) -> None:
    s = parse_codex(codex_log)
    assert (s.tool, s.id, s.cwd, s.version, s.git_branch) == ("codex", CODEX_SID, str(repo), "0.170.0", "main")
    assert s.user_prompts == ["Refactor the API client and add retries"]  # no AGENTS.md/env context
    assert s.assistant_texts == ["Client extracted; retries pending a dependency decision."]  # not duplicated


def test_calls_patch_plan_and_failures(codex_log: Path) -> None:
    s = parse_codex(codex_log)
    by_id = {c.id: c for c in s.calls}
    assert by_id["call_1"].kind == "shell" and by_id["call_1"].reads == ["src/api.py"]
    assert by_id["call_2"].kind == "edit" and by_id["call_2"].files == ["src/api.py", "src/new.py"]
    assert by_id["call_4"].summary == "pytest -q"
    assert s.results["call_4"].exit_code == 2 and s.results["call_4"].failed
    assert not s.results["call_1"].failed
    assert [(t.text, t.open) for t in s.todos] == [
        ("Extract client class", False), ("Add retry with backoff", True), ("Update docs", True)]


def test_rate_limit_from_token_count_and_error(codex_log: Path) -> None:
    s = parse_codex(codex_log)
    assert any("used_percent=100.0" in e for e in s.limit_evidence)
    assert any("hit your usage limit" in e for e in s.limit_evidence)
    assert s.limit_confirmed


def test_response_item_fallback_and_shell_patch(tmp_path: Path) -> None:
    heredoc = "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: a.py\n*** Move to: b.py\n*** End Patch\nEOF"
    s = parse_codex(write_jsonl(tmp_path / "rollout-x.jsonl", [
        _line("session_meta", {"id": "sid", "cwd": "/w"}),
        _line("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "do it"}]}),
        _line("response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}),
        _line("response_item", {"type": "function_call", "name": "shell", "call_id": "c1",
                                "arguments": json.dumps({"command": ["bash", "-lc", heredoc]})}),
        _line("response_item", {"type": "function_call", "name": "shell", "call_id": "c2",
                                "arguments": json.dumps({"command": ["bash", "-lc", "echo hi > notes.txt 2>&1"]})}),
        _line("response_item", {"type": "function_call_output", "call_id": "c2", "output": "Process exited with code 1"}),
    ], ["{bad json"]))
    assert s.user_prompts == ["do it"] and s.assistant_texts == ["done"]
    assert s.calls[0].kind == "edit" and s.calls[0].files == ["a.py", "b.py"]
    assert s.calls[1].kind == "shell" and s.calls[1].files == ["notes.txt"]
    assert s.results["c2"].exit_code == 1
    assert s.malformed_lines == 1


def test_missing_meta_falls_back_to_filename_id(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / f"rollout-2026-12-19T10-00-00-{CODEX_SID}.jsonl", ["just a string"]))
    assert s.id == CODEX_SID and s.malformed_lines == 1


def test_patch_files() -> None:
    assert patch_files("*** Add File: x\n*** Delete File: y\n") == ["x", "y"]


def test_entries_fixture_roundtrip() -> None:
    for e in codex_entries("/w") + codex170_entries("/w"):
        assert {"timestamp", "type", "payload"} <= set(e)


# ----------------------------------------------- 0.170 schema (P0: #1, #2, #10)


def test_170_single_real_prompt_excludes_harness(codex170_log: Path, repo: Path) -> None:
    s = parse_codex(codex170_log)
    assert s.id == CODEX170_SID and s.cwd == str(repo) and s.version == "0.170.0"
    assert s.user_prompts == [GOAL_170]
    assert HARNESS_TEXT not in "\n".join(s.user_prompts)
    assert s.assistant_texts[-1].startswith("The retry test times out.")
    assert s.assistant_count == 2  # item AgentMessages, not duplicated by response_item copies


def test_170_harness_never_becomes_goal_without_user_message_items(tmp_path: Path) -> None:
    # only response_item messages: harness provenance must be dropped, user provenance kept
    s = parse_codex(write_jsonl(tmp_path / "rollout-a.jsonl", [
        x_line("session_meta", {"id": "s", "cwd": "/w"}),
        x_msg("user", "Looks like a perfectly normal request", provenance=["harness"]),
        x_msg("user", "real ask", provenance=["user"]),
        x_msg("user", "<environment_context>x</environment_context>", "second block", provenance=["harness", "user"]),
    ]))
    assert s.user_prompts == ["real ask", "second block"]


def test_170_harness_text_echoed_as_user_message_item_is_excluded(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-b.jsonl", [
        x_msg("user", "Injected by the harness", provenance=["harness"]),
        x_item({"type": "UserMessage", "id": "u0", "content": [{"type": "text", "text": "Injected by the harness"}]}),
        x_item({"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "fix the bug"}]}),
    ]))
    assert s.user_prompts == ["fix the bug"]


def test_170_command_executions_are_shell_calls_with_failures(codex170_log: Path, repo: Path) -> None:
    s = parse_codex(codex170_log)
    shells = [c for c in s.calls if c.kind == "shell"]
    assert [c.summary for c in shells] == [
        "cat src/upload.py tests/test_upload.py", "rg retry src", "pytest -q tests/test_upload.py"]
    assert all(c.cwd == str(repo) for c in shells)
    pytest_call = shells[-1]
    res = s.results[pytest_call.id]
    assert res.exit_code == 1 and res.failed and "TimeoutError" in res.output
    fails = failures(s)
    assert [f.command for f in fails] == ["pytest -q tests/test_upload.py"]
    assert "[exit 1]" in fails[0].error


def test_170_exec_wrappers_not_double_counted(codex170_log: Path) -> None:
    s = parse_codex(codex170_log)
    names = [c.name for c in s.calls]
    # wrappers A and B are replaced by their 3 CommandExecution children; C (no children) stays
    assert names.count("exec_command") == 3
    assert names.count("exec") == 1
    (wrapper,) = [c for c in s.calls if c.name == "exec"]
    assert wrapper.kind == "other" and "web.search" in wrapper.summary
    assert not s.results[wrapper.id].failed


def test_170_parsed_cmd_reads_and_searches(codex170_log: Path) -> None:
    s = parse_codex(codex170_log)
    reads = [r for c in s.calls for r in c.reads]
    searches = [q for c in s.calls for q in c.searches]
    assert reads == ["src/upload.py", "tests/test_upload.py"]
    assert searches == ["retry in src"]
    assert not any(c.files for c in s.calls)


def test_170_report_end_to_end(codex170_log: Path) -> None:
    md = render(parse_codex(codex170_log), None)
    assert f"> {GOAL_170}" in md and HARNESS_TEXT not in md
    assert "`pytest -q tests/test_upload.py`" in md and "TimeoutError" in md
    assert "fix the 1 failing command(s)" in md
    assert "- Raise the upload timeout" in md


def test_custom_tool_output_array_is_normalized() -> None:
    res = _parse_output([{"type": "input_text", "text": "Exit code: 3"}, {"type": "input_text", "text": "boom\nline2"}])
    assert res.output == "Exit code: 3\nboom\nline2"
    assert res.exit_code == 3 and res.failed
    assert "{'type'" not in res.output and "\\n" not in res.output
    assert _parse_output("plain text").output == "plain text"
    assert _parse_output({"output": "x", "metadata": {"exit_code": 0}}).exit_code == 0
    assert _parse_output(json.dumps({"output": "x", "metadata": {"exit_code": "7"}})).exit_code == 7
    assert _parse_output({"content": "x", "success": False}).failed
    assert _parse_output(None).output == ""


def test_wrapper_without_children_uses_array_output_exit_code(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-c.jsonl", [
        x_exec_call("c1", "doSomething()"),
        x_exec_output("c1", "Exit code: 2", "kaboom"),
    ]))
    (call,) = s.calls
    assert s.results[call.id].exit_code == 2 and "kaboom" in s.results[call.id].output


def test_legacy_shell_call_completed_by_command_execution_is_not_duplicated(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-d.jsonl", [
        _line("response_item", {"type": "function_call", "name": "shell", "call_id": "call_9",
                                "arguments": json.dumps({"command": ["bash", "-lc", "make"], "workdir": "/w"})}),
        x_command("call_9", "make", "/w", exit_code=2, output="make: *** Error 2"),
        _line("response_item", {"type": "function_call_output", "call_id": "call_9", "output": "Exit code: 2"}),
    ]))
    assert len(s.calls) == 1 and s.results["call_9"].exit_code == 2


def test_repeated_raw_ids_do_not_collide(tmp_path: Path) -> None:
    # redacted/odd logs may reuse ids; each CommandExecution must keep its own result
    s = parse_codex(write_jsonl(tmp_path / "rollout-e.jsonl", [
        x_exec_call("same", "a"), x_command("dup", "true", "/w"), x_exec_output("same", "ok"),
        x_exec_call("same", "b"), x_command("dup", "false", "/w", exit_code=1), x_exec_output("same", "bad"),
    ]))
    assert [c.summary for c in s.calls] == ["true", "false"]
    assert [s.results[c.id].failed for c in s.calls] == [False, True]


def test_declined_command_is_not_a_failure(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-f.jsonl", [
        x_command("i1", "rm -rf build", "/w", exit_code=0, status="declined")]))
    assert failures(s) == []


# --------------------------------------------- result merging (#11, #12)


def _patch_entries(order: str) -> list[dict]:
    patch = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-a\n+b\n*** End Patch"
    call = _line("response_item", {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch", "input": patch})
    end = _line("event_msg", {"type": "patch_apply_end", "call_id": "p1", "success": False,
                              "stderr": "patch rejected: context mismatch"})
    out = _line("response_item", {"type": "custom_tool_call_output", "call_id": "p1",
                                  "output": json.dumps({"output": "Done", "metadata": {"exit_code": 0}})})
    return [call, end, out] if order == "end-first" else [call, out, end]


def test_failed_patch_not_overwritten_by_later_output(tmp_path: Path) -> None:
    for order in ("end-first", "output-first"):
        s = parse_codex(write_jsonl(tmp_path / f"rollout-{order}.jsonl", _patch_entries(order)))
        res = s.results["p1"]
        assert res.failed, order
        assert "context mismatch" in res.output, order
        changes = file_changes(s, None)
        assert changes.confirmed == [] and changes.failed == ["src/a.py"], order


def test_successful_patch_end_supersedes_text_failure(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-g.jsonl", [
        _line("response_item", {"type": "custom_tool_call", "call_id": "p", "name": "apply_patch",
                                "input": "*** Begin Patch\n*** Add File: n.py\n+x\n*** End Patch"}),
        _line("response_item", {"type": "custom_tool_call_output", "call_id": "p", "output": "error: maybe?"}),
        _line("event_msg", {"type": "patch_apply_end", "call_id": "p", "success": True, "changes": {"n.py": {}}}),
    ]))
    assert not s.results["p"].failed
    assert file_changes(s, None).confirmed == ["n.py"]


def test_apply_patch_failure_text_and_unanswered_patch(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-h.jsonl", [
        _line("response_item", {"type": "custom_tool_call", "call_id": "p", "name": "apply_patch",
                                "input": "*** Begin Patch\n*** Update File: bad.py\n*** End Patch"}),
        _line("response_item", {"type": "custom_tool_call_output", "call_id": "p",
                                "output": "apply_patch verification failed: no such file"}),
        _line("response_item", {"type": "custom_tool_call", "call_id": "q", "name": "apply_patch",
                                "input": "*** Begin Patch\n*** Add File: pending.py\n*** End Patch"}),
    ]))
    ch = file_changes(s, None)
    assert ch.confirmed == [] and ch.failed == ["bad.py"] and ch.unconfirmed == ["pending.py"]


def test_shell_merely_mentioning_apply_patch_is_not_an_edit(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-i.jsonl", [
        _line("response_item", {"type": "function_call", "name": "shell", "call_id": "c",
                                "arguments": json.dumps({"command": ["bash", "-lc", "grep -rn apply_patch src/"]})}),
    ]))
    assert s.calls[0].kind == "shell" and s.calls[0].files == []


# ----------------------------------------- structured rate limits (#25)


def test_structured_rate_limit_fields(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-j.jsonl", [x_token_count(reached="primary")]))
    assert s.limit_confirmed and any("rate_limit_reached_type=primary" in e for e in s.limit_evidence)
    s = parse_codex(write_jsonl(tmp_path / "rollout-k.jsonl", [x_token_count(spend=True)]))
    assert any("spend_control_reached" in e for e in s.limit_evidence)
    s = parse_codex(write_jsonl(tmp_path / "rollout-l.jsonl", [x_token_count(primary=12.5), x_token_count()]))
    assert s.limit_evidence == []


def test_assistant_quoting_limit_message_is_not_evidence(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-m.jsonl", [
        x_item({"type": "AgentMessage", "id": "a", "content": [{"type": "Text", "text":
                "I added handling so that when the API says \"usage limit reached\" we back off and retry."}]}),
    ]))
    assert s.limit_evidence == []


# -------------------------------------------- malformed shapes (#17, #18)


def test_malformed_nested_types_do_not_crash(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / "rollout-n.jsonl", [
        _line("session_meta", {"meta": None, "id": 5, "cwd": ["x"], "git": "nope"}),
        _line("turn_context", {"cwd": None}),
        _line("event_msg", {"type": "token_count", "rate_limits": {"primary": {"used_percent": "lots"},
                                                                    "secondary": None}}),
        _line("event_msg", {"type": "token_count", "rate_limits": "x"}),
        _line("event_msg", {"type": "item_completed", "item": None}),
        _line("event_msg", {"type": "item_completed", "item": {"type": "CommandExecution", "command": None,
                                                               "exit_code": "1", "parsed_cmd": "bad"}}),
        _line("event_msg", {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"text": 7}]}}),
        _line("event_msg", {"type": "exec_command_end", "call_id": None, "exit_code": "nan"}),
        _line("event_msg", {"type": "user_message", "message": {"not": "a string"}}),
        _line("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": None}],
                                "internal_chat_message_metadata_passthrough": {"content_item_metadata": "bad"}}),
        _line("response_item", {"type": "function_call", "name": "update_plan", "call_id": "u",
                                "arguments": json.dumps({"plan": [{"step": 3, "status": None}, "junk"]})}),
        _line("response_item", {"type": "custom_tool_call_output", "call_id": None, "output": 42}),
        {"type": "event_msg", "payload": "not a dict"},
    ]))
    assert s.id == "5"
    assert s.malformed_lines == 0


def test_large_outputs_are_bounded(tmp_path: Path) -> None:
    big = "x" * 200_000 + "\nFINAL LINE"
    s = parse_codex(write_jsonl(tmp_path / "rollout-o.jsonl", [
        x_command("i", "make", "/w", exit_code=1, output=big)]))
    (res,) = s.results.values()
    assert len(res.output) <= MAX_OUTPUT_CHARS + 1 and res.output.endswith("FINAL LINE")

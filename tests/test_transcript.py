"""handoff --full: readable chronological transcript (synthetic fixtures only)."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from conftest import (
    CLAUDE_SID,
    x_item,
    _c,
    c_assistant,
    c_result,
    c_user,
    claude_slug,
    text,
    tool_use,
    write_jsonl,
    x_command,
    x_exec_call,
    x_exec_output,
    x_line,
    x_msg,
)

from handoff.cli import main
from handoff.transcript import render_transcript, transcript_path, truncate

SECRET = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWX"
DENIED = ("Permission for this tool use was denied. It requires approval, and this session has no "
          "approval surface. What required approval: write to /w/calc.py")


def claude_session(cwd: str) -> list[dict]:
    return [
        c_user(cwd, "Fix add() in calc.py please"),
        c_assistant(cwd, text("EARLY assistant message: I will read calc.py first.")),
        c_assistant(cwd, {"type": "thinking", "thinking": "", "signature": "sig"}),
        c_assistant(cwd, tool_use("r1", "Read", file_path=f"{cwd}/calc.py")),
        c_result(cwd, "r1", "def add(a, b):\n    return a - b\n"),
        {"type": "api-request-blob", "sessionId": CLAUDE_SID,
         "body": {"system": "SYSTEM PROMPT BLOB SHOULD NOT APPEAR",
                  "messages": [{"role": "user", "content": "DUPLICATE BLOB CONTENT"}]}},
        {"type": "attachment", "sessionId": CLAUDE_SID, "attachment": {"content": "ATTACHMENT NOISE"}},
        c_assistant(cwd, {"type": "thinking", "thinking": "Visible reasoning text", "signature": "s"}),
        c_assistant(cwd, tool_use("e1", "Edit", file_path=f"{cwd}/calc.py",
                                  old_string="    return a - b", new_string="    return a + b ```")),
        c_user(cwd, [{"tool_use_id": "e1", "type": "tool_result", "content": DENIED, "is_error": True}],
               toolUseResult="Error: " + DENIED),
        c_user(cwd, "[Request interrupted by user for tool use]"),
        c_user(cwd, "<system-reminder>harness noise</system-reminder>"),
        c_user(cwd, "meta stuff", isMeta=True),
        _c("user", cwd, isSidechain=True, message={"role": "user", "content": "SIDECHAIN PROMPT"}),
        c_assistant(cwd, tool_use("b1", "Bash", command=f"export KEY={SECRET}; pytest -q")),
        c_result(cwd, "b1", "Exit code 1\n" + "x" * 3000 + "MIDDLE" + "y" * 3000 + "\nFAILED test_add",
                 is_error=True),
        c_assistant(cwd, text("Now writing notes <!-- hidden -->")),
        c_assistant(cwd, tool_use("w1", "Write", file_path=f"{cwd}/NOTES.md", content="# Notes\n")),
    ]


@pytest.fixture
def clog(tmp_path: Path) -> Path:
    return write_jsonl(tmp_path / "logs" / f"{CLAUDE_SID}.jsonl", claude_session("/w"))


def test_claude_transcript_content_and_order(clog: Path) -> None:
    md = render_transcript(clog, "claude")
    assert md.index("Fix add() in calc.py please") < md.index("EARLY assistant message") \
        < md.index("Tool call: Read `calc.py`") < md.index("return a - b") < md.index("Tool call: Edit")
    assert "Visible reasoning text" in md and "Assistant reasoning" in md
    assert md.count("Assistant reasoning") == 1  # the empty, signature-only block is omitted
    assert "Interrupted by user" in md
    assert "harness noise" not in md and "meta stuff" not in md
    assert "SIDECHAIN PROMPT" not in md and "Sidechain (subagent) records omitted: 1" in md
    assert "Session:** `" + CLAUDE_SID in md and str(clog) in md


def test_api_request_blob_and_other_records_excluded(clog: Path) -> None:
    md = render_transcript(clog, "claude")
    for noise in ("SYSTEM PROMPT BLOB", "DUPLICATE BLOB CONTENT", "ATTACHMENT NOISE"):
        assert noise not in md


def test_rejected_edit_shows_attempted_change_next_to_reason(clog: Path) -> None:
    md = render_transcript(clog, "claude")
    call = md.index("Tool call: Edit `calc.py`")
    result = md.index("Tool result for", call)
    block = md[call:md.index("### [", result + 5)]
    assert "REJECTED/DENIED" in block and "NOT applied" in block
    assert "    return a - b" in block and "    return a + b ```" in block
    assert "Permission for this tool use was denied" in block
    assert "````" in block  # longer fence protects the backticks in new_string
    # nothing else sits between the call and its result (only the result's own heading)
    assert md[call:result].count("### [") == 1


def test_failed_truncated_and_no_result(clog: Path) -> None:
    md = render_transcript(clog, "claude", max_output=200)
    assert "FAILED (exit 1)" in md
    assert "characters omitted" in md and "raw session log has the full output" in md
    assert "MIDDLE" not in md and "FAILED test_add" in md  # head + tail kept
    assert "NO RESULT RECORDED (session stopped here?)" in md
    assert "- Failed: 1" in md and "- Rejected/denied: 1" in md and "- No result recorded: 1" in md
    assert "- Tool calls: 4" in md and "- User prompts: 1" in md and "- Assistant messages: 2" in md
    unlimited = render_transcript(clog, "claude", max_output=0)
    assert "MIDDLE" in unlimited and "characters omitted" not in unlimited


def test_truncate_helper() -> None:
    assert truncate("abc", 0) == "abc" and truncate("abc", 3) == "abc"
    out = truncate("a" * 50 + "b" * 50, 20)
    assert out.startswith("a" * 10) and out.endswith("b" * 10) and "80 characters omitted" in out


def test_raw_html_is_fenced(clog: Path) -> None:
    md = render_transcript(clog, "claude")
    line = next(ln for ln in md.splitlines() if "<!-- hidden -->" in ln)
    before = md[: md.index(line)]
    assert before.rstrip().endswith("```markdown")  # inside a code block, not raw HTML


def test_redact_applies_to_transcript(clog: Path) -> None:
    assert SECRET in render_transcript(clog, "claude")
    md = render_transcript(clog, "claude", redact=True)
    assert SECRET not in md and "[REDACTED]" in md and "Redaction:" in md


def test_transcript_path() -> None:
    assert transcript_path(Path("/r/HANDOFF.md")) == Path("/r/HANDOFF-transcript.md")
    assert transcript_path(Path("/r/next.txt")) == Path("/r/next-transcript.txt")


# ---------------------------------------------------------------- Codex


def codex_session(cwd: str) -> list[dict]:
    return [
        x_line("session_meta", {"id": "0199cccc-1111-7222-8333-444444444444", "cwd": cwd, "cli_version": "0.170"}),
        x_msg("developer", "DEVELOPER INSTRUCTIONS SHOULD NOT APPEAR"),
        x_msg("user", "<environment_context><cwd>/w</cwd></environment_context>"),
        x_msg("user", "Make the upload test pass", provenance=["user"]),
        x_line("event_msg", {"type": "user_message", "message": "Make the upload test pass"}),
        x_msg("assistant", "EARLY codex message: looking around."),
        x_line("event_msg", {"type": "item_completed", "item": {"type": "AgentMessage",
                             "content": [{"type": "Text", "text": "EARLY codex message: looking around."}]}}),
        x_line("response_item", {"type": "reasoning", "summary": [], "encrypted_content": "xxx"}),
        x_line("response_item", {"type": "reasoning", "summary": [{"type": "summary_text",
                                                                    "text": "Plan: patch upload.py"}]}),
        x_line("response_item", {"type": "function_call", "name": "shell", "call_id": "c1",
                                 "arguments": json.dumps({"command": ["bash", "-lc", "rm -rf build"]})}),
        x_line("response_item", {"type": "function_call_output", "call_id": "c1",
                                 "output": "exec command rejected by user"}),
        x_line("response_item", {"type": "custom_tool_call", "name": "apply_patch", "call_id": "p1",
                                 "input": "*** Begin Patch\n*** Update File: upload.py\n-old\n+new\n*** End Patch"}),
        x_line("response_item", {"type": "custom_tool_call_output", "call_id": "p1",
                                 "output": json.dumps({"output": "error: patch failed: upload.py",
                                                       "metadata": {"exit_code": 1}})}),
        x_exec_call("x1", "await tools.exec_command({cmd: 'make deploy'})"),
        x_command("i9", "make deploy", cwd, status="declined"),
        x_exec_output("x1", "Script completed\nOutput:\n", "nothing ran"),
        x_line("response_item", {"type": "function_call", "name": "shell", "call_id": "c2",
                                 "arguments": json.dumps({"command": ["pytest", "-q"]})}),
        x_line("response_item", {"type": "function_call_output", "call_id": "c2",
                                 "output": json.dumps({"output": "1 passed", "metadata": {"exit_code": 0}})}),
        x_line("response_item", {"type": "function_call", "name": "shell", "call_id": "c3",
                                 "arguments": json.dumps({"command": ["pytest", "-x"]})}),
    ]


@pytest.fixture
def xlog(tmp_path: Path) -> Path:
    path = tmp_path / "rollout-2026-12-19T10-00-00-0199cccc-1111-7222-8333-444444444444.jsonl"
    return write_jsonl(path, codex_session("/w"))


def test_codex_transcript(xlog: Path) -> None:
    md = render_transcript(xlog, "codex")
    assert "DEVELOPER INSTRUCTIONS" not in md and "environment_context" not in md
    assert md.count("Make the upload test pass") == 1  # event_msg duplicates ignored
    assert md.count("EARLY codex message") == 1
    assert md.index("Make the upload test pass") < md.index("EARLY codex message") < md.index("rm -rf build")
    assert "(reasoning encrypted/not stored)" in md and "Plan: patch upload.py" in md
    assert "Codex" in md and "0199cccc-1111-7222-8333-444444444444" in md


def test_codex_statuses(xlog: Path) -> None:
    md = render_transcript(xlog, "codex")
    shell = md[md.index("rm -rf build"):]
    assert shell.index("REJECTED/DENIED") < shell.index("Tool call: apply\\_patch")
    patch = md[md.index("Tool call: apply\\_patch `upload.py`"):]
    assert "+new" in patch.split("Tool result")[0] and "```diff" in patch
    result = patch.split("### [")[1]
    assert "FAILED (exit 1)" in patch and "does not confirm whether it was applied" in result
    assert "NOT applied" not in result  # a failure alone does not prove the patch was not applied
    ex = md[md.index("Tool call: exec"):]
    assert "nested command declined: make deploy" in ex and "REJECTED/DENIED" in ex.split("### [")[1]
    assert "1 passed" in md
    assert "- Rejected/denied: 2" in md and "- Failed: 1" in md and "- No result recorded: 1" in md
    assert "- User prompts: 1" in md and "- Tool calls: 5" in md


# ------------------------------------------------------------------ CLI


def test_cli_full_writes_both_files(repo: Path, homes, capsys) -> None:
    log = write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))
    assert main(["--cwd", str(repo), "--full", "--transcript-max-output", "100"]) == 0
    t = repo / "HANDOFF-transcript.md"
    md = t.read_text()
    assert "EARLY assistant message" in md and "characters omitted" in md and str(log) in md
    assert stat.S_IMODE(t.stat().st_mode) == 0o600
    handoff = (repo / "HANDOFF.md").read_text()
    assert "HANDOFF-transcript.md" in handoff
    files = handoff.split("## Files Changed")[1].split("\n## ")[0]
    assert "HANDOFF-transcript.md" not in files  # our own outputs are not "changed files"
    out = capsys.readouterr().out  # same stream as the "Wrote HANDOFF.md" line
    assert f"Wrote {repo / 'HANDOFF.md'}" in out and f"Wrote {t} (full transcript)" in out
    assert [p.name for p in repo.iterdir() if p.name.startswith(".HANDOFF")] == []


def test_cli_full_custom_output_and_redact(repo: Path, homes, tmp_path: Path) -> None:
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))
    dest = tmp_path / "out" / "NEXT.md"
    assert main(["--cwd", str(repo), "--full", "--redact", "-o", str(dest), "--no-git"]) == 0
    md = (tmp_path / "out" / "NEXT-transcript.md").read_text()
    assert SECRET not in md and "[REDACTED]" in md


def test_cli_without_full_writes_no_transcript(claude_log: Path, repo: Path) -> None:
    assert main(["--cwd", str(repo)]) == 0
    assert not (repo / "HANDOFF-transcript.md").exists()


def test_cli_full_with_stdout_is_an_error(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--full", "--stdout"])
    assert exc.value.code != 0
    assert "--full cannot be combined with --stdout" in capsys.readouterr().err


def test_cli_negative_max_output_is_an_error(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--full", "--transcript-max-output", "-1"])
    assert exc.value.code != 0
    assert "must be >= 0" in capsys.readouterr().err


def test_cli_max_output_requires_full(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--transcript-max-output", "100"])
    assert exc.value.code != 0
    assert "only makes sense with --full" in capsys.readouterr().err


def test_cli_full_refuses_symlinked_transcript(repo: Path, homes, tmp_path: Path, capsys) -> None:
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (repo / "HANDOFF-transcript.md").symlink_to(victim)
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 1
    assert victim.read_text() == "keep" and "symlink" in capsys.readouterr().err


def test_hook_mode_ignores_full_with_warning(repo: Path, homes, capsys, monkeypatch) -> None:
    log = write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))
    payload = json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(log), "cwd": str(repo)})
    assert main(["--hook", "--full", payload]) == 0
    assert (repo / "HANDOFF.md").exists() and not (repo / "HANDOFF-transcript.md").exists()
    assert "--full is ignored in --hook mode" in capsys.readouterr().err


# ------------------------------------------- regressions (Codex review findings)
# Fixtures below mirror the shapes of real records found in local Claude Code / Codex logs.


def _real_exec_session(cwd: str) -> list[dict]:
    """A Codex 0.170 ``exec`` script that ran a command, a web search and a patch."""
    agg = "package adder\n\nfunc Add(a, b int) int {\n\treturn a - b\n}\n"
    wrapped = json.dumps({"chunk_id": "fd644c", "wall_time_seconds": 0.000006, "exit_code": 0,
                          "original_token_count": 12, "output": agg})
    return [
        x_line("session_meta", {"id": "01a2029d-cd67-70b1-955f-1f39a897a8e7", "cwd": cwd, "cli_version": "0.170.0"}),
        x_msg("user", "Fix Add so go test passes", provenance=["user"]),
        x_exec_call("call_1", "text(await tools.exec_command({cmd:'cat add.go'}));"
                              "await tools.web__run({search_query:[{q:'go add'}]});"
                              "text(await tools.apply_patch('*** Begin Patch...'))"),
        x_item({"type": "CommandExecution", "id": "exec-319fab76", "process_id": "18284",
                "command": ["/bin/bash", "-lc", "cat add.go"], "cwd": f"file://{cwd}",
                "parsed_cmd": [{"type": "unknown", "cmd": "cat add.go"}], "source": "unified_exec_startup",
                "status": "completed", "aggregated_output": agg, "exit_code": 0,
                "duration": {"secs": 0, "nanos": 1}}),
        x_item({"type": "CommandExecution", "id": "exec-711301e0", "process_id": "93588",
                "command": ["/bin/bash", "-lc", "ls review"], "cwd": f"file://{cwd}", "status": "failed",
                "aggregated_output": "ls: cannot access 'review': No such file or directory\n", "exit_code": 2}),
        x_item({"type": "Extension", "kind": "web.search", "id": "exec-8aa663f0",
                "query": "site:go.dev integer addition ...",
                "action": {"type": "search", "query": None,
                           "queries": ["site:go.dev integer addition", "golang Add function"]},
                "results": [{"type": "text_result", "domain": "go.dev", "ref_id": "turn0search0",
                             "snippet": "Arithmetic operators apply to numeric values", "title": "The Go Spec",
                             "url": "https://go.dev/ref/spec#Arithmetic_operators"}]}),
        x_item({"type": "FileChange", "id": "exec-89018fb4",
                "changes": {f"{cwd}/add.go": {"type": "update", "move_path": None, "unified_diff":
                            "@@ -4,4 +4,3 @@\n func Add(a, b int) int {\n-\treturn a - b\n+\treturn a + b\n }\n"}},
                "status": "completed", "stdout": "Success. Updated the following files:\nM add.go\n", "stderr": ""}),
        x_exec_output("call_1", "Script completed\nWall time 0.1 seconds\nOutput:\n", wrapped, "{}"),
        x_msg("assistant", "Fixed Add."),
    ]


def test_codex_nested_events_are_preserved_between_call_and_result(tmp_path: Path) -> None:
    log = write_jsonl(tmp_path / "rollout-n.jsonl", _real_exec_session("/w"))
    md = render_transcript(log, "codex")
    call = md.index("Tool call: exec")
    cmd, failed = md.index("Nested command in [2]: OK"), md.index("Nested command in [2]: FAILED (exit 2)")
    web, change = md.index("Web search in [2]: search"), md.index("File change in [2]: OK `add.go`")
    result = md.index("Tool result for [2]: OK")
    assert call < cmd < failed < web < change < result < md.index("Fixed Add.")
    assert "No such file or directory" in md[failed:web]
    assert "site:go.dev integer addition" in md[web:change] and "golang Add function" in md[web:change]
    assert "https://go.dev/ref/spec#Arithmetic_operators" in md and "The Go Spec" in md
    assert "+\treturn a + b" in md[change:result] and "```diff" in md[change:result]
    assert "Success. Updated the following files" in md[change:result]
    # the wrapper repeated the command output JSON-escaped: shown once, with a pointer
    assert md.count("\treturn a - b\n}") == 1  # the nested command section only; the diff has "+" next
    assert "package adder" not in md[result:]
    assert "[output of nested command [3]; shown there]" in md[result:]
    assert "- Nested commands: 2" in md and "- Web searches: 1" in md and "- File changes: 1" in md
    assert "- Nested events failed / rejected-denied: 1 / 0" in md
    assert "- Failed: 0" in md  # a failing nested command does not fail the whole script


def test_codex_nested_file_change_rejected_vs_failed(tmp_path: Path) -> None:
    def change(status: str, cid: str) -> list[dict]:
        return [x_exec_call(cid, "await tools.apply_patch('...')"),
                x_item({"type": "FileChange", "id": f"exec-{cid}", "status": status, "stdout": "", "stderr": "boom",
                        "changes": {"/w/a.py": {"type": "update", "unified_diff": "-a\n+b\n", "move_path": None}}}),
                x_exec_output(cid, "Script completed", "{}")]
    log = write_jsonl(tmp_path / "rollout-f.jsonl",
                      [x_line("session_meta", {"id": "s", "cwd": "/w"})] + change("declined", "d") + change("failed", "f"))
    md = render_transcript(log, "codex")
    declined = md[md.index("File change in [1]"):md.index("Tool call: exec", 10 + md.index("File change in [1]"))]
    failed = md[md.index("File change in [4]"):]
    assert "REJECTED/DENIED" in declined and "NOT applied" in declined
    assert "Tool result for [1]: REJECTED/DENIED" in md
    assert "FAILED" in failed and "does not confirm whether it was applied" in failed and "NOT applied" not in failed


def test_codex_event_only_messages_fall_back_and_duplicates_stay_single(tmp_path: Path) -> None:
    entries = [
        x_line("session_meta", {"id": "s", "cwd": "/w"}),
        x_item({"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "Please fix the parser",
                                                                  "text_elements": []}]}),
        x_item({"type": "AgentMessage", "id": "msg_a1", "content": [{"type": "Text", "text": "Looking."}],
                "phase": "commentary"}),
        x_line("response_item", {"type": "message", "id": "msg_a1", "role": "assistant",
                                 "content": [{"type": "output_text", "text": "Looking."}]}),
        # the session died after the final answer's event, before its response_item
        x_item({"type": "AgentMessage", "id": "msg_a2", "content": [{"type": "Text", "text": "FINAL ANSWER ONLY IN EVENT"}],
                "phase": "final_answer"}),
    ]
    md = render_transcript(write_jsonl(tmp_path / "rollout-e.jsonl", entries), "codex")
    assert md.count("Looking.") == 1 and "FINAL ANSWER ONLY IN EVENT" in md
    assert "Please fix the parser" in md and "- User prompts: 1" in md


def test_claude_successful_output_mentioning_blocked_is_ok(tmp_path: Path) -> None:
    # real case: a grep whose (short, successful) output contained "was blocked"
    out = ("150:- false-done count and rate: a false-done is a stop attempt that was blocked because "
           "verification failed (agent said it was done, but it wasn't)")
    log = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user("/w", "grep the design doc"),
        c_assistant("/w", tool_use("g1", "Bash", command="grep -n false-done DESIGN.md")),
        c_result("/w", "g1", out, stdout=out, stderr="", interrupted=False),
        c_assistant("/w", tool_use("g2", "Bash", command="cat note.txt")),
        c_result("/w", "g2", "This command requires approval", is_error=False),
        c_assistant("/w", tool_use("g3", "Bash", command="rm -rf /")),
        c_result("/w", "g3", "This command requires approval", is_error=True),
    ])
    md = render_transcript(log, "claude")
    assert "Tool result for [2]: OK" in md and "Tool result for [4]: OK" in md
    assert "Tool result for [6]: REJECTED/DENIED" in md and "- Rejected/denied: 1" in md


def test_claude_failed_edit_is_not_claimed_unapplied(tmp_path: Path) -> None:
    log = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_assistant("/w", tool_use("e1", "Edit", file_path="/w/a.py", old_string="x", new_string="y")),
        c_user("/w", [{"tool_use_id": "e1", "type": "tool_result", "is_error": True,
                       "content": "<tool_use_error>String to replace not found in file.</tool_use_error>"}],
               toolUseResult="Error: String to replace not found in file."),
    ])
    md = render_transcript(log, "claude")
    assert "Tool result for [1]: FAILED" in md
    assert "does not confirm whether it was applied" in md and "NOT applied" not in md.split("## Transcript")[1]


def test_claude_api_error_diagnostics_are_kept(tmp_path: Path) -> None:
    err = {"message": '401 {"type":"error","error":{"type":"authentication_error","message":'
                      '"OAuth access token has been revoked."},"request_id":"req_011ABC"}',
           "status": 401, "requestId": "req_011ABC", "formatted": "401 OAuth access token has been revoked.",
           "connection": None, "isNetworkDown": False, "rateLimits": None, "noResponse": None}
    log = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user("/w", "hello there"),
        _c("system", "/w", subtype="api_error", level="error", error=err, retryInMs=607, retryAttempt=1,
           maxRetries=10, source="request_retry"),
        c_assistant("/w", text("Not logged in · Please run /login"), isApiErrorMessage=True,
                    error="authentication_failed"),
    ])
    md = render_transcript(log, "claude")
    assert "[api_error] 401 OAuth access token has been revoked." in md
    assert "authentication_error" in md and "requestId: req_011ABC" in md and "status: 401" in md
    assert "retryAttempt: 1" in md and "maxRetries: 10" in md
    assert "[API error: authentication_failed] Not logged in" in md


def test_claude_text_next_to_tool_result_is_kept(tmp_path: Path) -> None:
    log = write_jsonl(tmp_path / f"{CLAUDE_SID}.jsonl", [
        c_user("/w", "run the tests"),
        c_assistant("/w", tool_use("b1", "Bash", command="pytest -q")),
        c_user("/w", [{"tool_use_id": "b1", "type": "tool_result", "content": "3 passed", "is_error": False},
                      {"type": "text", "text": "Also please update the changelog afterwards"}],
               toolUseResult={"stdout": "3 passed", "stderr": ""}),
    ])
    md = render_transcript(log, "claude")
    assert md.index("3 passed") < md.index("Also please update the changelog afterwards")
    assert "- User prompts: 2" in md


def test_lone_surrogates_do_not_abort_generation(repo: Path, homes, capsys) -> None:
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", [
        c_user(str(repo), "fix bug \ud800 here"),  # json.dumps writes the escape "\ud800"
        c_assistant(str(repo), text("ok \udfff done")),
    ])
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 0
    assert "\ufffd" in (repo / "HANDOFF-transcript.md").read_text(encoding="utf-8")
    (repo / "HANDOFF.md").read_text(encoding="utf-8")
    capsys.readouterr()
    assert main(["--cwd", str(repo), "--stdout", "--no-git"]) == 0
    assert "\ud800" not in capsys.readouterr().out


def test_cli_full_render_failure_writes_nothing(repo: Path, homes, capsys, monkeypatch) -> None:
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))
    (repo / "HANDOFF.md").write_text("<!-- generated by handoff -->\nOLD SUMMARY\n")
    old = (repo / "HANDOFF.md").read_text()

    def boom(*a, **k):
        raise ValueError("bad record")
    monkeypatch.setattr("handoff.cli.render_transcript", boom)
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 1
    assert (repo / "HANDOFF.md").read_text() == old and not (repo / "HANDOFF-transcript.md").exists()
    assert "cannot render the full transcript" in capsys.readouterr().err


def test_cli_full_transcript_write_failure_keeps_summary(repo: Path, homes, capsys, monkeypatch) -> None:
    import handoff.cli as cli
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / f"{CLAUDE_SID}.jsonl", claude_session(str(repo)))
    real = cli.write_report

    def flaky(out: Path, text: str, *a) -> None:
        if out.name == "HANDOFF-transcript.md":
            raise OSError("disk full")
        real(out, text, *a)
    monkeypatch.setattr(cli, "write_report", flaky)
    assert main(["--cwd", str(repo), "--full", "--no-git"]) == 1
    assert not (repo / "HANDOFF.md").exists()  # never points at a missing transcript
    assert "HANDOFF.md was not updated" in capsys.readouterr().err


def test_codex_events_of_a_yielded_exec_attach_to_it(tmp_path: Path) -> None:
    # real shape: exec yields ("Script running with cell ID 8"), its web search completes, then wait
    entries = [
        x_line("session_meta", {"id": "s", "cwd": "/w"}),
        x_exec_call("y1", '// @exec: {"yield_time_ms": 1000}\ntext(await tools.web__run({open:[{ref_id:"u"}]}))'),
        x_exec_output("y1", "Script running with cell ID 8\nWall time 1.0 seconds\nOutput:\n"),
        x_item({"type": "Extension", "kind": "web.search", "id": "exec-3a46", "query": "https://example.com/cli.rs",
                "action": {"type": "openPage", "url": "https://example.com/cli.rs"},
                "results": [{"type": "text_result", "domain": "example.com", "url": "https://example.com/cli.rs",
                             "snippet": "Total lines: 317"}]}),
        x_line("response_item", {"type": "function_call", "name": "wait", "call_id": "w1",
                                 "arguments": json.dumps({"cell_id": "8", "yield_time_ms": 1000})}),
        x_line("response_item", {"type": "function_call_output", "call_id": "w1",
                                 "output": [{"type": "input_text", "text": "Script completed\nOutput:\n"}]}),
        x_item({"type": "Extension", "kind": "web.search", "id": "exec-late", "query": "orphan", "action": {}}),
    ]
    md = render_transcript(write_jsonl(tmp_path / "rollout-y.jsonl", entries), "codex")
    assert "Web search in [1]: openPage" in md and "Total lines: 317" in md
    assert "Web search (structured event, no enclosing call)" in md  # after the wait completed it


# ---------------------------------------------------------------- review 2 (codex-findings-2)


def test_codex_direct_command_output_is_not_overwritten_by_wrapper(tmp_path: Path) -> None:
    full = "line 1\n" + "FULL DIRECT OUTPUT " * 10
    for event_first in (True, False):
        call = x_line("response_item", {"type": "function_call", "name": "exec_command", "call_id": "cmd1",
                                        "arguments": json.dumps({"cmd": "make test"})})
        event = x_command("cmd1", "make test", "/w", output=full)
        wrapper = x_line("response_item", {"type": "function_call_output", "call_id": "cmd1",
                                           "output": "Output truncated"})
        entries = [x_line("session_meta", {"id": "s", "cwd": "/w"}), call]
        entries += [event, wrapper] if event_first else [wrapper, event]
        md = render_transcript(write_jsonl(tmp_path / f"rollout-d{event_first}.jsonl", entries), "codex",
                               max_output=0)
        assert "FULL DIRECT OUTPUT " * 10 in md and "Output truncated" in md


def test_codex_repeated_messages_and_legacy_events_are_kept(tmp_path: Path) -> None:
    entries = [
        x_line("session_meta", {"id": "s", "cwd": "/w"}),
        # "continue" twice in response_items, mirrored by both event styles
        x_msg("user", "continue", provenance=["user"]),
        x_line("event_msg", {"type": "user_message", "message": "continue"}),
        x_item({"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "continue"}]}),
        x_msg("user", "continue", provenance=["user"]),
        x_line("event_msg", {"type": "user_message", "message": "continue"}),
        x_item({"type": "UserMessage", "id": "u2", "content": [{"type": "text", "text": "continue"}]}),
        # a third "continue" and a reply that exist only as events (twins missing)
        x_line("event_msg", {"type": "user_message", "message": "continue"}),
        x_item({"type": "UserMessage", "id": "u3", "content": [{"type": "text", "text": "continue"}]}),
        x_line("event_msg", {"type": "agent_message", "message": "LEGACY-ONLY REPLY"}),
        x_line("event_msg", {"type": "agent_message", "message": "LEGACY-ONLY REPLY"}),
    ]
    md = render_transcript(write_jsonl(tmp_path / "rollout-r.jsonl", entries), "codex")
    assert "- User prompts: 3" in md
    assert md.count("LEGACY-ONLY REPLY") == 2 and "- Assistant messages: 2" in md


def test_claude_tool_reference_results_are_shown(tmp_path: Path) -> None:
    cwd = "/w"
    entries = [
        c_user(cwd, "load the fetch tool"),
        c_assistant(cwd, tool_use("ts1", "ToolSearch", query="select:WebFetch,TaskStop")),
        c_user(cwd, [{"type": "tool_result", "tool_use_id": "ts1",
                      "content": [{"type": "tool_reference", "tool_name": "WebFetch"},
                                  {"type": "tool_reference", "tool_name": "TaskStop"}]}],
               toolUseResult={"matches": ["WebFetch", "TaskStop"], "query": "select:WebFetch,TaskStop"}),
        c_assistant(cwd, tool_use("ts2", "ToolSearch", query="select:Nothing")),
        c_user(cwd, [{"type": "tool_result", "tool_use_id": "ts2", "content": []}],
               toolUseResult={"matches": [], "query": "select:Nothing", "total_deferred_tools": 3}),
    ]
    md = render_transcript(write_jsonl(tmp_path / "c.jsonl", entries), "claude")
    assert "[tool_reference: WebFetch]" in md and "[tool_reference: TaskStop]" in md
    assert '"total_deferred_tools": 3' in md  # structured-only result is not "(empty output)"
    assert "_(empty output)_" not in md


def test_codex_web_search_keeps_ref_ids_and_other_fields(tmp_path: Path) -> None:
    entries = [
        x_line("session_meta", {"id": "s", "cwd": "/w"}),
        x_item({"type": "Extension", "kind": "web.search", "id": "exec-1", "query": "q",
                "action": {"type": "search", "queries": ["q"]},
                "results": [{"type": "text_result", "domain": "example.org", "ref_id": "turn0search12",
                             "snippet": "s", "title": "T", "url": "https://example.org/",
                             "thumbnail_url": "https://example.org/t.png"}]}),
    ]
    md = render_transcript(write_jsonl(tmp_path / "rollout-w.jsonl", entries), "codex")
    assert "ref_id: turn0search12" in md and "domain: example.org" in md
    assert "thumbnail_url: https://example.org/t.png" in md


def _edit_block(md: str, label: str) -> str:
    return md.split(label, 1)[1].split("_)", 1)[0]


def test_exact_edit_text_keeps_trailing_newline_and_cr(tmp_path: Path) -> None:
    cwd = "/w"
    entries = [
        c_user(cwd, "add a newline at EOF"),
        c_assistant(cwd, tool_use("e1", "Edit", file_path=f"{cwd}/a.py", old_string="x", new_string="x\n")),
        c_result(cwd, "e1", "ok"),
        c_assistant(cwd, tool_use("m1", "MultiEdit", file_path=f"{cwd}/a.py",
                                  edits=[{"old_string": "a\r\nb", "new_string": "a\nb"}])),
        c_result(cwd, "m1", "ok"),
    ]
    md = render_transcript(write_jsonl(tmp_path / "c.jsonl", entries), "claude")
    old = _edit_block(md, "old_string (text to replace):")
    new = _edit_block(md, "new_string (replacement):")
    assert old != new
    assert "```python\nx\n```" in old and "no trailing newline" in old
    assert "```python\nx\n\n```" in new and "ends with a newline" in new
    multi = _edit_block(md, "Edit 1 — old\\_string:")
    assert "a\r\nb" in multi and "contains CR" in multi


def test_cli_full_with_list_is_an_error(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--list", "--full"])
    assert exc.value.code != 0
    assert "--list cannot be combined with --full" in capsys.readouterr().err

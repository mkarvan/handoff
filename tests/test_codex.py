import json
from pathlib import Path

from conftest import CODEX_SID, TS, codex_entries, write_jsonl

from handoff.codex import parse_codex, patch_files


def test_parses_metadata_and_prompts(codex_log: Path, repo: Path) -> None:
    s = parse_codex(codex_log)
    assert (s.tool, s.id, s.cwd, s.version, s.git_branch) == ("codex", CODEX_SID, str(repo), "0.170.0", "main")
    assert s.user_prompts == ["Refactor the API client and add retries"]  # no AGENTS.md/env context
    assert s.assistant_texts == ["Client extracted; retries pending a dependency decision."]  # not duplicated


def test_calls_patch_plan_and_failures(codex_log: Path) -> None:
    s = parse_codex(codex_log)
    by_id = {c.id: c for c in s.calls}
    assert by_id["call_1"].kind == "read" and by_id["call_1"].files == ["src/api.py"]
    assert by_id["call_2"].kind == "edit" and by_id["call_2"].files == ["src/api.py", "src/new.py"]
    assert by_id["call_4"].summary == "pytest -q"
    assert s.results["call_4"].exit_code == 2 and s.results["call_4"].failed
    assert not s.results["call_1"].failed
    assert [(t.text, t.open) for t in s.todos] == [
        ("Extract client class", False), ("Add retry with backoff", True), ("Update docs", True)]


def test_rate_limit_from_token_count_and_error(codex_log: Path) -> None:
    ev = parse_codex(codex_log).limit_evidence
    assert any("used_percent=100.0" in e for e in ev)
    assert any("hit your usage limit" in e for e in ev)


def _line(kind: str, payload: dict) -> dict:
    return {"timestamp": TS, "type": kind, "payload": payload}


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
    assert s.calls[0].files == ["a.py", "b.py"]
    assert s.calls[1].kind == "edit" and s.calls[1].files == ["notes.txt"]
    assert s.results["c2"].exit_code == 1
    assert s.malformed_lines == 1


def test_missing_meta_falls_back_to_filename_id(tmp_path: Path) -> None:
    s = parse_codex(write_jsonl(tmp_path / f"rollout-2026-12-19T10-00-00-{CODEX_SID}.jsonl", ["just a string"]))
    assert s.id == CODEX_SID and s.malformed_lines == 1


def test_patch_files() -> None:
    assert patch_files("*** Add File: x\n*** Delete File: y\n") == ["x", "y"]


def test_entries_fixture_roundtrip(tmp_path: Path) -> None:
    # every synthetic line must be valid JSON with the rollout envelope
    for e in codex_entries("/w"):
        assert set(e) == {"timestamp", "type", "payload"}

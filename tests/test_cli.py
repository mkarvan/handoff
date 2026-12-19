import io
import json
from pathlib import Path

import pytest

from conftest import CLAUDE_SID, CODEX_SID

from handoff.cli import main


@pytest.fixture
def stdin(monkeypatch: pytest.MonkeyPatch):
    def feed(data: str) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO(data))
    return feed


def test_writes_handoff_for_latest_repo_session(claude_log: Path, repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(repo / "src")  # subdir of the repo still matches
    assert main([]) == 0
    out = (repo / "HANDOFF.md").read_text()
    assert out.startswith("# HANDOFF") and CLAUDE_SID in out
    assert "Wrote" in capsys.readouterr().out


def test_stdout_tool_and_no_git(claude_log: Path, codex_log: Path, repo: Path, capsys) -> None:
    assert main(["--cwd", str(repo), "--tool", "codex", "--stdout", "--no-git"]) == 0
    out = capsys.readouterr().out
    assert CODEX_SID in out and "git status" not in out
    assert not (repo / "HANDOFF.md").exists()


def test_custom_output_and_session_path(codex_log: Path, repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "out" / "H.md"
    assert main(["--cwd", str(tmp_path), "--session", str(codex_log), "-o", str(dest)]) == 0
    assert CODEX_SID in dest.read_text()


def test_list(claude_log: Path, codex_log: Path, repo: Path, tmp_path: Path, capsys) -> None:
    assert main(["--list", "--cwd", str(repo)]) == 0
    out = capsys.readouterr().out
    assert CLAUDE_SID in out and CODEX_SID in out
    assert main(["--list", "--cwd", str(tmp_path)]) == 0
    assert "No sessions found." in capsys.readouterr().out
    assert main(["--list", "--all", "--cwd", str(tmp_path)]) == 0
    assert CLAUDE_SID in capsys.readouterr().out


def test_no_session_is_an_error_outside_hooks(homes, tmp_path: Path, capsys) -> None:
    assert main(["--cwd", str(tmp_path)]) == 1
    assert "could not find" in capsys.readouterr().err


def test_hook_claude_stdin_transcript_path(claude_log: Path, repo: Path, tmp_path: Path, stdin, capsys) -> None:
    stdin(json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo),
                      "hook_event_name": "Stop", "stop_hook_active": False}))
    assert main(["--hook", "--tool", "claude"]) == 0
    assert CLAUDE_SID in (repo / "HANDOFF.md").read_text()
    assert capsys.readouterr().out == ""  # hooks stay quiet


def test_hook_claude_session_id_only(claude_log: Path, repo: Path, stdin) -> None:
    stdin(json.dumps({"session_id": CLAUDE_SID, "transcript_path": "/nope.jsonl", "cwd": str(repo)}))
    assert main(["--hook"]) == 0
    assert (repo / "HANDOFF.md").exists()


def test_hook_codex_notify_argv(codex_log: Path, repo: Path, stdin) -> None:
    stdin("")
    payload = {"type": "agent-turn-complete", "thread-id": CODEX_SID, "turn-id": "1",
               "cwd": str(repo), "input-messages": ["hi"], "last-assistant-message": "ok"}
    assert main(["--hook", "--tool", "codex", json.dumps(payload)]) == 0
    assert CODEX_SID in (repo / "HANDOFF.md").read_text()


@pytest.mark.parametrize("data", ["", "not json", "[1]", json.dumps({"cwd": "/definitely/missing"})])
def test_hook_miss_exits_zero_silently(homes, tmp_path: Path, monkeypatch, stdin, capsys, data) -> None:
    monkeypatch.chdir(tmp_path)
    stdin(data)
    assert main(["--hook"]) == 0
    assert capsys.readouterr() == ("", "")
    assert not (tmp_path / "HANDOFF.md").exists()


def test_hook_swallows_unexpected_errors(claude_log: Path, repo: Path, stdin, monkeypatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr("handoff.cli.render", boom)
    stdin(json.dumps({"transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook"]) == 0


def test_stray_positional_rejected_without_hook() -> None:
    with pytest.raises(SystemExit):
        main(["{}"])

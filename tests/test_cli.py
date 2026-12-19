import io
import json
import os
import stat
from pathlib import Path

import pytest

from conftest import CLAUDE_SID, CODEX170_SID, CODEX_SID, GOAL_170, HARNESS_TEXT, _c, claude_entries, claude_slug, write_jsonl

from handoff.cli import main
from handoff.report import MARKER


@pytest.fixture
def stdin(monkeypatch: pytest.MonkeyPatch):
    def feed(data: str) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO(data))
    return feed


def test_writes_handoff_for_latest_repo_session(claude_log: Path, repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(repo / "src")  # subdir of the repo still matches
    assert main([]) == 0
    out = (repo / "HANDOFF.md").read_text()
    assert out.startswith(MARKER + "\n# HANDOFF") and CLAUDE_SID in out
    assert "Wrote" in capsys.readouterr().out


def test_report_permissions_and_no_temp_leftovers(claude_log: Path, repo: Path) -> None:
    assert main(["--cwd", str(repo)]) == 0
    mode = stat.S_IMODE((repo / "HANDOFF.md").stat().st_mode)
    assert mode == 0o600
    assert [p.name for p in repo.iterdir() if p.name.startswith(".HANDOFF")] == []


def test_stdout_tool_and_no_git(claude_log: Path, codex_log: Path, repo: Path, capsys) -> None:
    assert main(["--cwd", str(repo), "--tool", "codex", "--stdout", "--no-git"]) == 0
    out = capsys.readouterr().out
    assert CODEX_SID in out and "git status" not in out
    assert not (repo / "HANDOFF.md").exists()


def test_custom_output_and_session_path(codex_log: Path, repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "out" / "H.md"
    assert main(["--cwd", str(tmp_path), "--session", str(codex_log), "-o", str(dest)]) == 0
    assert CODEX_SID in dest.read_text()


def test_custom_output_name_flows_into_prompt_and_git_exclusion(claude_log: Path, repo: Path) -> None:
    from conftest import git
    (repo / "NEXT.md").write_text("tracked\n")
    git(repo, "add", "NEXT.md")
    git(repo, "commit", "-q", "-m", "n")
    (repo / "NEXT.md").write_text("modified\n")
    assert main(["--cwd", str(repo), "-o", "NEXT.md"]) == 0
    md = (repo / "NEXT.md").read_text()
    assert "Read NEXT.md first" in md
    files = md.split("## Files Changed")[1].split("\n## ")[0]
    assert "NEXT.md" not in files


def test_list(claude_log: Path, codex_log: Path, repo: Path, tmp_path: Path, capsys) -> None:
    assert main(["--list", "--cwd", str(repo)]) == 0
    out = capsys.readouterr().out
    assert CLAUDE_SID in out and CODEX_SID in out
    assert main(["--list", "--cwd", str(tmp_path)]) == 0
    assert "No sessions found." in capsys.readouterr().out
    assert main(["--list", "--all", "--cwd", str(tmp_path)]) == 0
    assert CLAUDE_SID in capsys.readouterr().out


def test_list_does_not_collect_git_diffs(claude_log: Path, repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr("handoff.cli.capture", lambda *a, **k: pytest.fail("capture called for --list"))
    assert main(["--list", "--cwd", str(repo)]) == 0


def test_no_session_is_an_error_outside_hooks(homes, tmp_path: Path, capsys) -> None:
    assert main(["--cwd", str(tmp_path)]) == 1
    assert "could not find" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["--all"], ["--list", "--session", "x"], ["--list", "--stdout"], ["--list", "-o", "X.md"],
    ["--hook", "--list"], ["--hook", "--stdout"], ["--hook", "--session", "x"], ["--hook", "--cwd", "/"],
])
def test_contradictory_flags_rejected(argv: list[str], capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""


def test_ambiguous_session_prefix_is_an_error(homes, tmp_path: Path, capsys) -> None:
    proj = homes[0] / "projects" / "-p"
    write_jsonl(proj / "abc1.jsonl", [_c("user", "/p", sessionId="abc1", message={"content": "x"})])
    write_jsonl(proj / "abc2.jsonl", [_c("user", "/p", sessionId="abc2", message={"content": "y"})])
    assert main(["--session", "abc", "--stdout", "--no-git"]) == 1
    err = capsys.readouterr().err
    assert "ambiguous" in err and "abc1" in err and "abc2" in err
    assert main(["--session", "abc1", "--stdout", "--no-git", "--cwd", "/p"]) == 0


def test_explicit_session_from_other_repo_warns(homes, repo: Path, tmp_path: Path, capsys) -> None:
    other = tmp_path / "elsewhere"
    write_jsonl(homes[0] / "projects" / claude_slug(other) / f"{CLAUDE_SID}.jsonl", claude_entries(str(other)))
    assert main(["--cwd", str(repo), "--session", CLAUDE_SID, "--stdout", "--no-git"]) == 0
    cap = capsys.readouterr()
    assert "warning" in cap.err and "**Warning:** this session ran in" in cap.out


def test_manual_mode_refuses_symlink_destination(claude_log: Path, repo: Path, tmp_path: Path, capsys) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious\n")
    (repo / "HANDOFF.md").symlink_to(victim)
    assert main(["--cwd", str(repo)]) == 1
    assert "symlink" in capsys.readouterr().err
    assert victim.read_text() == "precious\n" and (repo / "HANDOFF.md").is_symlink()


# ------------------------------------------------------------------- hook mode


def test_hook_claude_stdin_transcript_path(claude_log: Path, repo: Path, stdin, capsys) -> None:
    stdin(json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo),
                      "hook_event_name": "Stop", "stop_hook_active": False}))
    assert main(["--hook", "--tool", "claude"]) == 0
    assert CLAUDE_SID in (repo / "HANDOFF.md").read_text()
    assert stat.S_IMODE((repo / "HANDOFF.md").stat().st_mode) == 0o600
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


def test_hook_codex_170_session(codex170_log: Path, repo: Path, stdin) -> None:
    stdin("")
    payload = {"type": "agent-turn-complete", "thread-id": CODEX170_SID, "cwd": str(repo)}
    assert main(["--hook", "--tool", "codex", json.dumps(payload)]) == 0
    md = (repo / "HANDOFF.md").read_text()
    assert f"> {GOAL_170}" in md and HARNESS_TEXT not in md and "TimeoutError" in md


@pytest.mark.parametrize("data", ["", "not json", "[1]", "null", json.dumps({"cwd": "/definitely/missing"})])
def test_hook_miss_exits_zero_silently(homes, tmp_path: Path, monkeypatch, stdin, capsys, data) -> None:
    monkeypatch.chdir(tmp_path)
    stdin(data)
    assert main(["--hook"]) == 0
    assert capsys.readouterr() == ("", "")
    assert not (tmp_path / "HANDOFF.md").exists()


@pytest.mark.parametrize("data", [
    "", "   ", "{not json", "[1, 2]", '"string"', "{}",
    json.dumps({"hook_event_name": "Stop"}),  # no identity at all
    json.dumps({"session_id": None, "transcript_path": 5}),  # wrong types
    json.dumps({"session_id": CLAUDE_SID[:8]}),  # prefixes are not accepted in hook mode
    json.dumps({"session_id": "0000-not-a-session", "transcript_path": "/missing.jsonl"}),
])
def test_invalid_hook_input_never_falls_back_to_newest_session(
        claude_log: Path, repo: Path, monkeypatch, stdin, capsys, data) -> None:
    """A matching session *exists* for the CWD; an unusable payload must still write nothing."""
    monkeypatch.chdir(repo)
    original = MARKER + "\n# HANDOFF\nprevious good report\n"
    (repo / "HANDOFF.md").write_text(original)
    stdin(data)
    assert main(["--hook"]) == 0
    assert capsys.readouterr() == ("", "")
    assert (repo / "HANDOFF.md").read_text() == original


def test_hook_refuses_symlink_destination(claude_log: Path, repo: Path, tmp_path: Path, stdin) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious\n")
    (repo / "HANDOFF.md").symlink_to(victim)
    stdin(json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook"]) == 0
    assert victim.read_text() == "precious\n" and (repo / "HANDOFF.md").is_symlink()


def test_hook_refuses_output_outside_repo(claude_log: Path, repo: Path, tmp_path: Path, stdin) -> None:
    stdin(json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook", "-o", "../escape.md"]) == 0
    assert not (tmp_path / "escape.md").exists()
    linked = repo / "linkdir"
    linked.symlink_to(tmp_path)
    stdin(json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook", "-o", "linkdir/out.md"]) == 0
    assert not (tmp_path / "out.md").exists()


def test_hook_does_not_clobber_hand_written_report(claude_log: Path, repo: Path, stdin) -> None:
    (repo / "HANDOFF.md").write_text("# My own notes\n")
    stdin(json.dumps({"session_id": CLAUDE_SID, "transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook"]) == 0
    assert (repo / "HANDOFF.md").read_text() == "# My own notes\n"


def test_hook_identity_mismatch_writes_nothing(claude_log: Path, repo: Path, stdin) -> None:
    stdin(json.dumps({"session_id": "someone-else", "transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook"]) == 0
    assert not (repo / "HANDOFF.md").exists()


def test_hook_swallows_unexpected_errors(claude_log: Path, repo: Path, stdin, monkeypatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr("handoff.cli.render", boom)
    stdin(json.dumps({"transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook"]) == 0


def test_hook_uses_overall_deadline(claude_log: Path, repo: Path, stdin, monkeypatch) -> None:
    seen = []
    import handoff.cli as cli
    real = cli.capture
    monkeypatch.setattr(cli, "capture", lambda *a, **k: seen.append(k.get("deadline")) or real(*a, **k))
    stdin(json.dumps({"transcript_path": str(claude_log), "cwd": str(repo)}))
    assert main(["--hook"]) == 0
    assert seen and seen[0] is not None and seen[0].timeout() <= cli.HOOK_DEADLINE


def test_stray_positional_rejected_without_hook() -> None:
    with pytest.raises(SystemExit):
        main(["{}"])


def test_installed_entry_point_is_isolated(tmp_path: Path) -> None:
    """`python -I -m handoff` must ignore a repo-local handoff.py on the CWD."""
    import subprocess
    import sys
    (tmp_path / "handoff.py").write_text("print('SHADOWED')\n")
    out = subprocess.run([sys.executable, "-I", "-m", "handoff", "--version"], cwd=tmp_path,
                         capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(tmp_path)})
    assert "SHADOWED" not in out.stdout and out.stdout.startswith("handoff ")

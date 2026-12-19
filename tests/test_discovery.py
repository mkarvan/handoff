import os
from pathlib import Path

from conftest import CLAUDE_SID, CODEX_SID, claude_entries, claude_slug, write_jsonl

from handoff.discovery import claude_home, codex_home, detect_tool, discover, find_session, matches


def test_homes_respect_env(homes: tuple[Path, Path]) -> None:
    assert claude_home() == homes[0] and codex_home() == homes[1]


def test_homes_default(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert claude_home() == tmp_path / ".claude" and codex_home() == tmp_path / ".codex"


def test_discover_both_tools(claude_log: Path, codex_log: Path, repo: Path) -> None:
    refs = discover()
    assert {(r.tool, r.id, r.cwd) for r in refs} == {
        ("claude", CLAUDE_SID, str(repo)), ("codex", CODEX_SID, str(repo))}
    assert [r.tool for r in discover("codex")] == ["codex"]


def test_newest_matching_session_wins(claude_log: Path, codex_log: Path, repo: Path) -> None:
    os.utime(codex_log, (1_000, 1_000))
    assert find_session(discover(), repo / "src", repo).tool == "claude"
    os.utime(claude_log, (500, 500))
    assert find_session(discover(), repo, repo).tool == "codex"


def test_other_projects_and_subagent_logs_ignored(homes, repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    write_jsonl(homes[0] / "projects" / claude_slug(other) / "x.jsonl", claude_entries(str(other)))
    write_jsonl(homes[0] / "projects" / claude_slug(repo) / "agent-abc.jsonl", claude_entries(str(repo)))
    assert find_session(discover(), repo, repo) is None


def test_matches_subdir_and_symlink(repo: Path, tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(repo)
    assert matches(str(repo / "src"), repo, repo)  # session in a repo subdir
    assert matches(str(repo), repo / "src", repo)  # we're in a subdir, session at root
    assert matches(str(link), repo, repo)
    assert matches(str(repo) + "/", repo, None)
    assert not matches(str(repo) + "-other", repo, repo)
    assert not matches("", repo, repo)
    # outside git, only an exact cwd match counts
    assert not matches(str(repo / "src"), repo, None)


def test_explicit_session_prefix(claude_log: Path, codex_log: Path, tmp_path: Path) -> None:
    refs = discover()
    assert find_session(refs, tmp_path / "nowhere", None, CODEX_SID[:8]).tool == "codex"
    assert find_session(refs, tmp_path, None, "nope") is None


def test_detect_tool(claude_log: Path, codex_log: Path, tmp_path: Path) -> None:
    assert detect_tool(claude_log) == "claude" and detect_tool(codex_log) == "codex"
    junk = write_jsonl(tmp_path / "rollout-junk.jsonl", [], ["garbage"])
    assert detect_tool(junk) == "codex"

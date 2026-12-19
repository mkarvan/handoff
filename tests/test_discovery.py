import json
import os
from pathlib import Path

import pytest

from conftest import CLAUDE_SID, CODEX_SID, _c, claude_entries, claude_slug, codex_entries, git, write_jsonl

from handoff.claude import parse_claude
from handoff.discovery import (
    AmbiguousSession,
    _head,
    claude_home,
    codex_home,
    detect_tool,
    discover,
    find_by_id,
    find_session,
    matches,
    select_by_id,
)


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


def test_nested_repository_is_not_part_of_outer_repo(repo: Path) -> None:
    nested = repo / "vendor" / "lib"
    nested.mkdir(parents=True)
    git(nested, "init", "-q")
    (nested / "deep").mkdir()
    assert not matches(str(nested), repo, repo)
    assert not matches(str(nested / "deep"), repo, repo)
    assert matches(str(nested), nested, nested)  # from inside the nested repo it matches
    sub = repo / "vendor" / "gitlink"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../../.git/modules/x\n")  # submodule-style .git file
    assert not matches(str(sub), repo, repo)
    assert matches(str(repo / "vendor"), repo, repo)


def test_explicit_session_prefix(claude_log: Path, codex_log: Path, tmp_path: Path) -> None:
    refs = discover()
    assert find_session(refs, tmp_path / "nowhere", None, CODEX_SID[:8]).tool == "codex"
    assert find_session(refs, tmp_path, None, "nope") is None


def test_exact_id_beats_prefix_and_ambiguity_is_reported(homes, tmp_path: Path) -> None:
    proj = homes[0] / "projects" / "-p"
    a = write_jsonl(proj / "abc.jsonl", [_c("user", "/p", sessionId="abc", message={"content": "x"})])
    b = write_jsonl(proj / "abcdef.jsonl", [_c("user", "/p", sessionId="abcdef", message={"content": "y"})])
    os.utime(a, (1, 1))  # older exact match must still beat a newer prefix match
    refs = discover("claude")
    assert select_by_id(refs, "abc").path == a
    with pytest.raises(AmbiguousSession) as exc:
        select_by_id(refs, "ab")
    assert {r.path for r in exc.value.candidates} == {a, b}
    assert select_by_id(refs, "abcd").path == b
    assert select_by_id(refs, "abcd", exact=True) is None


def test_filename_substring_no_longer_selects_sessions(codex_log: Path) -> None:
    refs = discover()
    assert find_session(refs, Path("/"), None, "2026-12-19") is None  # date fragment of the filename
    assert find_session(refs, Path("/"), None, "rollout") is None


def test_find_by_id_fast_path(claude_log: Path, codex_log: Path, monkeypatch) -> None:
    monkeypatch.setattr("handoff.discovery.discover", lambda *a, **k: pytest.fail("full scan"))
    assert [r.path for r in find_by_id(CLAUDE_SID)] == [claude_log]
    assert [r.path for r in find_by_id(CODEX_SID, "codex")] == [codex_log]
    assert find_by_id(CODEX_SID[:8]) == []  # prefixes need the full scan
    assert find_by_id("../../etc/passwd") == [] and find_by_id("*") == []


def test_first_cwd_policy_is_consistent(tmp_path: Path) -> None:
    entries = [_c("user", "/proj", message={"content": "go"}), _c("assistant", "/proj/sub", message={"content": []}),
               _c("assistant", "/elsewhere", message={"content": []})]
    path = write_jsonl(tmp_path / "s.jsonl", entries)
    s = parse_claude(path)
    assert _head(path, "claude")[1] == s.cwd == "/proj"
    assert s.last_cwd == "/elsewhere"
    codex = codex_entries("/start") + [{"timestamp": "t", "type": "turn_context", "payload": {"cwd": "/moved"}}]
    cpath = write_jsonl(tmp_path / "rollout-z.jsonl", codex)
    from handoff.codex import parse_codex
    cs = parse_codex(cpath)
    assert _head(cpath, "codex")[1] == cs.cwd == "/start" and cs.last_cwd == "/moved"


def test_malformed_heads_do_not_break_discovery(homes, claude_log: Path, repo: Path) -> None:
    bad = homes[1] / "sessions" / "2026" / "rollout-bad.jsonl"
    write_jsonl(bad, [{"type": "session_meta", "payload": {"meta": None, "id": None, "cwd": 5}},
                      {"type": "turn_context", "payload": None}])
    worse = homes[1] / "sessions" / "2026" / "rollout-worse.jsonl"
    worse.write_bytes(b"\xff\xfe\x00garbage\n" + json.dumps({"type": "session_meta", "payload": []}).encode())
    (homes[1] / "sessions" / "2026" / "rollout-dir.jsonl").mkdir()
    refs = discover()
    assert {r.id for r in refs} >= {CLAUDE_SID, "rollout-bad", "rollout-worse"}


def test_detect_tool(claude_log: Path, codex_log: Path, tmp_path: Path) -> None:
    assert detect_tool(claude_log) == "claude" and detect_tool(codex_log) == "codex"
    junk = write_jsonl(tmp_path / "rollout-junk.jsonl", [], ["garbage"])
    assert detect_tool(junk) == "codex"

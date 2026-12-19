import subprocess
from pathlib import Path

import pytest

from conftest import git

from handoff.gitstate import Deadline, StatusEntry, capture, find_root, parse_porcelain_z


def test_parse_porcelain_z_renames_and_special_names() -> None:
    data = (b" M src/a.py\0A  new.py\0R  renamed.py\0old.py\0?? a -> b\0"
            b"?? tab\there\0?? new\nline\0C  copy.py\0orig.py\0?? \xff\xfe.bin\0")
    entries = parse_porcelain_z(data)
    assert entries[:6] == [
        StatusEntry(" M", "src/a.py"), StatusEntry("A ", "new.py"), StatusEntry("R ", "renamed.py", "old.py"),
        StatusEntry("??", "a -> b"), StatusEntry("??", "tab\there"), StatusEntry("??", "new\nline")]
    assert entries[6] == StatusEntry("C ", "copy.py", "orig.py")
    assert entries[7].code == "??" and entries[7].path.endswith(".bin")  # undecodable bytes survive
    assert parse_porcelain_z(b"") == []


def test_capture_status_and_diffs(repo: Path) -> None:
    (repo / "src" / "app.py").write_text("print('changed')\n")
    (repo / "staged.py").write_text("x = 1\n")
    git(repo, "add", "staged.py")
    (repo / "untracked.txt").write_text("u\n")
    state = capture(repo / "src")
    assert state.root == repo and state.branch == "feature/login" and state.errors == []
    assert {e.path: e.code for e in state.status} == {"src/app.py": " M", "staged.py": "A ", "untracked.txt": "??"}
    assert "src/app.py" in state.diff_stat and "staged.py" in state.staged_stat


def test_capture_unusual_filenames_and_renames(repo: Path) -> None:
    names = ["a -> b", 'quo"te.txt', "tab\tname.txt", "new\nline.txt", "back\\slash.txt", "ünï.txt"]
    for n in names:
        (repo / n).write_text("x\n")
    git(repo, "mv", "src/app.py", "src/main.py")
    state = capture(repo)
    paths = {e.path: e for e in state.status}
    for n in names:
        assert n in paths and paths[n].code == "??"
    assert paths["src/main.py"].code == "R " and paths["src/main.py"].orig == "src/app.py"


def test_not_a_repo(tmp_path: Path) -> None:
    state = capture(tmp_path)
    assert state.root is None and state.status == [] and state.error is None
    assert find_root(tmp_path) == (None, None)


def test_unborn_branch_and_staged_before_first_commit(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "trunk")
    (tmp_path / "first.py").write_text("x\n")
    git(tmp_path, "add", "first.py")
    state = capture(tmp_path)
    assert state.branch == "trunk"
    assert state.status == [StatusEntry("A ", "first.py")]
    assert state.staged_stat is not None and "first.py" in state.staged_stat


def test_exclude_output_from_status_and_diffs(repo: Path) -> None:
    (repo / "HANDOFF.md").write_text("old\n")
    git(repo, "add", "HANDOFF.md")
    git(repo, "commit", "-q", "-m", "handoff")
    (repo / "HANDOFF.md").write_text("new\n")
    (repo / "src" / "app.py").write_text("changed\n")
    state = capture(repo / "src", exclude=["HANDOFF.md"])
    assert [e.path for e in state.status] == ["src/app.py"]
    assert "HANDOFF.md" not in state.diff_stat and "src/app.py" in state.diff_stat


def test_git_timeout_is_reported_not_clean(repo: Path, monkeypatch) -> None:
    real = subprocess.run

    def fake(cmd, *a, **k):
        if cmd[1] in ("status", "diff"):
            raise subprocess.TimeoutExpired(cmd, k.get("timeout"))
        return real(cmd, *a, **k)

    monkeypatch.setattr("handoff.gitstate.subprocess.run", fake)
    state = capture(repo)
    assert state.root == repo and state.status is None and state.diff_stat is None
    assert any("timed out" in e for e in state.errors)


def test_git_missing_is_an_error_not_no_repo(tmp_path: Path, monkeypatch) -> None:
    def fake(*a, **k):
        raise FileNotFoundError(2, "No such file or directory", "git")

    monkeypatch.setattr("handoff.gitstate.subprocess.run", fake)
    root, err = find_root(tmp_path)
    assert root is None and err and "not available" in err
    state = capture(tmp_path)
    assert state.error and state.status is None


def test_deadline_exhausted_skips_commands(repo: Path) -> None:
    state = capture(repo, deadline=Deadline(0))
    assert state.root is None and state.error and "time budget" in state.error


def test_include_diff_false_skips_diffs(repo: Path, monkeypatch) -> None:
    calls = []
    real = subprocess.run
    monkeypatch.setattr("handoff.gitstate.subprocess.run", lambda cmd, *a, **k: calls.append(cmd) or real(cmd, *a, **k))
    state = capture(repo, include_diff=False)
    assert state.diff_stat is None and not any(c[1] == "diff" for c in calls)


@pytest.mark.parametrize("seconds", [5.0])
def test_deadline_caps_timeout(seconds: float) -> None:
    d = Deadline(seconds)
    assert 0 < d.timeout() <= seconds and Deadline(None).timeout() == 15.0

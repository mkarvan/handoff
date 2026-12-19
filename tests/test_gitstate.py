from pathlib import Path

from conftest import git

from handoff.gitstate import capture, parse_porcelain


def test_parse_porcelain() -> None:
    out = " M src/a.py\nA  new.py\nR  old.py -> renamed.py\n?? \"sp ace.txt\"\n"
    assert parse_porcelain(out) == [(" M", "src/a.py"), ("A ", "new.py"), ("R ", "renamed.py"), ("??", "sp ace.txt")]


def test_capture_status_and_diffs(repo: Path) -> None:
    (repo / "src" / "app.py").write_text("print('changed')\n")
    (repo / "staged.py").write_text("x = 1\n")
    git(repo, "add", "staged.py")
    (repo / "untracked.txt").write_text("u\n")
    state = capture(repo / "src")
    assert state.root == repo and state.branch == "feature/login"
    assert dict((p, c) for c, p in state.status) == {"src/app.py": " M", "staged.py": "A ", "untracked.txt": "??"}
    assert "src/app.py" in state.diff_stat and "staged.py" in state.staged_stat


def test_not_a_repo(tmp_path: Path) -> None:
    state = capture(tmp_path)
    assert state.root is None and state.status == []


def test_unborn_branch(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "trunk")
    assert capture(tmp_path).branch == "trunk"

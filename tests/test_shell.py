import pytest

from handoff.shell import infer, patch_files, strip_heredocs


@pytest.mark.parametrize("cmd, edits, reads", [
    ("cat a.py b.py", [], ["a.py", "b.py"]),
    ("cat README", [], ["README"]),
    ("echo hi > README", ["README"], []),
    ("echo hi >> CHANGELOG", ["CHANGELOG"], []),
    ('echo x > "my file.txt" 2>&1', ["my file.txt"], []),
    ("cat 'with space.py'", [], ["with space.py"]),
    ("sed -n '1,80p' src/api.py", [], ["src/api.py"]),
    ("sed -e 's/a/b/' x.py", [], ["x.py"]),
    ("sed -i 's/a/b/' x.py y.py", ["x.py", "y.py"], []),
    ("head -n 20 a.txt | tee -a log.txt", ["log.txt"], ["a.txt"]),
    ("tail -f app.log", [], ["app.log"]),
    ("make 2>/dev/null >/dev/null", [], []),
    ("make > build.log 2>&1", ["build.log"], []),
    ("cd sub && cat ../x y && echo 1 > out", ["sub/out"], ["x", "sub/y"]),
    ("grep -rn apply_patch src/", [], []),
    ("rg 'cat foo' src", [], []),
    ("FOO=1 cat a", [], ["a"]),
    ("cat > out.md <<EOF\n> not a redirect\ncat fake\nEOF\nls", ["out.md"], []),
    ("echo 'unterminated", [], []),
    ("python -c 'print(1)' > /dev/null", [], []),
])
def test_infer(cmd: str, edits: list[str], reads: list[str]) -> None:
    found = infer(cmd)
    assert (found.edits, found.reads) == (edits, reads)


def test_apply_patch_requires_patch_body() -> None:
    heredoc = "apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: z.py\n+x\n*** End Patch\nEOF"
    assert infer(heredoc).patch
    assert not infer("apply_patch --help").patch
    assert not infer("echo '*** Begin Patch' | grep apply_patch").patch
    assert patch_files(heredoc) == ["z.py"]


def test_strip_heredocs() -> None:
    assert strip_heredocs("cat <<'X' > f\nbody > g\nX\necho done") == "cat <<'X' > f\necho done"

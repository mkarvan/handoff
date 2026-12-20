import json
import shlex
import sys
from pathlib import Path

import pytest

import handoff.hooks as hooks
from handoff.cli import main
from handoff.hooks import (
    CODEX_MARK,
    HookError,
    TomlAmbiguous,
    claude_settings_path,
    codex_config_path,
    codex_line,
    hook_argv,
    install_claude,
    install_codex,
    is_our_argv,
    scan_toml_top_level,
    uninstall_claude,
    uninstall_codex,
)

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = pytest.importorskip("tomli")

EXISTING = {
    "model": "opus",
    "permissions": {"allow": ["Bash(ls:*)"]},
    "hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "notify-send done"}]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}],
    },
}
LEGACY_CLAUDE_CMD = shlex.join([sys.executable, "-m", "handoff", "--hook", "--tool", "claude"])


def _ours(settings: dict, event: str) -> list[dict]:
    return [h for g in settings["hooks"].get(event, []) for h in g["hooks"] if "handoff --hook" in h["command"]]


@pytest.fixture(params=["tomllib", "scanner"])
def toml_mode(request, monkeypatch):
    """Run Codex tests with tomllib (3.11+) and with the conservative 3.10 scanner."""
    if request.param == "scanner":
        monkeypatch.setattr(hooks, "tomllib", None)
    return request.param


# ---------------------------------------------------------------- Claude Code


def test_hook_argv_is_isolated() -> None:
    argv = hook_argv("claude")
    assert argv[0] == sys.executable and argv[1:] == ["-I", "-m", "handoff", "--hook", "--tool", "claude"]
    assert is_our_argv(argv, "claude") and not is_our_argv(argv, "codex")
    assert is_our_argv(["/usr/bin/python3", "-m", "handoff", "--hook", "--tool", "claude"], "claude")  # legacy
    for foreign in (["my-handoff", "--hook"], ["/bin/sh", "-I", "-m", "handoff", "--hook", "--tool", "claude"],
                    ["python3", "-I", "-m", "handoff", "--hook", "--tool", "claude", "--extra"], "str", None):
        assert not is_our_argv(foreign, "claude")


def test_claude_install_is_idempotent_and_non_clobbering(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(EXISTING))
    assert install_claude(path) == ["Stop", "SessionEnd"]
    assert install_claude(path) == []
    data = json.loads(path.read_text())
    assert data["model"] == "opus" and data["permissions"] == EXISTING["permissions"]
    assert data["hooks"]["PreToolUse"] == EXISTING["hooks"]["PreToolUse"]
    assert data["hooks"]["Stop"][0] == EXISTING["hooks"]["Stop"][0]
    for event in ("Stop", "SessionEnd"):
        (hook,) = _ours(data, event)
        assert hook["type"] == "command" and hook["command"].endswith("-I -m handoff --hook --tool claude")


def test_claude_uninstall_restores_original(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(EXISTING))
    install_claude(path, ("Stop", "SessionEnd", "StopFailure"))
    assert uninstall_claude(path) == 3
    assert json.loads(path.read_text()) == EXISTING
    assert uninstall_claude(path) == 0


def test_claude_install_creates_file_and_uninstall_drops_empty_hooks(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "settings.json"
    install_claude(path)
    uninstall_claude(path)
    assert json.loads(path.read_text()) == {}
    assert uninstall_claude(tmp_path / "missing.json") == 0


def test_claude_refuses_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{ not json")
    with pytest.raises(HookError):
        install_claude(path)
    assert path.read_text() == "{ not json"


def test_unrelated_handoff_like_commands_are_never_ours(tmp_path: Path) -> None:
    lookalikes = {
        "Stop": [
            {"hooks": [{"type": "command", "command": "my-handoff --hook"}]},
            {"hooks": [{"type": "command", "command": "handoff --hook --tool claude"}]},  # user's own wrapper
            {"hooks": [{"type": "command", "command": "/opt/wrap.sh python -m handoff --hook --tool claude"}]},
            {"hooks": []},  # pre-existing empty group must survive
        ],
        "SessionEnd": [{"matcher": "", "hooks": []}],
    }
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": lookalikes}))
    assert install_claude(path) == ["Stop", "SessionEnd"]  # lookalikes did not count as installed
    assert uninstall_claude(path) == 2
    assert json.loads(path.read_text()) == {"hooks": lookalikes}


def test_claude_legacy_install_is_upgraded_and_uninstallable(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": LEGACY_CLAUDE_CMD, "timeout": 60}]}]}}))
    assert install_claude(path, ("Stop",)) == ["Stop"]
    (hook,) = _ours(json.loads(path.read_text()), "Stop")
    assert " -I -m handoff" in hook["command"]
    assert install_claude(path, ("Stop",)) == []
    assert uninstall_claude(path) == 1


@pytest.mark.parametrize("hooks_value", [
    {"Stop": [{"hooks": None}]},
    {"Stop": ["not a group"]},
    {"Stop": [{"hooks": ["not an object"]}]},
    {"Stop": {"not": "a list"}},
    ["not", "an", "object"],
])
def test_claude_malformed_structure_is_refused_before_mutation(tmp_path: Path, hooks_value) -> None:
    path = tmp_path / "settings.json"
    original = json.dumps({"hooks": hooks_value})
    path.write_text(original)
    with pytest.raises(HookError):
        install_claude(path, ("Stop",))
    assert path.read_text() == original


def test_claude_uninstall_tolerates_malformed_unrelated_groups(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": {"Other": [{"hooks": None}], "Weird": "x"}}))
    assert uninstall_claude(path) == 0
    assert json.loads(path.read_text()) == {"hooks": {"Other": [{"hooks": None}], "Weird": "x"}}


def test_filesystem_and_encoding_errors_become_hook_errors(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_bytes(b'{"x": "\xff"}')
    with pytest.raises(HookError, match="UTF-8"):
        install_claude(bad)
    with pytest.raises(HookError):
        uninstall_claude(bad)
    directory = tmp_path / "dir.json"
    directory.mkdir()
    with pytest.raises(HookError, match="regular file"):
        install_claude(directory)
    cfg = tmp_path / "config.toml"
    cfg.write_bytes(b"model = '\xfe'\n")
    with pytest.raises(HookError):
        install_codex(cfg)


def test_symlinked_config_is_edited_at_its_target(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text(json.dumps(EXISTING))
    link = tmp_path / "settings.json"
    link.symlink_to(real)
    install_claude(link)
    assert link.is_symlink() and _ours(json.loads(real.read_text()), "Stop")


def test_concurrent_modification_is_detected(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{}")
    real_load = hooks._load

    def racing_load(p):
        loaded = real_load(p)
        p.write_text(json.dumps({"changed": True}))  # someone else writes meanwhile
        return loaded

    monkeypatch.setattr(hooks, "_load", racing_load)
    with pytest.raises(HookError, match="changed while"):
        install_claude(path)
    assert json.loads(path.read_text()) == {"changed": True}


def test_install_requires_isolated_import(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(hooks, "_isolated_import_ok", lambda exe: False)
    with pytest.raises(HookError, match="-I"):
        install_claude(tmp_path / "s.json")
    with pytest.raises(HookError, match="-I"):
        install_codex(tmp_path / "c.toml")
    assert not (tmp_path / "s.json").exists()


# ---------------------------------------------------------------------- Codex


CODEX_CFG = 'model = "gpt-5-codex"\n\n[mcp_servers.docs]\ncommand = "docs-mcp"\n'


def test_codex_install_idempotent_and_uninstall(tmp_path: Path, toml_mode) -> None:
    path = tmp_path / "config.toml"
    path.write_text(CODEX_CFG)
    assert install_codex(path) is True
    assert install_codex(path) is False
    text = path.read_text()
    first = text.splitlines()[0]
    assert first == codex_line() and '"-I"' in first and CODEX_MARK in first
    assert text.endswith(CODEX_CFG)
    assert uninstall_codex(path) is True
    assert path.read_text() == CODEX_CFG
    assert uninstall_codex(path) is False


def test_codex_install_parses_as_toml(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(CODEX_CFG)
    install_codex(path)
    data = tomllib.loads(path.read_text())
    assert data["notify"] == hook_argv("codex")
    assert data["mcp_servers"]["docs"]["command"] == "docs-mcp"


@pytest.mark.parametrize("cfg", [
    'notify = ["my-notifier"]\n',
    '"notify" = ["existing-notifier"]\n',
    "'notify' = ['lit']\n",
    'notify.program = "x"\n',
    '  notify   =   [\n  "multi",\n  "line",\n]\n',
])
def test_codex_never_replaces_foreign_notify(tmp_path: Path, toml_mode, cfg: str) -> None:
    path = tmp_path / "config.toml"
    original = cfg + CODEX_CFG
    path.write_text(original)
    with pytest.raises(HookError):
        install_codex(path)
    assert path.read_text() == original
    assert uninstall_codex(path) is False and path.read_text() == original


@pytest.mark.parametrize("cfg", [
    '[profiles.x]\nnotify = ["y"]\n',  # notify inside a table is not top level
    'matrix = [\n  ["[not a table]", "x"],\n  [1, 2],\n]\nnotes = "notify = [1]"\n[t]\nk = 1\n',
    'doc = """\nnotify = ["inside a string"]\n[fake.table]\n"""\nlit = \'\'\'\nnotify = 1\n\'\'\'\n',
    '# notify = ["commented"]\nmodel = "m" # notify = 1\n',
    'inline = { a = 1, "b.c" = [1, {d = "e"}] }\ndate = 1979-05-27 07:32:00Z\nflt = 1e3\n',
    "\ufeffmodel = 'bom'\n",
    'model = "crlf"\r\n[t]\r\nx = 1\r\n',
])
def test_codex_install_on_tricky_valid_toml(tmp_path: Path, toml_mode, cfg: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(cfg, newline="")
    assert install_codex(path) is True
    new = path.read_text(encoding="utf-8")
    before = tomllib.loads(cfg.lstrip("\ufeff"))
    after = tomllib.loads(new.lstrip("\ufeff"))
    assert after["notify"] == hook_argv("codex")
    assert {k: v for k, v in after.items() if k != "notify"} == before
    assert uninstall_codex(path) is True
    assert path.read_bytes() == cfg.encode("utf-8")


def test_codex_foreign_marker_lines_are_preserved(tmp_path: Path, toml_mode) -> None:
    cfg = ('model = "m"  # managed-by: handoff (someone copied this comment)\n'
           '[profiles.p]\nnotify = ["x"]  # managed-by: handoff\n'
           'doc = """\n' + codex_line() + '\n"""\n')
    path = tmp_path / "config.toml"
    path.write_text(cfg)
    assert uninstall_codex(path) is False and path.read_text() == cfg  # none of these are ours
    assert install_codex(path) is True
    assert uninstall_codex(path) is True
    assert path.read_text() == cfg


def test_codex_legacy_notify_is_upgraded(tmp_path: Path, toml_mode) -> None:
    legacy = codex_line([sys.executable, "-m", "handoff", "--hook", "--tool", "codex"])
    path = tmp_path / "config.toml"
    path.write_text(legacy + "\n" + CODEX_CFG)
    assert install_codex(path) is True
    assert path.read_text() == codex_line() + "\n" + CODEX_CFG
    assert uninstall_codex(path) is True and path.read_text() == CODEX_CFG


def test_codex_invalid_toml_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("model = \n[[[")
    # 3.11+ rejects it via tomllib; 3.10's scanner refuses it as unanalysable.
    with pytest.raises(HookError, match="not valid TOML|cannot safely analyse"):
        install_codex(path)
    assert path.read_text() == "model = \n[[["


def test_scanner_refuses_ambiguous_constructs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(hooks, "tomllib", None)
    for cfg in ('s = "unterminated\n', 'x = """never closed\n', "weird line\n", 'a = [1, 2\n', 'k = "\\U0001F600"\n'):
        path = tmp_path / "config.toml"
        path.write_text(cfg)
        with pytest.raises(HookError):
            install_codex(path)
        assert path.read_text() == cfg


def test_scanner_reports_top_level_keys() -> None:
    keys, first_table = scan_toml_top_level(
        'a = 1\n"q.k" = [\n 1,\n 2\n]\nb.c = "x"\n[t]\nnotify = 1\n')
    assert [(k.key, k.start_line, k.end_line) for k in keys] == [
        (("a",), 0, 0), (("q.k",), 1, 4), (("b", "c"), 5, 5)]
    assert first_table == 6
    with pytest.raises(TomlAmbiguous):
        scan_toml_top_level("= 1\n")


def test_scope_paths(homes, tmp_path: Path) -> None:
    claude, codex = homes
    assert claude_settings_path("user", tmp_path) == claude / "settings.json"
    assert claude_settings_path("project", tmp_path) == tmp_path / ".claude" / "settings.local.json"
    assert codex_config_path("user", tmp_path) == codex / "config.toml"
    assert codex_config_path("project", tmp_path) == tmp_path / ".codex" / "config.toml"


# ------------------------------------------------------------------------ CLI


@pytest.mark.parametrize("install, uninstall", [
    ("install-hook", "uninstall-hook"),  # primary names
    ("install-hooks", "uninstall-hooks"),  # compatibility aliases
])
def test_cli_install_uninstall(tmp_path: Path, capsys, install: str, uninstall: str) -> None:
    s, c = tmp_path / "s.json", tmp_path / "c.toml"
    args = ["--claude-settings", str(s), "--codex-config", str(c)]
    assert main([install, *args]) == 0
    assert main([install, *args]) == 0
    out = capsys.readouterr().out
    assert "added Stop, SessionEnd" in out and "already installed" in out
    assert main([uninstall, *args]) == 0
    assert json.loads(s.read_text()) == {} and c.read_text() == ""


def test_cli_tool_is_alias_for_target(tmp_path: Path) -> None:
    s, c = tmp_path / "s.json", tmp_path / "c.toml"
    assert main(["install-hook", "--tool", "codex", "--claude-settings", str(s), "--codex-config", str(c)]) == 0
    assert c.exists() and not s.exists()
    assert main(["uninstall-hook", "--target", "codex", "--codex-config", str(c)]) == 0


def test_cli_reports_conflict(tmp_path: Path, capsys) -> None:
    c = tmp_path / "c.toml"
    c.write_text('notify = ["x"]\n')
    assert main(["install-hook", "--target", "codex", "--codex-config", str(c)]) == 1
    assert "refusing" in capsys.readouterr().err


def test_cli_reports_filesystem_errors_cleanly(tmp_path: Path, capsys) -> None:
    d = tmp_path / "dir.json"
    d.mkdir()
    assert main(["install-hook", "--target", "claude", "--claude-settings", str(d)]) == 1
    assert "Claude Code:" in capsys.readouterr().err


@pytest.mark.parametrize("events, msg", [
    ("", "at least one"), (" , ", "at least one"), ("Stop,NotAnEvent", "unknown event"), ("stop;rm", "invalid"),
])
def test_cli_event_validation(tmp_path: Path, capsys, events: str, msg: str) -> None:
    s = tmp_path / "s.json"
    with pytest.raises(SystemExit):
        main(["install-hook", "--target", "claude", "--claude-settings", str(s), "--events", events])
    assert msg in capsys.readouterr().err and not s.exists()


def test_cli_unknown_event_allowed_explicitly(tmp_path: Path) -> None:
    s = tmp_path / "s.json"
    assert main(["install-hook", "--target", "claude", "--claude-settings", str(s),
                 "--events", "Stop,FutureEvent", "--allow-unknown-events"]) == 0
    assert list(json.loads(s.read_text())["hooks"]) == ["Stop", "FutureEvent"]


def test_cli_user_scope_uses_env_homes(homes) -> None:
    assert main(["install-hook", "--target", "claude", "--events", "Stop"]) == 0
    data = json.loads((homes[0] / "settings.json").read_text())
    assert list(data["hooks"]) == ["Stop"]

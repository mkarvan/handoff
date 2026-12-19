import json
from pathlib import Path

import pytest

from handoff.cli import main
from handoff.hooks import (
    CODEX_MARK,
    HookError,
    claude_settings_path,
    codex_config_path,
    install_claude,
    install_codex,
    uninstall_claude,
    uninstall_codex,
)

EXISTING = {
    "model": "opus",
    "permissions": {"allow": ["Bash(ls:*)"]},
    "hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "notify-send done"}]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}],
    },
}


def _ours(settings: dict, event: str) -> list[dict]:
    return [h for g in settings["hooks"].get(event, []) for h in g["hooks"] if "handoff --hook" in h["command"]]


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
        assert hook["type"] == "command" and hook["command"].endswith("-m handoff --hook --tool claude")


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


CODEX_CFG = 'model = "gpt-5-codex"\n\n[mcp_servers.docs]\ncommand = "docs-mcp"\n'


def test_codex_install_idempotent_and_uninstall(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(CODEX_CFG)
    assert install_codex(path) is True
    assert install_codex(path) is False
    text = path.read_text()
    first = text.splitlines()[0]
    assert first.startswith("notify = [") and '"--hook"' in first and CODEX_MARK in first
    assert text.endswith(CODEX_CFG)
    assert uninstall_codex(path) is True
    assert path.read_text() == CODEX_CFG
    assert uninstall_codex(path) is False


def test_codex_install_parses_as_toml(tmp_path: Path) -> None:
    tomllib = pytest.importorskip("tomllib")
    path = tmp_path / "config.toml"
    path.write_text(CODEX_CFG)
    install_codex(path)
    data = tomllib.loads(path.read_text())
    assert data["notify"][-3:] == ["--hook", "--tool", "codex"]
    assert data["mcp_servers"]["docs"]["command"] == "docs-mcp"


def test_codex_never_replaces_foreign_notify(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    original = 'notify = ["my-notifier"]\n' + CODEX_CFG
    path.write_text(original)
    with pytest.raises(HookError):
        install_codex(path)
    assert path.read_text() == original
    # a notify key inside a table is not the top-level notify
    path.write_text('[profiles.x]\nnotify = ["y"]\n')
    assert install_codex(path) is True


def test_scope_paths(homes, tmp_path: Path) -> None:
    claude, codex = homes
    assert claude_settings_path("user", tmp_path) == claude / "settings.json"
    assert claude_settings_path("project", tmp_path) == tmp_path / ".claude" / "settings.local.json"
    assert codex_config_path("user", tmp_path) == codex / "config.toml"
    assert codex_config_path("project", tmp_path) == tmp_path / ".codex" / "config.toml"


def test_cli_install_uninstall(tmp_path: Path, capsys) -> None:
    s, c = tmp_path / "s.json", tmp_path / "c.toml"
    args = ["--claude-settings", str(s), "--codex-config", str(c)]
    assert main(["install-hooks", *args]) == 0
    assert main(["install-hooks", *args]) == 0
    out = capsys.readouterr().out
    assert "added Stop, SessionEnd" in out and "already installed" in out
    assert main(["uninstall-hooks", *args]) == 0
    assert json.loads(s.read_text()) == {} and c.read_text() == ""


def test_cli_reports_conflict(tmp_path: Path, capsys) -> None:
    c = tmp_path / "c.toml"
    c.write_text('notify = ["x"]\n')
    assert main(["install-hooks", "--target", "codex", "--codex-config", str(c)]) == 1
    assert "refusing" in capsys.readouterr().err


def test_cli_user_scope_uses_env_homes(homes) -> None:
    assert main(["install-hooks", "--target", "claude", "--events", "Stop"]) == 0
    data = json.loads((homes[0] / "settings.json").read_text())
    assert list(data["hooks"]) == ["Stop"]

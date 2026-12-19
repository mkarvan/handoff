# handoff

When Claude Code or Codex hits its usage limit, the input box locks and the agent you
switch to starts with no context. `handoff` reads the stuck agent's session log from
disk, adds the repo's git state, and writes a **`HANDOFF.md`** that the next agent can
read in one pass.

- Stdlib only at runtime, Python 3.10+.
- Deterministic heuristics, no LLM calls, no network.
- Reads Claude Code (`~/.claude/projects/**.jsonl`) and Codex (`~/.codex/sessions/**/rollout-*.jsonl`) logs.

## Install

```bash
pipx install /path/to/handoff        # isolated, recommended
# or
pip install -e /path/to/handoff      # editable, for development
pip install -e '/path/to/handoff[test]' && pytest
```

This installs a `handoff` console script (`python -m handoff` also works).

## Demo

```console
$ cd ~/code/shop
$ handoff
Wrote /home/me/code/shop/HANDOFF.md (claude session 3f1c9a2e-7b44-4d1a-9c0e-2a6f5e8b1d37)
$ codex "Read HANDOFF.md and continue"      # or paste its Next-Agent Prompt
```

Sample `HANDOFF.md`:

````markdown
# HANDOFF

- **Tool:** Claude Code 2.1.326
- **Session:** `3f1c9a2e-7b44-4d1a-9c0e-2a6f5e8b1d37`
- **Log:** `/home/me/.claude/projects/-home-me-code-shop/3f1c9a2e-7b44-4d1a-9c0e-2a6f5e8b1d37.jsonl`
- **CWD:** `/home/me/code/shop`
- **Git branch:** `feature/login`
- **Generated:** 2026-12-19T14:02:11Z
- **Usage/rate limit detected:** yes — rate_limit You've hit your limit · resets 3pm (Europe/Berlin)

## Original Goal

> Add a login form with validation to the app

**Follow-up asks:**
- also make the button blue

## What's Done

- 2 user prompt(s), 3 assistant message(s), 6 tool call(s) (2×Bash, 1×Read, 1×Edit, 1×Write, 1×TodoWrite).
- Files edited (2): `src/app.py`, `src/login.py`
- Files inspected (1): `src/app.py`
- Recent commands (2 unique):
  - `pytest -q tests/test_login.py`
  - `ruff check src`

**Latest assistant summary:**

> Progress: login form added, one test failing.
>
> Next steps:
> - Fix the empty password check
> - TODO: wire the blue button style

## Files Changed

**Working tree (`git status --porcelain`):**

```
 M src/app.py
?? src/login.py
```

**Unstaged (`git diff --stat`):**

```
 src/app.py | 12 +++++++++---
 1 file changed, 9 insertions(+), 3 deletions(-)
```

**Edited/written per session log:**

- `src/app.py`
- `src/login.py`

## Failing Tests & Commands

- `pytest -q tests/test_login.py`

  ```
  [exit 1] Exit code 1
  FAILED tests/test_login.py::test_empty - AssertionError
  1 failed, 3 passed
  ```

## Open TODOs

- [in_progress] Fix empty-password validation
- [pending] Add CSRF token
- Fix the empty password check
- wire the blue button style

## Usage / Rate Limit

**Detected.** Evidence:

- `rate_limit You've hit your limit · resets 3pm (Europe/Berlin)`

## Next-Agent Prompt

```text
Read HANDOFF.md first — you are taking over a Claude Code session that stopped mid-task. Goal: "Add a login form with validation to the app". Verify the working tree against "Files Changed", fix the 1 failing command(s) and finish the 4 open TODO(s), then continue; don't redo completed work.
```
````

## CLI

```
handoff [--tool auto|claude|codex] [--session ID|PATH] [--cwd DIR] [-o FILE]
        [--stdout] [--no-git] [--list [--all]] [--hook]
handoff install-hooks   [--target all|claude|codex] [--scope user|project]
                        [--claude-settings PATH] [--codex-config PATH] [--events Stop,SessionEnd]
handoff uninstall-hooks [--target all|claude|codex] [--scope user|project]
                        [--claude-settings PATH] [--codex-config PATH]
```

| Option | Meaning |
| --- | --- |
| `--tool` | Only consider one agent's logs. `auto` (default) picks the newest matching session from either. |
| `--session` | Session id, id prefix, or a direct path to a `.jsonl` log. |
| `--cwd` | Project directory to match (default: current directory). |
| `-o, --output` | Output file (default `HANDOFF.md`). Relative paths resolve against the git repo root. |
| `--stdout` | Print instead of writing a file. |
| `--no-git` | Skip `git status` / `git diff`. |
| `--list` | List sessions for this repo (`--all`: every project) and exit. |
| `--hook` | Hook mode: read hook JSON from stdin or a trailing argument. Never fails and prints nothing; exits 0 when nothing matches. |

**Session matching.** A session matches when its recorded `cwd` (with symlinks resolved)
is the current directory, the git repo root, or any directory inside the repo. The most
recently modified match wins. Log locations follow `CLAUDE_CONFIG_DIR` (default
`~/.claude`) and `CODEX_HOME` (default `~/.codex`).

**What goes in each section**

- **Original Goal**: the first real user prompt. Slash-command wrappers, caveats, `isMeta`
  entries, tool results, and Codex `<environment_context>`/AGENTS.md injections are skipped.
  Later prompts are listed as follow-up asks.
- **What's Done**: tool-call tally, files edited and inspected, recent unique commands, and
  the latest assistant message.
- **Files Changed**: `git status --porcelain`, `git diff --stat`, `git diff --cached --stat`,
  plus files touched in the log (Claude `Edit`/`Write`/`MultiEdit`/`NotebookEdit`; Codex
  `apply_patch`, including `apply_patch` heredocs and `>`/`tee` redirects in shell).
- **Failing Tests & Commands**: tool results with a non-zero exit code or `is_error`. Shows
  the last few output lines, deduplicated by command, and notes when a later run of the same
  command passed. Tool uses you rejected are ignored.
- **Open TODOs**: unfinished items from `TodoWrite`, `TaskCreate`/`TaskUpdate`,
  `ExitPlanMode` checklists, and Codex `update_plan`, plus `- [ ]`, `TODO:`, and
  "Next steps:" bullets in recent assistant messages.
- **Usage / Rate Limit**: Claude API error messages (`isApiErrorMessage`,
  `error: "rate_limit"`), system entries, Codex `error` events, and Codex `token_count`
  rate limits at 100% or more. Plain assistant text only counts on strong phrases such as
  "hit your limit" or "usage limit reached", so code *about* rate limiting is not flagged.

## Hooks

```bash
handoff install-hooks                    # Claude Code (user settings) + Codex (user config)
handoff install-hooks --scope project    # <repo>/.claude/settings.local.json + <repo>/.codex/config.toml
handoff uninstall-hooks                  # removes only what handoff added
```

Both commands are idempotent. Existing settings and other hooks are never touched. Invalid
JSON, or a conflicting key, is reported and the file is left unchanged. The hook command
uses the absolute path of the Python that ran `install-hooks`, so it works without `PATH`
setup.

**Claude Code** gets standard command hooks for `Stop` (refreshes the file after every
turn) and `SessionEnd` (when you quit the locked session):

```json
{
  "hooks": {
    "Stop": [{ "hooks": [{ "type": "command", "command": "/path/python -m handoff --hook --tool claude", "timeout": 60 }] }],
    "SessionEnd": [{ "hooks": [{ "type": "command", "command": "/path/python -m handoff --hook --tool claude", "timeout": 60 }] }]
  }
}
```

The hook reads `session_id`, `transcript_path`, and `cwd` from the hook's stdin JSON. Use
`--events` to choose other events, e.g. `--events Stop,SessionEnd,StopFailure` if your
Claude Code version has a failure event.

**Codex** has no general hook system for this. It has the top-level `notify` program in
`config.toml`, which runs after each agent turn with one JSON argument (`thread-id`, `cwd`,
…). handoff adds:

```toml
notify = ["/path/python", "-m", "handoff", "--hook", "--tool", "codex"]  # managed-by: handoff
```

If you already have a `notify` program, handoff will **not** replace it. Either call
`handoff --hook --tool codex "$1"` from your existing notify script, or use a shell wrapper,
which also covers turns that end on a usage-limit error:

```bash
# ~/.bashrc / ~/.zshrc
codex() { command codex "$@"; local rc=$?; handoff --tool codex >/dev/null 2>&1; return $rc; }
```

Hook-generated `HANDOFF.md` files land in the repo root. Add `HANDOFF.md` to your
`.gitignore` (or global gitignore) if you don't want to commit them.

## Limitations

- Heuristics only: summaries are the agent's own latest message, not a real summary.
- Log formats are internal and change between releases. Parsing targets Claude Code 2.1.x
  and Codex 0.170-era rollouts and skips unknown or malformed lines instead of failing.
- Codex `notify` doesn't fire when a turn aborts (e.g. on a usage-limit error), so the file
  may be one turn old; use the wrapper above to refresh on exit.
- Claude `Stop` hooks don't fire when a turn ends on an API error. `SessionEnd` (on quit)
  covers that case.
- Shell-based file edits are only detected for `apply_patch`, `>`/`>>` redirects, and `tee`.
- Sub-agent (sidechain) transcripts are ignored.

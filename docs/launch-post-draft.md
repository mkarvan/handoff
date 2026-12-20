# Launch post draft (NOT posted)

Status: draft for Michael's review. Nothing has been posted. The repo is still private,
so the post has no link yet.

## Option A: single post

```text
Hit your Claude Code or Codex usage limit and the input box locks? The next agent starts blind.

handoff reads the stuck agent's session log straight from disk, adds your git state, and writes a HANDOFF.md with the goal, what's done, files changed, failing tests and open TODOs.

Runs on its own via hooks. No LLM calls, no network.
```

## Option B: short thread

```text
1/ Hit your Claude Code or Codex usage limit mid-task? The input box locks, you switch agents, and the new one starts with zero context.

2/ handoff reads the session log from disk (no need to type anything into the locked session) and writes HANDOFF.md:
- original goal and follow-up asks
- what's done
- files changed (git + session log)
- failing tests and commands
- open TODOs
- a one-line prompt for the next agent

3/ It can run automatically when a session ends: Stop/SessionEnd hooks for Claude Code, notify for Codex. Python 3.10+, standard library only, no LLM calls, no network.

4/ Demo: Claude Code stops with a failing test, handoff writes HANDOFF.md, Codex picks it up and finishes with tests passing. [attach docs/demo.gif]
```

## Notes for review
- Claims checked: reads logs from disk, git state, listed sections, hooks, stdlib only, no LLM or network. The demo matches docs/demo.gif.
- Not claimed: that it was tested on a real usage-limit lock (it hasn't been yet).
- Add the repo link only after Michael decides to make it public.

"""One rule for "this tool call was rejected/denied, not failed", shared by HANDOFF.md and
the ``--full`` transcript so both always agree.

A rejection is a tool call the user or the permission system refused to run; it is not a
failure and must not be retried without the user's approval. Evidence, strongest first:

1. Codex: a structured status in the log (``status: declined | rejected | denied``);
2. Claude Code: a result already marked as failed (``is_error``) whose output *starts with*
   one of the harness's own refusal messages (``REFUSAL_RE``). Anchoring at the start matters:
   refusals are emitted instead of running the tool, so they never follow program output,
   while application errors that merely mention "requires approval" or "denied by policy"
   ("Exit code 1\\nAssertionError: deployment requires approval") stay failures. A successful
   result is never a rejection, whatever its output says;
3. Codex, for shell / patch / exec outputs with no exit code: output that starts with Codex's
   own "<what> rejected by user" message (``CODEX_UNFLAGGED_RE``), which Codex writes with no
   error flag. Codex results are never matched against ``REFUSAL_RE``: their text is raw
   program output (``aggregated_output``, stdout/stderr), not a harness message.
"""

from __future__ import annotations

import re

# Optional wrappers seen in front of a harness message.
_LEAD = r"\A\s*(?:<tool_use_error>\s*)?(?:Error:\s*)?"

# End of a short refusal phrase: end of text or line, or a sentence end.
_END = r"(?:\s*[.!]?\s*(?:</tool_use_error>\s*)?(?:\n|\Z)|[.!]\s)"

# Claude Code / Codex refusal messages, as observed in real logs (Claude Code 1.x-2.1.3xx,
# Codex). Kept specific on purpose: generic words ("rejected", "declined", "permission denied")
# also appear in real failures (git push "[rejected]", EACCES "Permission denied",
# "patch rejected: context mismatch").
REFUSAL_RE = re.compile(_LEAD + r"(?:" + "|".join([
    r"The user doesn't want to (?:proceed|take this action)",  # older Claude Code: user said no
    r"(?:The )?tool use was (?:rejected|denied)",
    r"Permission for this tool use was denied",  # Claude Code 2.1.3xx, no approval surface
    r"Permission to use [^\n]{1,300}? has been denied",  # deny rules
    r"Claude requested permissions? to [^\n]{1,300}? but you haven't granted it yet",
    r"This (?:\w+ )?command requires (?:explicit )?approval",
    r"This (?:\w+ )?command contains multiple operations\. The following parts? requires? approval",
    r"[^\n]{1,80}? in '[^'\n]{0,500}' was blocked\. For security, Claude Code may only",
    r"Dangerous \w+ operation detected: [^\n]{0,400}?requires explicit approval",
    r"(?:Operation |Tool use |Tool call |Command )?(?:blocked|denied) by (?:a |the )?(?:\S+ )?hook\b",
    # "exec command rejected by user": at most three plain words in front, and the phrase must
    # end the message or its first sentence, so "HTTP 403: denied by user policy" stays a failure.
    r"(?:[A-Za-z_]+ ){0,3}(?:rejected|denied|declined) by (?:the )?user" + _END,
    r"(?:The )?user (?:rejected|declined|denied)\b",
]) + r")", re.IGNORECASE)

# Codex writes some refusals as plain output with no error flag or exit code.
CODEX_UNFLAGGED_RE = re.compile(
    r"\A\s*(?:exec command|patch|command)?\s*(?:was )?rejected by (?:the )?user" + _END, re.IGNORECASE)

# Structured statuses (Codex CommandExecution / FileChange items) meaning "refused, not run".
REFUSED_STATUSES = frozenset({"declined", "rejected", "denied"})
FAILED_STATUSES = frozenset({"failed", "error"})
# Affirmative completion. A FileChange confirms an edit only with one of these: a missing,
# pending, in-progress or unknown status is not evidence that the change was applied.
COMPLETED_STATUSES = frozenset({"completed", "succeeded", "success", "applied"})


def is_rejection(output: str, failed: bool) -> bool:
    """Rule 2: a failed result whose output starts with a harness refusal message."""
    return failed and REFUSAL_RE.match(output) is not None


def is_codex_text_refusal(output: str) -> bool:
    """Rule 3 (the caller checks the tool and that no exit code was recorded)."""
    return CODEX_UNFLAGGED_RE.match(output) is not None


def structured_refusal_text(status: str, output: str = "") -> str:
    """Output to show for a Codex item refused through its structured status."""
    text = f"Rejected/denied by the user or the permission system (status: {status}); not run or applied."
    return f"{text}\n{output}" if output.strip() else text


def refusal_reason(output: str) -> str:
    """First sentence of a refusal, plus Claude Code's "What required approval: ..." detail."""
    text = " ".join(output.split())
    text = re.sub(r"^<tool_use_error>\s*|\s*</tool_use_error>$", "", text)
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    what = re.search(r"What required approval:\s*(.+)", text)
    return f"{_clip(first, 120)} {_clip(what.group(1), 160)}" if what else _clip(first, 120)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

"""Opt-in masking of common secrets (``handoff --redact``).

Pattern-based and best effort: it catches well-known credential formats and obvious
``key=value`` assignments, not every secret a transcript can contain.
"""

from __future__ import annotations

import re

MASK = "[REDACTED]"

# (pattern, replacement). Patterns with a group 1 keep that prefix and mask the rest.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     "-----BEGIN PRIVATE KEY-----" + MASK + "-----END PRIVATE KEY-----"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{8,}"), MASK),  # Anthropic
    (re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{16,}"), MASK),  # OpenAI
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})"), MASK),  # GitHub
    (re.compile(r"\b(?:AKIA|ASIA|AROA|AIDA)[0-9A-Z]{16}\b"), MASK),  # AWS access key id
    (re.compile(r"(?i)(aws_secret_access_key[\"']?\s*[=:]\s*[\"']?)[A-Za-z0-9/+=]{20,}"), r"\1" + MASK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), MASK),  # Slack
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), MASK),  # Google API key
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"), MASK),  # GitLab
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), MASK),  # JWT
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/\-]{8,}=*"), r"\1" + MASK),
    (re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:basic|token)\s+)[A-Za-z0-9._~+/\-]{6,}=*"), r"\1" + MASK),
    (re.compile(r"(?i)(\b[a-z][a-z0-9]*://[^\s:/@]+:)[^\s@/]{3,}(@)"), r"\1" + MASK + r"\2"),  # URL credentials
    (re.compile(
        r"(?i)(\b[A-Za-z0-9_.-]*(?:api[_-]?key|secret|token|passwd|password|access[_-]?key|private[_-]?key)"
        r"[\"']?\s*[=:]\s*[\"']?)(?![\[\s])[^\s\"'`,;]{6,}"),
     r"\1" + MASK),
]


def redact(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text

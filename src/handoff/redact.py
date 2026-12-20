"""Opt-in masking of common secrets (``handoff --redact``).

Pattern-based and best effort: it catches well-known credential formats and obvious
``key=value`` assignments, not every secret a transcript can contain.
"""

from __future__ import annotations

import os
import re
from typing import Any

from handoff.shell import SHELL_FLAG_RE, SHELLS

MASK = "[REDACTED]"
# An optional quote around a key or value; inside serialized JSON it is escaped (\").
_Q = r"(?:\\?[\"'])?"
# One character of an assigned value: stops at whitespace, quotes and separators, and at a
# backslash that escapes a quote (the end of a JSON-escaped quoted value).
_V = r"(?:[^\s\"'`,;\\]|\\[ \t]|\\(?![\"'\s]))"
# A quoted segment concatenated to a shell word (abc'def ghi'): not one that starts with a
# separator, so "password=abcdef', 'next'" does not run into the following item.
_SEG_Q = r"(?:'(?![\s,;])[^'\n]*'|\"(?![\s,;])(?:\\.|[^\"\\\n])*\")"
# One more piece of a shell word after a closing quote ('DB_PASSWORD=it'"'"'s secret').
# Only shell word characters: brackets, braces and backslashes around a quoted string in
# JSON or code ("password=abcdef"}) are not part of the value.
_SEG = r"(?:" + _SEG_Q + r"|[\w@%+=/.~^!#$*?-])"
# A key naming a credential (api_key, client_secret, DB_PASSWORD, secret_key, ...).
_NAME = r"[A-Za-z0-9_.-]*(?:api[_-]?key|secret|token|passwd|password|access[_-]?key|private[_-]?key)(?:[_-]?key)?"
_KEY = r"\b" + _NAME
_SENSITIVE_KEY = re.compile("(?i)" + _NAME)

# (pattern, replacement). Patterns with a group 1 keep that prefix and mask the rest.
_PATTERNS: list[tuple[re.Pattern[str], str | int | None]] = [  # None: _mask_wrapped, 0: _mask_unquoted
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     "-----BEGIN PRIVATE KEY-----" + MASK + "-----END PRIVATE KEY-----"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{8,}"), MASK),  # Anthropic
    (re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{16,}"), MASK),  # OpenAI
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})"), MASK),  # GitHub
    (re.compile(r"\b(?:AKIA|ASIA|AROA|AIDA)[0-9A-Z]{16}\b"), MASK),  # AWS access key id
    (re.compile(r"(?i)(aws_secret_access_key" + _Q + r"\s*[=:]\s*" + _Q + r")[A-Za-z0-9/+=]{20,}"), r"\1" + MASK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), MASK),  # Slack
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), MASK),  # Google API key
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"), MASK),  # GitLab
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), MASK),  # JWT
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/\-]{8,}=*"), r"\1" + MASK),
    (re.compile(r"(?i)(authorization" + _Q + r"\s*[:=]\s*" + _Q + r"(?:basic|token)\s+)[A-Za-z0-9._~+/\-]{6,}=*"),
     r"\1" + MASK),
    (re.compile(r"(?i)(\b[a-z][a-z0-9]*://[^\s:/@]+:)[^\s@/]{3,}(@)"), r"\1" + MASK + r"\2"),  # URL credentials
    # A whole assignment inside shell quotes ('DB_PASSWORD=abc def', "--api-key=a b", as
    # shlex.join writes an argv item with spaces): masked through the closing quote and any
    # shell word pieces glued to it. Only "=" counts here, so quoted prose such as
    # "Password: at least 8 characters" is left alone. A value that is itself quoted
    # inside a double-quoted string ("password=\"x\" y") is left to the quoted-value rules
    # below; inside single quotes it can only be shell concatenation ('K='"'"'a b'"'"'').
    (re.compile(r"(?i)(?<![\w\\])(')(" + _NAME + r"\s*=)([^'\n]*)(?:'" + _SEG + r"*|$)", re.M), None),
    (re.compile(r"(?i)(?<![\w\\])(\")(" + _NAME + r"\s*=)(?!\s*\\?[\"'])((?:\\.|[^\"\\\n])*)(?:\"" + _SEG + r"*|$)", re.M), None),
    (re.compile(r"(?i)(\\\")(" + _NAME + r"\s*=)(?!\s*\\?[\"'])((?:(?!\\\")[^\n])*)(?:\\\"|$)", re.M), None),
    # Quoted values are masked through their closing quote (or the end of the line, if the
    # quote is never closed), so spaces, commas and semicolons inside them cannot leak the
    # rest. Escaped quotes (\" inside serialized JSON) first, then "..." and '...'.
    (re.compile(r"(?i)(" + _KEY + _Q + r"\s*[=:]\s*\\\")(?:(?!\\\")[^\n]){6,}"), r"\1" + MASK),
    (re.compile(r"(?i)(" + _KEY + _Q + r"\s*[=:]\s*\")(?:\\.|[^\"\\\n]){6,}"), r"\1" + MASK),
    (re.compile(r"(?i)(" + _KEY + _Q + r"\s*[=:]\s*')[^'\n]{6,}"), r"\1" + MASK),
    # Unquoted values stop at whitespace and separators.
    # A quoted piece glued to the value (abc'def ghi') is part of the same shell word.
    (re.compile(r"(?i)(" + _KEY + _Q + r"\s*[=:]\s*" + _Q + r")(?![\[\s\"'])((?:" + _V + "|" + _SEG_Q + ")+)"), 0),
]


MIN_VALUE = 6  # shorter assigned values (password="abc", token=None) are left alone


def _mask_wrapped(m: re.Match[str]) -> str:
    """'KEY=value' inside quotes: keep the quote and the key, mask the value."""
    quote, key, value = m.group(1), m.group(2), m.group(0)[len(m.group(1)) + len(m.group(2)):]
    inner = value[: -len(quote)] if value.endswith(quote) else value
    if len(inner.strip("'\"\\ \t")) < MIN_VALUE:
        return m.group(0)
    return quote + key + MASK + quote


def _mask_unquoted(m: re.Match[str]) -> str:
    if len(m.group(2).replace("'", "").replace('"', "")) < MIN_VALUE:
        return m.group(0)
    return m.group(1) + MASK


def redact(text: str) -> str:
    """*text* with common secrets masked: first shell words that are credential assignments
    (or follow a credential flag) are masked whole, then the text-level patterns run."""
    text = _redact_shell(text)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(_mask_wrapped if repl is None else _mask_unquoted if repl == 0 else repl, text)
    return text


# ------------------------------------------------------------------ shell-word pass
#
# Shell scripts (Codex ``bash -lc`` scripts, Claude Bash commands, commands echoed in output)
# hide a value's extent behind quoting: env 'DB_PASSWORD=abc'"'"' def' make is one word whose
# value is "abc' def", and DB_PASSWORD=abc,def is one word too. Each line is split into shell
# words by a small quote-aware scanner that keeps every decoded character's source position;
# the argv rules are applied to the decoded words and the masked values are replaced in the
# original text, keeping the key, the surrounding text and the operators. Lines are scanned
# independently, so an apostrophe in prose cannot pull the following lines into one "word";
# a quote left open at the end of a line ends the word there. Lines with backslash-escaped
# quotes (a command shown as a Python repr) are also read one escaping level down.

_SEPARATORS = frozenset(" \t\r\f\v;&|<>()`")
_WORD_ASSIGN = re.compile(r"(?i)-{0,2}" + _NAME + r"\s*=")
_TRAILING_PUNCT = frozenset(",]})")
_QUOTES = ("'", '"')
_OPENER = {"]": "[", "}": "{", ")": "("}
_GLUE = frozenset("@%+=/.~^!#$*?-_") | frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_SEGMENT_STOP = frozenset(" \t,;")
_MAX_DEPTH = 3


class _Word:
    __slots__ = ("chars", "pos", "quote", "start", "end", "unclosed", "after_sep")

    def __init__(self, start: int) -> None:
        self.chars: list[str] = []  # decoded characters
        self.pos: list[int] = []  # source index of each decoded character
        self.quote: list[str] = []  # how each decoded character was quoted: "", "'", '"' or "\\"
        self.start = start
        self.end = start
        self.unclosed = -1  # source index of a quote still open at the end of the line
        self.after_sep = False  # an operator/separator other than blanks precedes this word

    def add(self, ch: str, i: int, q: str) -> None:
        self.chars.append(ch)
        self.pos.append(i)
        self.quote.append(q)


def _scan_words(line: str, base: int) -> list[_Word]:
    """Split one line (no newline) into shell words; source positions are offset by *base*."""
    words: list[_Word] = []
    w: _Word | None = None
    op = False
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch in _SEPARATORS:
            if w is not None:
                w.end = base + i
                words.append(w)
                w = None
            if ch not in " \t\r\f\v":
                op = True
            i += 1
            continue
        if w is None:
            w = _Word(base + i)
            w.after_sep, op = op, False
        if ch == "'":
            j = line.find("'", i + 1)
            if j < 0:
                w.unclosed = base + i
                j = n
            for k in range(i + 1, j):
                w.add(line[k], base + k, "'")
            i = j + 1
        elif ch == '"':
            j = i + 1
            while j < n and line[j] != '"':
                if line[j] == "\\" and j + 1 < n and line[j + 1] in '"\\$`':
                    j += 1
                w.add(line[j], base + j, '"')
                j += 1
            if j >= n:
                w.unclosed = base + i
            i = j + 1
        elif ch == "\\" and i + 1 < n:
            w.add(line[i + 1], base + i + 1, "\\")  # escaped: glued like a quoted character
            i += 2
        else:
            w.add(ch, base + i, "")
            i += 1
    if w is not None:
        w.end = base + n
        words.append(w)
    return words


def _value_span(text: str, w: _Word, v0: int) -> tuple[int, int] | None:
    """Source span to mask for a credential value starting at decoded character *v0* of *w*.

    A value that starts inside quotes ('DB_PASSWORD=abc'"'"' def', KEY="a b") runs through
    every quoted piece and shell word character glued to it, and stops at other unquoted
    punctuation ('API_KEY=abcdef','next' in code, "password=abcdefgh"} in JSON); the closing
    quote is kept. An unquoted value (DB_PASSWORD=abc,def) runs to the end of the word, except
    into a quoted piece that starts with a separator (password=abcdef', 'next': 'value') unless
    that piece closes right at the end of the word (DB_PASSWORD=abc' def'), and trailing
    list/JSON punctuation (",", "]", "}") is not part of it. A quote left open at the end of the
    line extends the value to the end of the line (or to a backtick ending a Markdown code
    span), when no other quote follows it (DB_PASSWORD=abc' def)."""
    n = len(w.chars)
    if v0 >= n:
        return None
    start = w.pos[v0]
    if w.quote[v0]:
        k = v0
        while k + 1 < n and (w.quote[k + 1] or w.chars[k + 1] in _GLUE):
            k += 1
        end = w.end if (k == n - 1 and w.unclosed >= 0) else w.pos[k] + 1
        return (start, end) if end > start else None
    end, last = w.end, n - 1
    for k in range(v0 + 1, n):
        if w.quote[k] in _QUOTES and w.quote[k - 1] not in _QUOTES and w.chars[k] in _SEGMENT_STOP:
            seg = k
            while seg + 1 < n and w.quote[seg + 1] == w.quote[k] and w.pos[seg + 1] == w.pos[seg] + 1:
                seg += 1
            closes_word = w.unclosed < 0 and seg == n - 1 and w.pos[seg] + 2 == w.end
            # DB_PASSWORD=abc' def: a quote opened in the value and never closed, with no other
            # quote after it, runs to the end of the line (only the value can have opened it),
            # or to a backtick (the end of a Markdown code span: `DB_PASSWORD=abc' def` is ...)
            tail = text[w.pos[k]:w.end]
            open_tail = w.unclosed == w.pos[k] - 1 and seg == n - 1 and not any(c in tail for c in _QUOTES)
            if open_tail and "`" in tail:
                end = w.pos[k] + tail.index("`")
                last = max(j for j in range(k, n) if w.pos[j] < end)
            elif not (closes_word or open_tail):
                end, last = w.pos[k] - 1, k - 1  # up to the opening quote of that piece
            break
    while last > v0 and w.quote[last] == "" and w.chars[last] in _TRAILING_PUNCT and w.pos[last] + 1 == end:
        ch = w.chars[last]
        if ch != "," and w.chars[v0:last + 1].count(_OPENER[ch]) >= w.chars[v0:last + 1].count(ch):
            break  # a balanced bracket is part of the value ({KEYS['x']}, f(x))
        end = w.pos[last]
        last -= 1
    return (start, end) if end > start else None


def _shell_spans(text: str, depth: int = 0) -> list[tuple[int, int]]:
    """Source spans of *text* whose characters are credential values in shell words."""
    spans: list[tuple[int, int]] = []
    base = 0
    for line in text.split("\n"):
        if _SENSITIVE_KEY.search(line):
            found = _line_spans(text, line, base, depth)
            if depth < _MAX_DEPTH and ("\\'" in line or '\\"' in line):
                found = _unescaped_spans(line, base, depth, found)
            spans.extend(found)
        base += len(line) + 1
    return spans


# --- backslash-escaped quotes (a command shown as a Python repr or string literal)
#
# In  ['env \'DB_PASSWORD=abc\'"\'"\' defghijk\' make']  the scanner reads \' as an escaped
# literal quote, so the decoded word starts with a quote and is no assignment. Such a line is
# also read one escaping level down: each string literal containing \' or \" (and the whole
# line, if escaped quotes occur outside any literal) is unescaped (\\ \' \" -> \ ' ") keeping
# source positions, scanned as shell text, and the spans found there are mapped back.


def _escaped_regions(line: str) -> tuple[list[tuple[int, int]], bool]:
    """Contents (start, end) of the quoted literals of *line* that contain a backslash-escaped
    quote, and whether escaped quotes also occur outside them. A quote preceded by a letter or
    digit (an apostrophe: don't) does not open a literal; an unclosed one is skipped."""
    regions: list[tuple[int, int]] = []
    outside = False
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":
            if i + 1 < n and line[i + 1] in _QUOTES:
                outside = True
            i += 2
            continue
        if ch in _QUOTES and not (i and line[i - 1].isalnum()):
            j, esc = i + 1, False
            while j < n and line[j] != ch:
                if line[j] == "\\" and j + 1 < n:
                    esc = esc or line[j + 1] in _QUOTES
                    j += 1
                j += 1
            if j < n:
                if esc:
                    regions.append((i + 1, j))
                i = j + 1
                continue
        i += 1
    return regions, outside


def _unescape(line: str, a: int, b: int) -> tuple[str, list[int], list[int]]:
    """line[a:b] with \\, \' and \" unescaped; for each decoded character the source start and
    end of its representation (relative to *line*)."""
    out: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    i = a
    while i < b:
        if line[i] == "\\" and i + 1 < b and line[i + 1] in "\\'\"":
            out.append(line[i + 1])
            starts.append(i)
            ends.append(i + 2)
            i += 2
        else:
            out.append(line[i])
            starts.append(i)
            ends.append(i + 1)
            i += 1
    return "".join(out), starts, ends


def _unescaped_spans(line: str, base: int, depth: int, raw: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """*raw* (the spans of *line* read as is) plus the spans found in its unescaped reading. Within
    a literal, a raw span overlapping an unescaped one is dropped: the raw reading of a quote
    escaped for a string literal is the wrong one and may swallow the closing quote."""
    regions, outside = _escaped_regions(line)
    found: list[tuple[int, int]] = []
    literal: list[tuple[int, int, list[tuple[int, int]]]] = []
    for a, b in regions + ([(0, len(line))] if outside else []):
        u, starts, ends = _unescape(line, a, b)
        if not _SENSITIVE_KEY.search(u):
            continue
        mapped = [(base + starts[s], base + ends[e - 1]) for s, e in _shell_spans(u, depth + 1) if e > s]
        found.extend(mapped)
        if (a, b) != (0, len(line)) or not outside:
            literal.append((base + a - 1, base + b + 1, mapped))
    keep = [
        (s, e) for s, e in raw
        if not any(a <= s and e <= b and any(s < me and ms < e for ms, me in mapped) for a, b, mapped in literal)
    ]
    return keep + found


# A quote at a word boundary in the source that opens a credential assignment ('DB_PASSWORD=...).
_QUOTED_ASSIGN = re.compile(r"(?i)(?<=[ \t])[\"'](?=-{0,2}" + _NAME + r"\s*=)")


def _line_spans(text: str, line: str, base: int, depth: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    words = _scan_words(line, base)
    # An apostrophe earlier in the line (prose: "a value's extent ... env 'DB_PASSWORD=x' make")
    # can put the scanner out of step, so that the quote opening an assignment is read as a
    # closing one and the value runs to the end of the line. Such a quote is read as opening:
    # the line is scanned in two parts, before it and from it. (A quote that is content of a
    # quoted string, "env 'DB_PASSWORD=x' make", is in step and decoded as a character.)
    starts = {w.start - base for w in words}
    for m in _QUOTED_ASSIGN.finditer(line):
        if m.start() not in starts and not any(base + m.start() in w.pos for w in words):
            p = m.start()
            return _line_spans(text, line[:p], base, depth) + _line_spans(text, line[p:], base + p, depth)
    mask_next = False
    for w in words:
        word = "".join(w.chars)
        # (prose placeholders such as "--api-key VALUE," stay: punctuation is not counted)
        if mask_next and not w.after_sep and len(word.strip().rstrip(",.:")) >= MIN_VALUE \
                and not word.startswith(("-", MASK)):
            q = w.quote[0] if w.quote else ""
            s, e = w.start, w.end
            if q and text[s] == q and w.unclosed < 0 and e - 1 > s and text[e - 1] == q:
                s, e = s + 1, e - 1
            spans.append((s, e))
            mask_next = False
            continue
        mask_next = bool(_ARG_FLAG.fullmatch(word))
        m = _WORD_ASSIGN.match(word)
        # A value that is itself a quoted string inside a quoted string (password=\"x\" y in
        # serialized JSON or code, possibly escaped twice) is left to the text patterns' quoted-value rules; one that
        # starts with the mask was already handled (redaction runs more than once).
        value = word[m.end():] if m else ""
        if m and len(value.strip()) >= MIN_VALUE and value[0] not in "\"'\\" and not value.startswith(MASK):
            span = _value_span(text, w, m.end())
            if span:
                spans.append(span)
                continue
        # (not an assignment whose value is backslash-escaped text: decoding that again as a
        # script would merge words, e.g. password=\\"abc\\" x in code that builds JSON)
        if depth < _MAX_DEPTH and any(q for q in w.quote) and _SENSITIVE_KEY.search(word) \
                and not (m and value.startswith("\\")):
            # quoted shell text inside the word (bash -lc '...', "$(...)"): scan it as a script
            for a, b in _shell_spans(word, depth + 1):
                spans.append((w.pos[a], w.pos[b - 1] + 1))
    if words and words[-1].unclosed >= 0:
        # The open quote may really close a quote begun on an earlier line, or be an
        # apostrophe in prose: scan what follows it as well.
        q0 = words[-1].unclosed - base
        if not any(s <= words[-1].unclosed < e for s, e in spans):
            spans.extend(_line_spans(text, line[q0 + 1:], base + q0 + 1, depth))
    return spans


def _redact_shell(text: str) -> str:
    if not _SENSITIVE_KEY.search(text):
        return text
    try:
        spans = sorted(set(_shell_spans(text)))
    except Exception:  # never let the scanner break redaction: the text patterns still run
        return text
    out: list[str] = []
    last = 0
    for s, e in spans:
        if s < last:  # overlapping: extend the previous mask
            if e > last:
                last = e
            continue
        out.append(text[last:s])
        out.append(MASK)
        last = e
    out.append(text[last:])
    return "".join(out)


# A whole string that is one credential assignment, as an argv item or env entry
# ("DB_PASSWORD=abc def", "--api-key=a b", "DB_PASSWORD=abc' def"): everything after "=" is
# the value, spaces and quotes included.
_ARG_ASSIGN = re.compile(r"(?i)(\s*-{0,2}" + _NAME + r"\s*=)(.+)", re.S)
# A flag whose *next* argv item is a credential (--password VALUE, --api-key VALUE, -token VALUE).
_ARG_FLAG = re.compile(r"(?i)-{1,2}(?![-]|no-)" + _NAME)


def _redact_arg(item: str) -> str:
    m = _ARG_ASSIGN.fullmatch(item)
    if m and len(m.group(2).strip()) >= MIN_VALUE:
        return m.group(1) + MASK
    return redact(item)


def redact_argv(argv: list[Any]) -> list[Any]:
    """An argv list with credential-bearing items masked on the raw items, before any shell
    joining or quoting can split them: a whole ``KEY=value`` / ``--key=value`` assignment
    whose key names a credential keeps the key and loses the value, and the item after a
    credential flag (``--password VALUE``) is masked whole. The script argument of a shell's
    ``-c`` flag and other string items get the text-level patterns; non-string items are
    redacted recursively."""
    out: list[Any] = []
    mask_next = False
    shell = bool(argv) and isinstance(argv[0], str) and os.path.basename(argv[0]) in SHELLS
    script_next = False
    for item in argv:
        if isinstance(item, str):
            if mask_next and item.strip():
                out.append(MASK)
            elif script_next:  # the script of ``sh -c SCRIPT``: shell text, not one assignment
                out.append(redact(item))
            else:
                out.append(_redact_arg(item))
            mask_next = bool(_ARG_FLAG.fullmatch(item))
            script_next = shell and bool(SHELL_FLAG_RE.fullmatch(item))
        else:
            out.append(redact_obj(item))
            mask_next = script_next = False
    return out


def redact_obj(value: Any) -> Any:
    """*value* (decoded JSON) with every string key and value redacted, recursively, so
    patterns are matched before JSON escaping can split them. A non-empty string stored
    under a credential-named key (``{"password": "..."}``) is masked whole."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact(k) if isinstance(k, str) else k: _redact_member(k, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return redact_argv(list(value))  # an argv-style list: masked item by item
    return value


def _redact_member(key: Any, value: Any) -> Any:
    if isinstance(key, str) and isinstance(value, str) and value.strip() and _SENSITIVE_KEY.fullmatch(key):
        return MASK
    return redact_obj(value)

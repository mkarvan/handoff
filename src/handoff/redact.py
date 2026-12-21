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
_KW = (r"(?:api[_-]?key|secret|token|passwd|password|access[_-]?key|private[_-]?key"
       r"|signing[_-]?key|session[_-]?key)")
_RUN = r"[A-Za-z0-9_.-]"
# Password aliases (pwd, mysql_pwd, pass, db_pass, passphrase, passcode, credentials): only as
# a whole key or after a "_" / "." / "-" separator, and only at the end of the key, so that
# ordinary words (passport, passenger, bypass, compass, pass_through, --passphrase-file) are not
# keys. The shell's working-directory variable PWD (upper case, alone) is no password.
_ALIAS = r"(?:pwd|pass|passphrase|passcode|credentials?)"
_ALIAS_NAME = r"(?!(?-i:PWD)(?!" + _RUN + r"))(?:" + _RUN + r"*[_.-])?" + _ALIAS + r"(?!" + _RUN + r")"
_NAME = r"(?:" + _RUN + r"*" + _KW + r"(?:[_-]?key)?|" + _ALIAS_NAME + r")"
# For the free-text "key: value" / "key=value" patterns a bare "pass" is no key: prose and test
# output use it as a word ("First pass: removed duplicates", "--- PASS: TestLogin").
_TEXT_NAME = r"(?:" + _RUN + r"*" + _KW + r"(?:[_-]?key)?|(?!pass(?!" + _RUN + r"))" + _ALIAS_NAME + r")"
# Where a credential key may start: at the start of a run of key characters, or after at most
# three leading dots/dashes (--password, .api_key), or anywhere after four. A later start in the
# same run cannot match when the earliest one does not (its prefix can absorb the difference),
# so this changes no match; it only stops the regex engine from retrying every position of a
# long run (quadratic: "a-a-a-...-password" took seconds at 8k characters).
_RUN_START = (r"(?:(?<!" + _RUN + r")|(?<=(?<!" + _RUN + r")[.-])|(?<=(?<!" + _RUN + r")[.-][.-])"
              r"|(?<=(?<!" + _RUN + r")[.-][.-][.-])|(?<=[.-][.-][.-][.-]))")
_KEY = r"\b" + _RUN_START + _TEXT_NAME
_SENSITIVE_KEY = re.compile("(?i)" + _RUN_START + _NAME)
# Whether text may contain a credential key (a linear pre-check: true whenever _SENSITIVE_KEY.search is).
_HAS_KEY = re.compile("(?i)(?:" + _KW + r"|pwd|pass|credential)")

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
    (re.compile(r"(?i)(?<![\w\\])(')(\+?" + _NAME + r"\s*=)([^'\n]*)(?:'" + _SEG + r"*|$)", re.M), None),
    (re.compile(r"(?i)(?<![\w\\])(\")(\+?" + _NAME + r"\s*=)(?!\s*\\?[\"'])((?:\\.|[^\"\\\n])*)(?:\"" + _SEG + r"*|$)", re.M), None),
    (re.compile(r"(?i)(\\\")(\+?" + _NAME + r"\s*=)(?!\s*\\?[\"'])((?:(?!\\\")[^\n])*)(?:\\\"|$)", re.M), None),
    # Quoted values are masked through their closing quote (or the end of the line, if the
    # quote is never closed), so spaces, commas and semicolons inside them cannot leak the
    # rest. Escaped quotes (\" inside serialized JSON) first, then "..." and '...'.
    # A bare "pass" key is no key in free text ("First pass: removed duplicates"), but at the start
    # of a line, with a quoted value, it is a config entry: pass: "Lemon7!xQ".
    # (A double-quoted value may hold backslash-escaped quotes: pass: "abcdef\"Lemon7!xQ".)
    (re.compile(r"(?m)((?:^|(?<=\\n))[ \t]*(?:[+-][ \t]*)?(?:\\{0,3}[\"']){0,2}[Pp]ass(?:\\{0,3}[\"'])?[ \t]*[=:][ \t]*"
                r"\\\\\\\")(?:\\{8}|\\{7}\"|(?!\\\\\\\")[^\n]){6,}"), r"\1" + MASK),  # serialized twice
    (re.compile(r"(?m)((?:^|(?<=\\n))[ \t]*(?:[+-][ \t]*)?(?:\\?[\"'])?[Pp]ass(?:\\?[\"'])?[ \t]*[=:][ \t]*"
                r"\")(?:\\[^\n]|[^\"\\\n]){6,}"), r"\1" + MASK),
    (re.compile(r"(?m)((?:^|(?<=\\n))[ \t]*(?:[+-][ \t]*)?(?:\\?[\"'])?[Pp]ass(?:\\?[\"'])?[ \t]*[=:][ \t]*"
                r"\\\")(?:\\{4}|\\{3}\"|(?!\\\")[^\n]){6,}"), r"\1" + MASK),
    (re.compile(r"(?m)((?:^|(?<=\\n))[ \t]*(?:[+-][ \t]*)?(?:\\?[\"'])?[Pp]ass(?:\\?[\"'])?[ \t]*[=:][ \t]*"
                r"(\\?[\"']))(?:(?!\2)[^\n]){6,}"), r"\1" + MASK),
    # "PASS" in capitals is test-runner output ("PASS: test-suite.sh", PASS: "suite one"), but a
    # quoted value without blanks there is one word, read as a value: PASS: "Lemon7!xQ".
    (re.compile(r"(?m)((?:^|(?<=\\n))[ \t]*(?:[+-][ \t]*)?(?:\\?[\"'])?PASS(?:\\?[\"'])?[ \t]*[=:][ \t]*"
                r"\\\")(?:(?!\\\")[^\s]){6,}(?=\\\")"), r"\1" + MASK),
    (re.compile(r"(?m)((?:^|(?<=\\n))[ \t]*(?:[+-][ \t]*)?(?:\\{0,3}[\"']){0,2}PASS(?:\\{0,3}[\"'])?[ \t]*[=:][ \t]*"
                r"\\\\\\\")(?:(?!\\\\\\\")[^\s]){6,}(?=\\\\\\\")"), r"\1" + MASK),  # serialized twice
    (re.compile(r"(?m)((?:^|(?<=\\n))[ \t]*(?:[+-][ \t]*)?(?:\\?[\"'])?PASS(?:\\?[\"'])?[ \t]*[=:][ \t]*"
                r"([\"']))(?:\\[^\s]|(?!\2)[^\s\\]){6,}(?=\2)"), r"\1" + MASK),
    # (Serialized, a backslash or quote escaped for the shell inside the value is \\\\ / \\\" once,
    # \\\\\\\\ / \\\\\\\" twice: part of the value, not its closing quote: \"abcdef\\\"Lemon7!xQ\".)
    (re.compile(r"(?i)(" + _KEY + _Q + r"\s*[=:]\s*\\\\\\\")(?:\\{8}|\\{7}\"|(?!\\\\\\\")[^\n]){6,}"), r"\1" + MASK),  # twice
    (re.compile(r"(?i)(" + _KEY + _Q + r"\s*[=:]\s*\\\")(?:\\{4}|\\{3}\"|(?!\\\")[^\n]){6,}"), r"\1" + MASK),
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
    if len(inner.strip("'\"\\ \t")) < MIN_VALUE or _MASKED_LINE.fullmatch(inner):
        return m.group(0)  # (or already masked up to a final serialized line break: "TOKEN=x\n")
    return quote + key + MASK + quote


_MASKED_LINE = re.compile(re.escape(MASK) + r"(?:\\r)?(?:\\n)?")


def _mask_unquoted(m: re.Match[str]) -> str:
    if len(m.group(2).replace("'", "").replace('"', "")) < MIN_VALUE:
        return m.group(0)
    return m.group(1) + MASK


# A line that is nothing but one credential assignment, as in a .env / config file or a diff
# of one: "DB_PASSWORD=R9v;Lemon7!xQ", "+DB_PASSWORD=R9v,Lemon7!xQ", "export API_TOKEN=a;b",
# "  password: a;b" (an optional diff/list marker "+" / "-", indentation and "export ", then
# KEY=VALUE or KEY: VALUE with an unquoted value without blanks, then optionally a " # comment").
# The whole value is masked: a config value runs to the end of the line, and the shell reading
# (where ";" ends a command) would leak the rest. A line whose value has blanks after the
# separator ("DB_PASSWORD=secret123; make test", "password=optional, token=...") is not such a
# line and keeps the shell / text rules.
#
# Serialized text (a JSON string shown raw: "A=1\nDB_PASSWORD=a;b\nB=2") delimits its lines by a
# literal "\n". That reading applies only to a line that itself starts after a literal "\n": its
# value then ends at a literal "\n" / "\r" that starts what looks like another line (another
# "KEY=" / "KEY:", a comment, a blank line, the end of the text or the string's closing quote),
# and an escaped backslash ("\\") is part of it. Any other literal "\n" stays in the value
# (A=1\nDB_PASSWORD=abcdef\new-strong-password masks "abcdef\new-strong-password"), unless the
# value can only end there (A=1\nDB_PASSWORD=a;b\nnext line: "a;b"); a blank also ends it, and
# so does a double or single quote or a backtick (the end of the string or Markdown code span the
# text is in: r'A=1\nDB_PASSWORD=abcdef\new-strong-password' masks it whole). A line at the
# start of a real line is plain config text, whose value runs to the end of the line,
# backslashes included (DB_PASSWORD=abcdef\new-strong-password is one value). A line right after
# an opening double or single quote ("export DB_PASSWORD=a;b" in code, a JSON string, or a shell
# command; 'password: a;b' in a Python list, unless more of a shell word is glued to the closing
# single quote: 'DB_PASSWORD=abc'"'"' def' is shell concatenation, left to the shell pass) is
# masked only when its value runs to the closing quote (or a final "\n" before it), literal "\n" / "\r" included:
# "DB_PASSWORD=abcdef\new-strong-password" is a shell or raw-string value just as well as a
# serialized one, and keeping what follows the "\n" would leak it.
_CONFIG_KEY = r"[ \t]*(?:[+-][ \t]*)?(?:export[ \t]+)?" + _NAME + r"[ \t]*[=:][ \t]*"
# (at the start of a real line the key may be quoted, as in YAML: "password": apple;pie)
_CONFIG_KEY_Q = (r"[ \t]*(?:[+-][ \t]*)?(?:export[ \t]+)?(?:\"" + _NAME + r"\"|'" + _NAME + r"'|" + _NAME + r")"
                 r"[ \t]*[=:][ \t]*")
_SERIALIZED_EOL = (r"\\[nr](?=\\[nr]|\"|\r?$|[ \t]*(?:[+-][ \t]*)?(?:export[ \t]+)?[A-Za-z_][\w.-]*[ \t]*[=:]"
                   r"|[ \t]*[#;\[\]{}]|(?:EOF|EOT|END|[A-Z_]*_EOF)(?=\\[nr]|\"|\r?$))")  # (a heredoc end)
# (right after an opening quote, the key may be quoted too: '"password": apple;pie' in code)
_CONFIG_KEY_QQ = (r"[ \t]*(?:[+-][ \t]*)?(?:export[ \t]+)?(?:\\?\"" + _NAME + r"\\?\"|'" + _NAME + r"'|" + _NAME + r")"
                  r"[ \t]*[=:][ \t]*")
# The last alternative is a YAML line whose value goes on after a blank ("password: apple;pie
# extra"): its first word is masked when it holds a separator, which the text patterns below
# would stop at ("apple" alone is too short to count), and so is a literal with a separator
# ("password: true, extra", like "password: true," at the end of the line).
_CONFIG_LINE = re.compile(
    r"(?im)(^" + _CONFIG_KEY_Q + r")(?![\"'\[]|\\[\"'])([^\s\"'`]+)(?=(?:[ \t]+#[^\n]*)?[ \t]*\r?$)"
    r"|((?<=\\n)" + _CONFIG_KEY + r")"
    r"(?![\"'\[])((?:[^\s\"'`\\]|\\\\|(?!" + _SERIALIZED_EOL + r")\\[nr])+)"
    r"(?=\s|\\[nr]|[\"'`]|$)"
    r"|(?<=(\")|')(" + _CONFIG_KEY_QQ + r")(?![\"'\[])((?:[^\s\"'`\\]|\\[^\s\"'])+?)((?:\\r)?(?:\\n)?)"
    r"(?=(?(5)\\?\"|\\?'(?![\w\"'\\])))"
    r"|(^" + _CONFIG_KEY_Q.replace("[=:]", ":") + r")(?![\"'\[]|\\[\"'])"
    r"([^\s\"'`,;]*(?:[,;]+[^\s\"'`,;]+)+[,;]*|(?:true|false|null|none|nil)[,;]+)(?=[ \t]+[^\s#])")


# The same continuation inside serialized text (a JSON string: "--password \\\n  VALUE"): an
# escaped backslash directly followed by an escaped newline. A lone literal "\n" is not one.
# Text serialized twice ("--password \\\\\\n  VALUE") is recognized too, and so is an indented
# diff marker before the value. A quoted value (\"VALUE\", \\\"VALUE\\\" or 'VALUE') is masked
# inside its quotes; see _quoted_end for where it ends. An unquoted value may contain escaped
# backslashes (abc\\def).
# An unescaped double quote, as decoded: the end of the string the text is in (JSON), or a shell
# quote inside code that delimits its strings otherwise (json.dumps('... abcdef"Lemon7" db')).
_RAW_QUOTE = "\ue000"
_JSON_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "/": "/", "\\": "\\", '"': '"', "'": "'",
                 _RAW_QUOTE: '"'}


class _Serialized:
    """The characters of serialized text (a JSON string, once or twice) from index *start* on,
    decoded *level* times, each with the source index just after it. A double quote not escaped
    at every level is decoded as _RAW_QUOTE. Decoding stops at a real line break. Characters are
    decoded on demand, so a scan that stops early stays cheap."""

    def __init__(self, text: str, start: int, level: int, keep_breaks: bool = False) -> None:
        self.chars: list[str] = []
        self.ends: list[int] = []
        self.text, self.level = text, level
        self._it = self._decode(self._raw(text, start), level, keep_breaks)

    @staticmethod
    def _raw(text: str, start: int):  # type: ignore[no-untyped-def]
        for k in range(start, len(text)):
            yield text[k], k + 1

    @classmethod
    def _decode(cls, src, level: int, keep_breaks: bool = False):  # type: ignore[no-untyped-def]
        # (with *keep_breaks* only a real line break stops decoding, not a serialized one decoded
        # by an inner level: text serialized twice holding "\\\\n" goes on)
        if level > 1:
            src = cls._decode(src, level - 1, keep_breaks)
        for c, e in src:
            if c == "\n" and (level == 1 or not keep_breaks):
                return
            if c == '"':
                c = _RAW_QUOTE
            elif c == "\\":
                nxt = next(src, None)
                if nxt is None:
                    return
                c2, e = nxt
                if c2 == "u":
                    hexits = ""
                    for _ in range(4):
                        h, e = next(src, ("", e))
                        hexits += h
                    if len(hexits) != 4 or not all(h in "0123456789abcdefABCDEF" for h in hexits):
                        return
                    c = chr(int(hexits, 16))
                elif c2 in _JSON_ESCAPES:
                    c = _JSON_ESCAPES[c2]
                else:
                    return  # (not serialized text after all)
            yield c, e

    def get(self, k: int) -> str | None:
        while len(self.chars) <= k:
            nxt = next(self._it, None)
            if nxt is None:
                return None
            self.chars.append(nxt[0])
            self.ends.append(nxt[1])
        return self.chars[k]


def _serialized_word(text: str, p: int, level: int, open_sq: bool = False,
                     brackets: str = "") -> tuple[int, int] | None:
    """The shell word starting at *p* in text serialized *level* times: (its source end, how
    many characters of the word it holds, not counting quoting and escaping), or None for no
    word.

    The serialized text is decoded (_Serialized, keeping the source offsets) and read with shell
    quoting: the word runs to a blank, a line break, a backtick or the end of the string it is
    in. A backslash escapes the next character (prefix\\ Lemon7, \\u00e9); a single-quoted piece
    runs to the next single quote with backslashes and double quotes in it literal
    (prefix'\\Lemon7', prefix'"Lemon7"'); a double-quoted piece runs to the next unescaped
    double quote. Quoted pieces are part of the word whatever they hold: empty (prefix''Lemon7),
    blank (prefix" "Lemon7) or punctuation only (prefix" !!!@#$%"). A quote in code around the
    text is told from a shell quote by four guards only:
      - a quote followed by a blank, a line break or the end of the text, or one that is never
        closed, is a closing quote (abcdefgh"} at the end of a JSON string; abcdef' db);
      - a double quote not escaped at every serialization level (the end of the string the text
        is in) stops a quoted piece that starts with a blank or list punctuation, and a word
        when it is followed by one, by a quote or by a backslash (abcdef"), '{...'; abc"' if);
      - a quoted piece that opens with a blank or list punctuation and holds nothing but blanks
        and list / operator punctuation is the gap between two strings in code, not part of the
        word (abcdef', 'next'; abc' + 'def; abcdef"), ("; abc' -> 'def), when the same quote
        comes again later in the string the text is in (the end of the next string in code);
        without one it is a quoted piece of the shell word (prefix','Lemon7 db; prefix' + 'x y);
      - with *open_sq* (a single quote left open before the flag on its line), a single-quoted
        piece holding only blanks is the gap between two quoted shell arguments
        ('export DB_PASSWORD=\\\\\\n  abcdefgh' 'next argument').
    """
    s = _Serialized(text, p, level)
    k = count = 0
    while True:
        c = s.get(k)
        if c is None or c in " \t\r\n\f\v`":
            break
        if c == "\\":
            c2 = s.get(k + 1)
            if c2 is None or c2 in "\r\n":
                break  # (a line continuation)
            k, count = k + 2, count + 1
            continue
        if c in "'\"" + _RAW_QUOTE:
            nxt = s.get(k + 1)
            if nxt is None or nxt in "\r\n\f\v" + _RAW_QUOTE:
                break  # (the end of the text or of the string it is in)
            if c == _RAW_QUOTE and nxt in " \t,;)]}\"'\\":
                break
            # a piece that opens with a blank or list punctuation may be the gap between strings
            lead = nxt in " \t,;)]}"
            close = (c,) if c == "'" or lead else ('"', _RAW_QUOTE)
            j = k + 1
            while True:
                cj = s.get(j)
                if cj is None or cj in "\r\n" or cj in close or lead and cj == _RAW_QUOTE:
                    break
                j += 2 if c != "'" and cj == "\\" and s.get(j + 1) not in (None, "\r", "\n") else 1
            closed = s.get(j) in close
            inner = "".join(s.chars[k + 1:j])
            # (a piece opening with other operator punctuation may be such a gap too: abcdef': 'next')
            gap = (lead or nxt in _GAP_START) and closed and bool(_CODE_GAP.fullmatch(inner)) \
                and (_string_follows(s, j + 1, c, " " in inner or "\t" in inner, open_sq, brackets, inner)
                     or _assign_follows(s, j + 1))
            if gap or lead and (not closed or open_sq and c == "'" and not inner.strip(" \t")):
                break  # (a closing quote: abcdef' db, abcdef', 'next', abcdefgh"})
            if closed:  # a closed quoted piece: its contents are part of the word
                count += j - k - 1
                k = j + 1
            else:
                k += 1  # an unclosed quote: glued to the rest of the word
            continue
        k, count = k + 1, count + 1
    return (s.ends[k - 1], count) if k else None


def _string_follows(s: _Serialized, j: int, quote: str, spaced: bool = False, open_sq: bool = False,
                    brackets: str = "", gap: str = ",") -> bool:
    """Whether a string in code plausibly starts at index *j* of *s*, after a gap between two
    strings (abcdef', 'next'; abc': 'value'; ['abc','def']): the next *quote* on the same decoded
    line closes it. That quote must end a string: not be glued to a word (don't, 'ok', 'z'), and
    after a gap without blanks (',') be followed by list punctuation or the end of the string the
    text is in, a blank only after a gap with blanks (abc', 'next' and). A string holding a
    comment or another command (Lemon7 db # it, Lemon7 db && echo) is no next string. A shell
    word glued to a quoted piece (prefix','Lemon7!xQ db # don't) has no such quote.

    The quote must plausibly close a string, not open a later shell argument or command, nor
    end an enclosing quoted string (with *open_sq*, a single quote left open before the flag):
      - a string ending in a blank or in closing punctuation is none (prefix','Lemon7!xQ db; echo
        '/tmp', db | grep '.*', db '--help', db]', db,', db)');
      - a string holding a blank follows only a gap with blanks or a "," / ":" one (*gap*: not
        prefix'='Lemon7!xQ db', prefix';'Lemon7!xQ db');
      - a string holding a blank is none when its quote is followed by a closing bracket that
        no bracket opened before it on the line (*brackets*: the brackets before the flag) closes
        (prefix','Lemon7!xQ db'], db')), by list punctuation other than before another string or
        inside such a bracket (db',), or, with *open_sq*, ends the text ('... prefix','Lemon7!xQ
        db'); the text before the blank is then more of the shell word."""
    if not j or s.get(j - 1) is None:
        return False
    k = s.ends[j - 1]
    t = _Serialized(s.text, k, s.level, keep_breaks=True)
    i = 0
    while True:
        c = t.get(i)
        if c is None or c in "\r\n" or c == _RAW_QUOTE and quote != _RAW_QUOTE:
            return False
        if c == quote:
            break
        i += 1
    inner = "".join(t.chars[:i])
    if " #" in inner or "\t#" in inner or "&&" in inner or "||" in inner:
        return False
    if inner[-1:] in (" ", "\t", ",", ";", ")", "]", "}"):
        return False
    blank = " " in inner or "\t" in inner
    if blank and not spaced and gap.strip(" \t") not in (",", ":"):
        return False  # (only a list or dict gap comes before a string with blanks: not prefix'='Lemon7!xQ db')
    d = t.get(i + 1)
    end = d is None or d in "\r\n" or d == _RAW_QUOTE
    if blank and end and open_sq and quote == "'":
        return False
    if blank and d is not None and d in ")]}":
        # (only when it closes a bracket opened before: ['--password \\\n  abcdef', 'next item'];
        # abcdef'), ('next item'))
        if not _open_bracket(brackets + "".join(s.chars[:j]) + inner, d):
            return False
    if blank and d is not None and d in ",;":
        # (only before another string: abcdef', 'next item', 'x'; or inside a bracket opened before)
        rest = t.get(i + 2)
        n = i + 2
        while rest is not None and rest in " \t":
            n += 1
            rest = t.get(n)
        seen = brackets + "".join(s.chars[:j]) + inner
        if rest not in ("'", '"', _RAW_QUOTE) and not any(_open_bracket(seen, cl) for cl in _OPENER):
            return False
    if end or d in ",;:)]}*+%.=[|&<>/-":
        return True
    return spaced and d in " \t"


_OPENER = {")": "(", "]": "[", "}": "{"}


def _open_bracket(seen: str, closer: str) -> bool:
    """Whether *seen* leaves a bracket open that *closer* closes; a closer with no opener before
    it in *seen* is ignored (abcdef'), ('next item': the "(" in the gap is open)."""
    depth = 0
    for ch in seen:
        if ch == _OPENER[closer]:
            depth += 1
        elif ch == closer:
            depth = max(0, depth - 1)
    return depth > 0


def _assign_follows(s: _Serialized, j: int) -> bool:
    """Whether a credential assignment starts at index *j* of *s* ('abcdef','+API_KEY=abc' in code):
    the next item, masked on its own, rather than more of the same word."""
    head = []
    for i in range(j, j + 80):
        c = s.get(i)
        if c is None:
            break
        head.append(c)
    return bool(_WORD_ASSIGN.match("".join(head)))


# What lies between two quoted strings in code ("', '", "' + '", "'), ('", "': '", "' || '",
# "' -> '", "' => '", "' . '"): blanks and list or string-operator punctuation, at least one of
# them. A blank-only or empty piece is shell quoting (prefix" "Lemon7, prefix''Lemon7).
_GAP_START = frozenset(":+([{=|&<>.-")
_CODE_GAP = re.compile(r"[ \t]*[,;:+)\]}([{=|&<>.-]+(?:[ \t]+[,;:+)\]}([{=|&<>.-]+)*[ \t]*")


_LITERAL_BREAK = re.compile(r"(\\+)n")


def _line_start(text: str, flag: int, level: int) -> int:
    """Where the serialized line holding *flag* starts: after the last real line break or literal
    line break before it ("\\n" serialized once, "\\\\n" twice). An escaped backslash before an
    "n" ("printf '%s\\\\n'" serialized once) is no line break."""
    start = text.rfind("\n", 0, flag) + 1
    for b in _LITERAL_BREAK.finditer(text, start, flag):
        run = len(b.group(1))
        if run % 2 or level == 2 and run % 4 == 2:
            start = b.end()
    return start


def _apostrophe(nxt: str | None, after: str | None = None) -> bool:
    """Whether a single quote after a letter or digit, followed by *nxt* (and *after* that), is
    an apostrophe in prose rather than an opening quote: between two letters (it's, don't) or a
    trailing possessive followed by a blank or the end of the text (users' docker ...), also
    with punctuation before that blank (users': docker ..., users', docker ...)."""
    if nxt is not None and nxt in ",:;.!?":
        return after is None or after in " \t\r\n" or after == _RAW_QUOTE
    return nxt is None or nxt.isalnum() or nxt in " \t\r\n" or nxt == _RAW_QUOTE


def _open_single_quote(text: str, flag: int, level: int) -> bool:
    """Whether a single quote is left open before *flag* on its serialized line (since the last
    real or serialized line break), read with shell quoting on the decoded text: an apostrophe
    inside a double-quoted string (echo "don't") or between two letters in prose (it's) opens
    nothing, and an unescaped double quote (the start of the string the text is in) resets."""
    start = _line_start(text, flag, level)
    s = _Serialized(text, start, level)
    state, k = "", 0
    while True:
        c = s.get(k)
        if c is None:
            if not s.ends or s.ends[-1] < flag - 1:
                return text.count("'", start, flag) % 2 == 1  # (not serialized text: count them)
            break
        if s.ends[k] > flag:
            break
        if c == _RAW_QUOTE:
            state = ""
        elif state == "'":
            state = "" if c == "'" else state
        elif c == "\\":
            k += 1
        elif state == '"':
            state = "" if c == '"' else state
        elif c == '"':
            state = c
        elif c == "'" and not (k and s.chars[k - 1].isalnum() and _apostrophe(s.get(k + 1), s.get(k + 2))):
            state = c
        k += 1
    return state == "'"


def _line_brackets(text: str, flag: int, level: int) -> str:
    """The brackets before *flag* on its serialized line, decoded, since the start of the string
    the text is in (an unescaped double quote resets): ['--password \\\n  abcdef', 'next item']
    opens a list whose closing bracket may follow a later string."""
    start = _line_start(text, flag, level)
    s = _Serialized(text, start, level)
    out: list[str] = []
    k = 0
    while True:
        c = s.get(k)
        if c is None or s.ends[k] > flag:
            break
        if c == _RAW_QUOTE:
            out = []
        elif c in "([{)]}":
            out.append(c)
        k += 1
    return "".join(out)


# Blanks in serialized text: real ones or a serialized tab ("\t", "\\t" when serialized twice).
_SBLANK = r"(?:[ \t]|\\{1,2}t)"
# The flag and the serialized line break, then the next line's indentation and diff marker
# (group "mk") with the blanks after it (group "gap").
_ESCAPED_CONTINUATION = re.compile(
    r"(?i)(?:^|(?<=[\s'\"(;&|]))(?:-{1,2}(?!-|no-)" + _NAME + r"|-{0,2}" + _NAME + r"[ \t]*=)[ \t]*"
    r"(?:\\\\[ \t]*(?:\\r)?\\n|(?P<l2>\\\\\\\\)[ \t]*(?:\\\\r)?\\\\n)" + _SBLANK + r"*"
    r"(?:(?P<mk>[+-])(?P<gap>" + _SBLANK + r"*))?")
_ESCAPED_QUOTE_OPEN = re.compile(r"(\\(?:\\\\)?\"|')(?=[^\n])")
# The start of the serialized line holding the flag, up to its diff marker: at the start of the
# line, or after the opening quote of the string it is in ({"content":"  -docker login ...,
# json.dumps('  -docker login ...).
_LINE_MARKER = re.compile(r"(?:.*[\"'])?" + _SBLANK + r"*([+-])")
# A short list ("token: one,two", "token: 1,2,3,4" in YAML or prose) under a bare "token" key:
# not a credential value. Any other key names one (DB_PASSWORD, API_KEY, ACCESS_TOKEN,
# client_secret, pwd, ...), and "apple;pie" or "12345,67890" there is a value that happens to
# contain a separator.
_SHORT_LIST = re.compile(r"(?:[a-z]{1,5}|[0-9]{1,5})(?:[,;](?:[a-z]{1,5}|[0-9]{1,5}))+[,;]?")
# The bare key of a config line: its marker, indentation, "export", quotes and separator removed.
_BARE_KEY = re.compile(r"[ \t]*(?:[+-][ \t]*)?(?:export[ \t]+)?(?:\\?[\"'])?([^\\\"'=:\s]*)")
# A literal that is no secret even with a trailing list separator ("token: false,").
_LITERALS = frozenset(("true", "false", "null", "none", "nil"))


def _mask_config(m: re.Match[str]) -> str:
    """A config line's value masked whole. A line right after an opening quote loses a final
    serialized line break as well ("DB_PASSWORD=abcdef\n" in a shell or code string: the "\n"
    may as well be part of the password, and nothing readable follows it before the quote)."""
    g = next(g for g in (1, 3, 6, 9) if m.group(g) is not None)
    key, value = m.group(g), m.group(g + 1)
    yaml = key.rstrip().endswith(":")
    bare = _BARE_KEY.match(key).group(1)
    token = bare.lower() == "token"
    if yaml and (bare == "PASS" and not re.search(r"[,;]", value) or token and _SHORT_LIST.fullmatch(value)):
        return m.group(0)  # (a test runner's "PASS: test-suite.sh"; "PASS: apple;pie" is a value)
    literal = value.rstrip(",;").lower()
    literal = literal if literal in _LITERALS else ""
    if literal and (yaml and token or value == value.rstrip(",;")):
        return m.group(0)  # (a literal alone: "DB_PASSWORD=false", "password: true"; "token: false,")
    if literal and not (yaml and literal in ("none", "nil") or value == "None,"):
        return key + MASK  # with a separator it may be a value: "DB_PASSWORD = false,", "API_KEY: true;"
    # (in a "key:" line "none" / "nil" reads as "no password": "password: none," keeps, like
    # Python's "password=None,"; only the length counts there: "DB_PASSWORD: NONE;;" is masked)
    # Trailing list punctuation does not count under a bare "token" key ("token: abcde," reads as
    # a list item; in "token=abcde," only the ","); under any other key a trailing "," or ";" may
    # be part of the value (DB_PASSWORD: abcde;, password = abcde,) and counts.
    trail = ("," if not yaml else ",;") if token else ""
    value = value.rstrip(trail)
    # A value with a separator inside it (a;b, x,yz) is no prose or list on a config line, whatever
    # its length (+DB_PASSWORD=a;b, password: a;b more); "token: a,b" is a list, kept above.
    return key + MASK if len(value) >= (MIN_SEP_VALUE if _INNER_SEP.search(value) else MIN_VALUE) else m.group(0)


MIN_SEP_VALUE = 3
_INNER_SEP = re.compile(r"[^,;\s][,;]+[^,;\s]")


def _quoted_end(text: str, i: int, opener: str) -> int:
    """Where the quoted continuation value starting at *i* ends (the index of its closing quote,
    or the end of the line). Inside \\"...\\" (a double-quoted shell word serialized once) or
    \\\\\\"...\\\\\\" (twice), the run of backslashes before a quote is unescaped once per
    serialization level: an odd number of shell backslashes left is a quote escaped for the
    shell, which does not close the value (\\"abcdef\\\\\\"Lemon7\\" is one value); an even
    number (zero, or an escaped backslash: \\"abcdef\\\\\\\\\\" ) is the closing quote."""
    n = len(text)
    if opener == "'":
        j = text.find("'", i)
        nl = text.find("\n", i)
        return n if j < 0 and nl < 0 else nl if j < 0 or (0 <= nl < j) else j
    level = 1 if opener == '\\"' else 2  # how many times the text was serialized
    while i < n and text[i] != "\n":
        if text[i] == "\\":
            r = i
            while r < n and text[r] == "\\":
                r += 1
            if r < n and text[r] == '"':
                d = r - i  # unescape the run of backslashes before the quote *level* times
                for _ in range(level):
                    d = (d - 1) // 2 if d % 2 else -1
                if d < 0 or d % 2 == 0:  # the closing quote, after d/2 literal backslashes
                    return max(i, r + 1 - len(opener))
                i = r + 1  # an escaped interior quote
            else:
                i = r + 1 if r < n and text[r] != "\n" else r
        elif text[i] == '"':
            return i
        else:
            i += 1
    return i


def _same_marker(text: str, flag: int, marker: str, level: int) -> bool:
    """Whether the serialized line holding the flag at *flag* starts with the diff marker
    *marker* (so that a marker glued to the next line's value is one: +docker login --password
    \\\n+VALUE, -docker ... \\\n-VALUE)."""
    start = _line_start(text, flag, level)
    lm = _LINE_MARKER.match(text, start, flag)
    return bool(lm) and lm.group(1) == marker


# A command-line option rather than a value: lower case, as options are written (--other-flag,
# -u); a mixed-case word after a dash (--Lemon7xQ, -Lemon7!xQ) may be a password.
_LONG_OPTION = re.compile(r"--[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*(?![^\s\\\"'=])")
_OPTION = re.compile(r"-{1,2}[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*(?![^\s\\\"'=])")




def _mask_escaped_continuations(text: str) -> str:
    out: list[str] = []
    last = 0
    for m in _ESCAPED_CONTINUATION.finditer(text):
        if m.start() < last:
            continue
        p = m.end()
        level = 2 if m.group("l2") else 1  # how many times the text was serialized
        sq = _open_single_quote(text, m.start(), level)
        brackets = _line_brackets(text, m.start(), level)
        # a diff marker glued to the value: consumed only when the flag's line has the same one
        glued_mk = bool(m.group("mk")) and not m.group("gap")
        if glued_mk and not _same_marker(text, m.start(), m.group("mk"), level):
            p, glued_mk = m.start("mk"), False  # not a diff marker: "-" / "+" starts the word (--other, +abc)
        q = _ESCAPED_QUOTE_OPEN.match(text, p)
        if q:
            opener = q.group(1)
            v0 = q.end()
            v1 = _quoted_end(text, v0, opener)
            value = text[v0:v1]
            if not text.startswith(opener, v1) and re.match(re.escape(MASK) + r"(?:[ \t]|$)", value):
                continue  # masked already, with the quoted piece glued to it ("abc "Lemon7 db -> "[REDACTED] db)
            glued = _serialized_word(text, v1 + len(opener), level, sq, brackets) if text.startswith(opener, v1) else None
            size = len(value.replace("\\", "").strip())
            if glued:  # more of the same shell word after the closing quote ("abcdef"Lemon7, ''Lemon7)
                # the whole word counts ("abc "Lemon7, " "Lemon7, ' x'Lemon7); not ' + ' between two
                # strings in code, nor a blank between two quoted arguments
                code = value[:1] in (" ", "\t") and (
                    _CODE_GAP.fullmatch(value) and _string_follows(_Serialized(text, v1, level), 1, opener[-1], True, sq,
                                                         brackets)
                    or sq and opener == "'" and not value.strip(" \t"))
                if not code:
                    size = len(value.replace("\\", "")) + glued[1]
                v1 = glued[0]
            if size >= MIN_VALUE:
                # (with more of the word glued to the closing quote, the opening quote goes too:
                # a lone quote before the mask would read as one left open, ''Lemon7 db -> [REDACTED] db)
                out.append(text[last:q.start() if glued else v0])
                out.append(MASK)
                last = v1
        elif p < len(text) and (text[p] not in "-[\\'\"" or text.startswith(MASK, p) or text[p] == "\\"
                                or text[p] in "-[" and (
                glued_mk and not _LONG_OPTION.match(text, p - 1)
                # ("-" glued to the value with no such marker on the flag's line: the value starts
                # with it, unless it is a long option; it's x -docker ... \\\n-prefix' 'Lemon7)
                or m.group("mk") == "-" and not m.group("gap") and p == m.start("mk")
                and not _LONG_OPTION.match(text, p)
                or m.group("gap") and _same_marker(text, m.start(), m.group("mk"), level) and not _OPTION.match(text, p))):
            # (a value starting with a backslash is read as a shell word: \\Lemon7, \\ Lemon7, \\'Lemon7;
            # a serialized line break or another continuation there is no word)
            # (after a diff marker a value may start with "-" or "[": +-Lemon7, +[Lemon7], + -Lemon7;
            # not an option: -docker ... \\\n  --other-flag, +docker ... \\\n+  -u admin)
            g = _serialized_word(text, p, level, sq, brackets)
            if g and text[p:g[0]] == MASK:
                continue  # already masked: exactly "[REDACTED]" ("[REDACTED]-Lemon7" is not, and is masked whole)
            if g and g[1] >= MIN_VALUE:
                out.append(text[last:p])
                out.append(MASK)
                last = g[0]
    out.append(text[last:])
    return "".join(out)


def redact(text: str) -> str:
    """*text* with common secrets masked: first whole-line config assignments, then shell words
    that are credential assignments (or follow a credential flag) are masked whole, then the
    text-level patterns run."""
    if _HAS_KEY.search(text):
        text = _CONFIG_LINE.sub(_mask_config, text)
        text = _mask_escaped_continuations(text)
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
# (a leading "+" or "-" is also a diff marker: +DB_PASSWORD=abc,def in a diff shown inline)
_WORD_ASSIGN = re.compile(r"(?i)\+?-{0,2}" + _NAME + r"\s*=")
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
    carry = False  # the previous line ended with a credential flag and a continuation backslash
    marker = ""  # the diff marker ("+" / "-") the continued line started with, if any
    for line in text.split("\n"):
        if carry:
            # in a diff (+docker login --password \ / +  VALUE) the next line has the same marker,
            # possibly indented (an indented patch or quoted diagnostic output)
            mm = _DIFF_MARKER.match(line)
            skip = mm.end() if marker and mm and mm.group(1) == marker else 0
            if not line[skip:].strip(" \t\r\\"):  # a blank or "\" only line continues the continuation
                carry = bool(_CONTINUATION.search(line))
            else:
                words = _scan_words(line[skip:], base + skip)
                span = _flag_value_span(text, words[0]) if words else None
                if span:
                    spans.append(span)
                carry = False
        if _HAS_KEY.search(line):
            found = _line_spans(text, line, base, depth)
            if depth < _MAX_DEPTH and ("\\'" in line or '\\"' in line):
                found = _unescaped_spans(line, base, depth, found)
            spans.extend(found)
            if not carry and _CONTINUED_FLAG.search(line):
                mm = _DIFF_MARKER.match(line)
                carry, marker = True, mm.group(1) if mm else ""
        base += len(line) + 1
    return spans


# A line continued with a backslash (bash removes "\<newline>"; trailing blanks after the
# backslash and a CR from CRLF are tolerated) whose last word is a credential flag or an
# assignment with nothing after "=" ("docker login --password \", "export DB_PASSWORD=\"):
# the first word of the next line is the value. Only a real newline continues a line; a
# literal "\n" inside serialized text is part of one line. The flag may be inside a quoted
# script (bash -lc 'login --password \ ...').
_DIFF_MARKER = re.compile(r"[ \t]*([+-])")
_CONTINUATION = re.compile(r"(?<!\\)(?:\\\\)*\\[ \t]*\r?$")
_CONTINUED_FLAG = re.compile(
    r"(?i)(?:^|(?<=[\s'\"(;&|]))(?:-{1,2}(?!-|no-)" + _NAME + r"|-{0,2}" + _NAME + r"[ \t]*=)[ \t]*\\[ \t]*\r?$")


# A serialized line break with the next line's indentation and diff marker (\\\n  +\t).
_SERIALIZED_BREAK = re.compile(r"\\+(?:\\+r)?\\+n(?:[ \t+-]|\\+t)*")


# More of a shell word right after a mask in serialized text: a plain character, a unicode escape,
# or a quote glued to more text ("[REDACTED]-x", "[REDACTED]\u00e9x", "[REDACTED]\":x\"); not a
# serialized line break, closing punctuation or the quote closing the string ("[REDACTED]\nnext",
# "[REDACTED]\"}", "[REDACTED]}").
_MASK_GLUED = re.compile(r"[^\s\"'\\,;)\]}]|\\+u[0-9a-fA-F]{4}|\\*[\"'](?=[^\s\"'\\,;)\]}])")


_MASK_QUOTE = re.compile(r"(?:\\{1,3}\"|')?")


def _flag_value_span(text: str, w: _Word) -> tuple[int, int] | None:
    """The span to mask for word *w* following a credential flag (--password VALUE), or None for
    a word that is no value: an operator follows the flag, another option, a value already
    masked, or a short prose placeholder ("--api-key VALUE," keeps: punctuation not counted).
    A mask with more of the word glued to it ([REDACTED]"(Lemon7!xQ") is masked whole."""
    word = "".join(w.chars)
    if w.after_sep or len(word.strip().rstrip(",.:")) < MIN_VALUE or word.startswith("-") \
            or word.startswith(MASK) and not word[len(MASK):].strip(",.:;"):
        return None
    brk = _SERIALIZED_BREAK.match(text, w.start, w.end)
    # (the value may have been masked inside its opening quote: \\\n+\"[REDACTED] db)
    mpos = brk.end() + len(_MASK_QUOTE.match(text, brk.end()).group()) if brk else 0
    if brk and text.startswith(MASK, mpos) and not (
            _MASK_GLUED.match(text, mpos + len(MASK), w.end)
            and _serialized_word(text, mpos + len(MASK), 2 if "\\\\\\\\" in brk.group() else 1, brackets="([{")):
        # a serialized continuation whose value is already masked (\\\n-[REDACTED]; not \\\n+[REDACTED]":x"),
        # nor followed by a gap between two strings in code (\\\n+[REDACTED]': 'next'). (This view
        # of the text may have lost the brackets opened before, as in a JSON object's members, while
        # keeping its closing one: any closing bracket is taken as closing one; the continuation
        # pass checked the brackets on the text itself.)
        return None
    q = w.quote[0] if w.quote else ""
    s, e = w.start, w.end
    if q and text[s] == q and w.unclosed < 0 and e - 1 > s and text[e - 1] == q:
        s, e = s + 1, e - 1
    return s, e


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
        if not _HAS_KEY.search(u):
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
_QUOTED_ASSIGN = re.compile(r"(?i)(?<=[ \t])[\"'](?=\+?-{0,2}" + _NAME + r"\s*=)")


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
    mask_next = broken = False
    for w in words:
        word = "".join(w.chars)
        if mask_next:
            # a continuation shown on one line ("--password \ ⏎   VALUE", "--password \  VALUE"):
            # the backslash-escaped blank or the line-break mark is not the value, nor a diff
            # marker after the line-break mark ("+docker login --password \ ⏎ +  VALUE")
            if not word.replace("\u23ce", "").strip() or (broken and word in ("+", "-")):
                broken = broken or "\u23ce" in word
                continue
            span = _flag_value_span(text, w)
            if span:
                spans.append(span)
                mask_next = False
                continue
        mask_next, broken = bool(_ARG_FLAG.fullmatch(word)), False
        m = _WORD_ASSIGN.match(word)
        # A value that is itself a quoted string inside a quoted string (password=\"x\" y in
        # serialized JSON or code, possibly escaped twice) is left to the text patterns' quoted-value rules; one that
        # starts with the mask was already handled (redaction runs more than once).
        value = word[m.end():].lstrip() if m else ""
        if m and len(value) >= MIN_VALUE and value[0] not in "\"'\\" and not value.startswith(MASK):
            span = _value_span(text, w, m.end())
            if span:
                spans.append(span)
                continue
        # (not an assignment whose value is backslash-escaped text: decoding that again as a
        # script would merge words, e.g. password=\\"abc\\" x in code that builds JSON)
        if depth < _MAX_DEPTH and any(q for q in w.quote) and _HAS_KEY.search(word) \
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
    if not _HAS_KEY.search(text):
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

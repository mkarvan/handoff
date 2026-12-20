"""Conservative file inference for shell command lines.

Only clear-cut patterns are recognized: output redirections, ``tee``, ``sed -i``, and the
operands of a few read-only commands. The tokenizer keeps track of quoting and ``#``
comments, so ``echo '>' f`` or ``true # > f`` are not edits. Redirections that only run
conditionally (after ``||``, or inside ``if``/``case``/loops) are reported as *inferred*
rather than as edits. Anything that cannot be tokenized is ignored rather than guessed at.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field

SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ash", "ksh"}
SHELL_FLAG_RE = re.compile(r"-[a-z]*c[a-z]*")  # -c, -lc, -ic, -lic, ...

PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.MULTILINE)
HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w-]*)\1")
READ_CMDS = {"cat", "head", "tail", "nl", "less", "more", "bat", "wc", "sed"}
OPTS_WITH_ARG = {
    "head": {"-n", "-c"},
    "tail": {"-n", "-c"},
    "sed": {"-e", "-f", "-l"},
    "nl": {"-b", "-n", "-s", "-v", "-w"},
    "wc": set(),
    "bat": {"-l", "--language", "-r", "--line-range"},
}
PREFIX_WORDS = {"sudo", "command", "time", "nice", "nohup", "env", "builtin", "exec"}
# Words that make everything after them conditional (a redirect there may never run).
CONDITIONAL_WORDS = {"if", "then", "else", "elif", "while", "until", "for", "do", "case", "select", "!"}
# Longest first, so ">>" wins over ">".
OPERATORS = sorted(
    {"&>>", "<<<", "<<-", ">>", ">|", ">&", "&>", "<<", "<&", "<>", "||", "&&", ";;", "|&",
     ">", "<", "|", "&", ";", "(", ")", "\n"},
    key=len, reverse=True,
)
OP_START = set("<>|&;()\n")
CONTROL = {"|", "||", "&&", ";", "&", "\n", "(", ")", ";;", "|&"}
REDIRECTS = {">", ">>", ">|", "&>", "&>>"}
FD_OPS = REDIRECTS | {">&", "<", "<&", "<>"}
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


class Tok(str):
    """A shell word or operator. ``op`` is True only for unquoted operators;
    ``dynamic`` marks words containing unexpanded ``$``/backtick substitutions."""

    op: bool = False
    dynamic: bool = False

    @classmethod
    def make(cls, text: str, *, op: bool = False, dynamic: bool = False) -> "Tok":
        t = cls(text)
        t.op, t.dynamic = op, dynamic
        return t


@dataclass
class ShellFiles:
    edits: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    inferred: list[str] = field(default_factory=list)  # conditional redirects: may not have run
    patch: bool = False


def patch_files(patch: str) -> list[str]:
    return [(a or b).strip() for a, b in PATCH_FILE_RE.findall(patch)]


def strip_heredocs(command: str) -> str:
    """Drop heredoc bodies so their contents are not mistaken for shell syntax."""
    out: list[str] = []
    pending: list[str] = []
    for line in command.split("\n"):
        if pending:
            if line.strip() == pending[0]:
                pending.pop(0)
            continue
        out.append(line)
        pending.extend(m.group(2) for m in HEREDOC_RE.finditer(line))
    return "\n".join(out)


def _substitution_end(s: str, i: int) -> int | None:
    """Index just past the ``$(...)`` / backtick substitution starting at *i*."""
    if s[i] == "`":
        j = s.find("`", i + 1)
        return None if j < 0 else j + 1
    depth, j = 0, i + 1
    while j < len(s):
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            k = s.find("'", j + 1)
            if k < 0:
                return None
            j = k + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def _tokens(command: str) -> list[Tok] | None:
    """Split *command* into words and operators, honouring quotes and comments.

    Returns None for unbalanced quotes or substitutions (refuse to guess).
    """
    toks: list[Tok] = []
    word: list[str] | None = None
    dynamic = False
    i, n = 0, len(command)

    def flush() -> None:
        nonlocal word, dynamic
        if word is not None:
            toks.append(Tok.make("".join(word), dynamic=dynamic))
        word, dynamic = None, False

    while i < n:
        c = command[i]
        if c in " \t\r":
            flush()
            i += 1
        elif c in OP_START:
            flush()
            op = next(o for o in OPERATORS if command.startswith(o, i))
            toks.append(Tok.make(op, op=True))
            i += len(op)
        elif c == "#" and word is None:  # a comment only starts at the beginning of a word
            j = command.find("\n", i)
            i = n if j < 0 else j
        elif c == "\\":
            if command[i + 1:i + 2] == "\n":  # line continuation
                i += 2
                continue
            word = (word or []) + [command[i + 1:i + 2]]
            i += 2
        elif c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                return None
            word = (word or []) + [command[i + 1:j]]
            i = j + 1
        elif c == '"':
            buf, j = [], i + 1
            while j < n and command[j] != '"':
                if command[j] == "\\" and j + 1 < n and command[j + 1] in '"\\$`\n':
                    buf.append(command[j + 1])
                    j += 2
                    continue
                if command[j] in "$`":
                    dynamic = True
                buf.append(command[j])
                j += 1
            if j >= n:
                return None
            word = (word or []) + buf
            i = j + 1
        elif c == "`" or (c == "$" and command[i + 1:i + 2] in ("(", "{")):
            if command[i + 1:i + 2] == "{":
                j = command.find("}", i)
                end = None if j < 0 else j + 1
            else:
                end = _substitution_end(command, i)
            if end is None:
                return None
            word = (word or []) + [command[i:end]]
            dynamic = True
            i = end
        else:
            if c == "$":
                dynamic = True
            word = (word or []) + [c]
            i += 1
    flush()
    return toks


def _segments(tokens: list[Tok]) -> list[tuple[list[Tok], str]]:
    """Simple commands, each paired with the control operator that preceded it."""
    segs: list[tuple[list[Tok], str]] = [([], "")]
    for tok in tokens:
        if tok.op and tok in CONTROL:
            segs.append(([], str(tok)))
        else:
            segs[-1][0].append(tok)
    return [s for s in segs if s[0]]


def _is_file_target(word: Tok | str) -> bool:
    if not word or getattr(word, "op", False) or getattr(word, "dynamic", False):
        return False
    return not word.startswith(("&", "/dev/")) and word not in REDIRECTS


def infer(command: str) -> ShellFiles:
    found = ShellFiles()
    has_patch_body = "*** Begin Patch" in command
    tokens = _tokens(strip_heredocs(command))
    if tokens is None:
        return found
    prefix = ""  # directory from a preceding "cd DIR &&" in the same command line
    conditional = False  # set once a later redirect might be skipped on a successful run
    for seg, before in _segments(tokens):
        seg_found = ShellFiles()
        words: list[Tok] = []
        conditional = conditional or before == "||"
        i = 0
        while i < len(seg):  # pull out redirections first
            tok = seg[i]
            nxt = seg[i + 1] if i + 1 < len(seg) else None
            if tok.op and (tok in REDIRECTS or (tok == ">&" and nxt is not None and not nxt.isdigit())):
                if nxt is not None and _is_file_target(nxt):
                    seg_found.edits.append(str(nxt))
                i += 2
                continue
            if tok.op and tok in ("<", "<<", "<<<", "<&", ">&", "<<-", "<>"):
                i += 2
                continue
            if not tok.op and tok.isdigit() and nxt is not None and nxt.op and nxt in FD_OPS:
                i += 1  # fd number of "2> file" / "2>&1"
                continue
            words.append(tok)
            i += 1
        if words and words[0] in CONDITIONAL_WORDS:
            conditional = True
        while words and (ASSIGN_RE.match(words[0]) or words[0] in PREFIX_WORDS or words[0] in CONDITIONAL_WORDS):
            words.pop(0)
        prog = words[0].rsplit("/", 1)[-1] if words else ""
        args = words[1:]
        if prog == "apply_patch" and has_patch_body:
            found.patch = True
        elif prog == "tee":
            seg_found.edits += [str(a) for a in args if not a.startswith("-") and _is_file_target(a)]
        elif prog in READ_CMDS:
            _read_operands(prog, args, seg_found)
        edits = [_join(prefix, f) for f in seg_found.edits]
        if conditional:
            found.inferred += edits
        else:
            found.edits += edits
        found.reads += [_join(prefix, f) for f in seg_found.reads]
        if prog == "cd":
            target = next((a for a in args if not a.startswith("-")), "")
            prefix = "" if not target or target.startswith(("~", "$")) else _join(prefix, target)
    found.edits = list(dict.fromkeys(found.edits))
    found.inferred = [f for f in dict.fromkeys(found.inferred) if f not in found.edits]
    found.reads = [r for r in dict.fromkeys(found.reads) if r not in found.edits and r not in found.inferred]
    return found


def _join(prefix: str, path: str) -> str:
    if not prefix or path.startswith(("/", "~")):
        return path
    return posixpath.normpath(posixpath.join(prefix, path))


def _read_operands(prog: str, args: list[Tok], found: ShellFiles) -> None:
    takes_arg = OPTS_WITH_ARG.get(prog, set())
    operands: list[str] = []
    in_place = has_script = False
    skip = False
    for j, a in enumerate(args):
        if skip:
            skip = False
            continue
        if a == "--":
            operands += args[j + 1:]
            break
        if a.startswith("-") and a != "-":
            if prog == "sed" and (a in ("-i", "--in-place") or re.fullmatch(r"-[a-zA-Z]*i\S*", a)):
                in_place = True
            if prog == "sed" and (a in ("-e", "-f") or a.startswith(("--expression", "--file"))):
                has_script = True
            if a in takes_arg:
                skip = True
            continue
        operands.append(a)
    if prog == "sed" and not has_script and operands:
        operands = operands[1:]  # first operand is the sed script
    operands = [str(o) for o in operands if o != "-" and _is_file_target(o)]
    if prog == "sed" and in_place:
        found.edits += operands
    else:
        found.reads += operands

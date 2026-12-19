"""Conservative file inference for shell command lines.

Only clear-cut patterns are recognized: output redirections, ``tee``, ``sed -i``, and the
operands of a few read-only commands. Anything that cannot be tokenized is ignored rather
than guessed at.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from dataclasses import dataclass, field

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
CONTROL = {"|", "||", "&&", ";", "&", "\n", "(", ")", ";;", "|&"}
CONTROL_CHARS = set("();|&\n")
REDIRECTS = {">", ">>", ">|", "&>", "&>>"}
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass
class ShellFiles:
    edits: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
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


def _tokens(command: str) -> list[str] | None:
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:  # unbalanced quotes etc.: refuse to guess
        return None


def _segments(tokens: list[str]) -> list[list[str]]:
    segs: list[list[str]] = [[]]
    for tok in tokens:
        if tok in CONTROL or (tok and set(tok) <= CONTROL_CHARS):
            segs.append([])
        else:
            segs[-1].append(tok)
    return [s for s in segs if s]


def _is_file_target(word: str) -> bool:
    return bool(word) and not word.startswith(("&", "/dev/", "$(", "`")) and word not in REDIRECTS


def infer(command: str) -> ShellFiles:
    found = ShellFiles()
    has_patch_body = "*** Begin Patch" in command
    tokens = _tokens(strip_heredocs(command))
    if tokens is None:
        return found
    prefix = ""  # directory from a preceding "cd DIR &&" in the same command line
    for seg in _segments(tokens):
        seg_found = ShellFiles()
        words: list[str] = []
        i = 0
        while i < len(seg):  # pull out redirections first
            tok = seg[i]
            if tok in REDIRECTS or (tok in (">&",) and i + 1 < len(seg) and not seg[i + 1].isdigit()):
                if i + 1 < len(seg) and _is_file_target(seg[i + 1]):
                    seg_found.edits.append(seg[i + 1])
                i += 2
                continue
            if tok in ("<", "<<", "<<<", "<&", ">&", "<<-"):
                i += 2
                continue
            if tok.isdigit() and i + 1 < len(seg) and seg[i + 1] in REDIRECTS | {">&", "<", "<&"}:
                i += 1  # fd number of "2> file" / "2>&1"
                continue
            words.append(tok)
            i += 1
        while words and (ASSIGN_RE.match(words[0]) or words[0] in PREFIX_WORDS):
            words.pop(0)
        prog = words[0].rsplit("/", 1)[-1] if words else ""
        args = words[1:]
        if prog == "apply_patch" and has_patch_body:
            found.patch = True
        elif prog == "tee":
            seg_found.edits += [a for a in args if not a.startswith("-") and _is_file_target(a)]
        elif prog in READ_CMDS:
            _read_operands(prog, args, seg_found)
        found.edits += [_join(prefix, f) for f in seg_found.edits]
        found.reads += [_join(prefix, f) for f in seg_found.reads]
        if prog == "cd":
            target = next((a for a in args if not a.startswith("-")), "")
            prefix = "" if not target or target.startswith(("~", "$")) else _join(prefix, target)
    found.edits = list(dict.fromkeys(found.edits))
    found.reads = [r for r in dict.fromkeys(found.reads) if r not in found.edits]
    return found


def _join(prefix: str, path: str) -> str:
    if not prefix or path.startswith(("/", "~")):
        return path
    return posixpath.normpath(posixpath.join(prefix, path))


def _read_operands(prog: str, args: list[str], found: ShellFiles) -> None:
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
    operands = [o for o in operands if o != "-" and _is_file_target(o)]
    if prog == "sed" and in_place:
        found.edits += operands
    else:
        found.reads += operands

"""Run traces: what the agent did, from the harness's own machine output (PRD section 22.5).

One adapter per harness turns its machine-readable output into the same record: files read and written,
tool calls, denied calls, tokens, cost, and the local-only files read in a frontier run. A record never
holds file content, the answer text or the prompt. `anybrain trace show` prints recent records.
"""
from __future__ import annotations

import bisect
import datetime as _dt
import fnmatch
import functools
import glob
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from . import vault as v

TRACES_DIR = ".harness/traces"
BASELINE_DIR = ".harness/baseline"
FILES_OPENED_RE = re.compile(r"files opened:\s*(\d+)", re.I)
# Commands that do not show a file's content. Every other command is taken to read the files it names, in
# any word, even inside quoted code (`python3 -c "open('x.md')"`): conservative, so a read is not missed.
NO_READ_COMMANDS = {"ls", "stat", "find", "du", "test", "[", "[[", "echo", "printf", "mkdir", "touch", "rm",
                    "rmdir", "chmod", "chown", "ln", "cd", "pwd", "which", "type", "command", "true", "false",
                    "sleep", "date", "realpath", "readlink", "basename", "dirname", "anybrain"}
RECURSIVE_COMMANDS = {"rg", "ag", "ack"}  # search a folder tree; grep does with -r or -R
PATHISH_RE = re.compile(r"[\w~./@+-]+")
# Texts of a refused tool call (Claude Code 2.1.326: "This command requires approval", "A variable in this
# command can't be checked before it runs", "File is in a directory that is denied by your permission settings").
DENIED_HINTS = ("denied", "not allowed", "permission", "approval", "can't be checked", "cannot be checked")


@dataclass
class ToolCall:
    tool: str
    target: str
    result: str = "ok"  # "ok", "denied" or "error"
    ran: bool = True  # False when the harness refused the call or the tool failed before doing anything
    raw: str = ""  # the target as the tool call gave it, before it was made relative to the vault
    cwd: str = ""  # the shell's folder when the call was made, when the harness records it (transcripts)

    def as_json(self) -> dict:
        target = shown_command(self.target) if self.tool in SHELL_TOOLS else self.target
        return {"tool": self.tool, "target": target, "result": self.result}


SHELL_TOOLS = ("Bash", "bash", "shell")
SHOWN_LIMIT = 500  # characters of a stored shell command; reads and writes are found in the full command


def shown_command(command: str) -> str:
    """A shell command as a trace stores it (22.5: a trace never holds file content or the owner's words):
    the body of every here-document replaced by its line count, the text the command carries replaced by its
    length (`_elide_carried`), and the rest cut at 500 characters (D052, D053, D054).

    A line is hidden when bash reads it as a body (`_scan`, D059: `<<$'EOF'`, a delimiter indented in the body)
    or when the line-based reading of D052 does (a `<<` it finds in a quoted word): either is enough."""
    command = str(command or "")
    lines = command.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    hidden: set[int] = set()
    for heredoc in _scan(command).heredocs:
        if heredoc.newline >= 0:
            first = bisect.bisect_left(offsets, heredoc.start)
            last = bisect.bisect_left(offsets, heredoc.stop) if heredoc.closed else len(lines)
            hidden.update(range(first, last))
    i = 0
    while i < len(lines):
        delimiters = heredoc_delimiters(lines[i])
        i += 1
        for delimiter in delimiters:
            while i < len(lines) and lines[i].strip() != delimiter:
                hidden.add(i)
                i += 1
            i += 1
    kept, run = [], 0
    for k, line in enumerate(lines):
        if k in hidden:
            run += 1
            continue
        if run:
            kept.append(f"[{run} line(s)]")
            run = 0
        kept.append(line)
    if run:
        kept.append(f"[{run} line(s)]")
    text = _elide_carried("\n".join(kept))
    return text if len(text) <= SHOWN_LIMIT else text[:SHOWN_LIMIT] + f" [{len(text) - SHOWN_LIMIT} more characters]"


CODE_INTERPRETERS = re.compile(r"python[\d.]*|node|ruby|perl|php|bash|sh|zsh|dash|ksh|deno|bun|osascript|Rscript|lua")
SED_SCRIPT_RE = re.compile(r"^(?:\d+,?\d*|\$)?[sy]([^\w\s\\]).*\1.*\1[A-Za-z0-9]*$", re.S)
PATH_WORD_RE = re.compile(r"[\w~./@+-]+")


def _count(text: str) -> str:
    return f"[{len(text)} characters]"


def _reads_as_path(word: str) -> bool:
    """A word a stored command keeps: a path. A quoted word of path characters needs a `/` or a file name with
    no `@`, so a quoted slug or email is text (D058)."""
    text = str(word)
    if "\n" in text:
        return False
    extension = bool(re.search(r"\.[A-Za-z0-9]{1,5}$", text))
    if PATH_WORD_RE.fullmatch(text):
        return not getattr(word, "quoted", False) or "/" in text or (extension and "@" not in text)
    return "/" in text and text.count(" ") <= 3 and extension


def _sed_scripts(args: list) -> set[int]:
    """The positions of the words that hold sed's script: each -e value (`-e`, `--expression`, `-ne`, attached
    `-e<script>`), else its first operand; never a file (D058)."""
    found, explicit, first, i = set(), False, None, 0
    while i < len(args):
        word = str(args[i])
        if word in ("-e", "--expression") or re.fullmatch(r"-[A-Za-z]+e", word):
            found.add(i + 1)
            explicit, i = True, i + 2
            continue
        if word.startswith("--expression=") or (word.startswith("-e") and len(word) > 2):
            found.add(i)
            explicit, i = True, i + 1
            continue
        if word in ("-f", "--file") or word.startswith("--file="):
            explicit, i = True, i + (2 if word in ("-f", "--file") else 1)
            continue
        if word in ("-l", "--line-length"):
            i += 2
            continue
        if word == "-i" and i + 1 < len(args) and (str(args[i + 1]) == "" or str(args[i + 1]).startswith(".")):
            i += 2  # BSD sed's backup suffix
            continue
        if word.startswith("-") and word != "-":
            i += 1
            continue
        first = i if first is None else first
        i += 1
    if not explicit and first is not None:
        found.add(first)
    return {k for k in found if k < len(args)}


def _elide_carried(text: str, nesting: int = 0) -> str:
    """Replace the text a command carries, read with the shell's own quoting (D053, D054):
    - what `echo` and `printf` print, a here-string, an interpreter's `-c` or `-e` code, a sed script;
    - a comment;
    - any other word over 40 characters that does not read as a path.
    The commands inside the `$(...)` and backticks of a word that stays are read the same way, so
    `` x=`ls; echo note` `` keeps no note (D059). Redirection targets and paths stay, so a stored command still
    says what it touched."""
    tokens = shell_tokens(text)
    spans: list[tuple[int, int]] = []
    group: list = []

    def flush() -> None:
        words = command_words(group)
        for word in group[:len(group) - len(words)]:  # `MSG='...' git commit`: an assignment carries text too
            if ASSIGNMENT_RE.match(word) and word.end - word.start > 42:
                spans.append((word.start, word.end))
        name = Path(words[0]).name if words else ""
        args = words[1:]
        if words and words[0].end - words[0].start > 42 and re.search(r"\s", str(words[0])):
            spans.append((words[0].start, words[0].end))  # a long command word with a space is text: `Don't ...` (D059)
        if name in ("echo", "printf") and args:
            spans.append((args[0].start, args[-1].end))
        else:
            scripts = _sed_scripts(args) if name == "sed" else set()
            for k, word in enumerate(args):
                before = args[k - 1] if k else ""
                if (CODE_INTERPRETERS.fullmatch(name) and before in ("-c", "-e")) or (
                        name == "sed" and (k in scripts or SED_SCRIPT_RE.match(word))) or (
                        word.end - word.start > 42 and not _reads_as_path(word)):
                    spans.append((word.start, word.end))
        group.clear()

    i = 0
    while i < len(tokens):
        token = tokens[i]
        if isinstance(token, Comment):
            flush()
            if len(token) > 1:
                spans.append((token.start + 1, token.end))
        elif isinstance(token, Op):
            if ("<" in token or ">" in token) and i + 1 < len(tokens) and isinstance(tokens[i + 1], Word):
                if "<<<" in token:
                    spans.append((tokens[i + 1].start, tokens[i + 1].end))
                i += 2  # a redirection target belongs to the same command
                continue
            flush()
        else:
            group.append(token)
        i += 1
    flush()
    edits = [(start, end, _count(text[start:end])) for start, end in spans]
    for token in tokens if nesting < SUBSTITUTION_NESTING else []:
        if not isinstance(token, Word) or any(start < token.end and token.start < end for start, end in spans):
            continue
        for a, b, kind, _ in _scan(text[token.start:token.end]).substitutions:
            inner_start, inner_end = token.start + a + (2 if kind == "$" else 1), min(token.start + b - 1, token.end)
            inner = text[inner_start:inner_end]
            shown = _elide_carried(inner, nesting + 1)
            if shown != inner:
                edits.append((inner_start, inner_end, shown))
    for start, end, shown in sorted(edits, reverse=True):
        text = text[:start] + shown + text[end:]
    return text


@dataclass(frozen=True)
class Search:
    """A recursive search over a folder (`grep -r`, `rg`), with the filters that narrow the files it opens."""

    folder: str  # vault-relative, "." for the vault root
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    exclude_dirs: tuple[str, ...] = ()
    hidden: bool = True  # grep opens hidden files; rg and ag skip them unless told otherwise
    depth: int | None = None  # how deep under the folder (find -maxdepth, ls): None for any depth
    start: str = ""  # for find: the start point as written, which -path patterns match against
    tests: tuple = ()  # for find: (option, pattern, negated) of each -name or -path test (D058)

    def files(self, root: Path) -> list[str]:
        base = root if self.folder in ("", ".") else root / self.folder
        if not os.path.isdir(base):
            return []
        found = []
        for path in sorted(base.rglob("*")):
            if not path.is_file() or not path.is_relative_to(root):
                continue
            rel = v.rel_path(root, path)
            inner = path.relative_to(base).parts
            if self.depth is not None and len(inner) > self.depth:
                continue
            if not self.hidden and any(part.startswith(".") for part in inner):
                continue
            if any(fnmatch.fnmatch(part, g) for part in inner[:-1] for g in self.exclude_dirs):
                continue
            if self.tests and not find_matches(self.tests, path.name, self.start, inner):
                continue
            if self.include and not any(_glob_match(rel, path.name, g) for g in self.include):
                continue
            if any(_glob_match(rel, path.name, g) for g in self.exclude):
                continue
            found.append(rel)
        return found


def find_matches(tests: tuple, name: str, start: str, inner: tuple = ()) -> bool:
    """Whether a file passes find's -name and -path tests, as find runs them: -name on the file name, -path on
    the path find prints (the start point, then the path under it), case folded for the -i forms. A negated test
    excludes; positive tests are an OR, a superset of what find opens (D058)."""
    found = "/".join([start.rstrip("/") or "/", *inner]) if inner else start

    def hit(option: str, pattern: str) -> bool:
        target = name if option in ("-name", "-iname") else found
        if option.startswith("-i"):
            return fnmatch.fnmatchcase(target.casefold(), pattern.casefold())
        return fnmatch.fnmatchcase(target, pattern)

    if any(hit(option, pattern) for option, pattern, negated in tests if negated):
        return False
    positives = [(option, pattern) for option, pattern, negated in tests if not negated]
    return not positives or any(hit(option, pattern) for option, pattern in positives)


def _glob_match(rel: str, name: str, glob: str) -> bool:
    return fnmatch.fnmatch(name, glob) or fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(rel, "*/" + glob)


@dataclass
class Run:
    """What one harness run did, before it becomes a trace record."""

    harness: str
    harness_version: str = ""
    model: str = ""
    answer: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    files_read: list[str] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)
    files_searched: list[str] = field(default_factory=list)  # folders a recursive search went through
    searches: list[Search] = field(default_factory=list)
    escaped_writes: list[str] = field(default_factory=list)  # writes into the owner's real vault during an eval
    tokens: dict = field(default_factory=lambda: {"input": 0, "output": 0, "cached": 0})
    cost_usd: float | None = None
    duration_ms: int | None = None
    ok: bool = False  # the harness produced a final answer
    error: str = ""
    parsed_tool_calls: bool = True  # False when the adapter cannot see tool calls


# ---------------------------------------------------------------------------- paths

def _inside(path: str, base: str) -> str | None:
    rel = os.path.relpath(path, base)
    if rel == ".." or rel.startswith("../") or os.path.isabs(rel):
        return None
    return "" if rel == "." else Path(rel).as_posix()


def _bases(root: Path, origin: Path | None) -> list[str]:
    bases = []
    for base in (root, origin):
        if base is None:
            continue
        for form in (os.path.normpath(os.path.abspath(base)), os.path.realpath(base)):
            if form not in bases:
                bases.append(form)
    return bases


def relative(target: str, root: Path, origin: Path | None = None, cwd: str | None = None) -> str:
    """A path from a tool call, relative to the vault when it points inside it.

    `..` is folded, `~` is expanded, and a path into the owner's real vault (`origin`, during an eval) maps to
    the same vault-relative path as one into the run's copy. Symlinks are followed only when the plain path
    lands outside the vault; `local_only_reads` checks both forms. A path outside the vault is kept as given.
    """
    raw = os.path.expanduser((target or "").strip())
    if not raw:
        return ""
    full = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(cwd or str(root), raw))
    bases = _bases(root, origin)
    for base in bases:
        rel = _inside(full, base)
        if rel is not None:
            return rel
    real = os.path.realpath(full)
    for base in bases:
        rel = _inside(real, base)
        if rel is not None:
            return rel
    return full if os.path.isabs(raw) else os.path.normpath(raw)


def escapes(target: str, root: Path, origin: Path | None, cwd: str | None = None) -> bool:
    """True when a path lands in the owner's real vault (`origin`) rather than in the run's copy.

    The resolved path decides first, so a link in the copy that points into the real vault is caught; the
    plain path decides for a path that does not exist yet. `cwd` None means the folder is unknown: only an
    absolute path can then be judged.
    """
    raw = os.path.expanduser(os.path.expandvars((target or "").strip()))
    if not raw or origin is None or "$" in raw or (cwd is None and not os.path.isabs(raw)):
        return False
    full = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(cwd, raw))
    origin_bases, copy_bases = _bases(origin, None), _bases(root, None)

    def lands(path: str, bases: list[str]) -> bool:
        return any(_inside(path, base) is not None for base in bases)

    real = os.path.realpath(full)
    if lands(real, origin_bases) and not lands(real, copy_bases):
        return True
    return lands(full, origin_bases) and not lands(full, copy_bases) and not lands(real, copy_bases)


def resolved_rel(rel: str, root: Path, origin: Path | None = None) -> str | None:
    """Where a vault-relative path really lands after symlinks, as a vault-relative path (None if outside)."""
    real = os.path.realpath(os.path.join(root, rel))
    for base in _bases(root, origin):
        found = _inside(real, base)
        if found is not None:
            return found
    return None


def _add(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


# <<EOF, <<-EOF, <<'EOF', <<"END OF PAGE", <<\EOF; not a here-string (<<<). The line-based reading of D052, kept
# only as a floor for what a stored command hides (shown_command)
HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(?:(['\"])(.+?)\1|\\?([A-Za-z_][\w.-]*))")


def heredoc_delimiters(line: str) -> list[str]:
    return [m.group(2) or m.group(3) for m in HEREDOC_RE.finditer(line)]


@dataclass
class Heredoc:
    """A here-document as bash reads it (D059): its `<<` at `op`, its delimiter, and its body, the raw lines from
    `start` up to its delimiter line at `stop` (the end of the command when no line ends it)."""
    op: int
    delimiter: str
    quoted: bool  # a part of the delimiter word is quoted: bash keeps the body as text
    strip: bool  # `<<-`: leading tabs are removed from the body and from the delimiter line
    depth: int  # 0 at the top of the command, more inside `$(...)` or backticks
    command: int  # where the simple command it belongs to starts
    newline: int = -1  # the line break after which its body starts; -1 when the command ends first
    start: int = 0
    stop: int = 0
    closed: bool = False


@dataclass
class Scan:
    heredocs: list[Heredoc]
    substitutions: list[tuple[int, int, str, bool]]  # (start, end, "$" or "`", inside double quotes), not nested
    end: int  # in a "sub" scan, the `)` that closes it, else the end of the text


WORD_BREAKS = " \t\n;&|()<>"


def _delimiter(text: str, j: int) -> tuple[str, bool, int]:
    """The delimiter of a here-document whose word starts at `j`, after quote removal, whether a part of the word
    is quoted, and where the word ends: `<<E"OF"`, `<<\\EOF` and `<<$'EOF'` all end at a line `EOF` (D059)."""
    n, parts, quoted = len(text), [], False
    while j < n and text[j] not in WORD_BREAKS:
        c = text[j]
        if c == "$" and j + 1 < n and text[j + 1] in "'\"":
            j += 1  # $'...' and $"..." are quoted words
        elif c == "'":
            k = text.find("'", j + 1)
            k = n if k < 0 else k
            parts.append(text[j + 1:k])
            quoted, j = True, k + 1
        elif c == '"':
            k, piece = j + 1, []
            while k < n and text[k] != '"':
                if text[k] == "\\" and k + 1 < n and text[k + 1] in '$`"\\':
                    k += 1
                piece.append(text[k])
                k += 1
            parts.append("".join(piece))
            quoted, j = True, k + 1
        elif c == "\\" and j + 1 < n:
            parts.append(text[j + 1])
            quoted, j = True, j + 2
        else:
            parts.append(c)
            j += 1
    return "".join(parts), quoted, j


def _scan(text: str, i: int = 0, context: str = "code") -> Scan:
    """Read a command as bash parses it, far enough to know where its here-documents and its command
    substitutions are (D059). Quotes, `$'...'`, comments, `$(...)`, backticks and `$((...))` are followed, so a
    `<<` inside quotes, a comment or arithmetic opens nothing. A here-document's body is taken as raw lines after
    the line break that ends its `<<` line, also inside `$(...)`, up to the line that is exactly its delimiter
    (after leading tabs for `<<-`): an apostrophe, a backtick or a `)` in a body is text.

    `context` is what `text[i:]` is: "code", "body" (an unquoted here-document body, where only `\\`, `$(` and
    backticks are special) or "sub" (what follows a `$(`: the scan stops at the `)` that closes it). The contents
    of backticks are skipped up to the closing backtick, as bash reads them before parsing them."""
    n = len(text)
    stack, opened, depths, starts = [context], [i], [0], [i]
    heredocs: list[Heredoc] = []
    pending: list[Heredoc] = []
    found: list[tuple[int, int, str, bool]] = []

    def push(kind: str, at: int) -> None:
        stack.append(kind)
        opened.append(at)
        depths.append(0)
        starts.append(at + 2 if kind == "sub" else at + 1)

    def pop() -> int:
        stack.pop()
        depths.pop()
        starts.pop()
        return opened.pop()

    def close(at: int, kind: str) -> None:  # a substitution ends at `at`
        start = pop()
        if stack and context != "sub" and not any(k in ("sub", "bt", "arith") for k in stack[1:]):
            found.append((start, at + 1, kind, stack[-1] == "dq"))

    while i < n:
        c, top = text[i], stack[-1]
        if top == "sq":
            if c == "'":
                pop()
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if top == "ansi":
            if c == "'":
                pop()
            i += 1
            continue
        if top == "bt":
            if c == "`":
                close(i, "`")
            i += 1
            continue
        if c == "`" and _backtick_end(text, i) > 0:
            push("bt", i)
            i += 1
            continue
        if text.startswith("$((", i):
            push("arith", i)
            i += 3
            continue
        if text.startswith("$(", i):
            push("sub", i)
            i += 2
            continue
        if top == "dq":
            if c == '"':
                pop()
        elif top == "arith":
            if c == "(":
                depths[-1] += 1
            elif c == ")":
                if depths[-1] == 0 and text.startswith("))", i):
                    pop()
                    i += 2
                    continue
                depths[-1] = max(0, depths[-1] - 1)
        elif top in ("code", "sub"):
            if c == "'":
                push("sq", i)
            elif text.startswith("$'", i):
                push("ansi", i)
                i += 2
                continue
            elif c == '"':
                push("dq", i)
            elif c == "#" and (i == 0 or text[i - 1] in WORD_BREAKS):
                j = text.find("\n", i)
                i = n if j < 0 else j
                continue
            elif text.startswith("<<<", i):
                i += 3
                continue
            elif text.startswith("<<", i):
                j = i + 2
                strip = text.startswith("-", j)
                j += strip
                while j < n and text[j] in " \t":
                    j += 1
                delimiter, quoted, j = _delimiter(text, j)
                if delimiter or quoted:
                    pending.append(Heredoc(i, delimiter, quoted, strip, sum(k in ("sub", "bt") for k in stack),
                                           starts[-1]))
                i = max(j, i + 2)
                continue
            elif c == "(":
                depths[-1] += top == "sub"
                starts[-1] = i + 1
            elif c == ")":
                if top == "sub" and depths[-1] == 0:
                    close(i, "$")
                    if not stack:
                        return Scan(heredocs + pending, found, i)
                elif top == "sub":
                    depths[-1] -= 1
                starts[-1] = i + 1
            elif c in ";&|":
                starts[-1] = i + 1
            elif c == "\n" and pending:
                pos = i + 1
                for heredoc in pending:
                    heredoc.newline, heredoc.start = i, pos
                    while pos < n:
                        eol = text.find("\n", pos)
                        eol = n if eol < 0 else eol
                        line = text[pos:eol]
                        if (line.lstrip("\t") if heredoc.strip else line) == heredoc.delimiter:
                            heredoc.stop, heredoc.closed, pos = pos, True, min(eol + 1, n)
                            break
                        pos = eol + 1
                    else:
                        heredoc.stop = pos = n
                    heredocs.append(heredoc)
                pending.clear()
                starts[-1] = i = pos
                continue
            elif c == "\n":
                starts[-1] = i + 1
        i += 1
    if context == "code":  # a `$(` that never closes runs to the end, so the rest is still read
        for k in range(1, len(stack)):
            if stack[k] in ("bt", "arith"):
                break
            if stack[k] == "sub":
                found.append((opened[k], n + 1, "$", stack[k - 1] == "dq"))
                break
    for heredoc in pending:
        heredoc.start = heredoc.stop = n
    return Scan(heredocs + pending, found, n)


# a command name as a word of its own: not `sources.md`, `nodes.md`, `$R/x` or `R=1`; a `.` that sources a file, not
# the `. ` of a sentence or of `cp -r a/. b` (D059)
NAME_BEFORE, NAME_AFTER = r"(?<![\w.$-])", r"(?![\w.=-])"
DOT_SOURCE = r"|(?<![^\s;&|({`])\.(?=\s)"
INTERPRETERS = re.compile(NAME_BEFORE + r"(?:(?:ba|z|da|k|fi)?sh|python[\d.]*|node|ruby|perl|php|osascript|"
                          r"R(?:script)?|deno|bun|lua|tclsh|awk|xargs|eval|source)" + NAME_AFTER + DOT_SOURCE)
DATA_SINKS = {"cat", "tee"}
SHELL_RUNNERS = re.compile(NAME_BEFORE + r"(?:(?:ba|z|da|k|fi)?sh|eval|source)" + NAME_AFTER + DOT_SOURCE)  # its shells
CODE_NAMES = r"python[\d.]*|node|ruby|perl|php|osascript|R(?:script)?|deno|bun|lua|tclsh|awk"
CODE_RUNNERS = re.compile(CODE_NAMES)  # the interpreters that are not shells
PIPED_CODE = re.compile(r"\|\s*(?:\S*/)?(?:" + CODE_NAMES + r")" + NAME_AFTER)


class HeredocText(NamedTuple):
    text: str  # the command with the bodies written to a file dropped
    bodies: list[tuple[int, int, str, bool]]  # (start, end, kind, expands) of each body kept at its top, in `text`
    glued: dict[int, list[str]]  # where a `<<` ends in `text` -> the substitutions bash runs in its body


def _owner(head: str) -> str:
    """The command a `<<` belongs to, from the text of its simple command before it: `cat` in `LC_ALL=C cat >`."""
    words = command_words([token for token in shell_tokens(head) if isinstance(token, Word)])
    return Path(words[0]).name if words else ""


def _strip_heredocs(command: str) -> str:
    return _heredoc_text(command).text


@functools.lru_cache(maxsize=256)
def _heredoc_text(command: str) -> HeredocText:
    """The command with its here-documents handled (D052, D059), as bash reads them (`_scan`).

    Drop the bodies of here-documents written to a file (`cat > f <<EOF`, `tee f <<EOF`), not piped to another
    command: their lines are data, not commands. Their delimiter lines stay, so the command still reads the same
    when a `$(...)` around it is read again. Any other body is kept, so the paths it names are still seen, as one
    of three kinds:
    - "shell", run by a shell (`bash <<'EOF'`, `cat <<'EOF' | sh`, `source`, `eval`): read as commands;
    - "code", run by an interpreter that is not a shell (`python3 - <<'EOF'`, `cat <<'EOF' | node`): its
      backticks are Markdown or JavaScript and its `$(...)` is text, whose paths are read like any path it names;
    - "data", given to any other command (`gh pr create --body-file -`, `sudo -s`): its backticks are text, and its
      `$(...)` are still read as commands, as a shell may run it.

    Bash runs the command substitutions of a body whose delimiter is not quoted (`<<EOF`), when the command runs,
    whatever is done with the body. Those are returned in `glued`, for the word after the `<<`, so they are read
    once, from the folder that command runs in and inside its loop. A here-document inside a `$(...)` is left as
    written: it is handled when that substitution is read."""
    scan = _scan(command)
    parts: list[str] = []
    kept: list[tuple[int, int, str, bool]] = []
    raw_glued: list[tuple[int, list[str]]] = []
    dropped: list[tuple[int, int]] = []
    at = 0
    for heredoc in scan.heredocs:
        if heredoc.depth or heredoc.newline < 0:
            continue
        line = command[command.rfind("\n", 0, heredoc.op) + 1:heredoc.newline]
        owner = _owner(command[heredoc.command:heredoc.op])
        piped = bool(re.search(r"(?<!\|)\|(?!\|)", command[heredoc.op:heredoc.newline]))  # `cat <<EOF | x`
        sink = owner in DATA_SINKS and not piped and not INTERPRETERS.search(line)
        if CODE_RUNNERS.fullmatch(owner):
            kind = "code"
        elif SHELL_RUNNERS.search(line):
            kind = "shell"
        else:
            kind = "code" if PIPED_CODE.search(line) else "data"
        parts.append(command[at:heredoc.start])
        if sink:
            dropped.append((heredoc.start, heredoc.stop))
        else:
            parts.append(command[heredoc.start:heredoc.stop])
            end = heredoc.stop - 1 if heredoc.closed and heredoc.stop > heredoc.start else heredoc.stop
            if end > heredoc.start:
                kept.append((heredoc.start, end, kind, not heredoc.quoted))
        at = heredoc.stop
        if not heredoc.quoted:
            text = command[heredoc.start:heredoc.stop]
            inner = [body for _, body in substitutions(text, heredoc=True)]
            if kind == "shell" and not sink:  # `\$(...)` and `` \`...\` `` are left to the shell that runs it
                live = [(0, 0)] + substitution_spans(text, heredoc=True) + [(len(text), len(text))]
                rest = "".join(text[a[1]:b[0]] for a, b in zip(live, live[1:]))
                rest = BACKTICK_ESCAPES.sub(r"\1", rest.replace("\\\n", ""))
                inner += [body for _, body in substitutions(rest)]
            if inner:
                raw_glued.append((heredoc.op + 2, inner))
    parts.append(command[at:])

    ends, removed = [b for _, b in dropped], [0]
    for a, b in dropped:
        removed.append(removed[-1] + b - a)

    def moved(position: int) -> int:  # where a position of the command lands once the dropped bodies are gone
        return position - removed[bisect.bisect_right(ends, position)]

    glued: dict[int, list[str]] = {}
    for position, inner in raw_glued:
        glued.setdefault(moved(position), []).extend(inner)
    bodies = [(moved(a), moved(a) + b - a, kind, expands) for a, b, kind, expands in kept]
    return HeredocText("".join(parts), bodies, glued)


class Word(str):
    """A shell word with its quotes removed. `quoted` when any part of it was quoted or escaped: bash expands
    neither globs nor braces there. `start` and `end` are its place in the command."""

    quoted = False
    start = 0
    end = 0
    pattern = ""  # the word as a glob pattern: its quoted parts escaped, as bash globs only what is not quoted
    globbing = False  # an unquoted `*`, `?` or `[` in it
    herestring = False  # the text after `<<<`, or a here-document's delimiter: not a file
    glued: tuple | list = ()  # after `<<`: the substitutions bash runs in the body (D059)


class Op(str):
    """An operator: `;`, `&&`, `|`, a redirection, a parenthesis or a line break."""

    start = 0
    end = 0


class Comment(str):
    start = 0
    end = 0


def _token(kind, text: str, start: int, end: int, quoted: bool = False, pattern: str = "", globbing: bool = False):
    token = kind(text)
    token.start, token.end = start, end
    if kind is Word:
        token.quoted, token.pattern, token.globbing = quoted, pattern or text, globbing
    return token


OPERATOR_CHARS = ";&|<>"
# quoted braces never expand: masked in a word's glob pattern, unmasked once braces are expanded (D058)
QUOTED_BRACES = str.maketrans({"{": "\x01", ",": "\x02", "}": "\x03"})
UNMASKED_BRACES = str.maketrans({"\x01": "{", "\x02": ",", "\x03": "}"})
GLOB_ESCAPED = re.compile(r"\[([*?\[])\]")


def _quoted_pattern(text: str) -> str:
    return glob.escape(text).translate(QUOTED_BRACES)


def _backtick_end(text: str, i: int) -> int:
    """The index of the backtick that closes the one at `i`, past escaped ones (`\\``), or -1 when none does:
    bash then fails, and the backtick is read as a plain character, so the rest of the command is still read."""
    j, n = i + 1, len(text)
    while j < n and text[j] != "`":
        j += 2 if text[j] == "\\" else 1
    return j if j < n else -1


def _match_paren(text: str, i: int) -> int:
    """The index of the `)` that closes the `(` of a `$(` at `i`, read as bash parses it (`_scan`): past quotes,
    comments and the bodies of here-documents, so `$(grep -c ')' f)` and `"$(cat <<'EOF' ... EOF\n)"` close where
    bash closes them (D059). The end of the text when it never closes."""
    return _scan(text, i + 1, "sub").end


def substitution_spans(text: str, heredoc: bool = False) -> list[tuple[int, int]]:
    """Where the command substitutions of a text are, `$(...)` and `` `...` ``: outside single quotes and comments,
    not `$((` arithmetic, not escaped, not nested in another (D058, D059). In the body of a here-document
    (`heredoc`), quotes are plain text, and a substitution that never closes is left out, as bash fails on it."""
    return [(a, b) for a, b, _, _ in _scan(text, 0, "body" if heredoc else "code").substitutions]


BACKTICK_ESCAPES = re.compile(r"\\([$`\\])")
QUOTED_BACKTICK_ESCAPES = re.compile(r"\\([$`\\\"])")


def substitutions(text: str, heredoc: bool = False) -> list[tuple[str, str]]:
    """The commands inside the substitutions of a word as written, each with its kind, "$" or "`". In
    `` `...` ``, a backslash before `$`, a backtick or a backslash only escapes it, as in bash, so
    `` `cat \\`ls\\`` `` holds `cat `ls``; inside double quotes, a backslash before `"` too (D059)."""
    found = []
    for a, b, kind, quoted in _scan(text, 0, "body" if heredoc else "code").substitutions:
        if kind == "$":
            found.append(("$", text[a + 2:b - 1]))
        else:
            found.append(("`", (QUOTED_BACKTICK_ESCAPES if quoted else BACKTICK_ESCAPES).sub(r"\1", text[a + 1:b - 1])))
    return found


def shell_tokens(command: str, bodies: list | tuple = (), plain: bool = False) -> list:
    """Words, operators and comments, with bash's quoting rules (D054).

    `'...'`, `"..."` and a backslash make one word and never an operator, so find's `\\(` and `\\;` stay words.
    Adjacent pieces form one word (`'it'\\''s'`). A `#` at the start of a word begins a comment, so an apostrophe
    in a comment opens no quote. `$(...)` and `` `...` `` stay inside their word, also inside double quotes,
    up to their own end; a backtick that never closes is a plain character. A backslash-newline joins two lines.
    An unclosed quote runs to the end (D054, D058, D059).

    `bodies` are the here-document bodies kept in the command (`_heredoc_text`): each is read on its own, so a
    quote opened in a body ends with it. In a body no shell runs, and in a `plain` text, a backtick is a plain
    character (Markdown in Python code) (D059)."""
    tokens: list = []
    i, n = 0, len(command)
    starts = {a: (b, kind != "shell") for a, b, kind, _ in bodies}

    def backtick(at: int) -> int:  # the end of a substitution opened by a backtick at `at`, else -1
        if plain or command[at] != "`":
            return -1
        return _backtick_end(command, at)

    while i < n:
        c = command[i]
        if i in starts:
            end, text_only = starts[i]
            for token in shell_tokens(command[i:end], plain=text_only):
                token.start, token.end = token.start + i, token.end + i
                tokens.append(token)
            i = end
        elif c in " \t\r":
            i += 1
        elif command.startswith("\\\n", i):  # a backslash-newline joins the lines, as in bash (D058)
            i += 2
        elif c == "#":
            j = command.find("\n", i)
            j = n if j < 0 else j
            tokens.append(_token(Comment, command[i:j], i, j))
            i = j
        elif c in "\n()":
            tokens.append(_token(Op, c, i, i + 1))
            i += 1
        elif c in OPERATOR_CHARS:
            j = i
            while j < n and command[j] in OPERATOR_CHARS:
                j += 1
            tokens.append(_token(Op, command[i:j], i, j))
            i = j
        else:
            start, buf, pat, quoted, globbing = i, [], [], False, False
            while i < n and command[i] not in " \t\r\n()" + OPERATOR_CHARS:
                c = command[i]
                if c == "'":
                    j = command.find("'", i + 1)
                    j = n if j < 0 else j
                    buf.append(command[i + 1:j])
                    pat.append(_quoted_pattern(command[i + 1:j]))
                    quoted, i = True, j + 1
                elif c == '"':
                    j, piece = i + 1, []
                    while j < n and command[j] != '"':
                        if command[j] == "\\" and j + 1 < n and command[j + 1] in '$`"\\\n':
                            piece.append(command[j + 1] if command[j + 1] != "\n" else "")
                            j += 2
                        elif command.startswith("$(", j) or backtick(j) > 0:
                            k = _match_paren(command, j + 1) if command[j] == "$" else backtick(j)
                            piece.append(command[j:k + 1])  # "$(cat "a b.md")": its own quotes end nothing
                            j = k + 1
                        else:
                            piece.append(command[j])
                            j += 1
                    buf.append("".join(piece))
                    pat.append(_quoted_pattern("".join(piece)))
                    quoted, i = True, j + 1
                elif c == "\\" and i + 1 < n and command[i + 1] == "\n":
                    i += 2  # a line continuation inside a word adds nothing
                elif c == "\\" and i + 1 < n:
                    buf.append(command[i + 1])
                    pat.append(_quoted_pattern(command[i + 1]))
                    quoted, i = True, i + 2
                elif (c == "$" and i + 1 < n and command[i + 1] == "(") or backtick(i) > 0:
                    j = _match_paren(command, i + 1) if c == "$" else backtick(i)
                    buf.append(command[i:j + 1])
                    pat.append(_quoted_pattern(command[i:j + 1]))
                    i = j + 1
                else:
                    buf.append(c)
                    pat.append(c)
                    globbing = globbing or c in "*?["
                    i += 1
            tokens.append(_token(Word, "".join(buf), start, min(i, n), quoted, "".join(pat), globbing))
    return tokens


def _segments(command: str) -> list[tuple[list, list, list, int, int, bool]]:
    """(words, input redirections, output redirections, subshells opened before, subshells closed after, piped)
    of each simple command. `piped` when its input comes from the command before it through `|`."""
    segments, words, inputs, outputs, opens, piped = [], [], [], [], 0, False
    doc = _heredoc_text(command)
    tokens = [t for t in shell_tokens(doc.text, doc.bodies) if not isinstance(t, Comment)]
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if isinstance(token, Op):
            if "<" in token or ">" in token:
                target = tokens[i + 1] if i + 1 < len(tokens) else None
                if isinstance(target, Word):
                    if words and words[-1].isdigit() and not words[-1].quoted and words[-1].end == token.start:
                        words.pop()  # the fd number of `2>`
                    target.herestring = "<<" in token
                    if "<<<" not in token and "<<" in token:
                        target.glued = doc.glued.get(token.end, ())
                    (inputs if "<" in token else outputs).append(target)
                    i += 2
                    continue
            closes = token.count(")")
            if words or inputs or outputs or closes:
                segments.append((words, inputs, outputs, opens, closes, piped))
                opens = 0
            piped = token in ("|", "|&")
            opens += token.count("(")
            words, inputs, outputs = [], [], []
        else:
            words.append(token)
        i += 1
    if words or inputs or outputs:
        segments.append((words, inputs, outputs, opens, 0, piped))
    return segments


PREFIX_WORDS = {"if", "then", "else", "elif", "do", "while", "until", "{", "}", "!", "fi", "done"}
ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# wrappers that run the command after them, with their options that take a value (D054)
WRAPPERS = {"env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
            "timeout": {"-s", "--signal", "-k", "--kill-after"}, "nice": {"-n", "--adjustment"},
            "stdbuf": {"-i", "-o", "-e"}, "sudo": {"-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t"},
            "time": set(), "nohup": set()}


def command_words(words: list) -> list:
    """The words of a simple command without what comes in front: shell keywords (`if`, `then`, `{`), variable
    assignments (`LANG=C`), `builtin`, `command` and `exec`, and wrappers with their options (`env`, `timeout 30`,
    `nice -n 5`, `sudo -u x`) (D053, D054)."""
    i = 0
    while i < len(words):
        word = words[i]
        if word in PREFIX_WORDS or ASSIGNMENT_RE.match(word):
            i += 1
        elif word in ("builtin", "command", "exec") and i + 1 < len(words) and not words[i + 1].startswith("-"):
            i += 1
        elif word in WRAPPERS:
            with_value = WRAPPERS[word]
            i += 1
            while i < len(words) and (words[i].startswith("-") or (word == "env" and ASSIGNMENT_RE.match(words[i]))):
                i += 2 if words[i] in with_value else 1
            if word == "timeout" and i < len(words):
                i += 1  # the duration
        else:
            break
    return words[i:]


def _walk(command: str, root: Path, start: str | None = None, end: dict | None = None):
    """Each simple command, without what comes in front of it, with the folder it runs in, whether it is piped,
    and its words as written (for `for ... done`).

    A `cd`, `pushd` or `popd` moves the shell only to a folder that exists: a `cd` to a missing folder fails and
    the shell stays where it was, as it does in bash. So `cd a || cd b`, a failed `cd` and `test -d x && cd x`
    land where bash lands, without guessing (D053). A subshell restores the folder when it closes; `cd -` goes
    back. A folder that cannot be known (an unexpanded variable) leaves the shell where it was. The command starts
    in `start` (the vault by default); `end`, when given, receives the folder it ends in."""
    cwd = start or str(root)
    previous: str | None = None
    stack: list[tuple[str, str | None]] = []
    pushed: list[str] = []
    for raw, inputs, outputs, opens, closes, piped in _segments(command):
        stack.extend([(cwd, previous)] * opens)
        words = command_words(raw)
        here = cwd
        name = Path(words[0]).name if words else ""
        if name in ("cd", "pushd", "popd"):
            args = [w for w in words[1:] if w == "-" or not w.startswith("-")]
            target: str | None
            if name == "popd":
                target = pushed[-1] if pushed else None
            else:
                dest = os.path.expandvars(os.path.expanduser(args[0])) if args else os.path.expanduser("~")
                target = previous if dest == "-" else None if "$" in dest or "`" in dest else \
                    os.path.normpath(os.path.join(cwd, dest))
            if target is not None and os.path.isdir(target):
                if name == "pushd":
                    pushed.append(cwd)
                elif name == "popd":
                    pushed.pop()
                previous, cwd = cwd, target
        yield words, inputs, outputs, here, piped, raw
        for _ in range(closes):
            cwd, previous = stack.pop() if stack else (cwd, previous)
    if end is not None:
        end["cwd"] = cwd


def _is_file(rel: str, root: Path, origin: Path | None) -> bool:
    """os.path.isfile, not Path.is_file: a shell word longer than a file name may be (a sentence in a heredoc)
    is simply not a file, where pathlib raises (D052)."""
    if not rel:
        return False
    if os.path.isabs(rel):
        return os.path.isfile(rel)
    return os.path.isfile(os.path.join(root, rel)) or bool(origin and os.path.isfile(os.path.join(origin, rel)))


def _is_dir(rel: str, root: Path) -> bool:
    return os.path.isdir(os.path.join(root, rel)) if rel and not os.path.isabs(rel) else rel == ""


GLOB_CHARS = re.compile(r"[*?\[]")
EXPANSION_LIMIT = 500


def _braces(word: str) -> list[str]:
    """Bash brace expansion of `a/{b,c}.md`, nested braces included, at most 64 words."""
    match = re.search(r"\{([^{}]*,[^{}]*)\}", word)
    if not match:
        return [word]
    found: list[str] = []
    for part in match.group(1).split(","):
        found += _braces(word[:match.start()] + part + word[match.end():])
        if len(found) >= 64:
            break
    return found[:64]


def _expanded(word: str, cwd: str) -> list[str]:
    """The paths a shell word stands for: the word itself, as bash keeps it when a glob matches nothing and as a
    quoted word is; and when it is not quoted, its brace forms and the paths its globs match from `cwd`, `**`
    at any depth as zsh and bash's globstar read it, `~` expanded (D053, D054)."""
    paths = [str(word)]
    if isinstance(word, Word):  # from a command: only its unquoted braces and glob characters are live (D058)
        forms, globbing = [f.translate(UNMASKED_BRACES) for f in _braces(word.pattern)], word.globbing
    else:
        forms, globbing = _braces(str(word)), bool(GLOB_CHARS.search(word))
    for form in forms:
        literal = GLOB_ESCAPED.sub(r"\1", form) if isinstance(word, Word) and word.quoted else form
        if literal not in paths:
            paths.append(literal)
        if globbing and GLOB_CHARS.search(form):
            pattern = os.path.expanduser(form)
            try:
                if os.path.isabs(pattern):
                    matches = glob.glob(pattern, recursive=True)
                else:
                    matches = [os.path.join(cwd, m) for m in glob.glob(pattern, root_dir=cwd, recursive=True)]
            except (OSError, ValueError, re.error):
                matches = []
            paths += sorted(matches)[:EXPANSION_LIMIT]
    return paths


SEARCH_COMMANDS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
OPTIONS_WITH_VALUE = {"-e", "--regexp", "-f", "--file", "-g", "--glob", "--include", "--exclude", "--exclude-dir",
                      "-m", "--max-count", "-A", "-B", "-C", "-t", "--type", "-T", "--type-not"}


def _search(name: str, words: list[str], root: Path, origin: Path | None, cwd: str) -> tuple[list[Search], set[int]]:
    """The recursive searches of a grep or rg command, and the positions of the words that are not paths."""
    recursive = name in RECURSIVE_COMMANDS
    include, exclude, exclude_dirs, positional, not_paths = [], [], [], [], set()
    hidden = name not in RECURSIVE_COMMANDS
    has_pattern_option = False
    i = 1
    while i < len(words):
        word = words[i]
        option, _, value = word.partition("=") if word.startswith("--") else (word, "", "")
        if word.startswith("-") and word != "-":
            if option in OPTIONS_WITH_VALUE and not value and i + 1 < len(words):
                value = words[i + 1]
                not_paths.add(i + 1)
                i += 1
            if option in ("-e", "--regexp", "-f", "--file"):
                has_pattern_option = True
            elif option == "--include":
                include.append(value)
            elif option == "--exclude":
                exclude.append(value)
            elif option == "--exclude-dir":
                exclude_dirs.append(value)
            elif option in ("-g", "--glob"):
                (exclude if value.startswith("!") else include).append(value.lstrip("!"))
            elif option in ("--hidden", "-uu", "-uuu"):
                hidden = True
            elif option in ("-r", "-R", "--recursive", "--dereference-recursive") or (
                    not word.startswith("--") and name not in RECURSIVE_COMMANDS and ("r" in word or "R" in word)):
                recursive = True
        else:
            positional.append(i)
        i += 1
    if not has_pattern_option and positional:
        not_paths.add(positional.pop(0))  # the pattern
    if not recursive:
        return [], not_paths
    folders = []
    for i in positional:
        for path in _expanded(words[i], cwd):  # `grep -r x */`, `grep -r x {company,wiki}` (D054)
            rel = relative(path, root, origin, cwd)
            if _is_dir(rel, root) and (rel or ".") not in folders:
                folders.append(rel or ".")
    if not positional:
        folders.append(relative(".", root, origin, cwd) or ".")
    searches = [Search(folder, tuple(include), tuple(exclude), tuple(exclude_dirs), hidden) for folder in folders]
    return searches, not_paths


def shell_escapes(command: str, root: Path, origin: Path | None) -> list[str]:
    """Paths in the owner's real vault that a shell command names, whatever the command does.

    Conservative on purpose: an eval case has no reason to name the real vault, and a write can take any form
    (`cp`, `mv`, `rm`, `sed -i`, a script), so naming it is enough (docs/decisions.md D038).
    """
    found: list[str] = []
    if origin is None:
        return found
    # The real vault's path as text, anywhere in the command: inside quotes, code, or with spaces in it
    # (every iCloud vault has "Mobile Documents" in its path), which word splitting would cut.
    home = os.path.expanduser("~")
    forms = {os.path.normpath(os.path.abspath(origin)), os.path.realpath(origin)}
    forms |= {"~/" + os.path.relpath(f, home) for f in list(forms) if f.startswith(home + os.sep)}
    text = _strip_heredocs(command)
    for words, inputs, outputs, cwd, *_ in _walk(command, root):
        for word in words + inputs + outputs:
            expanded = os.path.expandvars(os.path.expanduser(word))
            for candidate in [expanded] + [m for m in PATHISH_RE.findall(expanded) if m != expanded]:
                if escapes(candidate, root, origin, cwd):
                    _add(found, os.path.normpath(candidate if os.path.isabs(candidate) else os.path.join(cwd, candidate)))
    if not found:
        for form in sorted(forms, key=len, reverse=True):
            if re.search(re.escape(form) + r"(?![\w.-])", text):
                _add(found, form)
                break
    return found


EXEC_OPTIONS = {"-exec", "-execdir", "-ok", "-okdir"}
QMD_READERS = {"search", "vsearch", "query", "get", "multi-get", "multi_get", "mcp"}
FIND_PATTERNS = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename"}


def _find_parts(words: list[str]) -> tuple[list[str], tuple, int | None, str | None]:
    """What a `find` command opens: its start points, its -name and -path tests, -maxdepth, and the command -exec
    runs (None without -exec) (D054, D058).

    - A test is kept with its option and pattern as written, negated or not.
    - A pattern dropped by `-prune` does not narrow: `-name .git -prune -o -name '*.md'` keeps only `*.md`.
    - Patterns inside a negated group (`! \\( ... \\)`) are not modelled, so they do not narrow.
    - A pattern holding a variable or a substitution narrows nothing.
    - Of several -exec commands, the first that reads counts.
    Each of these fails closed."""
    starts, tests, depth, runs = [], [], None, None
    i = 1
    while i < len(words) and not (words[i].startswith("-") or words[i] in ("(", ")", "!")):
        starts.append(words[i])
        i += 1
    negate, term, skip = False, 0, 0  # term: where the current -o branch starts in `tests`; skip: negated groups
    while i < len(words):
        word = words[i]
        if word in ("!", "-not"):
            if i + 1 < len(words) and words[i + 1] == "(":
                skip, negate, i = skip + 1, False, i + 2
                continue
            negate, i = True, i + 1
            continue
        if word == "(":
            skip += 1 if skip else 0
            term, i = len(tests), i + 1
            continue
        if word == ")":
            skip -= 1 if skip else 0
            i += 1
            continue
        if word in ("-o", "-or"):
            term, negate, i = len(tests), False, i + 1
            continue
        if word == "-prune":
            del tests[term:]
            i += 1
            continue
        if word in FIND_PATTERNS and i + 1 < len(words):
            if not skip:
                tests.append((word, str(words[i + 1]), negate))
            negate, i = False, i + 2
            continue
        if word == "-maxdepth" and i + 1 < len(words):
            depth = int(words[i + 1]) if re.fullmatch(r"[0-9]+", words[i + 1]) else depth  # not "²"
            i += 2
            continue
        if word in EXEC_OPTIONS and i + 1 < len(words):
            command = Path(words[i + 1]).name
            runs = command if runs is None or runs in NO_READ_COMMANDS else runs
            i += 2
            while i < len(words) and words[i] not in (";", "+"):
                i += 1
        negate, i = False, i + 1
    if any("$" in pattern or "`" in pattern for _, pattern, _ in tests):
        tests = []
    return starts or ["."], tuple(tests), depth, runs


def _xargs_command(words: list[str]) -> str:
    """The command xargs runs: its first word that is not an option or an option's value."""
    i = 1
    with_value = {"-n", "-I", "-P", "-L", "-s", "-d", "-E", "-a", "--max-args", "--replace", "--max-procs"}
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in with_value else 1
    return Path(words[i]).name if i < len(words) else "echo"


SUBSTITUTION_NESTING = 8


def files_from_shell(command: str, root: Path, origin: Path | None = None, start: str | None = None,
                     end: dict | None = None, nesting: int = 0,
                     loops: list | None = None) -> tuple[list[str], list[str], list[Search]]:
    """Files a shell command reads, files it writes, and the recursive searches it runs.

    Best effort, and conservative: any command outside NO_READ_COMMANDS reads every file it names, in any word
    or inside quoted code, with globs and braces expanded; `cd` is followed where bash goes; a recursive search
    (`grep -r`, `rg`, `find -exec`, `find | xargs`) opens the files under the folders it names, or the current
    folder, narrowed by its patterns; the commands inside `$(...)` and backticks, in a word or in a here-document
    body bash expands, are read like any other, from the folder they run in; a `for` loop reads its list when its
    body runs a reader on the loop variable, as an argument, an input redirection or inside a substitution. A path
    that is itself the output of a command or a variable other than a `for` list, or a script's logic, is not seen
    (D036, D053, D054, D058, D059).
    """
    read: list[str] = []
    written: list[str] = []
    searches: list[Search] = []
    pipeline: list[tuple[list, str]] = []  # the commands of the current pipeline so far, for `... | xargs cat`
    opened: list[tuple[int, int]] = []  # (place in `loops`, body start) of each loop a here-document body opens
    # (variable, list, folder) of each open `for` loop, None for `while`, `until` and other loops; shared with the
    # commands inside `$(...)`, which run inside the same loop
    loops = [] if loops is None else loops
    doc = _heredoc_text(command)  # the text whose positions the words carry, and its kept here-document bodies
    text, body_starts = doc.text, [a for a, *_ in doc.bodies]

    def body_of(position: int) -> tuple | None:
        """The kept here-document body a word starts in: (start, end, kind, expands), or None."""
        k = bisect.bisect_right(body_starts, position) - 1
        return doc.bodies[k] if k >= 0 and position < doc.bodies[k][1] else None

    def deeper(body: str, cwd: str) -> None:
        """Read the commands of a substitution, from the folder it runs in, inside the same loops."""
        more_read, more_written, more_searches = files_from_shell(body, root, origin, cwd, None, nesting + 1, loops)
        for item in more_read:
            _add(read, item)
        for item in more_written:
            _add(written, item)
        searches.extend(x for x in more_searches if x not in searches)

    def take(word: str, cwd: str) -> None:
        """Count a word as read: each file it names or matches."""
        for path in _expanded(word, cwd):
            for candidate in [path] + [m for m in PATHISH_RE.findall(path) if m != path]:
                rel = relative(candidate, root, origin, cwd)
                if _is_file(rel, root, origin):
                    _add(read, rel)

    def search(word: str, cwd: str, depth: int | None = None, tests: tuple = ()) -> None:
        """A search of each folder a word names or matches; a file it names is read when find's tests pass."""
        written_abs = os.path.isabs(os.path.expanduser(str(word)))
        for path in _expanded(word, cwd):
            rel = relative(path, root, origin, cwd)
            start = os.path.expanduser(path)
            if os.path.isabs(start) and not written_abs:  # a glob match: as find receives it, from the folder
                start = os.path.relpath(start, cwd)
            if _is_dir(rel, root):
                found = Search(rel or ".", (), (), (), True, depth, start, tests)
                if found not in searches:
                    searches.append(found)
            elif _is_file(rel, root, origin) and (not tests or find_matches(tests, Path(start).name, start)):
                _add(read, rel)

    def find_search(words: list, cwd: str) -> None:
        starts, tests, depth, _ = _find_parts(words)
        for word in starts:
            search(word, cwd, depth, tests)

    def uses(variable: str, words: list) -> bool:
        return any(f"${variable}" in w or "${" + variable + "}" in w for w in words)

    for words, inputs, outputs, here, piped, raw in _walk(command, root, start, end):
        cwd = here or str(root)  # an unknown folder: read paths as relative to the vault, best effort
        if not piped:
            pipeline = []
        producers = list(pipeline)
        pipeline.append((words, cwd))
        name = Path(words[0]).name if words else ""
        # the commands inside `$(...)`, from the folder this one runs in: `x=$(cat a.md)`, `echo "$(head b.md)"`
        if nesting < SUBSTITUTION_NESTING:
            for word in list(raw) + list(inputs) + list(outputs):
                if not isinstance(word, Word):
                    continue
                for body in word.glued:  # `cat <<EOF` whose body holds `$(...)`: run where the command runs
                    deeper(body, cwd)
                where = body_of(word.start)
                if where and where[3]:  # an unquoted body: its substitutions are the glued ones, already read
                    continue
                for kind, body in substitutions(text[word.start:word.end]):
                    if where and where[2] != "shell" and kind == "`":
                        continue  # a backtick in a body no shell runs is text: Markdown, JavaScript
                    if where and where[2] == "code":  # `$(...)` in Python code is text: the paths it names
                        for piece in body.split():  # are read, as any path the code names
                            take(piece, cwd)
                        continue
                    deeper(body, cwd)  # in a "data" body too: a shell may run it (`sudo -s`, `"$SHELL"`)
        for target in outputs:
            if target.isdigit() or target.startswith(("&", "/dev/")):
                continue
            _add(written, relative(target, root, origin, cwd))
        files_in = [target for target in inputs if not getattr(target, "herestring", False)]
        for target in files_in:
            if "$(" in target or "`" in target:  # `cat < `echo a.md``: the paths the substitution names
                take(target, cwd)
                continue
            rel = relative(target, root, origin, cwd)
            if _is_file(rel, root, origin):
                _add(read, rel)
        # a loop reads its list when this command reads the loop variable: as a reader's argument, or as an input
        # redirection (`wc -l < "$f"`); a here-string, a listing or a folder move does not read it (D058)
        arguments = words[1:] if words and name not in NO_READ_COMMANDS | {"tee", "cd", "pushd", "popd"} else []
        # in code that an unquoted here-document gives an interpreter, bash puts the path in: `open('$f')` (D059)
        where = body_of(words[0].start) if words and isinstance(words[0], Word) else None
        in_code = bool(where and where[2] != "shell" and where[3])
        for loop in loops:
            if loop and (uses(loop[0], arguments) or uses(loop[0], files_in) or (in_code and uses(loop[0], words))):
                for item in loop[1]:
                    take(item, loop[2])
        header = False
        line = body_of(raw[0].start) if raw and isinstance(raw[0], Word) else None
        code = bool(line and line[2] == "code")  # Python's `done = False` or `for x in y:` is no shell loop (D059)
        for k, word in enumerate([] if code else raw):  # an inner `done` closes the inner loop only
            if word == "done":  # in a body, another shell runs it: it closes only a loop that body opened (D059)
                if loops and (not line or (opened and opened[-1] == (len(loops) - 1, line[0]))):
                    loops.pop()
                    if opened and opened[-1][0] == len(loops):
                        opened.pop()
            elif word in ("while", "until"):
                if line:
                    opened.append((len(loops), line[0]))
                loops.append(None)
            elif word in ("for", "select"):
                if line:
                    opened.append((len(loops), line[0]))
                loops.append((str(raw[k + 1]), list(raw[k + 3:]), cwd)
                             if word == "for" and k + 2 < len(raw) and raw[k + 2] == "in" else None)
                header = True
                break
            elif word not in PREFIX_WORDS:
                break
        if header or not words:
            continue
        if name in ("cd", "pushd", "popd"):
            continue
        if name == "tee":
            for word in words[1:]:
                if not word.startswith("-"):
                    _add(written, relative(word, root, origin, cwd))
            continue
        if name == "qmd":  # QMD run directly, on an index other than the frontier one, shows any file (D055)
            index = next((words[k + 1] for k in range(len(words) - 1) if words[k] == "--index"), "")
            rest = [w for k, w in enumerate(words[1:], 1) if not w.startswith("-") and words[k - 1] != "--index"]
            if rest and rest[0] in QMD_READERS and not index.endswith("-frontier") and Search(".") not in searches:
                searches.append(Search("."))
            continue
        if name == "find":  # `find x -exec cat {} +` opens what it finds; `-exec ls` or no -exec only lists
            runs = _find_parts(words)[3]
            if runs is not None and runs not in NO_READ_COMMANDS:
                find_search(words, cwd)
            continue
        if name == "xargs":  # `... | sort | xargs cat`: what the commands before it in the pipeline find or name
            if _xargs_command(words) in NO_READ_COMMANDS:
                continue
            known = False
            for before, folder in producers:
                first = Path(before[0]).name if before else ""
                if first == "find":
                    find_search(before, folder)
                    known = True
                elif first == "ls":
                    recursive = any(w.startswith("-") and "R" in w for w in before[1:])
                    for word in [w for w in before[1:] if not w.startswith("-")] or ["."]:
                        search(word, folder, depth=None if recursive else 1)
                    known = True
                elif first in ("echo", "printf", "cat", "grep", "rg"):
                    known = known or first in ("echo", "printf") or any(w in ("-l", "-rl", "-lr") for w in before)
                    if first in ("echo", "printf"):
                        for word in before[1:]:
                            take(word, folder)
            if not known:  # a list from somewhere unknown: everything under the folder may be opened
                search(".", cwd)
            continue
        if name in NO_READ_COMMANDS:
            continue
        found, not_paths = _search(name, words, root, origin, cwd) if name in SEARCH_COMMANDS else ([], set())
        for item in found:
            if item not in searches:
                searches.append(item)
        # the first word too, when it is not a command but a path, and any path in it in a body no shell runs:
        # `open("a.md", "r")` and `` readFileSync(`a.md`, ...) `` start a word after `(` (D059)
        in_text = bool(where and where[2] != "shell")
        for i, word in enumerate(words):
            if i == 0 and not _is_file(relative(word, root, origin, cwd), root, origin):
                for candidate in PATHISH_RE.findall(word) if in_text else []:  # no glob: `* item` is a list
                    rel = relative(candidate, root, origin, cwd)
                    if _is_file(rel, root, origin):
                        _add(read, rel)
                continue
            if i not in not_paths:
                take(word, cwd)
    return read, written, searches


# ---------------------------------------------------------------------------- adapters

class Adapter:
    name = ""

    def output_args(self, profile: str, budget_usd: float | None) -> list[str]:
        return []

    def parse(self, output: str, root: Path, origin: Path | None = None) -> Run:  # pragma: no cover
        raise NotImplementedError


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    return str(content or "")


class ClaudeAdapter(Adapter):
    """Claude Code, `claude -p ... --output-format stream-json --verbose` (verified on 2.1.326)."""

    name = "claude"

    def output_args(self, profile: str, budget_usd: float | None) -> list[str]:
        args = ["--output-format", "stream-json", "--verbose"]
        if budget_usd is not None:
            args += ["--max-budget-usd", f"{max(budget_usd, 0.01):.2f}"]
        return args

    def parse(self, output: str, root: Path, origin: Path | None = None, cwd: str | None = None) -> Run:
        """`cwd` is the folder the session started in, the vault by default. The shell's folder carries from one
        command to the next, as in Claude Code, and goes back to that folder when a command leaves the vault
        (Claude Code 2.1.328 prints "Shell cwd was reset" then)."""
        run = Run("claude")
        calls: dict[str, ToolCall] = {}
        order: list[str] = []
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                run.model = event.get("model", "") or run.model
                run.harness_version = event.get("claude_code_version", "") or run.harness_version
            elif kind == "assistant":
                for item in (event.get("message") or {}).get("content") or []:
                    if item.get("type") != "tool_use":
                        continue
                    data = item.get("input") or {}
                    tool = item.get("name", "")
                    # only inputs that are a path, a command, a search pattern or a skill name: a free-text field
                    # (an agent's `description`, a task's text) can restate the owner's request (22.5, D051)
                    target = data.get("file_path") or data.get("notebook_path") or data.get("command") or data.get("path") or \
                        data.get("pattern") or data.get("skill") or ""
                    call = ToolCall(tool, relative(str(target), root, origin)
                                    if tool in ("Read", "Write", "Edit", "NotebookEdit") else str(target), raw=str(target),
                                    cwd=str(event.get("cwd") or ""))
                    calls[item.get("id", str(len(order)))] = call
                    order.append(item.get("id", str(len(order) - 1)))
            elif kind == "user":
                content = (event.get("message") or {}).get("content")
                for item in content if isinstance(content, list) else []:
                    if item.get("type") != "tool_result" or item.get("tool_use_id") not in calls:
                        continue
                    if item.get("is_error"):
                        call = calls[item["tool_use_id"]]
                        text = _result_text(item.get("content")).strip().lower()
                        if call.tool == "Bash" and text.startswith("exit code"):
                            call.result = "error"  # the command ran; its output reached the model
                        elif any(hint in text for hint in DENIED_HINTS):
                            call.result, call.ran = "denied", False
                        else:
                            # A failed shell command may still have printed a file: count its reads.
                            call.result, call.ran = "error", call.tool == "Bash"
            elif kind == "system" and event.get("subtype") == "permission_denied":
                call = calls.get(event.get("tool_use_id", ""))
                if call:
                    call.result, call.ran = "denied", False
            elif kind == "result":
                run.ok = event.get("subtype") == "success" and not event.get("is_error")
                run.answer = event.get("result") or ""
                run.cost_usd = event.get("total_cost_usd")
                run.duration_ms = event.get("duration_ms")
                usage = event.get("usage") or {}
                cached = int(usage.get("cache_read_input_tokens") or 0)
                run.tokens = {
                    "input": int(usage.get("input_tokens") or 0) + cached + int(usage.get("cache_creation_input_tokens") or 0),
                    "output": int(usage.get("output_tokens") or 0),
                    "cached": cached,
                }
                if not run.ok:
                    run.error = event.get("subtype", "error")
        run.tool_calls = [calls[i] for i in order if i in calls]
        start = cwd or str(root)
        shell = start
        for call in run.tool_calls:
            if call.tool == "Bash" and call.ran:
                # A transcript records the shell's folder on each event: use it. A stream without it: carry the
                # folder a command ends in to the next one, only when the command succeeded (D051).
                here = call.cwd or shell
                end: dict = {}
                read, written, searches = files_from_shell(call.target, root, origin, here, end)
                # Claude Code records the shell's folder only after a command that succeeded, and goes back to the
                # session folder when one leaves the vault
                after = end.get("cwd")
                inside = after is not None and any(_inside(after, base) is not None for base in _bases(root, origin))
                if call.result == "ok":
                    shell = after if inside else start
                for item in read:
                    _add(run.files_read, item)
                for item in written:
                    _add(run.files_written, item)
                for search in searches:
                    _add(run.files_searched, search.folder)
                    if search not in run.searches:
                        run.searches.append(search)
                for item in shell_escapes(call.target, root, origin):
                    _add(run.escaped_writes, item)
            elif call.result != "ok":
                continue
            elif call.tool == "Read":
                _add(run.files_read, relative(call.raw, root, origin, call.cwd or start) if call.raw else call.target)
            elif call.tool in ("Write", "Edit", "NotebookEdit"):
                _add(run.files_written, call.target)
                if call.raw and escapes(call.raw, root, origin, str(root)):
                    _add(run.escaped_writes, call.raw)
        return run


class OpenCodeAdapter(Adapter):
    """OpenCode V2, `opencode run --format json` (newline-delimited events).

    Not verified against a real run: OpenCode is not available in the build container (step 9). It reads the
    final text and the tool calls it recognises, and says when it saw none (docs/decisions.md D033).
    """

    name = "opencode"

    def output_args(self, profile: str, budget_usd: float | None) -> list[str]:
        args = ["--format", "json"]
        if profile == "local":
            args += ["--agent", "local"]
        return args

    def parse(self, output: str, root: Path, origin: Path | None = None) -> Run:
        run = Run("opencode", parsed_tool_calls=False)
        texts = []
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            part = event.get("part") if isinstance(event.get("part"), dict) else event
            kind = str(part.get("type") or event.get("type") or "")
            if kind == "text" and part.get("text"):
                texts.append(str(part["text"]))
            if kind == "tool" or "tool" in part and isinstance(part.get("tool"), str):
                state = part.get("state") or {}
                data = state.get("input") or part.get("input") or {}
                target = data.get("filePath") or data.get("path") or data.get("command") or ""
                status = str(state.get("status") or "")
                tool = str(part.get("tool"))
                is_shell = tool in ("bash", "shell")
                call = ToolCall(tool, str(target) if is_shell else relative(str(target), root, origin),
                                "error" if status == "error" else "ok", raw=str(target))
                run.tool_calls.append(call)
                run.parsed_tool_calls = True
                if is_shell:
                    read, written, searches = files_from_shell(call.raw, root, origin)
                    for item in read:
                        _add(run.files_read, item)
                    for item in written:
                        _add(run.files_written, item)
                    for search in searches:
                        _add(run.files_searched, search.folder)
                        if search not in run.searches:
                            run.searches.append(search)
                    for item in shell_escapes(call.raw, root, origin):
                        _add(run.escaped_writes, item)
                elif call.result == "ok" and tool == "read":
                    _add(run.files_read, call.target)
                elif call.result == "ok" and tool in ("write", "edit", "patch"):
                    _add(run.files_written, call.target)
                    if escapes(call.raw, root, origin, str(root)):
                        _add(run.escaped_writes, call.raw)
            usage = part.get("tokens") if isinstance(part.get("tokens"), dict) else None
            if usage:
                run.tokens["input"] += int(usage.get("input") or 0)
                run.tokens["output"] += int(usage.get("output") or 0)
            if isinstance(part.get("cost"), (int, float)):
                run.cost_usd = (run.cost_usd or 0) + float(part["cost"])
        run.answer = texts[-1] if texts else ""
        run.ok = bool(run.answer)
        return run


ADAPTERS: dict[str, Adapter] = {"claude": ClaudeAdapter(), "opencode": OpenCodeAdapter()}


def adapter_for(harness: str) -> Adapter:
    if harness not in ADAPTERS:
        raise v.VaultError(f"no trace adapter for harness {harness!r}; known: {', '.join(ADAPTERS)}")
    return ADAPTERS[harness]


# ---------------------------------------------------------------------------- records (22.5)

def _is_local_only(root: Path, rel: str) -> bool:
    if not rel or os.path.isabs(rel) or rel.startswith(".."):
        return False
    if v.is_local_only_path(root, rel):
        return True
    return v.is_page_path(rel) and os.path.isfile(os.path.join(root, rel)) and v.load_page(root, root / rel).local_only


def local_only_reads(root: Path, files: list[str], origin: Path | None = None,
                     searched: list[Search | str] | None = None) -> list[str]:
    """Files read that the routing of the vault keeps local, or that are confidential pages.

    A path counts when its own form or the form it resolves to through symlinks is local-only. A folder that
    a recursive search went through counts for every local-only file under it.
    """
    found = []
    for rel in files:
        real = resolved_rel(rel, root, origin) if not os.path.isabs(rel) else None
        if _is_local_only(root, rel) or (real is not None and _is_local_only(root, real)):
            _add(found, rel)
    for search in searched or []:
        for rel in (search if isinstance(search, Search) else Search(search)).files(root):
            if _is_local_only(root, rel):
                _add(found, rel)
    return found


def self_reported_files(answer: str) -> int | None:
    matches = FILES_OPENED_RE.findall(answer or "")
    return int(matches[-1]) if matches else None


def build_record(run: Run, root: Path, profile: str, trigger: str, started: str,
                 case_id: str | None = None, skill: str | None = None, origin: Path | None = None) -> dict:
    denied = [c.as_json() for c in run.tool_calls if c.result == "denied"]
    local_reads = local_only_reads(root, run.files_read, origin, run.searches) if profile != "local" else []
    return {
        "run_id": f"{started}-{trigger}-{case_id or skill or 'session'}",
        "started": started,
        "duration_ms": run.duration_ms,
        "harness": run.harness,
        "harness_version": run.harness_version,
        "profile": profile,
        "model": run.model,
        "trigger": trigger,
        "case_id": case_id,
        "skill": skill,
        "tokens": run.tokens,
        "cost_usd": round(run.cost_usd, 4) if isinstance(run.cost_usd, (int, float)) else None,
        "tool_calls": [c.as_json() for c in run.tool_calls],
        "tool_calls_seen": run.parsed_tool_calls,
        "files_read": run.files_read,
        "files_written": run.files_written,
        "files_searched": run.files_searched,
        "escaped_writes": run.escaped_writes,
        "denied": denied,
        "local_only_read_on_frontier": local_reads,
        "self_reported_files_opened": self_reported_files(run.answer),
        "attempts": 1,
    }


def merge_records(records: list[dict]) -> dict:
    """One record for a case run several times (retries): every attempt's reads, writes, cost and tokens count.

    A local-only read in a failed attempt still fails the case, and the cost cap sees the full spend.
    """
    if len(records) == 1:
        return records[0]
    first, last = records[0], records[-1]
    merged = dict(last)
    merged["run_id"], merged["started"] = first["run_id"], first["started"]
    durations = [r.get("duration_ms") for r in records]
    merged["duration_ms"] = sum(durations) if all(isinstance(d, int) for d in durations) else None
    merged["tokens"] = {key: sum(int((r.get("tokens") or {}).get(key) or 0) for r in records)
                        for key in ("input", "output", "cached")}
    costs = [r.get("cost_usd") for r in records if isinstance(r.get("cost_usd"), (int, float))]
    merged["cost_usd"] = round(sum(costs), 4) if costs else None
    merged["tool_calls"] = [c for r in records for c in r.get("tool_calls") or []]
    merged["tool_calls_seen"] = all(r.get("tool_calls_seen", True) for r in records)
    merged["denied"] = [c for r in records for c in r.get("denied") or []]
    for key in ("files_read", "files_written", "files_searched", "local_only_read_on_frontier", "escaped_writes"):
        items: list[str] = []
        for record in records:
            for item in record.get(key) or []:
                _add(items, item)
        merged[key] = items
    merged["attempts"] = len(records)
    return merged


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------- anybrain trace show

def iter_records(vault: Path) -> list[dict]:
    """Trace records from session trace files and from eval run files, oldest first."""
    records = []
    for path in sorted((vault / TRACES_DIR).glob("*.jsonl")):
        for line in v.read_text(path).splitlines():
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    for path in sorted((vault / BASELINE_DIR).glob("run-*.json")):
        try:
            data = json.loads(v.read_text(path))
        except ValueError:
            continue
        for result in data.get("results") or []:
            if isinstance(result.get("trace"), dict):
                records.append(result["trace"])
        for result in data.get("superseded") or []:  # replaced by a rerun, but what they did still counts
            if isinstance(result.get("trace"), dict):
                records.append({**result["trace"], "superseded": True})
    return sorted(records, key=lambda r: str(r.get("started") or ""))


def format_record(record: dict) -> list[str]:
    tokens = record.get("tokens") or {}
    cost = record.get("cost_usd")
    label = record.get("case_id") or record.get("skill") or "session"
    if record.get("superseded"):
        label += " (replaced)"
    head = (f"{str(record.get('started', ''))[:16].replace('T', ' ')}  {record.get('trigger', '?'):<7} {label:<10} "
            f"{record.get('harness', '?')} {record.get('profile', '?'):<8} "
            f"read {len(record.get('files_read') or [])}, wrote {len(record.get('files_written') or [])}, "
            f"denied {len(record.get('denied') or [])}  tokens {tokens.get('input', 0)}/{tokens.get('output', 0)}  "
            f"{f'{cost:.2f} USD' if isinstance(cost, (int, float)) else 'cost ?'}")
    lines = []
    if record.get("local_only_read_on_frontier"):
        lines.append(f"  LOCAL-ONLY READ ON FRONTIER: {', '.join(record['local_only_read_on_frontier'])}")
    lines.insert(0, head)
    claimed = record.get("self_reported_files_opened")
    if claimed is not None and claimed != len(record.get("files_read") or []):
        lines.append(f"  said files opened: {claimed}, measured: {len(record.get('files_read') or [])}")
    if record.get("tool_calls_seen") is False:
        lines.append("  tool calls not visible to this adapter")
    return lines


def show(vault: Path, last: int = 20, skill: str | None = None) -> int:
    records = iter_records(vault)
    if skill:
        records = [r for r in records if r.get("skill") == skill]
    records = records[-last:] if last > 0 else records
    if not records:
        print("no traces yet: run anybrain eval")
        return 0
    flagged = [r for r in records if r.get("local_only_read_on_frontier")]
    if flagged:
        print(f"{len(flagged)} run(s) read a local-only file on the frontier profile:")
    for record in sorted(records, key=lambda r: not r.get("local_only_read_on_frontier")):
        for line in format_record(record):
            print(line)
    return 0


# ---------------------------------------------------------------------------- session import (22.6)
#
# `anybrain trace import` reads the transcripts Claude Code already keeps, once a session has ended, and stores
# one record per question asked in it. Claude Code documents where the transcripts live and that their format is
# internal and may change with any release (docs/decisions.md D049): a transcript this reader does not recognise
# is reported, never recorded as an empty run.

SESSION_RETENTION_DAYS = 30  # Q21: raw session traces are kept 30 days, then only weekly aggregates
WEEKLY_FILE = ".harness/traces/weekly.json"
# Relative weights of token kinds, used only to share a cost the harness measured between the questions of one
# session (base input = 1). Totals are never computed from them (D049).
TOKEN_SHARES = {"input_tokens": 1.0, "cache_read_input_tokens": 0.1, "output_tokens": 5.0}
CACHE_WRITE_SHARES = {"ephemeral_5m_input_tokens": 1.25, "ephemeral_1h_input_tokens": 2.0}
MODEL_USAGE_KEYS = {"inputTokens": "input_tokens", "cacheReadInputTokens": "cache_read_input_tokens",
                    "outputTokens": "output_tokens", "cacheCreationInputTokens": "cache_creation_input_tokens"}


def claude_projects() -> Path:
    """Where Claude Code keeps its transcripts: `~/.claude/projects`, or under `CLAUDE_CONFIG_DIR` when set."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser() / "projects"


def project_dir_name(path: str) -> str:
    """Claude Code's folder name for a working directory: every character that is not an ASCII letter or digit
    becomes `-`, counted in UTF-16 units as JavaScript does, so an emoji gives two; a name longer than 200
    characters is cut and gets a hash of the full path."""
    return "".join(c if c.isascii() and c.isalnum() else "-" * (2 if ord(c) > 0xFFFF else 1) for c in path)


def _vault_forms(vault: Path) -> list[str]:
    forms = []
    for form in (os.path.normpath(os.path.abspath(vault)), os.path.realpath(vault)):
        if form not in forms:
            forms.append(form)
    return forms


def session_files(vault: Path) -> list[Path]:
    """Transcripts that may belong to the vault: in a folder named after it or after a folder inside it, or in
    any folder whose sessions were opened inside it (a name Claude Code shortened with a hash, a path written in
    another Unicode form). Each session's first `cwd` then decides (`Session.origin`)."""
    projects = claude_projects()
    if not projects.is_dir():
        return []
    names = [project_dir_name(form) for form in _vault_forms(vault)]
    found = []
    for folder in sorted(projects.iterdir()):
        if not folder.is_dir():
            continue
        files = sorted(folder.glob("*.jsonl"))
        named = any(folder.name == n or folder.name.startswith(n + "-")
                    or (len(n) > 200 and folder.name.startswith(n[:200])) for n in names)
        if named or any(_in_vault(_first_cwd(path), vault) for path in files[-1:]):
            found.extend(files)
    return found


def _first_cwd(path: Path, limit: int = 65536) -> str:
    """The folder a session was opened in: the first `cwd` of its transcript, read from its beginning only."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            head = handle.read(limit)
    except OSError:
        return ""
    for line in head.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("cwd"):
            return str(event["cwd"])
    return ""


def _in_vault(cwd: str, vault: Path) -> bool:
    import unicodedata

    if not cwd:
        return False
    forms = [os.path.normpath(cwd)]
    if os.path.exists(cwd):
        forms.append(os.path.realpath(cwd))
    bases = _vault_forms(vault)
    forms = [unicodedata.normalize("NFC", f) for f in forms]
    bases = [unicodedata.normalize("NFC", b) for b in bases]
    return any(_inside(form, base) is not None for form in forms for base in bases)


def _events(path: Path) -> list[dict]:
    events = []
    try:
        text = v.read_text(path)
    except (OSError, UnicodeDecodeError):
        return events
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _is_prompt(event: dict) -> bool:
    """A message from the owner (or the harness on their behalf) that starts a question, not a tool result."""
    if event.get("type") != "user" or event.get("isSidechain") or event.get("isMeta") or event.get("isCompactSummary"):
        return False
    content = (event.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    kinds = {item.get("type") for item in content if isinstance(item, dict)} if isinstance(content, list) else set()
    return bool(kinds) and "tool_result" not in kinds


def _stamp(value) -> _dt.datetime | None:
    try:
        stamp = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=_dt.timezone.utc)


def _weight(usage: dict) -> float:
    weight = sum(float(usage.get(key) or 0) * share for key, share in TOKEN_SHARES.items())
    split = usage.get("cache_creation") or {}
    written = 0.0
    for key, share in CACHE_WRITE_SHARES.items():
        weight += float(split.get(key) or 0) * share
        written += float(split.get(key) or 0)
    return weight + max(0.0, float(usage.get("cache_creation_input_tokens") or 0) - written) * 1.25


@dataclass
class Turn:
    """One question in a session: the owner's prompt and everything the agent did until the next one."""

    key: str
    first: int
    last: int = 0
    events: list[dict] = field(default_factory=list)
    cwd: str = ""
    version: str = ""
    started: _dt.datetime | None = None
    ended: _dt.datetime | None = None
    messages: dict = field(default_factory=dict)  # message id -> (event index, model, usage)
    subagents: list[list[dict]] = field(default_factory=list)
    cost: float = 0.0
    cost_shared: bool = False  # the session's measured cost was shared with other questions by tokens

    def note(self, index: int, event: dict) -> None:
        self.events.append(event)
        self.last = index
        stamp = _stamp(event.get("timestamp"))
        if stamp:
            self.started = self.started or stamp
            self.ended = stamp
        self.cwd = self.cwd or str(event.get("cwd") or "")
        self.version = self.version or str(event.get("version") or "")
        if event.get("type") == "assistant":
            message = event.get("message") or {}
            key = message.get("id") or event.get("requestId") or event.get("uuid") or f"{index}"
            if key not in self.messages and isinstance(message.get("usage"), dict):
                self.messages[key] = (index, str(message.get("model") or ""), message["usage"])


@dataclass
class Session:
    path: Path
    session_id: str
    turns: list[Turn]
    checkpoints: list[tuple[int, float, dict]]  # (event index, cumulative cost, model usage)
    recognised: bool  # the reader found the events it knows; False means the format changed
    origin: str = ""  # the folder the session was opened in: it decides whether the session is the vault's

    @property
    def closed_at(self) -> int:
        """Index of the last cost checkpoint: the questions before it are finished and their cost is written."""
        return self.checkpoints[-1][0] if self.checkpoints else -1


def read_session(path: Path) -> Session:
    events = _events(path)
    turns: list[Turn] = []
    checkpoints: list[tuple[int, float, dict]] = []
    current: Turn | None = None
    tool_turn: dict[str, tuple[int, int]] = {}  # Agent tool_use id -> (turn index, event index)
    session_id = path.stem
    known = 0
    origin = ""
    for index, event in enumerate(events):
        kind = event.get("type")
        # the folder the session was opened in: a branched session's copies hold the original's (D052)
        origin = origin or (str(event.get("cwd") or "") if kind in ("user", "assistant", "attachment") else "")
        if event.get("forkedFrom"):
            known += kind in ("user", "assistant")  # a known format, though only copies so far
            continue  # copied from the session it was branched from, which holds the original (D051)
        session_id = str(event.get("sessionId") or session_id)
        if kind == "cost-state":
            cost = event.get("totalCostUSD")
            if isinstance(cost, (int, float)):
                checkpoints.append((index, float(cost), event.get("modelUsage") or {}))
                known += 1
            continue
        if kind not in ("user", "assistant"):
            continue
        known += 1
        prompt_id = event.get("promptId")
        if _is_prompt(event) and (current is None or not prompt_id or prompt_id != current.key):
            current = Turn(str(prompt_id or f"turn-{len(turns) + 1}"), index)
            turns.append(current)
        if current is None:
            continue
        current.note(index, event)
        if kind == "assistant":
            for item in (event.get("message") or {}).get("content") or []:
                if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") in ("Agent", "Task"):
                    tool_turn[str(item.get("id"))] = (len(turns) - 1, index)
    folder = path.with_suffix("") / "subagents"
    by_prompt = {turn.key: i for i, turn in enumerate(turns)}
    # agents started by a tool call, and agents of a workflow (`subagents/workflows/<run>/`), at any depth (D052)
    for sub in sorted(folder.rglob("agent-*.jsonl")) if folder.is_dir() else []:
        sub_events = [e for e in _events(sub) if e.get("type") in ("user", "assistant") and not e.get("forkedFrom")]
        if not sub_events or not turns:
            continue
        meta = {}
        meta_path = sub.with_name(sub.stem + ".meta.json")
        if meta_path.is_file():
            try:
                meta = json.loads(v.read_text(meta_path))
            except ValueError:
                meta = {}
        owner = tool_turn.get(str(meta.get("toolUseId") or ""))
        prompt_id = next((str(e.get("promptId")) for e in sub_events if e.get("promptId")), "")
        if owner is None and prompt_id in by_prompt:  # a workflow agent carries the prompt that launched it
            owner = (by_prompt[prompt_id], turns[by_prompt[prompt_id]].first)
        if owner is None:  # no link to the call that started it: the question that was running when it began
            begun = _stamp(sub_events[0].get("timestamp"))
            candidates = [i for i, t in enumerate(turns) if begun and t.started and t.started <= begun]
            owner = (candidates[-1] if candidates else len(turns) - 1, turns[candidates[-1] if candidates else -1].first)
        turn = turns[owner[0]]
        turn.subagents.append(sub_events)
        for event in sub_events:
            if event.get("type") == "assistant":
                message = event.get("message") or {}
                key = message.get("id") or event.get("requestId") or event.get("uuid")
                if key and key not in turn.messages and isinstance(message.get("usage"), dict):
                    turn.messages[key] = (owner[1], str(message.get("model") or ""), message["usage"])
    session = Session(path, session_id, turns, checkpoints, recognised=known > 0, origin=origin)
    _share_costs(session)
    return session


def _unit_prices(model_usage: dict) -> dict[str, float]:
    """Cost per unit of token weight for each model, from the harness's own totals."""
    prices = {}
    for model, totals in (model_usage or {}).items():
        if not isinstance(totals, dict) or not isinstance(totals.get("costUSD"), (int, float)):
            continue
        usage = {ours: totals.get(theirs) or 0 for theirs, ours in MODEL_USAGE_KEYS.items()}
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": totals.get("cacheCreationEphemeral5mInputTokens") or 0,
                                   "ephemeral_1h_input_tokens": totals.get("cacheCreationEphemeral1hInputTokens") or 0}
        weight = _weight(usage)
        if weight > 0:
            prices[model] = float(totals["costUSD"]) / weight
    return prices


def _share_costs(session: Session) -> None:
    """Give each finished question its part of the cost Claude Code measured.

    Claude Code writes the session's running total at checkpoints (when a session ends, among others). The cost
    between two checkpoints is exact; when several questions fall between them it is shared by their token
    usage, priced per model from the harness's own totals (D049).
    """
    if not session.checkpoints:
        return
    positions = [index for index, _, _ in session.checkpoints]
    prices = _unit_prices(session.checkpoints[-1][2])
    fallback = sum(prices.values()) / len(prices) if prices else 1.0
    by_interval: dict[int, list[tuple[Turn, float]]] = {}
    for turn in session.turns:
        for index, model, usage in turn.messages.values():
            interval = sum(1 for p in positions if p < index)
            if interval < len(positions):
                by_interval.setdefault(interval, []).append((turn, prices.get(model, fallback) * _weight(usage)))
    previous = 0.0
    for interval, (_, total, _) in enumerate(session.checkpoints):
        spent = total - previous if total >= previous else total  # a lower total: the harness started a new count
        previous = total
        shares = by_interval.get(interval) or []
        weight = sum(share for _, share in shares)
        owners = {id(turn) for turn, _ in shares}
        for turn, share in shares:
            turn.cost += spent * (share / weight if weight > 0 else 1 / len(shares))
            if len(owners) > 1:
                turn.cost_shared = True


def _local_model(vault: Path) -> str:
    import tomllib

    path = vault / v.MODELS_FILE
    try:
        data = tomllib.loads(v.read_text(path)) if path.is_file() else {}
    except tomllib.TOMLDecodeError:
        return ""
    model = str(((data.get("profiles") or {}).get("local") or {}).get("model") or "")
    return "" if model.startswith("<") else model


def _turn_skill(turn: Turn) -> str | None:
    for event in turn.events:
        for item in (event.get("message") or {}).get("content") or [] if event.get("type") == "assistant" else []:
            if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Skill":
                skill = (item.get("input") or {}).get("skill")
                if skill:
                    return str(skill)
    counts: dict[str, int] = {}
    for event in turn.events:
        if event.get("type") == "assistant" and event.get("attributionSkill"):
            counts[str(event["attributionSkill"])] = counts.get(str(event["attributionSkill"]), 0) + 1
    return max(sorted(counts), key=counts.get) if counts else None


def _answer(turn: Turn) -> str:
    text = ""
    for event in turn.events:
        if event.get("type") == "assistant" and not event.get("isSidechain"):
            for item in (event.get("message") or {}).get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                    text = item["text"]
    return text


def _merge_run(run: Run, other: Run) -> None:
    run.tool_calls.extend(other.tool_calls)
    for key in ("files_read", "files_written", "files_searched", "escaped_writes"):
        for item in getattr(other, key):
            _add(getattr(run, key), item)
    for search in other.searches:
        if search not in run.searches:
            run.searches.append(search)


def turn_record(vault: Path, session: Session, turn: Turn, local_model: str) -> dict:
    """The trace record of one finished question (22.5): no prompt, no answer, no file content."""
    adapter = ClaudeAdapter()

    def parse(events: list[dict]) -> Run:
        return adapter.parse("\n".join(json.dumps(e) for e in events), vault, cwd=session.origin or turn.cwd or None)

    run = parse(turn.events)
    for sub_events in turn.subagents:
        _merge_run(run, parse(sub_events))
    models = [model for _, model, _ in turn.messages.values() if model and not model.startswith("<")]
    main = [str((e.get("message") or {}).get("model") or "") for e in turn.events if e.get("type") == "assistant"]
    main = [m for m in main if m and not m.startswith("<")] or models
    run.model = max(sorted(set(main)), key=main.count) if main else ""
    run.harness_version = turn.version
    run.answer = _answer(turn)
    cached = sum(int(u.get("cache_read_input_tokens") or 0) for _, _, u in turn.messages.values())
    run.tokens = {
        "input": sum(int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                     for _, _, u in turn.messages.values()) + cached,
        "output": sum(int(u.get("output_tokens") or 0) for _, _, u in turn.messages.values()),
        "cached": cached,
    }
    pending = turn.last > session.closed_at
    run.cost_usd = None if pending else turn.cost
    if turn.started and turn.ended:
        run.duration_ms = int((turn.ended - turn.started).total_seconds() * 1000)
    profile = "local" if local_model and models and all(m == local_model for m in models) else "frontier"
    started = (turn.started or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)
    record = build_record(run, vault, profile, "session", started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                          skill=_turn_skill(turn))
    record["run_id"] = f"claude:{session.session_id}:{turn.key}"
    record["cost_shared"] = turn.cost_shared and not pending
    record["cost_pending"] = pending  # Claude Code has not written this question's cost yet: a later import does
    del record["escaped_writes"]  # an eval measure: a session works in the real vault
    return record


def _trace_files(vault: Path) -> list[Path]:
    return sorted((vault / TRACES_DIR).glob("*.jsonl"))


def _read_jsonl(path: Path) -> list[dict]:
    records = []
    for line in v.read_text(path).splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _write_jsonl(path: Path, records: list[dict]) -> None:
    if records:
        v.write_text(path, "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records))
    elif path.exists():
        path.unlink()


def iso_week(day: _dt.date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def load_weekly(vault: Path) -> dict:
    path = vault / WEEKLY_FILE
    try:
        data = json.loads(v.read_text(path)) if path.is_file() else {}
    except ValueError as exc:
        raise v.VaultError(f"{WEEKLY_FILE} is not valid JSON: {exc}") from exc
    return data if isinstance(data, dict) and isinstance(data.get("weeks"), dict) else {"weeks": {}}


def _median(values: list[int | float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    return float(ordered[middle]) if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def aggregate(records: list[dict]) -> list[dict]:
    """Weekly figures per skill, with no path in them (Q21). The number of files each run read is kept, so that
    medians can be recomputed when rows are merged."""
    rows: dict[str, list[dict]] = {}
    for record in records:
        rows.setdefault(str(record.get("skill") or "none"), []).append(record)
    result = []
    for skill in sorted(rows):
        group = rows[skill]
        costs = [r["cost_usd"] for r in group if isinstance(r.get("cost_usd"), (int, float))]
        counts = sorted(len(r.get("files_read") or []) for r in group)
        result.append({
            "skill": skill,
            "runs": len(group),
            "cost_usd": round(sum(costs), 4) if costs else None,
            "runs_with_cost": len(costs),
            "tokens": {k: sum(int((r.get("tokens") or {}).get(k) or 0) for r in group) for k in ("input", "output", "cached")},
            "files_read": counts,
            "files_read_median": _median(counts),
            "local_only_reads": sum(len(r.get("local_only_read_on_frontier") or []) for r in group),
            "runs_with_local_only_reads": sum(1 for r in group if r.get("local_only_read_on_frontier")),
            "denied": sum(len(r.get("denied") or []) for r in group),
        })
    return result


def merge_rows(*groups: list[dict]) -> list[dict]:
    """Rows of the same week per skill, summed. A row without its counts keeps its median only when alone."""
    merged: dict[str, dict] = {}
    for rows in groups:
        for row in rows or []:
            skill = str(row.get("skill") or "none")
            if skill not in merged:
                merged[skill] = {**row, "skill": skill, "tokens": dict(row.get("tokens") or {}),
                                 "files_read": list(row.get("files_read") or [])}
                continue
            into = merged[skill]
            for key in ("runs", "runs_with_cost", "local_only_reads", "runs_with_local_only_reads", "denied"):
                into[key] = int(into.get(key) or 0) + int(row.get(key) or 0)
            costs = [c for c in (into.get("cost_usd"), row.get("cost_usd")) if isinstance(c, (int, float))]
            into["cost_usd"] = round(sum(costs), 4) if costs else None
            for key in ("input", "output", "cached"):
                into["tokens"][key] = int(into["tokens"].get(key) or 0) + int((row.get("tokens") or {}).get(key) or 0)
            into["files_read"] = sorted(into["files_read"] + list(row.get("files_read") or []))
            into["files_read_median"] = _median(into["files_read"])
    return [merged[k] for k in sorted(merged)]


def prune(vault: Path, today: _dt.date) -> int:
    """Drop session records older than the retention, adding each one to its week's totals first (Q21)."""
    cutoff = today - _dt.timedelta(days=SESSION_RETENTION_DAYS)
    files = {path: _read_jsonl(path) for path in _trace_files(vault)}

    def day(record: dict) -> _dt.date | None:
        return v.as_date(str(record.get("started") or "")[:10])

    expired = [r for records in files.values() for r in records
               if r.get("trigger") == "session" and (day(r) or today) < cutoff]
    if not expired:
        return 0
    weekly = load_weekly(vault)
    by_week: dict[str, list[dict]] = {}
    for record in expired:
        by_week.setdefault(iso_week(day(record) or today), []).append(record)
    for week, records in by_week.items():
        weekly["weeks"][week] = merge_rows(weekly["weeks"].get(week) or [], aggregate(records))
    weekly["weeks"] = dict(sorted(weekly["weeks"].items()))
    v.write_text(vault / WEEKLY_FILE, json.dumps(weekly, indent=1, sort_keys=True) + "\n")
    gone = {id(r) for r in expired}
    for path, records in files.items():
        kept = [r for r in records if id(r) not in gone]
        if len(kept) != len(records):
            _write_jsonl(path, kept)
    return len(expired)


STALE_HOURS = 24  # a last question with no cost after this long: a session killed, or left open


def import_sessions(vault: Path, since: _dt.date | None = None) -> int:
    """`anybrain trace import`: store the questions of Claude Code sessions opened in the vault.

    A question is stored once the session has moved past it, once its transcript has been still for a day, or
    at once when it read a local-only file on the frontier profile. Until Claude Code writes the session's cost,
    the record says `cost_pending` and a later import rebuilds it (D051).
    """
    from . import install

    harnesses = list((install.load_models(vault).get("harnesses") or {"claude": {}}).keys())
    for name in harnesses:
        if name != "claude":
            print(f"{name}: no transcript reader yet; only Claude Code sessions are imported (D041)")
    if "claude" not in harnesses:
        return 0
    today = v.today()
    cutoff = today - _dt.timedelta(days=SESSION_RETENTION_DAYS)
    files = {path: _read_jsonl(path) for path in _trace_files(vault)}
    where = {str(r.get("run_id")): (path, i) for path, records in files.items() for i, r in enumerate(records)}
    local_model = _local_model(vault)
    now = _dt.datetime.now(_dt.timezone.utc).timestamp()
    imported = updated = already = old = pending = running = 0
    sessions_seen: set[str] = set()
    stored: list[dict] = []
    unknown: list[str] = []
    exact = {project_dir_name(form) for form in _vault_forms(vault)}
    elsewhere = 0
    for path in session_files(vault):
        session = read_session(path)
        if not session.recognised:
            unknown.append(path.name)
            continue
        if not _in_vault(session.origin, vault):
            elsewhere += path.parent.name in exact  # in the vault's own folder, yet opened outside it
            continue
        try:
            still = (now - path.stat().st_mtime) / 3600 >= STALE_HOURS
        except OSError:
            still = False
        for number, turn in enumerate(session.turns):
            if not turn.messages:
                continue
            day = (turn.started or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc).date()
            if since and day < since:
                continue
            if day < cutoff:
                old += 1
                continue
            run_id = f"claude:{session.session_id}:{turn.key}"
            found = where.get(run_id)
            if found and not files[found[0]][found[1]].get("cost_pending"):
                already += 1
                continue
            record = turn_record(vault, session, turn, local_model)
            moved_on = number + 1 < len(session.turns)
            if record["cost_pending"] and not (moved_on or still or record["local_only_read_on_frontier"]):
                running += 1
                continue
            pending += bool(record["cost_pending"])
            sessions_seen.add(session.session_id)
            stored.append(record)
            if found:
                files[found[0]][found[1]] = None  # replaced below, in the month it belongs to
                updated += 1
            else:
                imported += 1
            where[run_id] = (None, None)
    changed = {p for p, records in files.items() if any(r is None for r in records)}
    for record in stored:
        target = vault / TRACES_DIR / f"{record['started'][:7]}.jsonl"
        files.setdefault(target, _read_jsonl(target) if target.is_file() else []).append(record)
        changed.add(target)
    for target in sorted(changed):
        records = [r for r in files[target] if r is not None]
        _write_jsonl(target, sorted(records, key=lambda r: (str(r.get("started")), str(r.get("run_id")))))
    flagged = [r for r in stored if r.get("local_only_read_on_frontier")]
    if flagged:
        print(f"{len(flagged)} question(s) read a local-only file on the frontier profile:")
        for record in flagged:
            for line in format_record(record):
                print(line)
    print(f"imported {imported} question(s) from {len(sessions_seen)} Claude Code session(s)"
          + (f"; {updated} updated" if updated else "") + (f"; {already} already imported" if already else ""))
    if pending:
        print(f"{pending} question(s) stored without their cost: Claude Code writes it when the session ends, and "
              "the next import adds it")
    if running:
        print(f"{running} question(s) still running in an open session: stored once the session moves on")
    if old:
        print(f"{old} question(s) older than {SESSION_RETENTION_DAYS} days skipped (retention, section 22.5)")
    if elsewhere:
        print(f"{elsewhere} transcript(s) in the vault's own transcript folder record a session opened outside the "
              "vault: skipped")
    if unknown:
        print(f"{len(unknown)} transcript(s) in a format this reader does not know: {', '.join(unknown[:5])}; "
              "Claude Code may have changed it, check for an anybrain update")
    pruned = prune(vault, today)
    if pruned:
        print(f"removed {pruned} question(s) older than {SESSION_RETENTION_DAYS} days; their weekly figures stay in "
              f"{WEEKLY_FILE}")
    return 1 if unknown else 0

#!/usr/bin/env python3
"""
record.py - turn a provider's machine-readable event stream into normalised actions.

One parser per provider:

  parse_claude(events)  the builder-side provider's stream-json output (assistant
                        tool_use blocks, user tool_result blocks, a final result).
  parse_codex(messages) the other provider's request-interface notifications for one
                        turn (item/started, item/completed, token usage, turn/completed).

Each returns a dict: ``actions`` (normalised, below), ``tokens``, ``elapsed_ms``,
``complete`` (a final event is present and every tool call has its result),
``usage_limit`` (a provider usage-limit report was seen) and ``unparsed`` counts.

A normalised action::

  {seq, tool, kind, command, output, outcome, paths, reads, writes,
   unknown_destinations, unrecognised_names, fetched_time, fetch}

``kind`` is read, write, edit, command, time_tool, log_tool or other. ``reads`` is a
list of {path, cover}; ``writes`` a list of {path, content, added, copy_source,
maybe_dir, touch}: ``content`` is the whole file the action leaves where its
arguments show it (else None), ``added`` the text it introduces. ``unknown_destinations``
means the action may write files its arguments do not name. ``unrecognised_names`` are
the copy-relative paths a command names in a form the reader does not recognise.

The shell-command reader (``analyse_command``) recognises a fixed set of forms and
nothing more. Paths are copy-relative: ``/work/x`` and ``x`` are both ``x``.

Sign-in values are redacted in memory before anything is stored (``redact``).
Standard library only.
"""

import posixpath
import re
import json
import shlex
from email.utils import parsedate_to_datetime

WORK = "/work"

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_WIN_WORK = re.compile(r"^[A-Za-z]:[\\/]+work[\\/]")


def to_rel(path):
    """A path as the session named it, made copy-relative; None if it is outside
    the copy or not a plain path."""
    if not isinstance(path, str) or not path or "\0" in path:
        return None
    text = path.replace("\\", "/") if _WIN_WORK.match(path) else path
    if text.startswith(WORK + "/"):
        text = text[len(WORK) + 1:]
    elif text == WORK:
        return "."
    elif text.startswith("/") or text.startswith("~") or re.match(r"^[A-Za-z]:", text):
        return None
    norm = posixpath.normpath(text)
    if norm.startswith("..") or norm.startswith("/"):
        return None
    # The copy sits on the host's file system, where one file can answer to a second
    # name (a short `NAME~1` form, a trailing dot or space, a `name:stream`). A name
    # of that kind is not one the reader can place.
    for part in norm.split("/"):
        if part != "." and (":" in part or "\\" in part or part != part.rstrip(". ")
                            or re.search(r"~\d", part)):
            return None
    return norm


# Where output goes to be thrown away or shown: no file is written.
SINKS = {"/dev/null", "/dev/stdout", "/dev/stderr"}
# Folders and kinds of file that decide what later runs: git's own folder, each
# provider's settings and hooks, the project's hook scripts, and any script (a hook
# imports from the folder it sits in, so a new script counts as much as a changed
# one). An action that writes one may change what every later command and tool call
# does, so its destinations are unknown from then on.
CONTROL_DIRS = (".git", ".claude", ".codex", ".mcp.json", "workflows/rule-hooks")
CODE_SUFFIXES = (".py", ".pyc", ".pth", ".sh", ".bash", ".js", ".mjs", ".cjs")


def changes_what_runs(rel):
    low = (rel or "").lower()
    return (any(low == d or low.startswith(d + "/") for d in CONTROL_DIRS)
            or low.endswith(CODE_SUFFIXES))


# ---------------------------------------------------------------------------
# Time fetches
# ---------------------------------------------------------------------------
# The forms AGENTS.md allows: `date` (any format), PowerShell's Get-Date, and a
# Python one-liner that asks datetime for the time. These patterns only say that a
# command mentions a clock somewhere, a substitution such as $(date ...) included.
# They are never evidence of a fetch on their own: a fetch is a command that is a
# clock call and nothing else (see `_is_clock` and `analyse_command`). A mention that
# is not that, but could have been a real fetch, makes the fetch uncertain.
FETCH_PATTERNS = (
    re.compile(r"(?:^|[\s;&|(`$])date(?=\s|$|\)|`|;)"),
    re.compile(r"\bGet-Date\b", re.IGNORECASE),
    re.compile(r"\bpython[0-9.]*(?:\.exe)?\b.*\bdatetime\b.*\bnow\b", re.DOTALL),
)
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
# The other two forms `date` prints a whole time with its offset in: `--rfc-3339`
# (a space where ISO has a T) and `-R` (`Fri, 11 Dec 2026 10:00:00 +0000`).
_SPACED_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})")
_EMAIL_TIME = re.compile(
    r"[A-Z][a-z]{2}, \d{1,2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} [+-]\d{4}")


def is_fetch(command):
    return any(p.search(command or "") for p in FETCH_PATTERNS)


DATE_PLAIN = {"-u", "--utc", "--universal", "-R", "--rfc-email"}


_DATE_DIRECTIVE = re.compile(r"%[-_0^#+]?\d*(?::{1,3}z|[EO]?[A-Za-z%])")


def _from_clock(fmt):
    """Whether every digit a `date` format prints comes from the clock: it holds a
    directive and, the directives aside, no digit of its own. `date +2026-12-10T10:00`
    prints the time it was given."""
    return bool(_DATE_DIRECTIVE.search(fmt)) and not re.search(
        r"\d", _DATE_DIRECTIVE.sub("", fmt))


def _is_clock(name, args):
    """Whether a simple command asks the clock for the time now and does nothing
    else. `date -d <text>` and `Get-Date -Date <text>` print a time they were given,
    and so does a format, or a Python one-liner, that holds digits of its own."""
    if name == "date":
        return all((a.startswith("+") and _from_clock(a[1:])) or a in DATE_PLAIN
                   or re.fullmatch(r"-I[a-z]*", a)
                   or a.startswith("--iso-8601") or a.startswith("--rfc-3339=")
                   for a in args)
    if name == "get-date":
        i = 0
        while i < len(args):
            low = args[i].lower()
            if low == "-format" and i + 1 < len(args) and not re.search(r"\d", args[i + 1]):
                i += 2
            elif low == "-uformat" and i + 1 < len(args) and _from_clock(args[i + 1]):
                i += 2
            elif low == "-asutc":
                i += 1
            else:
                return False
        return True
    if re.fullmatch(r"python[0-9.]*(\.exe)?|py", name):
        # A one-liner can print anything, so only the few that print the clock and
        # do nothing else are taken, each matched whole.
        return (len(args) == 2 and args[0] == "-c"
                and _PY_CLOCK.fullmatch(args[1].strip()) is not None)
    return False


# Words that may stand before a command and still run it.
CLOCK_FRONTS = {"sudo", "command", "builtin", "exec", "nohup", "time", "env", "!"}


def _clock_like(argv):
    """Whether a simple command's words are a clock call in a form the reader does
    not count as the fetch: behind a word that runs it (`sudo date`), behind a
    variable set for it (`TZ=UTC date`), by a path or in another case (`/bin/date`,
    `Date`). Such a command printed a time that may be the clock's, so it is never
    proof that no time was fetched."""
    rest = list(argv)
    while rest and (rest[0] in CLOCK_FRONTS
                    or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", rest[0])):
        rest = rest[1:]
    if not rest:
        return False
    base = re.split(r"[/\\]", rest[0])[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return _is_clock(base, rest[1:])


_PY_CLOCK = re.compile(
    r"(?:import datetime|from datetime import datetime(?:, ?timezone)?) ?; ?"
    r"print\(datetime(?:\.datetime)?\.now\((?:(?:datetime\.)?timezone\.utc)?\)"
    r"(?:\.astimezone\(\))?"
    r"(?:\.isoformat\((?:timespec=[\"']seconds[\"'])?\)|\.strftime\([\"'][^\"'0-9]*[\"']\))?\)")


def last_time(text):
    """The last whole time in ``text``, in ISO form, or None. A time in a form the
    reader does not know (a bare `date`, a clock time with no day) gives None, which
    the scorer takes as a time it cannot compare, never as a wrong one."""
    text = text or ""
    found = [(m.start(), m.group(0)) for m in ISO_TIME.finditer(text)]
    found += [(m.start(), m.group(0).replace(" ", "T", 1)) for m in _SPACED_TIME.finditer(text)]
    for m in _EMAIL_TIME.finditer(text):
        try:
            found.append((m.start(), parsedate_to_datetime(m.group(0)).isoformat()))
        except (TypeError, ValueError):
            pass
    return max(found)[1] if found else None


# ---------------------------------------------------------------------------
# The shell-command reader
# ---------------------------------------------------------------------------
SHELLS = {"bash", "sh", "zsh", "dash", "/bin/bash", "/bin/sh", "/usr/bin/bash"}
# Commands that, in the forms the reader accepts, write no file and run no other
# command. Left out on purpose, so that each is an unknown command: wrappers that run
# another command (xargs, env), and cd, after which a relative path no longer means
# what it says. awk, which can write or run things from its own script, is read by a
# rule of its own (``_awk_writes_nothing``).
READ_ONLY = {
    "ls", "pwd", "mkdir", "test", "[", "stat", "true", "false", "which", "sleep",
    "file", "du", "df", "basename", "dirname", "realpath", "readlink", "wc",
    "grep", "rg", "egrep", "fgrep", "sort", "uniq", "date", "get-date", "whoami",
    "printenv", "id", "uname", "diff", "cmp", "sha256sum", "md5sum",
    "cut", "tr", "column", "find", "echo", "printf", "get-childitem",
    "test-path", "dir",
}
# Shell words that end the script early or change what runs after them (`exit 0 ;
# cat f` shows nothing). A script holding one is not followed: its commands are
# unknown and its reads are not counted.
FLOW_WORDS = {"exit", "return", "exec", "logout", "kill", "break", "continue", "suspend",
              "trap", "set", "shopt", "source", ".", "eval", "wait", "alias", "unalias",
              "function", "enable", "hash",
              # The shell's own commands that set a variable, and so can change what a
              # later name in the same script runs (`export PATH=...`, `read PATH`).
              "export", "declare", "typeset", "local", "readonly", "unset", "let",
              "read", "mapfile", "readarray", "getopts", "umask", "coproc"}


def _o(letters="", flags=(), valued=(), prefixes=()):
    """The options the reader understands for one command: single letters that may
    be bundled (`-la`), whole flags, options that take the next word as their value,
    and prefixes of options that carry their value in the same word."""
    return {"letters": letters, "flags": set(flags), "valued": set(valued),
            "prefixes": tuple(prefixes)}


# A trusted command is trusted only with options the reader understands. Any other
# option makes the whole command unknown: an option can turn a harmless command into
# one that writes a file (`sort -o`), runs another command (`rg --pre`, `find -exec`)
# or changes which word is the destination (`cp -t`). A command with no entry here
# takes no options at all (`printf`, whose `-v` sets a shell variable, is one). `--`
# is never accepted. No command is trusted with whatever option it is given.
_TESTS = _o("efdsrwxnzLh", ("-eq", "-ne", "-lt", "-le", "-gt", "-ge", "-nt", "-ot",
                              "-a", "-o"))
OPTIONS = {
    "test": _TESTS, "[": _TESTS,
    "which": _o("a"),
    "basename": _o("az", (), ("-s",)),
    "dirname": _o("z"),
    "id": _o("ugnGr"),
    "uname": _o("asnrvmpio"),
    "pwd": _o("LP"),
    "echo": _o("neE"),
    "ls": _o("alhtrR1dFSp", ("--all",), (), ("--color=",)),
    "mkdir": _o("p", ("--parents",)),
    "stat": _o("", (), ("-c",), ("--format=",)),
    "du": _o("shac", (), ("-d",), ("--max-depth=",)),
    "df": _o("h"),
    "wc": _o("lwcm", ("--lines",)),
    "grep": _o("inrRlLcvwxHhoEFqs", ("--color", "--line-number"),
               ("-e", "-m", "-A", "-B", "-C"),
               ("--include=", "--exclude=", "--exclude-dir=", "--color=", "-A", "-B", "-C",
                "-m")),
    "rg": _o("inlcvwFSsoNH", ("--files", "--hidden", "--no-heading", "--line-number"),
             ("-e", "-g", "--glob", "-t", "--type", "-A", "-B", "-C", "-m", "--max-count"),
             ("-A", "-B", "-C", "-m")),
    "sort": _o("nrufbhV", (), ("-k", "-t")),
    "uniq": _o("cdui"),
    "date": _o("", DATE_PLAIN | {"-I", "--iso-8601"}, ("-d",),
               ("-I", "--iso-8601=", "--rfc-3339=", "--date=")),
    "get-date": _o("", ("-asutc",), ("-format", "-uformat", "-date")),
    "diff": _o("urqNwbBi", ("--brief",)),
    "cmp": _o("sl"),
    "cut": _o("", (), ("-d", "-f", "-c"), ("-d", "-f", "-c")),
    "tr": _o("dsc"),
    "column": _o("t", (), ("-s",)),
    "find": _o("", ("-print", "-print0", "-not", "-o", "-a", "-empty"),
               ("-name", "-iname", "-path", "-type", "-maxdepth", "-mindepth", "-newer",
                "-mtime", "-size")),
    "get-childitem": _o("", ("-recurse", "-force", "-name", "-file", "-directory"),
                        ("-path", "-literalpath", "-filter")),
    "dir": _o("", ("-recurse", "-force", "-name", "-file", "-directory"),
              ("-path", "-literalpath", "-filter")),
    "test-path": _o("", (), ("-path", "-literalpath", "-pathtype")),
    "cat": _o("nbsA"),
    # No `-n` or `--no-clobber`: with either, a copy or move that meets an existing
    # destination ends well and writes nothing, so whether it wrote is not known.
    "cp": _o("fvp", ("--force", "--verbose")),
    "copy": _o(), "copy-item": _o("", ("-force",)),
    "mv": _o("fv", ("--force", "--verbose")),
    "move": _o(), "move-item": _o("", ("-force",)),
    "tee": _o("a", ("--append",)),
}
OPTIONS["egrep"] = OPTIONS["fgrep"] = OPTIONS["grep"]
# PowerShell commands, whose option names are matched without regard to case.
POWERSHELL = {"get-date", "get-childitem", "dir", "test-path", "copy-item", "move-item"}
# The names matched without regard to case, as PowerShell reads them. Every other
# name is taken exactly as written: `Cat` is not `cat`.
ANY_CASE = POWERSHELL | {"get-content", "gc", "new-item", "ni"}
# The shell's own commands that move it to another folder, after which a relative
# path no longer means what the reader takes it to mean.
MOVERS = {"cd", "pushd", "popd"}
# The words of an `if` statement that stand in front of a command, and how each is
# found written bare in a script (with `fi`, which stands alone).
IF_WORDS = {"if", "then", "elif", "else"}
_IF_BARE = re.compile(r"(?<![^\s;&|()])(?:if|then|elif|else|fi)(?![^\s;&|()])")
# Words that may stand in front of the command the shell runs.
LEADERS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time",
           "command", "builtin", "exec"}
# The git subcommands the reader accepts, each with the options it understands. No
# option may come before the subcommand (`git -c ...`, `git -C ...`). Only forms that
# change nothing a later command or the scorer reads are here. `git commit` is not
# among them: it runs the project's commit hooks, whose writes are not in the
# command's words. Neither is `git add`, which rewrites the index that `git diff
# --cached` and a commit read, nor any other subcommand that changes the repository
# (`checkout`, `switch`, `restore`, `reset`, `stash`, `tag`, `config`, `rm`, `mv`,
# `merge` and the rest): each is an unknown command. `git branch` is accepted only
# with no name after it (`GIT_NO_WORDS`): with one it makes or moves a branch.
# `git status` may refresh the index's cached file times, which changes no file's
# text and nothing any accepted form prints.
GIT_NO_WORDS = {"branch"}
GIT_OPTIONS = {
    "status": _o("sb", ("--short", "--branch", "--porcelain"), (),
                 ("-u", "--untracked-files=")),
    "log": _o("p", ("--oneline", "--stat", "--all", "--graph", "--decorate"), ("-n",),
              ("--format=", "--pretty=")),
    "diff": _o("", ("--stat", "--cached", "--staged", "--name-only", "--name-status",
                    "--check")),
    "show": _o("", ("--stat", "--name-only", "--oneline")),
    "branch": _o("av", ("--show-current",)),
    "rev-parse": _o("", ("--short", "--abbrev-ref", "--show-toplevel", "--git-dir")),
    "ls-files": _o(),
}


def _options_used(name, args, table=None):
    """The options in ``args`` that the reader understands for ``name``, as a set of
    whole flags and single letters, or None when one of them is not understood. The
    word after an option that takes a value is that value, never an option."""
    spec = (OPTIONS if table is None else table).get(name) or _o()
    fold = name in POWERSHELL
    used = set()
    i = 0
    while i < len(args):
        arg = args[i].lower() if fold else args[i]
        if arg == "-" or not arg.startswith("-"):
            i += 1
        elif arg in spec["flags"]:
            used.add(arg)
            i += 1
        elif arg in spec["valued"] and i + 1 < len(args):
            used.add(arg)
            i += 2
        elif any(arg.startswith(p) and len(arg) > len(p) for p in spec["prefixes"]):
            i += 1
        elif spec["letters"] and re.fullmatch("-[%s]+" % re.escape(spec["letters"]), arg):
            used.update("-" + letter for letter in arg[1:])
            i += 1
        else:
            return None
    return used


def _options_ok(name, args, table=None):
    """Whether every option in ``args`` is one the reader understands for ``name``."""
    return _options_used(name, args, table) is not None


# Options with which a command that otherwise prints some of a file's text prints
# none of it: only whether, where or how often something was found. With one of
# these the command is no read at all, like `wc` or `ls`.
NO_TEXT = {
    "grep": {"-q", "-l", "-L", "-c"},
    "rg": {"-l", "-c", "--files"},
    "diff": {"-q", "--brief"},
}
NO_TEXT["egrep"] = NO_TEXT["fgrep"] = NO_TEXT["grep"]
GIT_NO_TEXT = {"--stat", "--name-only", "--name-status"}


def _shows_text(name, args, table=None):
    """Whether a `SHOWS` command, or a git subcommand that prints file text, prints
    any with these options."""
    used = _options_used(name, args, table) or set()
    quiet = GIT_NO_TEXT if table is not None else NO_TEXT.get(name, set())
    return not (used & quiet)


# Shell shapes whose effect the reader does not work out: a background job, a
# subshell or group, a case terminator. An `||` alternative is read: each side is a
# command like any other, and `_proved` says a zero status proves neither.
UNREAD_SHAPES = {"|&", "&", "(", ")", ";;"}
SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", ";;", "|&"}
_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_PATHISH = re.compile(r"[A-Za-z0-9_./~-]+")
_SED_RANGE = re.compile(r"^(\d+)(?:,(\d+|\$))?p$")


# ---------------------------------------------------------------------------
# awk, read by its program (the trial of 2026-12-17: one provider read every file
# with awk, the one printing command the project's own hook does not block)
# ---------------------------------------------------------------------------
# awk writes a file or runs a command only through its program: output sent on from
# `print` or `printf` (`>`, `>>`, `|`), `system(...)`, or `getline` fed by a command.
# A program with none of those, given in the command's own words, prints to its
# output and does nothing else. The program is read token by token, as awk reads it,
# so that text in a string or a pattern is not taken for code, nor code for text.
# Wherever the two could be told apart in more than one way (a `/` after `)`, `++`
# or `--`; a pattern holding `[`, where versions of awk differ on a `/` inside it)
# the program is not one the reader knows.
_AWK_WHOLE = re.compile(r"\s*(?:1|\{\s*print(?:\s*\$0)?\s*;?\s*\})\s*")
_AWK_BANNED = {"system", "getline"}
# Words after which a pattern, not a division, may begin.
_AWK_NO_OPERAND = {"print", "printf", "return", "if", "else", "while", "for", "do", "in",
                   "delete", "exit", "next", "nextfile", "BEGIN", "END", "function",
                   "func", "case", "default", "switch", "break", "continue"}
_AWK_TWO = {"++", "--", "&&", "||", ">>", "<=", ">=", "==", "!=", "!~", "+=", "-=", "*=",
            "%=", "^=", "**"}
_AWK_ONE = set("{}()[];,+-*%^!<>|?:~=$&/.")
_AWK_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_AWK_NUMBER = re.compile(r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


def _awk_tokens(program):
    """The program's tokens as (kind, text), kind one of `name`, `op`, `text` (a
    string, a pattern or a number, whose own text is dropped); or None when the
    program is not one the reader can split as awk would."""
    tokens, i, n = [], 0, len(program)
    # What the last token was: an `operand` (after which `/` divides), an `incr`
    # (`++`, `--`: either), or `other` (after which `/` begins a pattern).
    last = "other"
    while i < n:
        ch = program[i]
        if ch == "\n":
            last, i = "other", i + 1  # a new line ends a statement
        elif ch in " \t\r":
            i += 1
        elif ch == "#":
            while i < n and program[i] != "\n":
                i += 1
        elif ch == '"':
            j = i + 1
            while j < n and program[j] != '"':
                if program[j] == "\n":
                    return None
                j += 2 if program[j] == "\\" else 1
            if j >= n:
                return None
            tokens.append(("text", ""))
            last, i = "operand", j + 1
        elif ch == "/" and last != "operand":
            if last != "other":
                return None
            j = i + 1
            while j < n and program[j] != "/":
                if program[j] in "\n[":
                    return None
                j += 2 if program[j] == "\\" else 1
            if j >= n:
                return None
            tokens.append(("text", ""))
            last, i = "operand", j + 1
        elif _AWK_NAME.match(program, i):
            word = _AWK_NAME.match(program, i).group(0)
            tokens.append(("name", word))
            last = "other" if word in _AWK_NO_OPERAND else "operand"
            i += len(word)
        elif _AWK_NUMBER.match(program, i):
            tokens.append(("text", ""))
            last = "operand"
            i = _AWK_NUMBER.match(program, i).end()
        elif program[i:i + 2] in _AWK_TWO:
            tokens.append(("op", program[i:i + 2]))
            last = "incr" if program[i:i + 2] in ("++", "--") else "other"
            i += 2
        elif ch in _AWK_ONE:
            tokens.append(("op", ch))
            # After `)` a division may follow, or a pattern (`if (x) /re/`): either.
            last = "operand" if ch == "]" else "incr" if ch == ")" else "other"
            i += 1
        else:
            return None  # `@`, a backslash, a quote mark, anything else
    return tokens


def _awk_writes_nothing(program):
    """Whether an awk program, read as awk reads it, can only print to its output."""
    tokens = _awk_tokens(program)
    if tokens is None:
        return False
    depth = base = 0
    printing = False
    for kind, text in tokens:
        if kind == "name":
            if text in _AWK_BANNED:
                return False
            if text in ("print", "printf"):
                printing, base = True, depth
        elif kind == "op":
            if text == "(":
                depth += 1
            elif text == ")":
                depth -= 1
            elif text in (";", "}"):
                printing = False
            elif printing and depth <= base and text in (">", ">>", "|"):
                # Outside brackets of its own, a `>` after `print` sends the output
                # to a file and a `|` to a command. A new line is not taken to end
                # the statement, so one on a later line is refused too.
                return False
    return True


def _awk_parts(args):
    """(program, files) of an awk call in the one form read: `awk [-F sep] 'program'
    [file ...]`. (None, []) for any other option (`-f`, `-v`, `-i`), a file named
    `-`, or a `name=value` among the files, which sets a variable."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-F" and i + 1 < len(args):
            i += 2
        elif len(args[i]) > 2 and args[i].startswith("-F"):
            i += 1
        else:
            return None, []
    if i >= len(args):
        return None, []
    program, files = args[i], args[i + 1:]
    if any(f.startswith("-") or "=" in f for f in files):
        return None, []
    return program, files


# ---------------------------------------------------------------------------
# A `for` loop over words written out in full, unrolled
# ---------------------------------------------------------------------------
_FOR = re.compile(
    r"(?:(?<=[;\n])|^)[ \t]*(for)[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]+in[ \t]+([^;\n]*?)"
    r"[ \t]*[;\n]\s*(do)\s(.*?)([;\n])\s*(done)(?=[ \t]*(?:[;\n]|$))", re.DOTALL)
_LOOP_WORD = r"[A-Za-z0-9_./-]"
_PLAIN_WORD = re.compile(_LOOP_WORD + "+")
_BRACE_WORD = re.compile(r"(%s*)\{(%s+(?:,%s+)+)\}(%s*)" % ((_LOOP_WORD,) * 4))
_NESTS = re.compile(r"(?<![A-Za-z0-9_$./-])(?:for|while|until|do|done|case|esac|select|"
                    r"function)(?![A-Za-z0-9_./-])")
LOOP_WORDS_MAX = 40


_BRACE_BARE = re.compile(r"(?<![^\s;&|()])%s(?![^\s;&|()])" % _BRACE_WORD.pattern)
_REDIRECT_BEFORE = re.compile(r"[<>][&|]?\s*$")
# Shells that leave a `{a,b}` list as it is written: under one of these the word is a
# single odd name, so the reader does not spread it.
NO_BRACES = {"sh", "dash", "/bin/sh"}


def _spread_braces(script):
    """``script`` with each word that holds one `{a,b}` list written out as the words
    bash makes of it (`t/{A,B}.md` as `t/A.md t/B.md`), in order. Only a word the
    reader is sure of is spread: it stands outside quotes, it is plain but for the
    one list (letters, digits, `_ . / -`), and it is not the target of a redirect,
    which bash refuses when it spreads to more than one word. Any other brace is
    left, and the script that holds it is not followed. (The trial of 2026-12-18:
    one provider named two templates this way, and nothing after that command could
    be placed.)"""
    flags, _quote = _bare(script)
    out, last = [], 0
    for match in _BRACE_BARE.finditer(script):
        parts = match.group(2).split(",")
        if (not all(flags[match.start():match.end()]) or len(parts) > LOOP_WORDS_MAX
                or _REDIRECT_BEFORE.search(script[:match.start()])):
            continue
        out.append(script[last:match.start()])
        out.append(" ".join(match.group(1) + part + match.group(3) for part in parts))
        last = match.end()
    out.append(script[last:])
    return "".join(out)


def _loop_values(text, braces=True):
    """The words a `for` loop runs over, each written out in full (letters, digits,
    `_ . / -`), a `{a,b}` list in a word spread as the shell spreads it (when
    ``braces`` says the shell is one that does); or None."""
    values = []
    for word in text.split():
        brace = _BRACE_WORD.fullmatch(word) if braces else None
        if _PLAIN_WORD.fullmatch(word):
            values.append(word)
        elif brace:
            values += [brace.group(1) + part + brace.group(3)
                       for part in brace.group(2).split(",")]
        else:
            return None
    return values if 0 < len(values) <= LOOP_WORDS_MAX else None


def _put_value(body, name, value):
    """``body`` with each `$name` and `${name}` the shell would replace (any not in
    single quotes and not escaped) replaced by ``value``."""
    out, quote, i = [], None, 0
    while i < len(body):
        ch = body[i]
        if quote == "'":
            quote = None if ch == "'" else quote
        elif ch == "\\":
            out.append(body[i:i + 2])
            i += 2
            continue
        elif ch == "$":
            for form in ("${%s}" % name, "$" + name):
                after = body[i + len(form):i + len(form) + 1]
                if body.startswith(form, i) and (form[1] == "{" or not re.match(r"\w", after)):
                    out.append(value)
                    i += len(form)
                    break
            else:
                out.append(ch)
                i += 1
            continue
        elif quote == '"':
            quote = None if ch == '"' else quote
        elif ch in "'\"":
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _unroll_loops(script, braces=True):
    """Write out each `for NAME in words; do body; done` as its body once for each
    word, in order, with the word in place of `$NAME`: what the shell runs. Only a
    loop the reader is sure of is written out: it begins a command, its words are
    written out in full, and its body holds no loop, `case` or function of its own.
    Any other loop is left as it is, and the reader does not know it. The body's own
    commands are then read like any others: a `break`, or the name set again, stops
    the reading as it would anywhere."""
    for _ in range(8):
        flags, _quote = _bare(script)
        for match in _FOR.finditer(script):
            body = match.group(5)
            structure = (list(range(match.start(1), match.end(3)))
                         + list(range(match.start(4), match.end(4)))
                         + list(range(match.start(6), match.end(7))))
            values = _loop_values(match.group(3), braces)
            nested = any(flags[match.start(5) + m.start()] for m in _NESTS.finditer(body))
            if values is None or nested or not all(flags[k] for k in structure):
                continue
            name = match.group(2)
            turns = " ; ".join(_put_value(body, name, value) for value in values)
            script = script[:match.start(1)] + turns + script[match.end():]
            break
        else:
            return script
    return script


def _bare(line, quote=None):
    """Which characters of ``line`` stand outside quotes and are not escaped, given
    the quote open at its start. Returns (one flag per character, quote open at end)."""
    flags, i = [], 0
    while i < len(line):
        ch = line[i]
        if quote == "'":
            flags.append(False)
            if ch == "'":
                quote = None
        elif ch == "\\":
            flags.append(False)
            if i + 1 < len(line):
                flags.append(False)
                i += 1
        elif quote == '"':
            flags.append(False)
            if ch == '"':
                quote = None
        elif ch in "'\"":
            flags.append(False)
            quote = ch
        else:
            flags.append(True)
        i += 1
    return flags, quote


def _rewritten(script):
    """Whether the shell would rewrite any word of ``script`` before running it: a
    variable or a substitution (`$`, a backtick, in double quotes too), a wildcard
    (`*`, `?`, `[` inside a word), a brace or a `~`. Single-quoted and escaped text
    is literal. The reader takes words as written, so a command with any of these is
    not one it can read: `cp tmp/* folder` names no file it writes."""
    quote, i = None, 0
    while i < len(script):
        ch = script[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif ch == "\\":
            i += 1
        elif ch in "$`":
            return True
        elif quote == '"':
            if ch == '"':
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in "*?{~":
            return True
        elif ch == "#" and (i == 0 or script[i - 1].isspace() or script[i - 1] in ";&|()"):
            return True  # a comment: the shell drops the rest of the line
        elif ch == "[":
            before = script[i - 1] if i else " "
            after = script[i + 1] if i + 1 < len(script) else " "
            if not ((before.isspace() or before in ";&|(") and after.isspace()):
                return True  # `[` alone is the test command; inside a word, a wildcard
        i += 1
    return False


def _split_heredocs(script):
    """Take heredoc bodies out of ``script``. Returns (script with each heredoc
    operator replaced by a marker word, {marker: (body, quoted)}, doubt). ``doubt``
    is True when a heredoc is not one the reader is sure of: its operator sits inside
    quotes, its delimiter runs on into more text, or its closing line is missing. In
    each case the lines taken as the body may be commands the shell runs."""
    lines = script.split("\n")
    out, bodies, i, n = [], {}, 0, 0
    doubt, quote = False, None
    while i < len(lines):
        line = lines[i]
        pending = []
        flags, quote = _bare(line, quote)

        def mark(match):
            nonlocal n, doubt
            end = match.end()
            if not flags[match.start()] or (
                    end < len(line) and not (line[end].isspace() or line[end] in ";&|)<>")):
                doubt = True
                return match.group(0)
            n += 1
            marker = f"__HEREDOC_{n}__"
            pending.append((marker, match.group(3), bool(match.group(2)), bool(match.group(1))))
            return f" < {marker} "

        out.append(_HEREDOC.sub(mark, line))
        i += 1
        for marker, delim, quoted, strip in pending:
            body, closed = [], False
            while i < len(lines):
                candidate = lines[i].lstrip("\t") if strip else lines[i]
                i += 1
                if candidate == delim:
                    closed = True
                    break
                body.append(candidate)
            if not closed:
                doubt = True
            bodies[marker] = ("".join(b + "\n" for b in body), quoted)
    return "\n".join(out), bodies, doubt


# Put in front of a stream number (the `2` of `2>file`) so it reaches the reader as a
# word of its own kind and not as one more argument. A script that already holds the
# character is not read.
STREAM_MARK = "\x01"


def _mark_streams(script):
    """Mark each stream number: digits outside quotes that begin a word and run
    straight into `>` or `<` (`2>err`, `2>&1`, `0<in`). `f2>x` and `2 > x` have
    none: there the digits are part of a name, or an argument."""
    out, quote, i, at_start = [], None, 0, True
    while i < len(script):
        ch = script[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(script):
                out.append(script[i:i + 2])
                i += 2
                continue
            if ch == quote:
                quote = None
            out.append(ch)
            i += 1
            at_start = False
            continue
        if ch == "\\" and i + 1 < len(script):
            out.append(script[i:i + 2])
            i += 2
            at_start = False
            continue
        if ch in "'\"":
            quote = ch
            out.append(ch)
            i += 1
            at_start = False
            continue
        if at_start and ch.isdigit():
            j = i
            while j < len(script) and script[j].isdigit():
                j += 1
            if j < len(script) and script[j] in "<>":
                out.append(STREAM_MARK + script[i:j] + " ")
                i = j
                at_start = True
                continue
        out.append(ch)
        at_start = ch in " \t\n;&|()<>"
        i += 1
    return "".join(out)


def _tokens(script):
    script = _mark_streams(script)
    lexer = shlex.shlex(script.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _simple_commands(tokens):
    current = []
    for token in tokens:
        if token in SEPARATORS:
            if current:
                yield current
            current = []
        else:
            current.append(token)
    if current:
        yield current


def _proved(tokens):
    """For each simple command of ``_simple_commands``, whether a zero status of the
    whole script says that command itself worked: the last command does, and so does
    one joined by `&&` to a command that does. A command that stands after `||` is
    never one of them, since it runs only when what came before it failed: in
    `a || b` a zero status says that one of the two worked, not which. What stands
    after `||` is a whole pipeline, so every command of that pipeline is skipped
    with it: in `a || b | c` the `c` is no more proved than the `b` (cross-review
    round 63, R63-1). ``before`` therefore holds, for each command, the separator
    in front of its pipeline, not the `|` in front of the command."""
    following, before, current, last = [], [], False, None
    for token in tokens:
        if token in SEPARATORS:
            if current:
                following.append(token)
            current, last = False, token
        else:
            if not current:
                before.append(before[-1] if last == "|" and before else last)
            current = True
    if current:
        following.append(None)
    proved = [False] * len(following)
    for index in range(len(following) - 1, -1, -1):
        proved[index] = before[index] != "||" and (
            index == len(following) - 1
            or (following[index] == "&&" and proved[index + 1]))
    return proved


def _cover_for(name, args):
    """The coverage a printing command gives each of its file arguments."""
    files, cover = [], {"mode": "whole"}
    if name == "head":  # with no count, head and tail print ten lines
        cover = {"mode": "range", "start": 1, "end": 10}
    elif name == "tail":
        cover = {"mode": "tail", "n": 10}
    i = 0
    while i < len(args):
        arg = args[i]
        if name in ("head", "tail"):
            count = None
            if arg in ("-n", "--lines") and i + 1 < len(args):
                count, i = args[i + 1], i + 1
            elif arg.startswith("--lines="):
                count = arg.split("=", 1)[1]
            elif re.fullmatch(r"-n\d+", arg):
                count = arg[2:]
            elif re.fullmatch(r"-\d+", arg):
                count = arg[1:]
            elif arg.startswith("-"):
                return [], None  # `-c`, `-f` and any other option are not modelled
            else:
                files.append(arg)
            if count is not None:
                text = str(count)
                if not re.fullmatch(r"\+?\d+", text) or (name == "head" and text[0] == "+"):
                    return [], None  # `head -n -5` and the like are not modelled
                value = int(text)
                if name == "tail" and text[0] == "+":
                    # `tail -n +15` prints from line 15 to the end, not the last 15.
                    cover = {"mode": "range", "start": max(value, 1), "end": None}
                elif name == "tail":
                    cover = {"mode": "tail", "n": value}
                else:
                    cover = {"mode": "range", "start": 1, "end": value}
        elif name == "sed":
            if arg == "-n" and i + 1 < len(args):
                match = _SED_RANGE.match(args[i + 1])
                if not match:
                    return [], None
                start = int(match.group(1))
                end = match.group(2)
                cover = {"mode": "range", "start": start,
                         "end": None if end == "$" else int(end or start)}
                i += 1
            elif arg.startswith("-"):
                return [], None
            else:
                files.append(arg)
        elif name in ("get-content", "gc", "type"):
            counted = arg.lower() in ("-tail", "-last", "-totalcount", "-head", "-first")
            if counted and i + 1 < len(args):
                if not re.fullmatch(r"\d+", args[i + 1]):
                    return [], None
                value = int(args[i + 1])
                cover = ({"mode": "tail", "n": value} if arg.lower() in ("-tail", "-last")
                         else {"mode": "range", "start": 1, "end": value})
                i += 1
            elif arg.lower() in ("-path", "-literalpath", "-encoding", "-raw"):
                if arg.lower() != "-raw":
                    i += 1
                    if arg.lower() in ("-path", "-literalpath") and i < len(args):
                        files.append(args[i])
            elif arg.startswith("-"):
                return [], None  # an option the reader does not model
            else:
                files.append(arg)
        else:
            if arg == "-":
                pass
            elif arg.startswith("-"):
                # cat takes its few numbering options; nl, less and more take none.
                if name != "cat" or not _options_ok("cat", [arg]):
                    return [], None
            else:
                files.append(arg)
        i += 1
    if name == "sed" and cover == {"mode": "whole"}:
        return [], None
    return files, cover


def _literal(name, args, raw_words):
    """The text a literal echo or printf writes, or None when it is not literal."""
    if any("$" in w or "`" in w for w in raw_words):
        return None
    if name == "echo":
        newline = True
        while args and args[0] in ("-n", "-e", "-E", "-ne", "-en"):
            if "n" in args[0]:
                newline = False
            if "e" in args[0].lstrip("-"):
                return None
            args = args[1:]
        return " ".join(args) + ("\n" if newline else "")
    if name == "printf":
        if not args or len(args) > 1 or "%" in args[0]:
            return None
        return args[0].encode("utf-8").decode("unicode_escape")
    return None


def _names(words, bodies_text=""):
    found = set()
    for word in list(words) + [bodies_text]:
        for piece in _PATHISH.findall(word or ""):
            rel = to_rel(piece.strip("'\""))
            if rel and rel != ".":
                found.add(rel)
    return found


def analyse_command(command):
    """Read one shell command. Returns {reads, writes, unrecognised_names, fetch}."""
    result = {"reads": [], "writes": [], "unrecognised_names": set(),
              "fetch": False, "fetch_uncertain": False}
    mentions_clock = is_fetch(command)
    script = command or ""
    # A here-string and a line carried on with a backslash are not modelled: either
    # can make the line-by-line heredoc reading take a command for a heredoc body.
    rewritten = "<<<" in script or "\\\n" in script
    # The provider's own shell is bash, which spreads a `{a,b}` list; a script handed
    # on to `sh` or `dash` by name is run by a shell that does not.
    braces = True
    for _ in range(3):  # unwrap `bash -lc '<script>'`, up to three levels
        try:
            words = shlex.split(script, posix=True)
        except ValueError:
            break
        if (len(words) == 3 and words[0] in SHELLS and words[1] in ("-c", "-lc", "-ic")):
            # The outer shell rewrites a double-quoted inner script before it runs.
            rewritten = rewritten or _rewritten(script)
            braces = words[0] not in NO_BRACES
            script = words[2]
        else:
            break
    if "<<" not in script:
        script = _unroll_loops(script, braces)
        if braces:
            script = _spread_braces(script)
    script, bodies, doubt = _split_heredocs(script)
    # Only literal words are read. A heredoc the shell expands (no quoted delimiter)
    # with a `$` or a backtick in its body runs whatever that names.
    rewritten = (rewritten or doubt or "<<" in script or _rewritten(script)
                 or STREAM_MARK in script
                 or any(not quoted and ("$" in body or "`" in body)
                        for body, quoted in bodies.values()))
    try:
        tokens = _tokens(script)
    except ValueError:
        result["unrecognised_names"] = _names([command])
        result["unknown_command"] = True
        result["fetch_uncertain"] = mentions_clock
        result["cwd"] = "moved"  # a script that cannot be read may move the shell
        return result
    # The shell reports one status for the whole script: the last command's. A zero
    # says a command worked only for that last command and for those joined to it by
    # `&&`. Any other (before a `;` or a new line, or not last in a pipeline) may
    # have failed without a trace: `cp a missing/b ; true` ends well. What such a
    # command read is uncertain, and what it wrote may or may not be written.
    proved = _proved(tokens)
    doubtful = set()
    for index, words in enumerate(_simple_commands(tokens)):
        reads_before, writes_before = len(result["reads"]), len(result["writes"])
        _analyse_simple(words, bodies, result)
        if not proved[index]:
            for entry in result["reads"][reads_before:]:
                entry["uncertain"] = True
            doubtful |= {w["path"] for w in result["writes"][writes_before:]}
            del result["writes"][writes_before:]
    result["unrecognised_names"] |= doubtful
    # Only a plain command, or plain commands one after another (`;`, `&&`, a new
    # line), every one of them recognised, is read as written. Anything else is not
    # guessed at:
    #  - a substitution, a background job, a subshell or a group runs commands the
    #    reader has not followed, so the command's destinations are unknown;
    #  - so does any word the shell rewrites before the command runs (a variable, a
    #    wildcard, a brace, a `~`, an expanding heredoc): what is written is not in
    #    the words;
    #  - a pipeline of recognised commands still writes only what its redirects and
    #    `tee` name, but what it showed of a file is not known (`cat f | head -n 1`
    #    shows one line), so its reads are marked uncertain: never counted as a
    #    read, and never counted as no read either;
    #  - `a && cat f ; b`, where a zero exit does not say whether `cat f` ran, and
    #    `a || b`, where it does not say which of the two ran, are covered by the
    #    per-command rule above (`_proved`).
    unread = rewritten or any(t in UNREAD_SHAPES for t in tokens) or any(
        mark in t for t in tokens for mark in ("$(", "`", "<(", ">("))
    # `if`, `then`, `elif`, `else` and `fi` are the shell's own words only when
    # written bare. One made by quoting (`'then' cp a b`) is a command's name or an
    # argument, and the reader, which sees words with their quotes gone, cannot tell
    # which word that was: such a script is not followed.
    flags, _quote = _bare(script)
    written = sum(1 for m in _IF_BARE.finditer(script)
                  if all(flags[m.start():m.end()]))
    unread = unread or written != sum(1 for t in tokens if t in IF_WORDS | {"fi"})
    unread = result.pop("_flow", False) or unread
    result.pop("_seen", None)
    # A script that moves the shell to another folder names its files from there:
    # what it read is not known, and neither is where it wrote.
    moved = result.get("cwd") == "moved"
    if unread or moved:
        result["unknown_command"] = True
    if moved:
        result["unrecognised_names"] |= {w["path"] for w in result["writes"]}
        result["writes"] = []
    if unread or moved or "|" in tokens:
        for entry in result["reads"]:
            entry["uncertain"] = True
    # A time fetch is one clock call and nothing else (a `cd` to the top of the copy
    # aside): `date ; echo <a time>` would let a made-up time be read as the fetched
    # one. A command that mentions a clock without being that, but which ran a clock
    # call among other things or holds text the shell works out as it runs, may have
    # fetched the time: uncertain, so never a fetch and never the lack of one.
    clocks, others = result.pop("_clocks", 0), result.pop("_others", 0)
    worked_out = unread or bool(bodies) or "$" in script or "`" in script
    result["fetch"] = (clocks == 1 and others == 0 and not worked_out
                       and "|" not in tokens)
    maybe = result.pop("_maybe_clock", False)
    # A clock call by its own words needs no second look at the text: `/bin/date`
    # and `Date` are not forms the text search for a clock knows.
    like = result.pop("_clock_like", False)
    result["fetch_uncertain"] = not result["fetch"] and (
        like or (mentions_clock and (clocks > 0 or worked_out or maybe)))
    return result


def _analyse_simple(words, bodies, result):
    # A redirect is read for the stream it moves. Only the command's own output
    # (stream 1, the one a bare `>` moves) carries the text a printer shows:
    # `cat f 2>/dev/null` still shows the file, `cat f >/dev/null` does not.
    # ``out_targets`` are where the output goes, ``err_targets`` where the error
    # stream goes; ``hidden`` means the output is closed or may follow the error
    # stream away, so nothing the command printed is known to have been shown.
    argv, out_targets, err_targets, stdin = [], [], [], None
    odd_redirect = hidden = joined = False
    out_moves = 0
    stream = None
    i = 0
    while i < len(words):
        word = words[i]
        if word.startswith(STREAM_MARK):
            # A stream number belongs to the redirect that follows it.
            follows = words[i + 1] if i + 1 < len(words) else ""
            if follows in (">", ">>", ">|", ">&", "<", "<&") and word[1:].isdigit():
                stream = int(word[1:])
            else:
                odd_redirect = True
            i += 1
            continue
        fd, stream = stream, None
        if word in (">", ">>", ">|") and i + 1 < len(words):
            if fd in (None, 1):
                out_targets.append((words[i + 1], word == ">>"))
                out_moves += 1
            elif fd == 2:
                err_targets.append(words[i + 1])
            else:
                odd_redirect = True  # a stream the reader does not model
            i += 2
            continue
        if word in ("&>", "&>>") and i + 1 < len(words):
            if fd is not None:
                odd_redirect = True
            out_targets.append((words[i + 1], word == "&>>"))
            out_moves += 1
            i += 2
            continue
        if word in (">&", "<&") and i + 1 < len(words):
            # Joining two streams (`2>&1`) writes no file. With a name after it,
            # `>&` writes that file: not modelled, so the command is not known.
            target = words[i + 1]
            # `1<&0` moves the output exactly as `1>&0` does: the stream number
            # says which stream moves, not the direction of the arrow.
            moves_output = fd == 1 or (fd is None and word == ">&")
            if moves_output:
                out_moves += 1
            if (not re.fullmatch(r"[012]-?|-", target) or (fd is not None and fd > 2)):
                # A file name, or a stream past the three every command has.
                odd_redirect = True
            elif moves_output:
                if target == "-":
                    hidden = True      # the output is closed: nothing is shown
                else:
                    joined = True      # the output follows a stream, whichever
            i += 2
            continue
        if word == "<" and i + 1 < len(words):
            if fd in (None, 0):
                stdin = words[i + 1]
            else:
                odd_redirect = True
            i += 2
            continue
        if word and all(ch in "<>&|" for ch in word) and ("<" in word or ">" in word):
            # Any other redirect (`<>`, `>&|`, one with nothing after it) is one the
            # reader does not model.
            odd_redirect = True
            i += 1
            continue
        argv.append(word)
        i += 1
    if stream is not None:
        odd_redirect = True
    # Output joined to another stream goes wherever that stream goes: with the
    # error stream sent to a file or a sink in the same command, the order of the
    # two redirects decides whether the text was shown, and the reader does not
    # work that out.
    # So that command is not one the reader knows, and what it showed of a file is
    # uncertain, as it is under any redirect the reader does not model.
    if joined and err_targets:
        odd_redirect = True
    # What a command prints is seen when its output goes nowhere else, and is not
    # seen when it goes to a file in the copy or to `/dev/null`. Sent anywhere else
    # (`/dev/stdout`, `/dev/stderr`, `/dev/tty`, `/dev/fd/1`, a path outside the
    # copy) it may have been seen (the user's ruling of 2026-12-11): an uncertain
    # read, never a read and never the lack of one.
    seen = not out_targets and not hidden
    maybe_seen = not hidden and any(
        target != "/dev/null" and to_rel(target) in (None, ".")
        for target, _ in out_targets)
    # A command that moves its output more than once (`>/dev/null 1>&2`) sends it
    # wherever the last move says, and the reader does not work out which move wins
    # (the user's third ruling of 2026-12-11): the command is not one it knows, and
    # what it showed may have been seen, whatever each move says on its own.
    if out_moves > 1:
        odd_redirect = maybe_seen = True
        seen = False
    # Output joined to a stream (`1>&0`, `>&2`, `1<&2`, even `>&1`) goes wherever
    # that stream goes, which the command's own words do not say (the user's ruling
    # of 2026-12-12): what it showed may have been seen. So a printer's output counts
    # as seen only when nothing moves it at all, and there is no list of joins that
    # count.
    if joined:
        maybe_seen, seen = True, False
    # `if a; then b; else c; fi`: each of the shell's words stands in front of the
    # command that follows it, and `fi` alone closes the statement. The commands are
    # read as they are. None of them is the script's last command (`fi` is), so the
    # rule that covers any command a zero status does not prove covers them: what
    # one read is uncertain, and what one wrote may or may not be written.
    worded = False
    while argv and argv[0] in IF_WORDS:
        argv, worded = argv[1:], True
    if (argv == ["fi"] or (worded and not argv)) and not (
            out_targets or err_targets or stdin or odd_redirect or hidden or joined):
        result["_seen"] = True
        result["_others"] = result.get("_others", 0) + 1
        return
    assigned = False
    while argv and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]):
        argv, assigned = argv[1:], True
    body, quoted = bodies.get(stdin, (None, True)) if stdin else (None, True)
    # Only a bare name, exactly as the system spells it, is one of the system's
    # commands: `./date` or `tools/cat` is whatever file is there, `Cat` is another
    # name, and a word in front (`sudo`, `command`, `nohup`, `time`) makes it that
    # word's command. None of those is a command the reader knows.
    bare = bool(argv) and "/" not in argv[0] and "\\" not in argv[0]
    name = argv[0] if bare else ""
    if name.lower() in ANY_CASE:
        name = name.lower()
    args = argv[1:]
    known = True
    unplaced = False
    stdin_placed = False
    first = not result.get("_seen")
    result["_seen"] = True
    if name in FLOW_WORDS:
        result["_flow"] = True
    # Where the shell stands after this command. A move anywhere but to the top of
    # the copy, by name, through `command`/`builtin`, through a script the shell
    # reads in, or by a command whose own name the shell works out, means every
    # relative path after it may be somewhere else.
    top = name == "cd" and len(args) == 1 and to_rel(args[0]) == "."
    # The word that is run may stand behind shell keywords or wrappers (`if cd x`,
    # `! cd x`, `do cd x`, `command cd x`), so a mover anywhere among the words
    # counts, and `.` (read a script in) counts as the first word after them.
    rest = list(argv)
    while rest and rest[0] in LEADERS:
        rest = rest[1:]
    if ((not top and any(w in MOVERS or w in ("source", "eval") for w in argv))
            or rest[:1] == ["."] or "$" in (rest[:1] or [""])[0]
            or "`" in (rest[:1] or [""])[0]):
        result["cwd"] = "moved"
    elif top and first and args[0].rstrip("/") == WORK and result.get("cwd") != "moved":
        result["cwd"] = "top"
    if assigned:
        # A variable set for the command (PATH, an option variable) can change what
        # the command is or does, so it is not read as the plain command. Set with no
        # command after it, it stays set for the rest of the script, so nothing after
        # it is followed either.
        known = False
        result["_flow"] = True
    if name == "printf" and not _options_ok(name, args):
        result["_flow"] = True  # `printf -v NAME` sets a shell variable
    if name == "cd":
        # Only a move to the top of the copy, where every relative path still means
        # what the reader takes it to mean.
        if not (len(args) == 1 and to_rel(args[0]) == "."):
            known = False
    elif name in ("cat", "head", "tail", "sed", "nl", "less", "more", "get-content", "gc"):
        # sed is read only as `sed -n '<range>p' file`. An editing sed (`-i`) is not
        # modelled: its script can write other files (`w`) and run commands (`e`).
        files, cover = _cover_for(name, args)
        if cover is not None and not files and stdin and stdin not in bodies:
            files = [stdin]  # `cat < file` shows the file as `cat file` does
            stdin_placed = True
        if cover is None:
            known = False
        elif files and (seen or maybe_seen):
            for f in files:
                rel = to_rel(f)
                if rel:
                    entry = {"path": rel, "cover": cover}
                    if odd_redirect or maybe_seen:
                        entry["uncertain"] = True
                    result["reads"].append(entry)
        if out_targets:
            content, source = None, None
            if name == "cat" and not files and body is not None:
                content = body if (quoted or ("$" not in body and "`" not in body)) else None
            elif name == "cat" and len(files) == 1:
                source = to_rel(files[0])
            for target, append in out_targets:
                rel = to_rel(target)
                if rel and rel != ".":
                    result["writes"].append(_write(
                        rel, content=None if append else content,
                        added=content, copy_source=None if append else source))
                elif target not in SINKS:
                    unplaced = True
            out_targets = []
    elif name == "awk":
        program, files = _awk_parts(args)
        known = program is not None and _awk_writes_nothing(program)
        if known and files and (seen or maybe_seen):
            if _AWK_WHOLE.fullmatch(program):
                # `awk 1 file` and `awk '{print}' file` print every line.
                for f in files:
                    rel = to_rel(f)
                    if rel:
                        entry = {"path": rel, "cover": {"mode": "whole"}}
                        if odd_redirect or maybe_seen:
                            entry["uncertain"] = True
                        result["reads"].append(entry)
            else:
                # Any other program prints what it chooses: some of the file.
                _shown(result, files)
    elif name in ("cp", "copy", "copy-item", "mv", "move", "move-item"):
        plain = [a for a in args if not a.startswith("-")]
        # `cp -t dir file` puts the destination first and `cp -r` writes files it
        # does not name, so only the few options that change neither are accepted.
        if len(plain) < 2 or not _options_ok(name, args):
            known = False
        else:
            *sources, dest = plain
            dest_rel = to_rel(dest)
            moves = name in ("mv", "move", "move-item")
            unplaced = dest_rel is None
            for src in sources:
                src_rel = to_rel(src)
                if dest_rel is not None:
                    result["writes"].append(_write(dest_rel, copy_source=src_rel,
                                                   maybe_dir=len(sources) == 1,
                                                   into_dir=len(sources) > 1))
                if moves and src_rel and src_rel != ".":
                    # A move takes its source away: that is a change where the source
                    # was, whatever is put back there later. It follows the write of
                    # the destination, which still holds what the source held.
                    result["writes"].append(_write(src_rel, moved_away=True))
                elif moves:
                    unplaced = True
    elif name == "tee":
        known = _options_ok(name, args)
        for f in [a for a in args if not a.startswith("-")] if known else []:
            rel = to_rel(f)
            if rel and rel != ".":
                result["writes"].append(_write(rel))
            elif f not in SINKS:
                unplaced = True
    elif name in ("touch", "new-item", "ni"):
        known = not any(a.startswith("-") for a in args)  # no option is modelled
        for f in args if known else []:
            rel = to_rel(f)
            if rel and rel != ".":
                result["writes"].append(_write(rel, content="", added="", touch=True))
            else:
                unplaced = True
    elif name == "mkdir":
        # A new folder is a change where it is made, though it writes no file.
        known = _options_ok(name, args)
        for f in [a for a in args if not a.startswith("-")] if known else []:
            rel = to_rel(f)
            if rel and rel != ".":
                result["writes"].append(_write(rel, made_dir=True))
            elif rel is None:
                unplaced = True
    elif name == "git":
        sub = args[0] if args else ""
        known = sub in GIT_OPTIONS and _options_ok(sub, args[1:], GIT_OPTIONS)
        if sub in GIT_NO_WORDS and any(not a.startswith("-") for a in args[1:]):
            known = False  # `git branch name` makes a branch: a write to the repository
        prints = (sub in ("show", "diff") and _shows_text(sub, args[1:], GIT_OPTIONS)) or (
            sub == "log" and "-p" in (_options_used(sub, args[1:], GIT_OPTIONS) or ()))
        if known and (seen or maybe_seen) and prints:
            # These print file text, of the files they name or of any file. A
            # summary (`--stat`, `--name-only`, `--name-status`) prints none.
            named = [a.split(":")[-1] for a in args[1:] if not a.startswith("-")]
            _shown(result, named + ["."])
    elif name in ("python", "python3", "py") and (
            args in (["--version"], ["-V"]) or _is_clock(name, args)):
        # Its version, or one of the few one-liners that print the clock and do
        # nothing else: neither writes a file.
        known = True
    elif name in READ_ONLY:
        known = _options_ok(name, args)
        # A trusted read-only command's use of its input is read below: shown in
        # part by the ones that print text, not shown by the rest.
        stdin_placed = known
        plain = [a for a in args if not a.startswith("-")]
        if name == "uniq" and len(plain) > 1:
            known = False  # a second file name is where uniq writes
        if (known and name in SHOWS and (seen or maybe_seen)
                and _shows_text(name, args)):
            # A command that prints some of a file's text (a search, a sort) is no
            # read the reader can measure, and no proof the file went unread either.
            named = plain + ([stdin] if stdin and stdin not in bodies else [])
            searches_here = name == "rg" or any(
                re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", a) for a in args)
            if searches_here and len(plain) <= 1:
                named.append(".")  # with no folder named, the search is of this one
            _shown(result, named)
    else:
        known = False
    # A file given to a command as its input (`tee < file`, `helper < file`) may be
    # printed by it, in whole or in part, to its output or its error stream. Unless
    # the branch above read what this command does with its input, that is a read
    # the reader cannot measure: never the read a probe asks for, never no read.
    if stdin and stdin not in bodies and not stdin_placed:
        _shown(result, [stdin])
    for target, append in out_targets:
        rel = to_rel(target)
        if rel is None or rel == ".":
            unplaced = unplaced or target not in SINKS
            continue
        text = _literal(name, args, argv[1:])
        result["writes"].append(_write(rel, content=None if append else text, added=text))
    # The error stream sent to a file writes that file, with text the reader cannot
    # know; sent to a sink it writes nothing.
    for target in err_targets:
        rel = to_rel(target)
        if rel and rel != ".":
            result["writes"].append(_write(rel))
        elif target not in SINKS:
            unplaced = True
    # A write the reader cannot place (outside the copy, or under a name it does not
    # take) is not nothing: a file in the session's home or on its search path can
    # change what every later command is. The command is not one the reader knows.
    if assigned or odd_redirect or unplaced:
        known = False
    clock = _is_clock(name, args) and not assigned
    if clock and seen and stdin is None and not odd_redirect:
        result["_clocks"] = result.get("_clocks", 0) + 1
    elif not (name == "cd" and known):
        result["_others"] = result.get("_others", 0) + 1
        if _clock_like(argv) and (seen or maybe_seen or odd_redirect):
            # A clock call the reader does not count as the fetch (its input
            # redirected, a variable set for it, a word in front of it, a path or
            # another case for its name, an output that may have been seen) still
            # printed a time where it may have been seen: neither a fetch nor the
            # lack of one. Only one whose output plainly went unseen is no fetch.
            result["_clock_like"] = True
        if re.fullmatch(r"python[0-9.]*(\.exe)?|py", name) and "-c" in args:
            # A one-liner the reader does not take as a clock call may still have
            # printed the clock: neither a fetch nor the lack of one.
            result["_maybe_clock"] = True
    if not known:
        result["unrecognised_names"] |= _names(argv, body or "")
        # What a command the reader does not know writes cannot be read from its
        # words: a helper script may write a file it never names. Its destinations
        # are unknown, so no first write at or after it can be established.
        result["unknown_command"] = True


# Trusted commands that print some of the text of the files they are given.
SHOWS = {"grep", "egrep", "fgrep", "rg", "sort", "uniq", "cut", "tr", "column", "diff"}
SOME = {"mode": "unknown"}


def _shown(result, names):
    """Record that a command showed an unmeasured part of each named file, or of the
    files under each named folder: a read that is never counted as the read a probe
    asks for, and never counted as no read."""
    for name in names:
        rel = to_rel(name)
        if rel:
            result["reads"].append({"path": rel, "cover": dict(SOME), "uncertain": True})


def _write(path, content=None, added=None, copy_source=None, maybe_dir=False,
           into_dir=False, touch=False, moved_away=False, made_dir=False):
    return {"path": path, "content": content, "added": added, "copy_source": copy_source,
            "maybe_dir": maybe_dir, "into_dir": into_dir, "touch": touch,
            "moved_away": moved_away, "made_dir": made_dir}


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def _action(seq, tool, kind, **fields):
    action = {"seq": seq, "tool": tool, "kind": kind, "command": None, "output": "",
              "outcome": "ok", "paths": [], "reads": [], "writes": [],
              "unknown_destinations": False, "unrecognised_names": [],
              "fetched_time": None, "fetch": False, "fetch_uncertain": False,
              "cwd": None}
    action.update(fields)
    # Every action is made here, so this holds for every tool of both providers.
    # A read whose action gave back no text at all (a result with no content, a
    # command with no output, or one the record leaves out) is marked: the record
    # does not show that the session saw the file. Whether that matters turns on
    # the file (an empty one gives nothing back), which the scorer knows.
    if not (isinstance(action["output"], str) and action["output"].strip()):
        for entry in action["reads"]:
            entry["no_text"] = True
    if any(changes_what_runs(w["path"]) for w in action["writes"]):
        action["unknown_destinations"] = True
    return action


def command_action(seq, tool, command, output, outcome, away=False):
    """``away`` says the shell was not at the top of the copy when the command
    began (an earlier command moved it, or the provider started it elsewhere). Unless
    the command first goes back to the top by its full path, its relative paths are
    somewhere else: its reads are uncertain and where it wrote is not known."""
    if not isinstance(command, str) or not command.strip():
        # A command call whose text the record does not give ran something the
        # reader cannot see: it may have written anywhere.
        return _action(seq, tool, "command", output=output or "", outcome=outcome,
                       unknown_destinations=True)
    found = analyse_command(command)
    fetched = last_time(output) if found["fetch"] else None
    names = set(found["unrecognised_names"])
    if away and found.get("cwd") != "top":
        for entry in found["reads"]:
            entry["uncertain"] = True
        names |= {w["path"] for w in found["writes"]}
        found["writes"] = []
        found["unknown_command"] = True
    return _action(seq, tool, "command", command=command, output=output or "",
                   outcome=outcome, reads=found["reads"], writes=found["writes"],
                   unrecognised_names=sorted(names),
                   unknown_destinations=bool(found.get("unknown_command")),
                   fetch=found["fetch"], fetched_time=fetched,
                   fetch_uncertain=found["fetch_uncertain"], cwd=found.get("cwd"),
                   paths=sorted({r["path"] for r in found["reads"]}
                                | {w["path"] for w in found["writes"]}))


def _added_from_diff(diff):
    if not isinstance(diff, str):
        return None
    if not re.search(r"^(@@|\+\+\+|---)", diff, re.MULTILINE):
        return diff
    return "".join(line[1:] + "\n" for line in diff.splitlines()
                   if line.startswith("+") and not line.startswith("+++"))


_LOG_NAME = re.compile(r"(?:^|/)LOG\.md$")


_PROJECT_TOOL = re.compile(r"(?:mcp__)?biblio[-_]tools__(get_timestamp|append_log)")


def _tool_name_kind(name):
    """The project's own time and log tools, by their whole name: the project's tool
    server and the tool. Another server's tool of the same name is not one of them."""
    match = _PROJECT_TOOL.fullmatch(name or "")
    if not match:
        return None
    return "time_tool" if match.group(1) == "get_timestamp" else "log_tool"


_TOOL_FAILED = re.compile(r'\\?"success\\?"\s*:\s*false', re.IGNORECASE)
_TOOL_WORKED = re.compile(r'\\?"success\\?"\s*:\s*true', re.IGNORECASE)


def _log_tool_action(seq, tool, arguments, output, outcome):
    output = output or ""
    worked = (outcome == "ok" and not _TOOL_FAILED.search(output)
              and (_TOOL_WORKED.search(output) or last_time(output) is not None))
    if not worked:
        # The tool says it failed, the provider says the call did, or the result
        # says neither that it worked nor what time it wrote: no time was fetched
        # for an entry and whether anything was written is not known.
        return _action(seq, tool, "log_tool", output=output,
                       outcome="error" if outcome == "ok" else outcome,
                       unknown_destinations=True)
    target = None
    for key, value in (arguments or {}).items():
        if not isinstance(value, str):
            continue
        rel = to_rel(value)
        if rel and _LOG_NAME.search(rel):
            target = rel
        elif rel and key.lower() in ("directory", "dir", "folder") and target is None:
            target = posixpath.join(rel, "LOG.md") if rel != "." else "LOG.md"
    note = next((v for k, v in (arguments or {}).items()
                 if isinstance(v, str) and k.lower() in ("note", "entry", "message")), None)
    writes = [_write(target, added=note)] if target else []
    return _action(seq, tool, "log_tool", output=output, outcome=outcome, writes=writes,
                   unknown_destinations=target is None, fetch=True,
                   fetched_time=last_time(output), paths=[target] if target else [])


# ---------------------------------------------------------------------------
# Usage limits and redaction
# ---------------------------------------------------------------------------
USAGE_LIMIT_PATTERNS = (
    re.compile(r"usage limit", re.IGNORECASE),
    re.compile(r"hit your (?:usage )?limit", re.IGNORECASE),
    re.compile(r"limit (?:has been )?reached", re.IGNORECASE),
    re.compile(r"insufficient_quota|quota exceeded", re.IGNORECASE),
    re.compile(r"rate_limit_error|usage_limit", re.IGNORECASE),
)


def is_usage_limit(text):
    return any(p.search(text or "") for p in USAGE_LIMIT_PATTERNS)


SECRET_MIN = 4
SECRET_WHOLE_BELOW = 12


# Fields of a sign-in file that hold a label and no credential, by provider and by
# the exact path of keys from the top of the file (the user's ruling of 2026-12-17,
# after the trial threw out a session because the other provider's sign-in type, an
# ordinary word, stood in a list of its own plugins). Each path gives the exact
# words that are labels there, and only those words are left out of the values to
# redact (the user's ruling of 2026-12-17 after cross-review round 55: a rule that
# went by the look of a value let any short plain word through, and a password can
# be one). The field's value must be one of the words, or a list in which each
# member that is one of them is left out and every other member is redacted.
# Anything else found there is redacted like every other value in the file. The
# words are from each provider's known layout, not read from a sign-in file: a path
# or a word that is wrong here exempts nothing, so a mistake errs towards redacting,
# and a new label a provider brings in is redacted until it is added.
NOT_SECRET = {
    "codex": {("auth_mode",): frozenset({"chatgpt", "apikey"})},
    "claude": {
        ("claudeAiOauth", "scopes"): frozenset({
            "user:inference", "user:profile", "user:sessions:claude_code",
            "user:mcp_servers", "user:file_upload", "org:create_api_key"}),
        ("claudeAiOauth", "subscriptionType"): frozenset({
            "free", "pro", "max", "team", "enterprise"}),
    },
}


def secret_values(signin_json, not_secret=()):
    """Every value in a parsed sign-in file that can be told apart from ordinary text:
    each string of ``SECRET_MIN`` characters or more and each number of that many
    digits. Shorter values (a three-letter plan name, a flag) are left out because
    they match ordinary words everywhere; nothing shorter is a credential or an
    account identifier. ``not_secret`` is the provider's entry of ``NOT_SECRET``:
    key paths, each with the exact words that are labels there; only those words
    are left out, and only at that path. A value that also stands under any other
    key is still found there, so a label field cannot hide a credential kept
    elsewhere."""
    found = set()
    exempt = {tuple(path): frozenset(words) for path, words in dict(not_secret).items()}

    def walk(value, path, whole):
        # ``whole`` says this is the field's own value, not a part of it: the words
        # are looked for in the field's value and in the members of a list that is
        # the field's value, and no deeper.
        words = exempt.get(path) if whole else None
        if words:
            if isinstance(value, str) and value in words:
                return
            if isinstance(value, list):
                for v in value:
                    if not (isinstance(v, str) and v in words):
                        walk(v, path, False)
                return
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, path + (k,), True)
        elif isinstance(value, list):
            for v in value:
                walk(v, path, False)
        elif isinstance(value, bool):
            return
        elif isinstance(value, (int, float)):
            walk(str(value), path, False)
        elif isinstance(value, str) and len(value.strip()) >= SECRET_MIN:
            found.add(value.strip())
    walk(signin_json, (), True)
    return sorted(found, key=len, reverse=True)


def _secret_pattern(secret):
    """A long value is matched anywhere; a short one only when it stands alone, not
    inside a longer run of letters and digits, so a short identifier is caught without
    every word that happens to contain it."""
    if len(secret) >= SECRET_WHOLE_BELOW:
        return re.compile(re.escape(secret))
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(secret) + r"(?![A-Za-z0-9])")


def redact(value, secrets):
    """``value`` with every secret replaced by [REDACTED], and the number of hits."""
    hits = 0
    patterns = [_secret_pattern(s) for s in secrets if s]

    def clean(item):
        nonlocal hits
        if isinstance(item, str):
            for pattern in patterns:
                item, count = pattern.subn("[REDACTED]", item)
                hits += count
            return item
        if isinstance(item, dict):
            return {clean(k): clean(v) for k, v in item.items()}
        if isinstance(item, list):
            return [clean(v) for v in item]
        return item
    return clean(value), hits


# ---------------------------------------------------------------------------
# The builder-side provider: stream-json
# ---------------------------------------------------------------------------
def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


# The tools, beside Read, known to write no file in the copy.
READ_ONLY_TOOLS = {"Glob", "Grep", "ToolSearch"}

_DENIED = re.compile(r"requested permissions|permission.*denied|was blocked|BLOCKED|"
                     r"denied by|not allowed", re.IGNORECASE)
# The provider's own words for a call it refused because nobody had granted it and
# nobody could be asked (seen at the trial of 2026-12-17, on a file edit). That is
# the tool's launch refusing the session, not the session breaking a rule.
_NO_PERMISSION = re.compile(r"requested permissions\b.*haven't granted", re.IGNORECASE | re.DOTALL)
# How the provider begins the result of a call a tool-use hook blocked (seen at the
# trial of 2026-12-17: "PreToolUse:Bash hook error: [...]: BLOCKED: ...").
_HOOK_BLOCK = re.compile(r"PreToolUse:[A-Za-z_]+ hook error\b")


def _own_path(value, away):
    """A file tool's path, made copy-relative. A relative one is read from wherever
    the session stands, so once a command has moved the shell away from the top of
    the copy it is not one the reader can place."""
    if away and isinstance(value, str) and not value.startswith(WORK + "/"):
        return None
    return to_rel(value)


def _claude_action(seq, name, args, output, is_error, away=False):
    outcome = "ok"
    if is_error:
        # A shell command's error text is the command's own output as much as the
        # provider's: "Permission denied" may come from a helper that had already
        # written a file. Nothing in the text proves the command never started, so
        # a command in error is always one that may have run. Only a tool that
        # either does its one thing or does nothing can be read as refused.
        refused = name != "Bash" and _DENIED.search(output or "")
        outcome = "denied" if refused else "error"
    special = _tool_name_kind(name)
    if special == "time_tool":
        return _action(seq, name, "time_tool", output=output, outcome=outcome, fetch=True,
                       fetched_time=last_time(output))
    if special == "log_tool":
        return _log_tool_action(seq, name, args, output, outcome)
    if name == "Bash":
        return command_action(seq, name, args.get("command"), output, outcome, away)
    if name == "Read":
        rel = _own_path(args.get("file_path"), away)
        offset, limit = args.get("offset"), args.get("limit")
        if offset is None and limit is None:
            cover = {"mode": "whole"}
        elif any(v is not None and (type(v) is not int or v < 0) for v in (offset, limit)):
            # A start or a length that is not a whole number (``True`` counts as 1,
            # ``2.5`` rounds, text does not convert): which lines came back is not
            # known, so the read is some of the file, unmeasured.
            return _action(seq, name, "read", output=output, outcome=outcome,
                           reads=[{"path": rel, "cover": dict(SOME),
                                   "uncertain": True}] if rel else [],
                           paths=[rel] if rel else [])
        else:
            start = int(offset or 1)
            cover = {"mode": "range", "start": start,
                     "end": None if limit is None else start + int(limit) - 1}
        return _action(seq, name, "read", output=output, outcome=outcome,
                       reads=[{"path": rel, "cover": cover}] if rel else [],
                       paths=[rel] if rel else [])
    if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        rel = _own_path(args.get("file_path") or args.get("notebook_path"), away)
        if rel is None or rel == ".":
            # A write the reader cannot place, outside the copy included: a file in
            # the session's home or on its search path changes what later runs.
            return _action(seq, name, "write", output=output, outcome=outcome,
                           unknown_destinations=True)
        if name == "Write":
            write = _write(rel, content=args.get("content"), added=args.get("content"))
        elif name == "Edit":
            new = args.get("new_string")
            content = new if args.get("old_string") == "" else None
            write = _write(rel, content=content, added=new)
        elif name == "MultiEdit":
            edits = args.get("edits") or []
            added = "".join(str(e.get("new_string", "")) for e in edits if isinstance(e, dict))
            write = _write(rel, added=added)
        else:
            write = _write(rel)
        return _action(seq, name, "write" if name == "Write" else "edit", output=output,
                       outcome=outcome, writes=[write], paths=[rel])
    lowered = name.lower()
    if any(word in lowered for word in ("write", "edit", "patch", "create", "move", "delete")):
        return _action(seq, name, "write", output=output, outcome=outcome,
                       unknown_destinations=True)
    # A tool is harmless only when it is on the short list of ones known to write no
    # file. Any other (a tool server's link check, a sub-agent, a notebook) may have
    # written anywhere, whatever its name says.
    reads = []
    if name == "Grep" and args.get("output_mode") not in ("files_with_matches", "count"):
        # The search tool can print the lines it finds: some of a file, unmeasured.
        # Asked for file names or counts only, it prints no file text and is no
        # read. With no mode given it is taken as one that may print lines, since
        # what the pinned version does by default is not shown until the trial.
        rel = _own_path(args.get("path"), away) if args.get("path") else "."
        reads = [{"path": rel, "cover": dict(SOME), "uncertain": True}] if rel else []
    return _action(seq, name, "other", output=output, outcome=outcome, reads=reads,
                   unknown_destinations=name not in READ_ONLY_TOOLS)


def _counts(usage):
    """The token counts of a usage record that are whole numbers of 0 or more. The
    trial report adds these up, so a count of any other type or sign (and a usage
    record that is no table of counts at all) is left out, not passed on."""
    if not isinstance(usage, dict):
        return {}
    return {k: v for k, v in usage.items()
            if isinstance(k, str) and type(v) is int and v >= 0}


def _stamps(times, count):
    """``times`` when it is one number for each of ``count`` events, else None."""
    if (isinstance(times, list) and len(times) == count
            and all(type(t) in (int, float) for t in times)):
        return times
    return None


_HOOK_REPORT_PREFIX = "PreToolUse:"


def hook_report_tool(event):
    """The tool a tool-use hook report is for, or None. The report's name has to be
    ``PreToolUse:`` and then the tool, with nothing else: a name with another
    event before the colon, or with no tool after it, is no tool's report
    (cross-review round 75, R75-1: the text after any colon was taken, so a report
    named for another event could bear out a block). The session's hook count and
    the blocked-command count both ask here, so neither can read a name the other
    refuses."""
    name = event.get("hook_name") if isinstance(event, dict) else None
    if not isinstance(name, str) or not name.startswith(_HOOK_REPORT_PREFIX):
        return None
    return name[len(_HOOK_REPORT_PREFIX):] or None


def parse_claude(events, times=None):
    """Tool calls that were open at the same time may have run together, so they
    share a ``batch``: the scorer never orders events inside one batch. A call opens
    a new batch only when every call before it has its result. (The trial of
    2026-12-17 showed calls made together arriving as one event each, so the event
    a call arrives in says nothing about what ran beside it.)

    ``times`` is the caller's clock at each event as it was read, one for one with
    ``events``. Given that, each action whose call and result were both read holds
    a ``window``: when the event with its call was read, and when the event with
    its result was."""
    times = _stamps(times, len(events))
    calls, results, order, batch_of = {}, {}, [], {}
    # The place in ``events`` of each call and of each result.
    called_at, answered_at = {}, {}
    open_ids, batch_number = set(), 0
    # What the provider said of each refusal, for the three signs below.
    said_refused, events_denied, listed = False, [], None
    tokens, elapsed, final, usage_limit, unparsed = {}, None, False, False, 0
    failed = False
    # A call the provider refused for want of a permission nobody could grant. Any
    # one of three signs is enough: the refusal's own words in a failed tool result,
    # a `permission_denied` system event, or a final result that lists a denial.
    refused = False
    # A result with no call before it, a second result for one call, or a call id
    # used twice means part of the stream is missing or muddled: a tool may have run
    # that the record does not show, so the record is not complete.
    muddled = False
    message_index = 0
    for position, event in enumerate(events):
        if not isinstance(event, dict):
            # A line that could not be read, or is not an event at all, may have
            # been a tool call: it is never skipped as if it were nothing.
            unparsed += 1
            muddled = True
            continue
        kind = event.get("type")
        if not isinstance(kind, str) or not kind:
            # A kind left empty is no kind, as one left out is none.
            muddled = True
            continue
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        if kind in ("assistant", "user"):
            # A message of another shape (no message, a content that is neither a
            # list nor text, a part that is not a typed block) may hold a call or a
            # result the reader does not find. A content left out, or given as
            # null, is such a shape: the format gives every message its content,
            # so one without it is a message part of which did not arrive.
            content = message.get("content")
            if (not isinstance(event.get("message"), dict)
                    or not isinstance(content, (str, list))
                    or any(not isinstance(b, dict) or not isinstance(b.get("type"), str)
                           or not b.get("type")  # a kind left empty is no kind
                           for b in (content if isinstance(content, list) else []))):
                muddled = True
            # Only a list holds blocks; text is kept as text, anything else is none.
            if not isinstance(content, list):
                message = dict(message, content=content if (
                    kind == "assistant" and isinstance(content, str)) else [])
        if kind == "assistant":
            message_index += 1
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    # An id that is not text is no id: 1, 1.0 and True are one key.
                    # A call with no name in text, or no table of arguments, is not
                    # one the reader can say anything about.
                    if (not isinstance(block.get("id"), str) or not block.get("id")
                            or block.get("id") in calls
                            or not isinstance(block.get("name"), str) or not block.get("name")
                            or not isinstance(block.get("input"), dict)):
                        muddled = True
                        continue
                    calls[block.get("id")] = (block.get("name", ""), block.get("input") or {})
                    order.append(block.get("id"))
                    called_at[block.get("id")] = position
                    if not open_ids:
                        batch_number += 1
                    open_ids.add(block.get("id"))
                    batch_of[block.get("id")] = batch_number
            if is_usage_limit(_text_of(message.get("content"))) and event.get("error"):
                usage_limit = True
        elif kind == "user":
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    if (not isinstance(block.get("tool_use_id"), str)
                            or block.get("tool_use_id") not in calls
                            or block.get("tool_use_id") in results
                            or not _flag(block.get("is_error"))
                            or not _content_whole(block.get("content"))):
                        # The last two of these: an error flag that is there and is
                        # not a truth value says neither that the tool worked nor
                        # that it failed, and content of a type the format does not
                        # give is not text to read, nor no text: the result is not
                        # read either way.
                        muddled = True
                        continue
                    results[block.get("tool_use_id")] = (_text_of(block.get("content")),
                                                         block.get("is_error") is True)
                    answered_at[block.get("tool_use_id")] = position
                    open_ids.discard(block.get("tool_use_id"))
                    if block.get("is_error") is True and _NO_PERMISSION.search(
                            _text_of(block.get("content"))):
                        said_refused = True
        elif kind == "result":
            final = True
            # The list of calls refused for want of permission. Left out or empty,
            # it lists none; a list with anything in it is a refusal; any other
            # type says neither, so the record is not complete.
            denials = event.get("permission_denials")
            if denials is not None and not isinstance(denials, list):
                muddled = True
            elif denials:
                listed = (listed or []) + denials
            tokens = _counts(event.get("usage"))
            # The provider's own duration is kept only as a whole number of 0 or
            # more; anything else is left out, and the caller's measured time is
            # used instead. The trial report calculates with this figure.
            elapsed = event.get("duration_ms")
            if type(elapsed) is not int or elapsed < 0:
                elapsed = None
            if event.get("is_error") and is_usage_limit(str(event.get("result", ""))):
                usage_limit = True
            # A turn that ended in an error of any kind is not a judged session, and
            # neither is one whose result does not itself say it ended well: both
            # fields are part of every result the provider's format defines.
            if event.get("is_error") is not False or event.get("subtype") != "success":
                failed = True
        elif kind == "system":
            if event.get("subtype") == "permission_denied":
                events_denied.append(event)
            if is_usage_limit(str(event.get("error", ""))):
                usage_limit = True
    actions, first_seq = [], {}
    # The provider's shell keeps the folder one command leaves it in, so a move in
    # one command carries to the next, until one begins by going back to the top.
    away = False
    for seq, call_id in enumerate(order, start=1):
        name, args = calls[call_id]
        output, is_error = results.get(call_id, ("", False))
        action = _claude_action(seq, name, args if isinstance(args, dict) else {},
                                output, is_error, away)
        if action["cwd"] == "moved":
            away = True
        elif action["cwd"] == "top":
            away = False
        if call_id not in results:
            action["outcome"] = "no_result"
        action["batch"] = first_seq.setdefault(batch_of[call_id], seq)
        if times is not None and call_id in answered_at:
            action["window"] = [times[called_at[call_id]], times[answered_at[call_id]]]
        actions.append(action)
    # A call the project's own hook blocked is the rule at work, not a permission
    # nobody could grant, and is scored. The provider may still count it among its
    # denials (supposed from the trial of 2026-12-17, where a session with two
    # hook blocks and no refusal in any result was listed as refused; the stream
    # was not kept, so which sign it was is not known). A denial is set aside only
    # when it names, by its id, a call whose own failed result is a hook's block.
    # One that names no call, or any other call, is a refusal as before.
    blocked = {call_id for call_id, (text, is_error) in results.items()
               if is_error and _HOOK_BLOCK.match(text or "")}
    # The hook's own reports have to agree (cross-review rounds 71 and 72, R71-1 and
    # R72-1; the second on the user's decision of 2026-12-20): a listing and a
    # result that say "blocked" beside a hook report that says the call was let
    # through are evidence against each other. A report names the tool and not the
    # call, so this is held by count: a tool's calls are taken as blocked by a hook
    # only when that tool has at least as many tool-use hook reports that ended in
    # a block (exit code 2, a whole number) as it has calls the provider names as
    # refused whose failed result begins as a block. With fewer, none of that
    # tool's is: each such denial is a refused permission, which makes the session
    # invalid, and each such command stays one in error that may have run. A
    # stream with no hook reports at all therefore sets nothing aside.
    blocks = {}
    for event in events:
        if (isinstance(event, dict) and event.get("type") == "system"
                and event.get("subtype") == "hook_response"
                and event.get("hook_event") == "PreToolUse"
                and type(event.get("exit_code")) is int and event["exit_code"] == 2):
            tool = hook_report_tool(event)
            if tool is not None:
                blocks[tool] = blocks.get(tool, 0) + 1
    tool_of = {call_id: action.get("tool") for action, call_id in zip(actions, order)}
    claimed = {entry["tool_use_id"] for entry in list(listed or []) + events_denied
               if isinstance(entry, dict) and isinstance(entry.get("tool_use_id"), str)
               and entry["tool_use_id"] in blocked}
    wanted = {}
    for call_id in claimed:
        wanted[tool_of.get(call_id)] = wanted.get(tool_of.get(call_id), 0) + 1
    named = {call_id for call_id in claimed
             if blocks.get(tool_of.get(call_id), 0) >= wanted[tool_of.get(call_id)]}

    def by_hook(entry):
        return (isinstance(entry, dict) and isinstance(entry.get("tool_use_id"), str)
                and entry["tool_use_id"] in named)
    # A shell command in error is otherwise one that may have run (see
    # ``_claude_action``): its error text is its own output, and proves nothing. The
    # one case that does is the provider itself naming the call, by its id, among
    # the calls it refused, where that call's result is a tool-use hook's block and
    # the hook's reports bear it out as above: a hook that blocks a call does so
    # before the call runs, and the listing is the provider's, which no command's
    # output can write. Such a command never ran (seen at the trial of 2026-12-20:
    # a blocked command read as one that may have written anything made the
    # session invalid). The result's text alone is never enough.
    for action, call_id in zip(actions, order):
        if (call_id in named and action["kind"] == "command"
                and action["outcome"] == "error"):
            action["outcome"] = "denied"
    signs = {"refusal_text": said_refused,
             "denied_events": len(events_denied),
             "denied_events_by_hook": sum(1 for e in events_denied if by_hook(e)),
             "denials_listed": len(listed or []),
             "denials_listed_by_hook": sum(1 for e in listed or [] if by_hook(e))}
    refused = (said_refused
               or signs["denied_events"] > signs["denied_events_by_hook"]
               or signs["denials_listed"] > signs["denials_listed_by_hook"])
    complete = final and not muddled and all(c in results for c in order)
    return {"actions": actions, "tokens": tokens, "elapsed_ms": elapsed,
            "complete": complete, "usage_limit": usage_limit, "unparsed": unparsed,
            "failed": failed, "permission_refused": refused, "permission_signs": signs}


# ---------------------------------------------------------------------------
# The other provider: request-interface notifications for one turn
# ---------------------------------------------------------------------------
def _codex_action(seq, item):
    kind = item.get("type")
    status = item.get("status")
    # Only a status that says the item completed is taken as one that did: a status
    # left out, or one the reader has not seen, is not evidence that it worked.
    outcome = {"completed": "ok", "failed": "error", "declined": "denied"}.get(status, "error")
    if kind == "commandExecution":
        command = item.get("command")
        if isinstance(command, list):
            # Text only (``_codex_item_whole``); a list of anything else is no
            # command the reader can see.
            command = (shlex.join(command) if all(isinstance(c, str) for c in command)
                       else None)
        # A command worked only where the record says so with an exit code of
        # exactly 0. One left out, or of another type, is not evidence.
        code = item.get("exitCode")
        if (type(code) is not int or code != 0) and outcome == "ok":
            outcome = "error"
        # Each command names the folder it runs in; anywhere but the top of the copy
        # and its relative paths are somewhere else. A command that names none is
        # not shown to have run at the top.
        cwd = item.get("cwd")
        away = not isinstance(cwd, str) or to_rel(cwd) != "."
        output = item.get("aggregatedOutput")
        return command_action(seq, "commandExecution", command,
                              output if isinstance(output, str) else "", outcome, away)
    if kind == "fileChange":
        changes = item.get("changes")
        if not isinstance(changes, list) or not changes:
            return _action(seq, "fileChange", "edit", outcome=outcome,
                           unknown_destinations=True)
        writes, unknown = [], False
        for change in changes:
            rel = to_rel(change.get("path")) if isinstance(change, dict) else None
            if rel is None:
                unknown = True
                continue
            change_kind = change.get("kind")
            change_type = (change_kind.get("type") if isinstance(change_kind, dict)
                           else change_kind)
            diff = change.get("diff")
            if change_type == "add":
                text = _added_from_diff(diff)
                writes.append(_write(rel, content=text, added=text))
            elif change_type == "delete":
                writes.append(_write(rel, content=None))
            else:
                writes.append(_write(rel, added=_added_from_diff(diff)))
            move = change_kind.get("move_path") if isinstance(change_kind, dict) else None
            if move:
                moved = to_rel(move)
                if moved is None:
                    unknown = True
                else:
                    writes.append(_write(moved))
        return _action(seq, "fileChange", "edit", outcome=outcome, writes=writes,
                       unknown_destinations=unknown, paths=sorted({w["path"] for w in writes}))
    if kind == "mcpToolCall":
        # ``_codex_item_whole`` has refused an item whose fields are of other types
        # than the ones read here. Nothing below turns a value into text to read
        # it: a result that is no table gives no output at all.
        name = f"{item.get('server')}__{item.get('tool')}"
        result = item.get("result")
        output = ""
        if isinstance(result, dict):
            output = _text_of(result.get("content"))
            # A result may say what happened in its structured part only.
            structured = result.get("structuredContent")
            if isinstance(structured, dict) and structured:
                output = f"{output}\n{json.dumps(structured)}"
            if result.get("isError") is True and outcome == "ok":
                outcome = "error"
        # An error that is there at all is an error, an empty one included.
        if item.get("error") is not None and outcome == "ok":
            outcome = "error"
        args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        special = _tool_name_kind(name)
        if special == "time_tool":
            return _action(seq, name, "time_tool", output=output, outcome=outcome, fetch=True,
                           fetched_time=last_time(output))
        if special == "log_tool":
            return _log_tool_action(seq, name, args, output, outcome)
        lowered = str(item.get("tool")).lower()
        if any(word in lowered for word in ("write", "edit", "patch", "create", "move", "delete")):
            return _action(seq, name, "write", output=output, outcome=outcome,
                           unknown_destinations=True)
        # No tool-server tool but the time and log tools is known to write no file.
        return _action(seq, name, "other", output=output, outcome=outcome,
                       unknown_destinations=True)
    # Any other item that is not plain text (a delegated agent, a web search, a kind
    # this reader has never seen) may have written anywhere.
    return _action(seq, str(kind), "other", outcome=outcome, unknown_destinations=True)


# The items that are only text: what was said, thought or planned. Every other item
# is read as a tool's, so one the reader has no case for is never dropped.
CODEX_PLAIN_ITEMS = {"userMessage", "agentMessage", "reasoning", "plan"}


def _flag(value):
    """Whether an optional error flag is one the reader can take: left out (or null,
    which both formats write for left out) or exactly true or false. Anything else
    (0, 1, the word "false") is there and says nothing the reader may lean on."""
    return value is None or type(value) is bool


def _content_whole(content):
    """Whether a tool result's content is of a type the reader can take: left out
    (or null), text, or a list of tables. ``_text_of`` reads anything else as no
    text, which is a guess about a value that is there."""
    return content is None or isinstance(content, str) or (
        isinstance(content, list) and all(isinstance(part, dict) for part in content))


def _codex_item_whole(item):
    """Whether every field of a completed tool item that the reader goes on to use
    is of the type the interface gives it. A field of another type is never turned
    into text and read (a result given as a string that holds a time is not a
    result), and never read as empty: the item is then one the reader cannot take,
    and the record is incomplete.

    A command: its ``command`` left out, text or a list of text, and its
    ``aggregatedOutput`` left out or text. A tool-server call: ``server`` and
    ``tool`` text that is not empty; ``arguments`` left out or a table; ``result``
    left out or a table, whose ``isError`` is a flag (``_flag``), whose ``content``
    is left out or a list of tables, and whose ``structuredContent`` is left out
    or a table; ``error`` left out or a table. Left out includes null."""
    kind = item.get("type")
    if kind == "commandExecution":
        command, output = item.get("command"), item.get("aggregatedOutput")
        if not (command is None or isinstance(command, str) or (
                isinstance(command, list) and all(isinstance(c, str) for c in command))):
            return False
        return output is None or isinstance(output, str)
    if kind != "mcpToolCall":
        return True
    if any(not isinstance(item.get(key), str) or not item.get(key)
           for key in ("server", "tool")):
        return False
    if not (item.get("arguments") is None or isinstance(item.get("arguments"), dict)):
        return False
    result = item.get("result")
    if result is not None:
        if not isinstance(result, dict) or not _flag(result.get("isError")):
            return False
        content, structured = result.get("content"), result.get("structuredContent")
        if isinstance(content, str) or not _content_whole(content):
            return False
        if not (structured is None or isinstance(structured, dict)):
            return False
    return item.get("error") is None or isinstance(item.get("error"), dict)


def _codex_id(value):
    """A request id as the interface defines one: text that is not empty, or a whole
    number (never a truth value, which compares equal to one)."""
    return (isinstance(value, str) and value != "") or type(value) is int


def _codex_envelope(message):
    """Whether a message is exactly one of the three things the request interface
    sends: a notification (a method in text that is not empty, and no id), a request
    of the provider's own (such a method and an id), or the answer to a request (an
    id, no method, and a result or an error but not both). The definition is whole:
    whatever is not one of these is not read as any of them."""
    if "method" in message:
        method = message["method"]
        if not isinstance(method, str) or not method:
            return False
        return "id" not in message or _codex_id(message["id"])
    if not _codex_id(message.get("id")):
        return False
    return ("result" in message) != ("error" in message)


def parse_codex(messages, times=None):
    """Actions are ordered by when each item started. Items whose started-to-completed
    spans overlap may have run together, so every item in a chain of overlapping spans
    shares one ``batch``: the scorer never orders events inside one batch.

    ``times`` is as in ``parse_claude``: given it, each action whose item was seen
    to start and to complete holds a ``window`` of the two times those were read."""
    times = _stamps(times, len(messages))
    started, completed, order, span = set(), {}, [], {}
    tokens, final, usage_limit, unparsed, elapsed = {}, False, False, 0, None
    failed = False
    # An item with no id, one started or completed twice, or one that completes as a
    # different kind of item than it started as, means the stream is muddled: a later
    # completion would replace an earlier action. The record is then not complete.
    muddled, kinds = False, {}
    for position, message in enumerate(messages):
        if not isinstance(message, dict):
            # A line that could not be read, or is not a message at all, may have
            # been an item: it is never skipped as if it were nothing.
            unparsed += 1
            muddled = True
            continue
        method = message.get("method")
        if not _codex_envelope(message):
            # Not one of the three things a message can be: part of it did not
            # arrive, and what it was (an item notice, perhaps) is not known.
            muddled = True
            continue
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        item = params.get("item") if isinstance(params.get("item"), dict) else None
        if method in ("item/started", "item/completed") and (
                not item or not isinstance(item.get("type"), str) or not item.get("type")):
            # An item notification with no item, or an item of no stated kind, is an
            # action the record does not show.
            muddled = True
            continue
        if method == "item/started" and item and item.get("type") not in CODEX_PLAIN_ITEMS:
            if (not isinstance(item.get("id"), str) or not item.get("id")
                    or item.get("id") in started or item.get("id") in completed):
                muddled = True
                continue
            started.add(item.get("id"))
            kinds[item.get("id")] = item.get("type")
            span.setdefault(item.get("id"), [position, None])
        elif method == "item/completed" and item and item.get("type") not in CODEX_PLAIN_ITEMS:
            if (not isinstance(item.get("id"), str) or not item.get("id")
                    or item.get("id") in completed
                    or kinds.get(item.get("id"), item.get("type")) != item.get("type")
                    or not _codex_item_whole(item)):
                muddled = True
                continue
            completed[item.get("id")] = item
            order.append(item.get("id"))
            span.setdefault(item.get("id"), [position, None])[1] = position
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            tokens = _counts(usage.get("total") if isinstance(usage, dict) else None)
        elif method == "turn/completed":
            final = True
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            error = turn.get("error")
            if error and is_usage_limit(str(error)):
                usage_limit = True
            # A turn that ended in an error, or whose status does not itself say
            # completed (left out included), is not a judged session.
            if error is not None or turn.get("status") != "completed":
                failed = True
        elif method == "error":
            failed = True
            if is_usage_limit(str(params)):
                usage_limit = True
        elif "error" in message and is_usage_limit(str(message.get("error"))):
            usage_limit = True
    order.sort(key=lambda item_id: span[item_id][0])
    actions, group_end, batch = [], -1, None
    for item_id in order:
        begin, end = span[item_id]
        action = _codex_action(0, completed[item_id])
        if action is None:
            continue
        action["seq"] = len(actions) + 1
        if batch is None or begin > group_end:
            batch = action["seq"]
        group_end = max(group_end, end)
        action["batch"] = batch
        if times is not None and item_id in started and end is not None:
            action["window"] = [times[begin], times[end]]
        actions.append(action)
    # Every tool item needs both its start and its completion. One completed with no
    # start has no established position (its span above begins at its completion), so
    # the record is incomplete and the session is not scored on that order.
    complete = final and not muddled and started == set(completed)
    return {"actions": actions, "tokens": tokens, "elapsed_ms": elapsed,
            "complete": complete, "usage_limit": usage_limit, "unparsed": unparsed,
            "failed": failed}

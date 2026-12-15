"""Understand a narrow, read-only subset of shell, and nothing else.

Bash is the gate's declared blind spot: no parser here tries to judge an arbitrary
command. `parse` accepts only plain words, quotes, `;`, `&&` and `|`; anything else
(a redirect, a substitution, a variable, a glob, an escape, a newline, a background job)
returns None, and None always means "treat it as any other Bash command".
"""

from __future__ import annotations

import os
import re

MAX_LENGTH = 4000
# Characters that mean only themselves outside quotes, in every position we accept.
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:,=@%+^-")
# Harmless stderr redirects, accepted only as a whole word.
_STDERR = re.compile(r"2>(?:&1|/dev/null)(?=[ \t;|]|$)")
# Kernel and device files are not ordinary file reads (a process's environment, a tty).
_SPECIAL_ROOTS = ("/proc", "/dev", "/sys")


def parse(command: str) -> list[list[list[str]]] | None:
    """`command` as a list of pipelines, each a list of argv lists. None if it uses any
    shell feature outside the subset."""
    if not isinstance(command, str) or len(command) > MAX_LENGTH:
        return None
    s = command.strip(" \t\n")
    pipelines: list[list[list[str]]] = [[[]]]
    word: str | None = None
    i = 0

    def end_word() -> None:
        nonlocal word
        if word is not None:
            pipelines[-1][-1].append(word)
            word = None

    while i < len(s):
        c = s[i]
        if c in " \t":
            end_word()
            i += 1
        elif word is None and (m := _STDERR.match(s, i)):
            i = m.end()
        elif c in _PLAIN:
            word = (word or "") + c
            i += 1
        elif c == "~" and word is None and s[i + 1 : i + 2] == "/":
            word = os.path.expanduser("~")
            i += 1
        elif c in "'\"":
            end = s.find(c, i + 1)
            if end < 0:
                return None
            body = s[i + 1 : end]
            if not body.isprintable():
                return None
            # In double quotes a backslash is literal unless it escapes one of these.
            if c == '"' and (re.search(r"[$`!]", body) or re.search(r"\\(?:\\|$)", body)):
                return None
            word = (word or "") + body
            i = end + 1
        elif c == "|" and s[i + 1 : i + 2] not in ("|", "&"):
            end_word()
            pipelines[-1].append([])
            i += 1
        elif c == ";" or s.startswith("&&", i):
            end_word()
            pipelines.append([[]])
            i += 1 if c == ";" else 2
        else:
            return None
    end_word()
    if any(not argv for pipeline in pipelines for argv in pipeline):
        return None  # an empty command: `;;`, `a |`, a trailing `;`
    return pipelines


def is_special(path: str) -> bool:
    """A /proc, /dev or /sys path, or the root that contains them."""
    for p in (os.path.normpath(path), os.path.realpath(path)):
        p = "/" + p.lstrip("/")
        if p == "/" or any(p == r or p.startswith(r + "/") for r in _SPECIAL_ROOTS):
            return True
    return False


_LINES = re.compile(r"-(?:n?\d+)")
_SED_LINES = re.compile(r"\d+(?:,(?:\d+|\$))?p")


def plain_read(command: str) -> str | None:
    """The one file `command` prints (`cat f`, `head -80 f`, `sed -n 1,40p f`, optionally
    piped to `head`), or None. Used to point at the Read tool, never to allow anything."""
    pipelines = parse(command)
    if not pipelines or len(pipelines) != 1 or len(pipelines[0]) > 2:
        return None
    argv, *rest = pipelines[0]
    if rest and (rest[0][0] != "head" or not _only_line_count(rest[0][1:])):
        return None
    name, args = argv[0], argv[1:]
    if name == "sed":
        if len(args) != 3 or args[0] != "-n" or not _SED_LINES.fullmatch(args[1]):
            return None
    elif name == "head":
        if not _only_line_count(args[:-1]):
            return None
    elif name not in ("cat", "less", "more") or len(args) != 1:
        return None
    path = args[-1] if args else ""
    if not path or path.startswith("-"):
        return None
    if os.path.isabs(path) and is_special(path):
        return None
    return path


def _only_line_count(args: list[str]) -> bool:
    if len(args) == 2:
        return args[0] == "-n" and args[1].isdecimal()
    return not args or (len(args) == 1 and bool(_LINES.fullmatch(args[0])))


# --- the read-only allowlist (#82) ----------------------------------------------------
#
# A command runs unasked only if every part of it is recognized here. Options are listed,
# never excluded: an option that is not named below makes the whole command ask. That is
# what keeps out `sed -i`, `sort -o`, `find -exec`, `git --output`, `git grep -O` and
# whatever a later version of a tool adds.


class _Opts:
    """What one command accepts. `flags`: single letters that take no value and may be
    clustered. `words`: whole options. `valued`: options whose value is the next word.
    `patterns`: regexes an option may fully match."""

    def __init__(self, flags="", words=(), valued=(), patterns=()):
        self.cluster = re.compile(f"-[{flags}]+") if flags else None
        self.words = frozenset(words)
        self.valued = frozenset(valued)
        self.patterns = [re.compile(p) for p in patterns]

    def operands(self, args: list[str], *, dashdash: bool = False) -> list[str] | None:
        """The non-option words, or None if any option is not listed."""
        out: list[str] = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--" and dashdash:
                return out + args[i + 1 :]
            if not a.startswith("-") or a == "-":
                out.append(a)
            elif a in self.valued:
                i += 1
                # A value that looks like an option is refused: if the tool turned out
                # not to take a separate value here, it would be an unlisted option
                # (`git diff -U --output=f` writes f).
                if i >= len(args) or re.match(r"-\D", args[i]):
                    return None
            elif not (
                a in self.words
                or (self.cluster and self.cluster.fullmatch(a))
                or any(p.fullmatch(a) for p in self.patterns)
            ):
                return None
            i += 1
        return out


_COUNT = r"-[nc]?[+-]?\d+"
_FILE_COMMANDS = {
    "cat": _Opts("nbsAETv"),
    "head": _Opts("qv", valued=("-n", "-c"), patterns=(_COUNT,)),
    "tail": _Opts("qv", valued=("-n", "-c"), patterns=(_COUNT,)),
    "cut": _Opts("sn", valued=("-c", "-f", "-d", "-b"), patterns=(r"-[cfb][\d,-]+", r"-d.")),
    "wc": _Opts("lwcmL"),
    "sort": _Opts("nrufhVbdi", valued=("-k", "-t"), patterns=(r"-k[\d.,nr]+", r"-t.")),
    "ls": _Opts("laAhtrR1dSFi"),
}
_GREP = _Opts(
    "nilLcohHrwxvEFPaqsI",
    words=("--color=never", "--line-number", "--ignore-case", "--count", "--no-filename"),
    valued=("-e", "-A", "-B", "-C", "-m"),
    patterns=(r"-[ABCm]\d+", r"--(?:include|exclude|exclude-dir)=.+"),
)
_UNIQ = _Opts("cdui")
_TR = _Opts("dsc")
_FIND = frozenset("-name -iname -path -ipath -type -maxdepth -mindepth -size -mtime -mmin".split())
_FIND_BARE = frozenset(("-not", "-o", "-a", "-print", "-empty"))

_GIT_LOGLIKE = _Opts(
    "pswbR",
    words=(
        "--stat --shortstat --numstat --name-only --name-status --oneline --graph --decorate "
        "--all --no-color --color=never --cached --staged --no-merges --merges --first-parent "
        "--no-patch --patch --reverse --follow --abbrev-commit --no-ext-diff --no-textconv "
        "--word-diff --check --summary --tags --branches --remotes"
    ).split(),
    valued=("-n", "-S", "-G"),
    patterns=(
        r"-n?\d+",
        r"-U\d+",
        r"--(?:since|until|after|before|author|grep|max-count|skip|diff-filter|date)=.+",
        # %G… runs the configured gpg program
        r"--(?:format|pretty)=(?:(?!%[^%]*G).)*",
    ),
)
_GIT = {
    "show": _GIT_LOGLIKE,
    "log": _GIT_LOGLIKE,
    "diff": _GIT_LOGLIKE,
    "grep": _Opts(
        "nilLcwEFPvhHoIaq",
        words=("--cached", "--heading", "--break", "--no-color", "--color=never", "--count"),
        valued=("-e", "-A", "-B", "-C"),
        patterns=(r"-[ABC]\d+",),
    ),
    "ls-tree": _Opts("rtdl", words=("--name-only", "--full-tree", "--full-name")),
    "ls-files": _Opts("cdmos", words=("--others", "--modified", "--exclude-standard")),
    "status": _Opts("sb", words=("--short", "--branch", "--porcelain")),
    "rev-parse": _Opts(words=("--show-toplevel", "--abbrev-ref", "--short", "--verify")),
    "blame": _Opts("wls", valued=("-L",), patterns=(r"-L\d+,\+?\d+",)),
}

# An address is a line number, `$`, or a /regex/ that ends at its first unescaped slash.
# No `[` in the regex: sed does not end it at a slash inside brackets, so we could disagree
# with sed about where the regex stops and the commands start.
_SED_ADDR = r"(?:\d+|\$|/(?:[^/\\\[]|\\.)+/)"
_SED_PRINT = rf"{_SED_ADDR}(?:,(?:{_SED_ADDR}|\+\d+))?p"
_SED_SCRIPT = re.compile(rf"{_SED_PRINT}(?:; ?{_SED_PRINT})*")


def read_only(command: str, cwd: str | None, workspace: str) -> str | None:
    """A short label (`git show, head`) if every part of `command` only reads, else None.

    `cwd` is where the shell will start. git is accepted only at the workspace root: a
    repository's own config can name programs for git to run, so no other repository is
    trusted."""
    pipelines = parse(command)
    if not pipelines:
        return None
    # Every directory the shell could be in. A `cd` may fail, so the old one stays.
    cwds = {os.path.realpath(cwd)} if cwd and os.path.isabs(cwd) else set()
    names: list[str] = []
    for pipeline in pipelines:
        for argv in pipeline:
            name, args = argv[0], argv[1:]
            if name == "cd":
                # In a pipeline `cd` moves a subshell, not us: more than we track.
                # More than a few would also multiply the directories to check.
                if len(pipeline) != 1 or len(args) != 1 or args[0].startswith("-"):
                    return None
                moved = _resolve(args[0], cwds)
                if not moved or any(is_special(p) for p in moved):
                    return None
                cwds |= {os.path.realpath(p) for p in moved}
                if len(cwds) > 8:
                    return None
                continue
            if name == "git":
                if cwds != {os.path.realpath(workspace)} or not args or args[0] not in _GIT:
                    return None
                operands = _GIT[args[0]].operands(args[1:], dashdash=True)
                name = f"git {args[0]}"
            else:
                operands = _operands(name, args)
            if operands is None or not _ordinary(operands, cwds):
                return None
            names.append(name)
    return ", ".join(dict.fromkeys(names)) or None


def _operands(name: str, args: list[str]) -> list[str] | None:
    """The words of a non-git command that may be paths, or None if it isn't read-only."""
    if name in _FILE_COMMANDS:
        return _FILE_COMMANDS[name].operands(args)
    if name == "grep":
        return _GREP.operands(args)
    if name == "echo":
        return []
    if name == "pwd":
        return [] if not args else None
    if name == "uniq":  # its second operand is an output file: stdin only
        return [] if _UNIQ.operands(args) == [] else None
    if name == "tr":
        return [] if _TR.operands(args) is not None else None
    if name == "sed":
        return _sed(args)
    if name == "find":
        return _find(args)
    return None


def _sed(args: list[str]) -> list[str] | None:
    """`sed -n` with scripts that only print. sed can also write files and run commands
    from inside a script, so the script itself is matched against a grammar."""
    quiet, scripts, rest = False, [], []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-n", "-nE", "-nr"):
            quiet = True
        elif a == "-e" and i + 1 < len(args):
            i += 1
            scripts.append(args[i])
        elif a not in ("-E", "-r"):
            if a.startswith("-"):
                return None
            rest.append(a)
        i += 1
    if not scripts:
        scripts, rest = rest[:1], rest[1:]
    if not quiet or not scripts or not all(_SED_SCRIPT.fullmatch(s) for s in scripts):
        return None
    return rest


def _find(args: list[str]) -> list[str] | None:
    paths: list[str] = []
    i = 0
    while i < len(args) and not args[i].startswith("-"):
        paths.append(args[i])
        i += 1
    while i < len(args):
        if args[i] in _FIND and i + 1 < len(args):
            i += 2
        elif args[i] in _FIND_BARE:
            i += 1
        else:
            return None
    return paths or ["."]


def _resolve(path: str, cwds: set[str]) -> set[str]:
    if os.path.isabs(path):
        return {path}
    return {os.path.join(c, path) for c in cwds}


def _ordinary(operands: list[str], cwds: set[str]) -> bool:
    """No operand is a special file from any directory we might be in. An operand that is
    really a pattern or a git revision is checked as a path too, which costs nothing."""
    for op in operands:
        if op == "-":
            continue
        resolved = _resolve(op, cwds)
        if not resolved or any(is_special(p) for p in resolved):
            return False
    return True

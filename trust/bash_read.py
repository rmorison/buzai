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

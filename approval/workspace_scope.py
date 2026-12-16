"""Workspace-scoped exception for unattended turns.

A dispatched worker must not run destructive commands, but it does have to clean up
inside the workspace it was given. This module answers one narrow question: does a
command consist of a single destructive invocation whose *every* target is an absolute
path that resolves inside an allowed root (``$HERMES_KANBAN_WORKSPACE`` or the Hermes
scratch dir)?

It answers False -- deny by default, never guess -- whenever it cannot prove that:

* the command is one simple invocation (no pipes, ``&&``/``;``, substitutions,
  globs or redirections; a compound command can smuggle a second destructive step
  past a path check on the first),
* the destructive command's targets are readable as operands (flags and mode/owner
  tokens stripped only where that is unambiguous), and
* every target is absolute and resolves inside an allowed root.

Relative targets are refused on purpose: the guard runs in the gateway process while
the shell may run in a different cwd, so resolving a relative path against the
process cwd would be a guess. A wrong guess is an escape, not a convenience.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

_WORKSPACE_ENV = "HERMES_KANBAN_WORKSPACE"
_SCRATCH_ENV = "HERMES_SCRATCH_DIR"
_HERMES_HOME_ENV = "HERMES_HOME"

# Programs whose operands are paths, not flags or modes. `rmdir` is listed because it
# removes a directory without -r; the path rule is the same.
_DESTRUCTIVE_PROGRAMS = {"rm", "rmdir", "chmod", "chown", "find"}

# Short option letters `rm`/`rmdir` accept that do not consume a following operand.
_RM_FLAGS = set("rfRiDvneI")

# chmod/chown long options; `--reference` and `--owner` consume a value.
_CHMOD_LONG_OPTIONS = {
    "recursive", "changes", "verbose", "silent", "quiet", "preserve-root",
    "no-preserve-root", "reference", "filesystem",
}
_CHOWN_LONG_OPTIONS = {
    "recursive", "changes", "verbose", "silent", "quiet", "reference",
    "dereference", "no-dereference", "from", "group", "owner", "physical",
}

# Anything that makes the command line more than one plain invocation, or makes an
# operand unresolvable without guessing.
_UNPROOVABLE = re.compile(r"\$\(|\$\{|`|[;&|<>\n]|\*|\?|\[|\]|\{")


def _allowed_roots() -> list[Path]:
    """Roots a dispatched command may clean inside: the workspace and Hermes scratch."""
    roots: list[Path] = []
    for var in (_WORKSPACE_ENV, _SCRATCH_ENV):
        value = os.environ.get(var)
        if value:
            roots.append(Path(value))
    home = os.environ.get(_HERMES_HOME_ENV) or os.path.expanduser("~/.hermes")
    roots.append(Path(home) / "cache" / "scratch")
    # The canonical scratch is <hermes_home>/cache/scratch (see hermes_constants.get_scratch_dir).
    # Build it directly: a guard must not create directories or read install manifests as a side
    # effect of deciding whether a command is safe.
    resolved: list[Path] = []
    for root in roots:
        try:
            root = root.resolve()
        except (OSError, RuntimeError):
            continue
        if root not in resolved:
            resolved.append(root)
    return resolved


def _looks_like_chmod_mode(token: str) -> bool:
    """True for `777`, `0755`, `a+rw`, `u+x`, `+x` -- the tokens chmod takes before paths."""
    if re.fullmatch(r"[0-7]{3,4}", token):
        return True
    if re.fullmatch(r"[ugoa]*[+-=][rwxXst]*", token):
        return True
    return bool(re.fullmatch(r"[+-][rwxXst]+", token))


def _rm_targets(argv: list[str]) -> list[str] | None:
    """Operands of `rm`/`rmdir`, or None when they cannot be read unambiguously."""
    paths: list[str] = []
    index = 1
    after_delimiter = False
    while index < len(argv):
        token = argv[index]
        if after_delimiter:
            paths.append(token)
            index += 1
            continue
        if token == "--":
            after_delimiter = True
            index += 1
            continue
        if token.startswith("-") and token != "-":
            if token.startswith("--"):
                if token[2:] not in {
                    "recursive", "force", "one-file-system", "preserve-root",
                    "no-preserve-root", "interactive", "dir", "verbose", "version",
                    "help",
                }:
                    return None
            elif any(char not in _RM_FLAGS for char in token[1:]):
                return None
            index += 1
            continue
        paths.append(token)
        index += 1
    return paths or None


def _chmod_targets(argv: list[str]) -> list[str] | None:
    """Operands of chmod/chown, or None when the mode/owner token is ambiguous."""
    is_chown = argv[0] == "chown"
    long_options = _CHOWN_LONG_OPTIONS if is_chown else _CHMOD_LONG_OPTIONS
    tokens = argv[1:]
    index = 0
    while index < len(tokens) and tokens[index].startswith("-") and tokens[index] != "-":
        token = tokens[index]
        if token.startswith("--"):
            name = token[2:]
            if name not in long_options:
                return None
            if name in {"reference", "from"} and index + 1 < len(tokens):
                index += 2  # consumes its value
                continue
            index += 1
            continue
        index += 1  # short flag cluster (-R, -Rv, -Rc)
    operands = tokens[index:]
    if not operands:
        return None
    if not is_chown and _looks_like_chmod_mode(operands[0]):
        operands = operands[1:]  # chmod <mode> <paths...>
    elif is_chown:
        if len(operands) < 2:
            # `chown owner` is invalid; a single operand is ambiguous between owner
            # and file, so refuse rather than guess.
            return None
        operands = operands[1:]  # chown <owner[:group]> <paths...>
    return operands or None


def _find_targets(argv: list[str]) -> list[str] | None:
    """Start paths of `find`, but only when the expression provably deletes them.

    GNU find takes paths before the expression, so the leading non-option tokens are
    the start points. Anything else (`-exec`, `-print` without `-delete`, a leading
    option) is refused: the deletion is not provably scoped to those paths.
    """
    paths: list[str] = []
    for token in argv[1:]:
        if token == "-delete":
            return paths or None
        if token.startswith("-"):
            return None
        paths.append(token)
    return None  # no -delete: nothing provably removed


def _destructive_targets(command: str) -> list[str] | None:
    """Absolute targets of a single destructive command, or None if not provable."""
    if _UNPROOVABLE.search(command):
        return None
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return None
    if not argv:
        return None
    program = os.path.basename(argv[0])
    if program in {"rm", "rmdir"}:
        targets = _rm_targets(argv)
    elif program in {"chmod", "chown"}:
        targets = _chmod_targets(argv)
    elif program == "find":
        targets = _find_targets(argv)
    else:
        return None
    if not targets:
        return None
    return targets


def _inside_roots(target: str, roots: list[Path]) -> Path | None:
    """Resolve *target* against the filesystem and return it when it is under a root."""
    if not target or "\x00" in target:
        return None
    expanded = os.path.expandvars(target)
    if "$" in expanded:  # an unset variable would silently become a relative path
        return None
    if expanded.startswith("~"):
        expanded = os.path.expanduser(expanded)
        if expanded.startswith("~"):
            return None
    path = Path(expanded)
    if not path.is_absolute():
        # Relative targets depend on the shell's cwd, which the guard cannot see.
        return None
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return None
    for root in roots:
        if resolved == root or root in resolved.parents:
            return resolved
    return None


def workspace_scoped_destructive(command: str) -> bool:
    """True only when *command* is a single destructive invocation whose targets all
    resolve inside the dispatched workspace or the Hermes scratch dir.

    The result is conservative by construction: an unparseable, compound, globbed or
    relative-target command is False, so the caller falls through to the deny path
    instead of guessing that the command was safe.
    """
    targets = _destructive_targets(command)
    if targets is None:
        return False
    roots = _allowed_roots()
    return all(_inside_roots(target, roots) for target in targets)
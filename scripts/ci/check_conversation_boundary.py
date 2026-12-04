"""Reject conversation reads that bypass the ConversationStore contract.

Two rules, both exact — the tree satisfies each one today, and each one is a pin on something that could silently
regress:

``legacy-shim``
    ``hermes_state`` — the pre-contract ``SessionDB`` monolith, kept importable as a deprecated shim until v0.26.0
    (contract §14) — may only be imported by its own modules and by the single place that must hand a genuine
    ``SessionDB`` to a third-party context engine. Every other conversation caller reads through
    ``hermes_state_store``. Without this rule the shim is a standing invitation to add the next direct read.

``single-door``
    A profile's store is opened as ``conversation_store(profile=..., read_only=...)``. Constructing
    ``SqliteConversationStore``/``open_conversation_store``/``open_store`` directly outside the storage layer is
    rejected: direct construction forces the caller to re-derive where the store lives, and that re-derivation is
    what this migration removes. ``tests/`` is exempt — a test seeds an exact file on purpose.

    This is one door for the flat contract, not one door for the repository. ``open_persistence`` /
    ``open_persistence_reader`` (78 modules: the gateway, the TUI, tools, subagents) hand out the repository
    aggregate — ``store.sessions``, ``store.messages`` — which is the interface the runtime is written against, and
    it resolves the same profile scope. Those callers are compliant; what is not is reaching past either door into
    a store file.

What this does **not** claim: raw SQL in maintenance, backup and admin modules. ``hermes_cli/backup_*``,
``hermes_cli/data_cleanup*``, ``gateway/hosted_rooms_legacy_import.py`` and the code-health toolkit open files by
path because their job is the file, not the rows; ``scripts/ci/check_backend_imports.py`` already keeps all of them
off ``persistence.sqlite``. A file-level "no ``sqlite3.connect``" rule was tried and dropped: 14 modules would need
exemptions to say what the backend-imports gate already says, and a guard that noisy gets switched off.

Run: ``python scripts/ci/check_conversation_boundary.py [--root DIR]`` — wired as ``conversation-boundary`` in
``scripts/check`` and in ``.github/workflows/lint.yml``.
"""

from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path

_LEGACY = "hermes_state"
#: The shim's own modules: the monolith, its writer registry, and the contract that replaced them.
_LEGACY_OWNERS = ("hermes_state.py", "hermes_state_registry.py", "hermes_state_store.py")
_LEGACY_ALLOWED: dict[str, str] = {
    "agent/conversation_compression.py":
        "a plugin context engine is outside code written against SessionDB, so it is handed the deprecated shim on the "
        "same profile's store (context_engine_session_db)",
    "evals/sibling_prompt_cache/worker.py":
        "the probe pins one exact state.db file to isolate a prompt-cache run; SessionDB is the only public way to "
        "name a file, and it opens that file's contract store and nothing else",
}

_DOOR = "conversation_store"
#: Names that reach a store file without going through the door.
_DIRECT_OPENERS = ("SqliteConversationStore", "open_conversation_store", "open_store")
#: Modules that legitimately build the storage layer itself.
_STORAGE_OWNERS = ("hermes_state_store.py", "persistence/", "persistence_assembly.py")

_SKIP_DIRS = {"venv", "node_modules", "__pycache__", "tests"}


def _iter_python_files(root: Path):
    """Every ``.py`` file under ``root`` outside the skipped trees (dot-directories included: ``.worktrees`` is a full
    checkout, and treating a sibling worktree as first-party source reported 200+ phantom offenders)."""
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames
                             if name not in _SKIP_DIRS and not name.startswith("."))
        for name in sorted(filenames):
            if name.endswith(".py"):
                yield Path(directory) / name


def legacy_import_lines(source: str) -> list[int]:
    """Line numbers where ``source`` imports :mod:`hermes_state` (or one of its submodules)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == _LEGACY or alias.name.startswith(_LEGACY + ".")
                   for alias in node.names):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if (node.module or "") == _LEGACY or (node.module or "").startswith(_LEGACY + "."):
                lines.append(node.lineno)
    return sorted(set(lines))


def direct_open_lines(source: str) -> list[int]:
    """Line numbers where ``source`` opens a store without the door: a call to a direct opener."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in _DIRECT_OPENERS:
            lines.append(node.lineno)
    return sorted(set(lines))


def find_offenders(root: Path) -> tuple[list[tuple[str, int, str]], set[str]]:
    """``(path, line, rule)`` for every violation, plus the allowlist entries that are still present.

    A stale entry is reported so a rule cannot rot into a lie: an exception for a file that no longer imports the
    shim is an exception nobody can evaluate.
    """
    root = root.resolve()
    if not root.is_dir():
        raise ValueError(f"repository root is not a directory: {root}")
    offenders: list[tuple[str, int, str]] = []
    seen_allowed: set[str] = set()
    for path in _iter_python_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        if rel not in _LEGACY_OWNERS and _LEGACY in source:
            import_lines = legacy_import_lines(source)
            if import_lines and rel in _LEGACY_ALLOWED:
                seen_allowed.add(rel)
            elif import_lines:
                offenders.extend((rel, line, "legacy-shim") for line in import_lines)
        if not rel.startswith(_STORAGE_OWNERS):
            offenders.extend((rel, line, "single-door") for line in direct_open_lines(source))
    return offenders, seen_allowed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reject conversation reads that bypass the ConversationStore contract.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2],
                        help="repository root to inspect (default: this checkout)")
    args = parser.parse_args(argv)
    try:
        offenders, allowed_seen = find_offenders(args.root)
    except ValueError as exc:
        parser.error(str(exc))
    for rel in sorted(set(_LEGACY_ALLOWED) - allowed_seen):
        print(f"::warning::{rel} is listed in this checker's allowlist but no longer imports {_LEGACY} — drop the entry")
    if offenders:
        for rule in ("legacy-shim", "single-door"):
            hits = [(rel, line) for rel, line, found in offenders if found == rule]
            if not hits:
                continue
            if rule == "legacy-shim":
                print(f"::error::{_LEGACY} is imported outside the shim; read through hermes_state_store instead")
            else:
                print(f"::error::a store is opened without the door; call {_DOOR}() from hermes_state_store instead")
            for rel, line in hits:
                print(f"  {rel}:{line}")
        return 1
    print(f"conversation boundary ok: one shim, one door ({len(_LEGACY_ALLOWED)} documented exception(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

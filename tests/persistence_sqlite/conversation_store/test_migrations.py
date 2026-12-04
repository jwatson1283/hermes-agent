"""Schema history through the contract handle: forward migration, refusing to migrate backwards, repair, idempotence.

The store issues no DDL of its own — ``create=True`` opens the repository eagerly, and the repository reconciles the
file to ``SCHEMA_SQL``. What these tests pin is the *contract-visible* consequence of that: a writable open brings an
older file up to the build's version and keeps every row, a read-only open leaves the file exactly as it found it
(§1.5), and a file written by a newer build is never stamped back down.

Every assertion is made against the file on disk — ``schema_version``, ``PRAGMA table_info``, ``sqlite_master`` —
not against the store's report of itself. "The store says 34" and "the file is 34" are different claims, and migration
bugs only ever show up in the second one.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from hermes_state_store import SCHEMA_VERSION, open_conversation_store

#: How far behind the build the simulated old file is. Relative, not literal, so bumping ``SCHEMA_VERSION`` keeps the
#: file genuinely "older" instead of silently turning this into a same-version no-op.
_VERSIONS_BEHIND = 4

_TRANSCRIPT = ["first turn", "second turn", "third turn"]


def _connect(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(db_path)


def _version(db_path: Path) -> int:
    """The version the *file* records (0 when it has never been initialized)."""
    connection = _connect(db_path)
    try:
        row = connection.execute("SELECT version FROM schema_version").fetchone()
    finally:
        connection.close()
    return int(row[0]) if row else 0


def _columns(db_path: Path, table: str) -> set[str]:
    connection = _connect(db_path)
    try:
        return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
    finally:
        connection.close()


def _indexes(db_path: Path) -> set[str]:
    connection = _connect(db_path)
    try:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
    finally:
        connection.close()


def _execute(db_path: Path, *statements: str) -> None:
    connection = _connect(db_path)
    try:
        for statement in statements:
            connection.execute(statement)
        connection.commit()
    finally:
        connection.close()


def _droppable_session_column(db_path: Path) -> str:
    """A ``sessions`` column that no index and no trigger mentions, so ``ALTER TABLE ... DROP COLUMN`` is legal.

    Measured on this schema: ``display_name`` and ``last_read_at`` are both named in the
    ``sessions_list_revision_update`` trigger, and SQLite refuses to drop them with "error in trigger ... after drop
    column". Choosing from the live catalog rather than hardcoding one column keeps the test alive when the schema
    grows instead of decaying into a skip.
    """

    connection = _connect(db_path)
    try:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(sessions)")]
        dependants = " ".join(
            row[0] or ""
            for row in connection.execute(
                "SELECT sql FROM sqlite_master WHERE type IN ('index', 'trigger') AND sql IS NOT NULL"
            )
        )
    finally:
        connection.close()

    for column in reversed(columns):
        if column == "id" or re.search(rf"\b{re.escape(column)}\b", dependants):
            continue
        return column
    raise AssertionError(
        "no droppable column on sessions; the migration test needs a new subject column"
    )


def _seed_and_downgrade(store_home: Path) -> tuple[Path, str, str]:
    """Build a current store, seed a transcript, then age the file: older version, one column and one index gone."""

    db_path = store_home / "state.db"
    handle = open_conversation_store(db_path)
    try:
        handle.create_session(
            "old-session", "cli", title="Old Session", model="test-model"
        )
        handle.append_messages(
            "old-session",
            [{"role": "user", "content": text} for text in _TRANSCRIPT],
        )
    finally:
        handle.close()

    column = _droppable_session_column(db_path)
    _execute(
        db_path,
        f"UPDATE schema_version SET version = {SCHEMA_VERSION - _VERSIONS_BEHIND}",
        "DROP INDEX idx_messages_session_active",
        f'ALTER TABLE sessions DROP COLUMN "{column}"',
    )
    return db_path, column, "idx_messages_session_active"


def test_a_writable_open_brings_an_older_file_up_to_the_build_version(
    store_home: Path,
) -> None:
    db_path, column, index = _seed_and_downgrade(store_home)
    assert _version(db_path) == SCHEMA_VERSION - _VERSIONS_BEHIND
    assert column not in _columns(db_path, "sessions")

    handle = open_conversation_store(db_path)
    try:
        assert handle.schema_version() == SCHEMA_VERSION
    finally:
        handle.close()

    assert _version(db_path) == SCHEMA_VERSION, (
        "a writable open must leave the file stamped at the build version"
    )
    assert column in _columns(db_path, "sessions"), (
        "the declared column must be reconciled back"
    )
    assert index in _indexes(db_path), "the declared index must be reconciled back"


def test_migrating_an_older_file_preserves_its_transcript(store_home: Path) -> None:
    """The upgrade rewrites the schema, not the conversation: rows, counters and ids come through untouched."""

    db_path, _column, _index = _seed_and_downgrade(store_home)
    handle = open_conversation_store(db_path)
    try:
        before_messages = handle.get_messages("old-session", include_inactive=True)
        before_session = handle.get_session("old-session")
        assert before_session is not None
        before_revision = handle.conversation_revision("old-session")
        before_count = handle.message_count("old-session")
    finally:
        handle.close()

    # A second open is the upgrade path a caller actually hits: the file is already current, so this must be a no-op.
    reopened = open_conversation_store(db_path)
    try:
        assert [
            row["content"] for row in reopened.get_messages("old-session")
        ] == _TRANSCRIPT
        assert reopened.message_count("old-session") == before_count == len(_TRANSCRIPT)
        assert reopened.conversation_revision("old-session") == before_revision
        after_session = reopened.get_session("old-session")
        assert after_session is not None
        for field in ("id", "source", "title", "model", "started_at", "message_count"):
            assert after_session[field] == before_session[field], field
        assert [row["id"] for row in reopened.get_messages("old-session")] == [
            row["id"] for row in before_messages
        ], "message ids are stable across the upgrade"
    finally:
        reopened.close()


def test_a_read_only_open_leaves_an_older_file_unmigrated(store_home: Path) -> None:
    """§1.5: a reader never migrates or heals the file it opens — the writer owns that, alone."""

    db_path, column, index = _seed_and_downgrade(store_home)
    old_version = SCHEMA_VERSION - _VERSIONS_BEHIND

    reader = open_conversation_store(db_path, read_only=True)
    try:
        # Reads still work on the un-migrated file: the columns and indexes a query needs are all still there.
        assert [
            row["content"] for row in reader.get_messages("old-session")
        ] == _TRANSCRIPT
        assert reader.schema_version() == old_version
    finally:
        reader.close()

    assert _version(db_path) == old_version, "the reader stamped the file"
    assert column not in _columns(db_path, "sessions"), (
        "the reader reconciled the schema"
    )
    assert index not in _indexes(db_path), "the reader rebuilt an index"


def test_a_file_from_a_newer_build_is_not_stamped_down(store_home: Path) -> None:
    """A downgraded binary must not claim an unknown file is current and start writing its older shape into it."""

    db_path = store_home / "state.db"
    handle = open_conversation_store(db_path)
    try:
        handle.create_session("future", "cli")
        handle.append_message(
            "future", {"role": "user", "content": "written by a newer release"}
        )
    finally:
        handle.close()

    future_version = SCHEMA_VERSION + 5
    _execute(db_path, f"UPDATE schema_version SET version = {future_version}")

    reopened = open_conversation_store(db_path)
    try:
        assert reopened.schema_version() == future_version, (
            "the older build stamped a newer file down"
        )
        health = reopened.health()
        assert health.schema_version == future_version
        assert health.ok is True, "an unknown-but-sound file is still readable"
        assert [row["content"] for row in reopened.get_messages("future")] == [
            "written by a newer release"
        ]
    finally:
        reopened.close()

    assert _version(db_path) == future_version


def test_health_reports_the_version_the_file_records(store_home: Path) -> None:
    """``health()`` describes the file, not the build; doctor and status read it to spot a half-finished upgrade."""

    db_path = store_home / "state.db"
    handle = open_conversation_store(db_path)
    try:
        assert (
            handle.health().schema_version == SCHEMA_VERSION == handle.schema_version()
        )
    finally:
        handle.close()

    behind = SCHEMA_VERSION - 1
    _execute(db_path, f"UPDATE schema_version SET version = {behind}")
    stale = open_conversation_store(db_path, read_only=True)
    try:
        assert stale.health().schema_version == behind
        assert stale.schema_version() == behind
    finally:
        stale.close()


def test_a_missing_version_row_is_repaired_without_losing_rows(
    store_home: Path,
) -> None:
    """A store whose ``schema_version`` row was lost (an interrupted build, a hand-repaired file) still opens."""

    db_path = store_home / "state.db"
    handle = open_conversation_store(db_path)
    try:
        handle.create_session("salvage", "cli")
        handle.append_message("salvage", {"role": "user", "content": "still mine"})
    finally:
        handle.close()

    _execute(db_path, "DELETE FROM schema_version")
    assert _version(db_path) == 0

    recovered = open_conversation_store(db_path)
    try:
        assert recovered.schema_version() == SCHEMA_VERSION
        assert [row["content"] for row in recovered.get_messages("salvage")] == [
            "still mine"
        ]
    finally:
        recovered.close()

    assert _version(db_path) == SCHEMA_VERSION


def test_a_zero_byte_file_is_preserved_beside_the_fresh_store(store_home: Path) -> None:
    """An empty file is a damaged store, not an empty one: the bytes are kept, and the suffix names the reason.

    Measured: the backup lands as ``state.db.zeroed-<stamp>.bak``, which is a different suffix from the
    ``state.db.notadb-<stamp>.bak`` a garbage file gets — the operator can tell the two failures apart.
    """

    db_path = store_home / "state.db"
    db_path.write_bytes(b"")

    handle = open_conversation_store(db_path)
    try:
        assert handle.schema_version() == SCHEMA_VERSION
        assert handle.list_sessions() == []
    finally:
        handle.close()

    backups = sorted(store_home.glob("state.db.zeroed-*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"", "the original bytes must survive the repair"
    assert db_path.exists(), "a fresh store takes the original name"


def test_reopening_a_current_file_changes_nothing(store_home: Path) -> None:
    """Migration is idempotent: opening a current file must not rewrite rows, counters or the version."""

    db_path = store_home / "state.db"
    handle = open_conversation_store(db_path)
    try:
        handle.create_session("stable", "cli")
        handle.append_messages(
            "stable",
            [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "two"},
            ],
        )
        handle.set_title("stable", "Stable", source="user")
        before = (
            handle.get_session("stable"),
            handle.get_messages("stable", include_inactive=True),
            handle.conversation_revision("stable"),
            handle.health().page_count,
        )
    finally:
        handle.close()

    for _ in range(3):
        reopened = open_conversation_store(db_path)
        try:
            assert (
                reopened.get_session("stable"),
                reopened.get_messages("stable", include_inactive=True),
                reopened.conversation_revision("stable"),
                reopened.health().page_count,
            ) == before
        finally:
            reopened.close()

    assert _version(db_path) == SCHEMA_VERSION


def test_a_fresh_store_lands_on_the_build_version(store_home: Path, store: Any) -> None:
    """The baseline the rest of these tests move away from."""

    assert store.schema_version() == SCHEMA_VERSION
    assert _version(store_home / "state.db") == SCHEMA_VERSION
    assert {"id", "source", "title"} <= _columns(store_home / "state.db", "sessions")

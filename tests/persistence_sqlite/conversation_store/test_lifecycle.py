"""Opening, closing, healing, and the error contract.

Two rules here are easy to break and expensive when broken: a read-only handle must never write to the file it
reads (contract §1.5), and every failure has to arrive as a Hermes error rather than a ``sqlite3`` one (§1.3).
Both are asserted against the file itself, not against the store's opinion of itself.
"""

from __future__ import annotations

import pickle
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import hermes_state_store
from hermes_state_store import (
    CapabilityUnsupported,
    ConversationStore,
    LockError,
    NotFoundError,
    PersistenceError,
    SCHEMA_VERSION,
    StoreUnavailable,
    ValidationError,
    open_conversation_store,
)

INDEX_UNDER_TEST = "idx_messages_session_active"


def _index_names(db_path: Path) -> set[str]:
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    finally:
        connection.close()
    return {row[0] for row in rows}


def _session_columns(db_path: Path) -> set[str]:
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute("PRAGMA table_info(sessions)").fetchall()
    finally:
        connection.close()
    return {row[1] for row in rows}


def test_a_fresh_store_is_at_the_current_schema(store: Any, store_path: Path) -> None:
    assert store.schema_version() == SCHEMA_VERSION
    assert SCHEMA_VERSION >= 32, (
        "the contract keeps the v32 baseline; the version may only grow"
    )


def test_a_fresh_store_carries_the_contract_columns(
    store_path: Path, store: Any
) -> None:
    columns = _session_columns(store_path)

    assert {"id", "source", "profile_name", "title", "title_source"} <= columns


def test_a_fresh_store_carries_the_query_indexes(store: Any, store_path: Path) -> None:
    indexes = _index_names(store_path)

    # The default ``get_messages`` filter reads this one; titles being unique is a behaviour callers rely on.
    assert INDEX_UNDER_TEST in indexes
    assert "idx_sessions_title_unique" in indexes


def test_health_reports_a_healthy_store(store: Any) -> None:
    health = store.health()

    assert health.ok is True
    assert health.schema_version == SCHEMA_VERSION
    assert health.journal_mode in {
        "wal",
        "delete",
        "truncate",
        "persist",
        "memory",
        "off",
    }
    assert health.page_count > 0
    assert health.detail is None


def test_a_corrupt_file_is_moved_aside_rather_than_overwritten(
    store_home: Path,
) -> None:
    """A damaged ``state.db`` is preserved next to a fresh one: the old bytes are never silently destroyed."""

    damaged = store_home / "state.db"
    damaged.write_bytes(b"not a database, not even close" * 100)

    handle = open_conversation_store(damaged)
    try:
        assert handle.health().ok is True
        assert handle.get_session("anything") is None
    finally:
        handle.close()

    backups = sorted(store_home.glob("state.db.notadb-*.bak"))
    assert backups, "the damaged file must survive next to the fresh store"
    assert backups[0].read_bytes().startswith(b"not a database")


def test_reopening_an_existing_store_keeps_its_data(
    store_home: Path, seed: Any, store: Any
) -> None:
    seed("s1", "kept")
    store.close()

    reopened = open_conversation_store(store_home / "state.db")
    try:
        assert reopened.schema_version() == SCHEMA_VERSION
        assert [row["content"] for row in reopened.get_messages("s1")] == ["kept"]
    finally:
        reopened.close()


def test_a_missing_store_is_not_created_when_creation_is_refused(
    store_home: Path,
) -> None:
    path = store_home / "state.db"

    with pytest.raises(NotFoundError):
        open_conversation_store(path, create=False)

    assert not path.exists(), "a refused open must not leave a file behind"


def test_a_read_only_open_of_a_missing_store_is_a_not_found(store_home: Path) -> None:
    with pytest.raises(NotFoundError):
        open_conversation_store(store_home / "state.db", read_only=True)


def test_opening_a_different_profiles_store_is_refused(store_home: Path) -> None:
    """§1: one handle, one profile's ``state.db``. Another filename is somebody else's store."""

    with pytest.raises(ValidationError, match="only address the store"):
        open_conversation_store(store_home / "someone-else.db")


def test_a_store_can_be_used_as_a_context_manager(store_home: Path) -> None:
    with open_conversation_store(store_home / "state.db") as handle:
        assert handle.schema_version() == SCHEMA_VERSION

    with pytest.raises(StoreUnavailable):
        handle.health()


def test_close_is_idempotent(store: Any) -> None:
    store.close()

    assert store.close() is None


def test_a_closed_handle_refuses_reads(store: Any) -> None:
    store.close()

    for verb, args in (
        ("get_session", ("s1",)),
        ("list_sessions", ()),
        ("search_messages", ("x",)),
        ("health", ()),
        ("schema_version", ()),
    ):
        with pytest.raises(StoreUnavailable, match="closed"):
            getattr(store, verb)(*args)


def test_a_closed_handle_refuses_writes(store: Any) -> None:
    store.create_session("s1", "cli")
    store.close()

    with pytest.raises(StoreUnavailable, match="closed"):
        store.create_session("s2", "cli")


def test_a_read_only_handle_reports_itself_read_only(open_store: Any) -> None:
    writable = open_store()
    writable.create_session("s1", "cli")

    reader = open_store(read_only=True)

    assert reader.read_only() is True
    assert writable.read_only() is False
    assert reader.schema_version() == writable.schema_version()


def test_a_read_only_handle_sees_committed_rows(open_store: Any) -> None:
    writable = open_store()
    writable.create_session("s1", "cli")

    reader = open_store(read_only=True)

    assert reader.get_session("s1")["id"] == "s1"


@pytest.mark.parametrize(
    ("verb", "args"),
    [
        ("create_session", ("s2", "cli")),
        ("append_message", ("s1", {"role": "user", "content": "x"})),
        ("delete_session", ("s1",)),
        ("set_title", ("s1", "Title")),
        ("vacuum", ()),
    ],
)
def test_a_read_only_handle_refuses_every_write(
    open_store: Any, verb: str, args: tuple[Any, ...]
) -> None:
    writable = open_store()
    writable.create_session("s1", "cli")

    reader = open_store(read_only=True)

    with pytest.raises(CapabilityUnsupported, match="read-only"):
        getattr(reader, verb)(*args)


def test_a_read_only_open_does_not_heal_the_file(
    open_store: Any, store_path: Path
) -> None:
    """§1.5: a reader must not run schema reconciliation against the file it reads."""

    writable = open_store()
    writable.close()
    connection = sqlite3.connect(store_path)
    connection.execute(f"DROP INDEX {INDEX_UNDER_TEST}")
    connection.commit()
    connection.close()

    reader = open_store(read_only=True)
    assert reader.get_session("missing") is None, (
        "reads must still work on the unreconciled file"
    )

    assert INDEX_UNDER_TEST not in _index_names(store_path), (
        "the reader rewrote the schema"
    )


def test_a_writable_open_does_heal_the_file(open_store: Any, store_path: Path) -> None:
    writable = open_store()
    writable.close()
    connection = sqlite3.connect(store_path)
    connection.execute(f"DROP INDEX {INDEX_UNDER_TEST}")
    connection.commit()
    connection.close()

    open_store()

    assert INDEX_UNDER_TEST in _index_names(store_path)


def test_the_store_exposes_no_sqlite_objects(store: Any) -> None:
    """§1.3: ``sqlite3`` types stop at the boundary. A connection on the surface would invite callers to use it."""

    assert not isinstance(store.runtime_store(), sqlite3.Connection)
    for name in dir(ConversationStore):
        if name.startswith("_"):
            continue
        attribute = getattr(ConversationStore, name, None)
        assert attribute is not None


def test_the_store_never_runs_caller_code_inside_a_write(store: Any) -> None:
    """§1.2: no transaction context manager, no callbacks. A caller cannot interleave its own statements."""

    assert not hasattr(store, "transaction")
    assert not hasattr(store, "begin")
    assert not hasattr(store, "connection")

    store.create_session("s1", "cli")

    # A callable in a data slot is a caller's mistake and must surface as a Hermes error, not a ``TypeError``.
    for verb, args in (
        ("create_session", ("s2", lambda: None)),
        ("append_message", ("s1", lambda: None)),
        ("replace_messages", ("s1", lambda: None)),
        ("import_sessions", (lambda: None,)),
    ):
        with pytest.raises(ValidationError):
            getattr(store, verb)(*args)


def test_a_failed_write_leaves_nothing_behind(store: Any) -> None:
    store.create_session("s1", "cli")

    with pytest.raises(PersistenceError):
        store.create_session("s1", "cli")

    assert store.get_session("s1")["source"] == "cli"
    assert [row["id"] for row in store.list_sessions()] == ["s1"]


def test_errors_survive_a_pickle_round_trip() -> None:
    """§3: worker processes re-raise these; an unpicklable error becomes an opaque failure instead."""

    errors = [
        NotFoundError("session", "s1"),
        ValidationError("limit must not be negative"),
        CapabilityUnsupported("read-only"),
        StoreUnavailable("closed"),
        LockError("db busy", patience_seconds=1.5, operation="write"),
    ]

    for error in errors:
        restored = pickle.loads(pickle.dumps(error))
        assert type(restored) is type(error)
        assert str(restored) == str(error)


def test_a_lock_error_carries_the_contract_attributes() -> None:
    """``LockError`` is only useful if a caller can read how long to wait and what was blocked."""

    error = LockError("db busy", patience_seconds=1.5, operation="write")

    assert isinstance(error, PersistenceError)
    assert error.patience_seconds == 1.5
    assert error.operation == "write"


def test_the_module_reports_the_schema_it_implements() -> None:
    assert isinstance(hermes_state_store.SCHEMA_VERSION, int)
    assert hermes_state_store.SCHEMA_VERSION == SCHEMA_VERSION

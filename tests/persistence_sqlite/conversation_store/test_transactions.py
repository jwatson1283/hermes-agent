"""Transaction expectations at the contract boundary.

§1.2 says a caller never holds a transaction: every method is one committed unit, there is no handle to resume a
half-finished write from, and no callback runs inside one. What that buys callers is the four properties asserted
here, all observed from *outside* the store:

* **Commit per call.** A row written through one handle is visible to another handle the moment the call returns —
  no ambient transaction is left open, so a second process never waits on an idle caller.
* **All-or-nothing.** A refused call moves nothing: no rows, no counters, no revision.
* **A refusal does not poison the handle.** The common failure mode in a hand-rolled store is a leaked transaction
  (``cannot start a transaction within a transaction`` on every later call); one refused call must leave the handle
  usable.
* **Snapshot reads.** A writer's uncommitted rows are invisible to a reader and do not block it.

The lock is never *forced* here: the write path has a 20 s patience, so a test that made the store wait would take
20 s. The uncommitted-writer tests take the write lock from a raw connection instead, which is what a competing
process looks like from the inside.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_state_store import (
    PersistenceError,
    ValidationError,
    open_conversation_store,
)

#: A read that blocks on another writer's lock is a regression; the measured snapshot read is ~5 ms.
_READ_MUST_NOT_BLOCK_S = 5.0


def _raw_writer(db_path: Path) -> sqlite3.Connection:
    """A competing process: its own connection, its own explicit transaction."""

    connection = sqlite3.connect(db_path, timeout=0)
    return connection


def _snapshot(store: Any, session_id: str) -> tuple[Any, ...]:
    """Everything a refused write must leave alone."""

    return (
        store.get_messages(session_id, include_inactive=True),
        store.message_count(session_id),
        store.conversation_revision(session_id),
        store.get_session(session_id),
    )


def test_a_write_is_visible_to_a_second_handle_the_moment_it_returns(
    open_store: Any,
) -> None:
    """Commit per call: nothing is buffered on the caller's behalf, so a second handle never sees a stale store."""

    writer = open_store()
    reader = open_store()
    writer.create_session("shared", "cli")

    assert reader.get_session("shared")["id"] == "shared"

    writer.append_message("shared", {"role": "user", "content": "now"})

    assert [row["content"] for row in reader.get_messages("shared")] == ["now"]
    assert reader.message_count("shared") == 1


def test_a_committed_batch_is_visible_in_full_or_not_at_all(open_store: Any) -> None:
    """The batch commits once: a reader between batches never observes a prefix of the next one."""

    writer = open_store()
    reader = open_store()
    writer.create_session("busy", "cli")

    for index in range(5):
        writer.append_messages(
            "busy",
            [
                {"role": "user", "content": f"q{index}"},
                {"role": "assistant", "content": f"a{index}"},
            ],
        )
        observed = [row["content"] for row in reader.get_messages("busy")]

        assert len(observed) % 2 == 0, f"a half-written batch was visible: {observed}"
        assert observed == [
            f"{turn}{index}" for index in range(index + 1) for turn in ("q", "a")
        ]


def test_an_uncommitted_writer_is_invisible_and_does_not_block_a_read(
    open_store: Any, store_path: Path
) -> None:
    """Snapshot isolation: a reader sees the last committed state while another process is mid-transaction."""

    store = open_store()
    store.create_session("s1", "cli")
    store.append_message("s1", {"role": "user", "content": "committed"})

    raw = _raw_writer(store_path)
    try:
        raw.execute("BEGIN IMMEDIATE")
        raw.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) VALUES (?, ?, ?, ?, 1)",
            ("s1", "user", "uncommitted", time.time()),
        )

        started = time.monotonic()
        observed = [row["content"] for row in store.get_messages("s1")]
        elapsed = time.monotonic() - started

        assert observed == ["committed"], "an uncommitted row leaked into a read"
        assert elapsed < _READ_MUST_NOT_BLOCK_S, (
            f"the read waited {elapsed:.2f}s on another writer's lock"
        )

        raw.commit()

        assert [row["content"] for row in store.get_messages("s1")] == [
            "committed",
            "uncommitted",
        ]
    finally:
        raw.close()


def test_a_rolled_back_writer_leaves_no_trace(
    open_store: Any, store_path: Path
) -> None:
    """The mirror of the previous test: whatever a competing process rolls back never becomes a row."""

    store = open_store()
    store.create_session("s1", "cli")

    raw = _raw_writer(store_path)
    try:
        raw.execute("BEGIN IMMEDIATE")
        raw.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) VALUES (?, ?, ?, ?, 1)",
            ("s1", "user", "never happened", time.time()),
        )
        raw.rollback()
    finally:
        raw.close()

    assert store.get_messages("s1", include_inactive=True) == []
    assert store.message_count("s1") == 0


def test_no_call_leaves_the_write_lock_held(open_store: Any, store_path: Path) -> None:
    """A call that returned must have released its transaction; otherwise every sibling process stalls behind it."""

    store = open_store()
    store.create_session("s1", "cli")
    store.append_messages("s1", [{"role": "user", "content": "one"}])
    store.set_title("s1", "Titled", source="user")

    raw = _raw_writer(store_path)
    try:
        raw.execute("BEGIN IMMEDIATE")
        raw.execute("DELETE FROM messages WHERE session_id = 's1'")
        raw.commit()

        store.append_message("s1", {"role": "user", "content": "two"})

        raw.execute("BEGIN IMMEDIATE")
        raw.rollback()
    finally:
        raw.close()


@pytest.mark.parametrize(
    ("verb", "args"),
    [
        ("create_session", ("s1", "cli")),  # already exists
        ("append_message", ("s1", {"role": "user"})),  # missing content
        (
            "append_messages",
            ("s1", [{"role": "user", "content": "ok"}, {"role": "user"}]),
        ),
        ("replace_messages", ("s1", [{"nonsense": 1}])),
    ],
)
def test_a_refused_write_moves_nothing(
    store: Any, seed: Any, verb: str, args: tuple[Any, ...]
) -> None:
    """All-or-nothing, measured on all four observable states at once.

    ``set_title`` is deliberately absent: naming an unknown session is answered with ``False``, not an error (see
    ``test_renaming_an_unknown_session_is_false``), so it is a read-shaped refusal rather than a failed write.
    """

    seed("s1", "kept")
    before = _snapshot(store, "s1")

    with pytest.raises(PersistenceError):
        getattr(store, verb)(*args)

    assert _snapshot(store, "s1") == before


def test_a_refused_write_leaves_the_handle_usable(store: Any, seed: Any) -> None:
    """The regression a leaked transaction causes: every later call fails with "within a transaction"."""

    seed("s1")

    with pytest.raises(ValidationError):
        store.append_message("s1", {"role": "user"})
    with pytest.raises(PersistenceError):
        store.create_session("s1", "cli")

    assert store.append_message("s1", {"role": "user", "content": "after"}) > 0
    assert store.create_session("s2", "cli") == "s2"
    assert [row["content"] for row in store.get_messages("s1")] == ["after"]


def test_the_counter_matches_the_rows_after_every_batch(store: Any, seed: Any) -> None:
    """``message_count`` is written in the same transaction as the rows it counts; drift is a lost-update symptom."""

    seed("s1")

    for index in range(4):
        store.append_messages(
            "s1",
            [
                {"role": "user", "content": f"q{index}"},
                {"role": "assistant", "content": f"a{index}"},
            ],
        )
        rows = store.get_messages("s1", include_inactive=True)

        assert store.message_count("s1") == len(rows) == 2 * (index + 1)
        assert store.get_session("s1")["message_count"] == len(rows)


def test_two_handles_writing_the_same_session_lose_nothing(open_store: Any) -> None:
    """Two writers, interleaved: every append survives and the counter agrees with the rows (no lost update)."""

    first = open_store()
    second = open_store()
    first.create_session("shared", "cli")

    for index in range(5):
        first.append_message("shared", {"role": "user", "content": f"first-{index}"})
        second.append_message(
            "shared", {"role": "assistant", "content": f"second-{index}"}
        )

    rows = first.get_messages("shared")
    assert len(rows) == 10
    assert {row["content"] for row in rows} == {
        *(f"first-{index}" for index in range(5)),
        *(f"second-{index}" for index in range(5)),
    }
    assert first.message_count("shared") == 10
    assert second.message_count("shared") == 10


def test_a_refused_import_writes_none_of_its_sessions(store: Any) -> None:
    """The batch form of all-or-nothing: one unreadable payload refuses the *whole* import, not just its session.

    Measured: the mixed batch reports ``imported: 0`` and one error naming the offending index, and the good payload
    beside it is not written. Validating the batch before writing is the stronger behaviour — a half-applied portability
    import would leave the caller with a transcript they cannot tell is incomplete.
    """

    report = store.import_sessions(
        [
            {"id": "good", "messages": [{"role": "user", "content": "fine"}]},
            {"id": "bad", "messages": "not a list"},
        ]
    )

    assert report["imported"] == 0
    assert report["imported_ids"] == []
    assert [error["session_id"] for error in report["errors"]] == ["bad"]
    assert report["errors"][0]["index"] == 1

    assert store.get_session("bad") is None
    assert store.get_session("good") is None, (
        "the good half must not land when the batch was refused"
    )
    assert store.list_sessions() == []


def test_a_clean_import_still_writes(store: Any) -> None:
    """The counterweight: the refusal above is validation, not a store that cannot import at all."""

    report = store.import_sessions(
        [{"id": "good", "messages": [{"role": "user", "content": "fine"}]}]
    )

    assert report["imported"] == 1
    assert report["errors"] == []
    assert [row["content"] for row in store.get_messages("good")] == ["fine"]

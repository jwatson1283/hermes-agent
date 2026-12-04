"""Regression coverage for the flows callers already depend on, plus the async twins.

These are the paths that existed before the interface and must keep working through it: compression lineage,
portability (export → import → adopt), cooperative locks, and the ``a*`` twins that callers await from the gateway.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hermes_state_store import (
    ConversationStore,
    LockError,
    PersistenceError,
    ValidationError,
    open_conversation_store,
)


def test_a_compressed_session_reports_its_lineage(store: Any, seed: Any) -> None:
    seed("parent", "u1", "a1")

    assert (
        store.publish_compression_child(
            "parent", "child", handoff=[{"role": "user", "content": "go on"}]
        )
        >= 0
    )

    assert store.get_session("child")["id"] == "child", (
        "publishing creates the child session"
    )
    assert [row["content"] for row in store.get_messages("child")] == ["go on"], (
        "the handoff lands in the child"
    )
    # A chain is walked downstream: from a session to whatever continues it.
    assert store.compression_chain("parent") == ["parent", "child"]
    assert store.compression_chain("child") == ["child"]
    assert store.compression_tip("parent") == "child"
    assert store.compression_tip("child") == "child"
    assert store.find_live_compression_child("parent")["id"] == "child"
    assert store.find_live_compression_child("child") is None


def test_a_session_nothing_continues_is_its_own_tip(store: Any, seed: Any) -> None:
    seed("solo")

    assert store.compression_chain("solo") == ["solo"]
    assert store.find_live_compression_child("solo") is None
    assert store.compression_tip("solo") == "solo"


def test_publishing_requires_a_live_parent(store: Any, seed: Any) -> None:
    seed("parent")
    seed("child")
    store.end_session("parent", "completed")

    with pytest.raises(PersistenceError, match="already ended"):
        store.publish_compression_child(
            "parent", "child", handoff=[{"role": "user", "content": "x"}]
        )


def test_publishing_requires_a_handoff(store: Any, seed: Any) -> None:
    seed("parent")
    seed("child")

    with pytest.raises(PersistenceError, match="handoff must not be empty"):
        store.publish_compression_child("parent", "child", handoff=[])


def test_a_compression_lock_is_exclusive_until_released(store: Any, seed: Any) -> None:
    seed("s1")

    assert store.try_acquire_compression_lock("s1", "worker-a") is True
    assert store.try_acquire_compression_lock("s1", "worker-b") is False

    assert store.release_compression_lock("s1", "worker-a") is None
    assert store.try_acquire_compression_lock("s1", "worker-b") is True


def test_a_turn_lease_is_exclusive_until_released(store: Any, seed: Any) -> None:
    seed("s1")

    assert store.try_acquire_turn_lease("s1", "holder-a", ttl_seconds=60.0) is True
    assert store.try_acquire_turn_lease("s1", "holder-b", ttl_seconds=60.0) is False

    store.release_turn_lease("s1", "holder-a")
    assert store.try_acquire_turn_lease("s1", "holder-b", ttl_seconds=60.0) is True


def test_an_exported_session_imports_into_a_second_profile(
    store: Any, seed: Any, store_home: Any
) -> None:
    """The portability flow: read one profile's session out and write it into a different store."""

    seed("portable", "hello", "there")
    store.set_title("portable", "Portable", source="user")
    payload = store.export_session("portable")
    store.close()

    other_home = store_home.parent / "second-profile"
    other_home.mkdir()
    other = open_conversation_store(other_home / "state.db")
    try:
        report = other.import_sessions([payload])

        assert report["imported"] == 1
        assert report["errors"] == []
        assert [row["content"] for row in other.get_messages("portable")] == [
            "hello",
            "there",
        ]
        assert other.get_session("portable")["title"] == "Portable"
    finally:
        other.close()


def test_importing_the_same_payload_twice_skips_it(store: Any, seed: Any) -> None:
    seed("portable", "hello")
    payload = store.export_session("portable")

    report = store.import_sessions([payload])

    assert report["imported"] == 0
    assert report["skipped"] == 1
    assert report["skipped_ids"] == ["portable"]


def test_importing_a_bad_payload_reports_it_without_writing(store: Any) -> None:
    report = store.import_sessions([{"id": "broken", "messages": "not a list"}])

    assert report["imported"] == 0
    assert report["errors"], (
        "a refused payload must be reported, not raised into the batch"
    )
    assert report["errors"][0]["session_id"] == "broken"
    assert store.get_session("broken") is None


def test_ownership_wins_when_a_donor_offers_a_session_this_store_already_has(
    store: Any, seed: Any, store_home: Any
) -> None:
    """§1.6: the local profile owns its rows. A donor copy may not overwrite them."""

    seed("shared", "mine")
    donor_path = store_home.parent / "donor"
    donor_path.mkdir()
    donor = open_conversation_store(donor_path / "state.db")
    try:
        donor.create_session("shared", "cli")
        donor.append_message("shared", {"role": "user", "content": "theirs"})

        report = store.adopt_lineage_from(donor, "shared")

        assert report["errors"] == []
        assert [row["content"] for row in store.get_messages("shared")] == ["mine"]
    finally:
        donor.close()


def test_the_async_twin_does_the_same_work(store: Any, seed: Any) -> None:
    """§1.4: ``a<method>`` is the same operation, awaited — not a second implementation with its own rules."""

    seed("s1", "one")

    async def scenario() -> None:
        assert await store.acreate_session("s2", "cli") == "s2"
        await store.aappend_message("s2", {"role": "user", "content": "two"})
        assert [row["content"] for row in await store.aget_messages("s2")] == ["two"]
        assert [row["id"] for row in await store.alist_sessions()] == ["s2", "s1"]
        with pytest.raises(PersistenceError):
            await store.acreate_session("s2", "cli")
        await store.aclose()

    asyncio.run(scenario())

    with pytest.raises(PersistenceError):
        store.get_session("s1")


def test_a_lock_contention_error_is_the_hook_callers_wait_on() -> None:
    """A caller retries on ``LockError``; the type must be importable from the store module and carry the wait."""

    error = LockError(
        "state.db is busy", patience_seconds=2.0, operation="create_session"
    )

    assert error.patience_seconds == 2.0
    assert error.operation == "create_session"
    assert isinstance(error, PersistenceError)
    assert issubclass(ConversationStore, object)

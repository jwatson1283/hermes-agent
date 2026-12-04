"""Sessions: create, read, update, delete, list, filter, order, titles.

The store is where callers stop caring how a conversation is laid out on disk: they create an id, read it back,
list it in a stable order, and rename it. Each test below pins one of those promises, including the ones a
caller only notices when they break — an ascending page that returns the wrong end of the window, a title that
another session can steal, a delete that orphans its delegates.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from hermes_state_store import (
    ConflictError,
    IntegrityError,
    NotFoundError,
    PersistenceError,
    ValidationError,
)
from persistence.conversation.sessions import TitleConflict


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [row["id"] for row in rows]


def test_create_stamps_a_readable_row(store: Any) -> None:
    returned = store.create_session("s1", "cli")

    assert returned == "s1"
    row = store.get_session("s1")
    assert row is not None
    assert row["id"] == "s1"
    assert row["source"] == "cli"
    assert row["started_at"] is not None
    assert row["ended_at"] is None
    assert row["title"] is None


def test_created_rows_carry_one_profile_stamp(store: Any, seed: Any) -> None:
    """§6: rows are stamped at write. Two rows from one handle must agree, or ownership is guesswork."""

    seed("s1", "one")
    seed("s2", "two")
    seed("s3", "three", source="telegram")

    stamps = {store.get_session(sid)["profile_name"] for sid in ("s1", "s2", "s3")}

    assert len(stamps) == 1


def test_create_accepts_the_exclusive_fields(store: Any) -> None:
    """``model``/``model_config``/``system_prompt``/``title`` route through the exclusive create path."""

    store.create_session(
        "exclusive",
        "cli",
        model="gpt-test",
        model_config={"temperature": 0.25},
        system_prompt="you are a test",
        title="Exclusive",
    )

    row = store.get_session("exclusive")
    assert row["model"] == "gpt-test"
    assert row["title"] == "Exclusive"

    exported = store.export_session("exclusive")
    # ``export_session`` is a portability payload: the config travels as the stored JSON text, which is what
    # ``import_sessions`` reads back.
    assert json.loads(exported["model_config"]) == {"temperature": 0.25}
    assert exported["system_prompt"] == "you are a test"


def test_creating_a_duplicate_id_is_a_conflict(store: Any) -> None:
    store.create_session("s1", "cli")

    with pytest.raises(IntegrityError):
        store.create_session("s1", "cli")


def test_creating_without_an_id_is_refused(store: Any) -> None:
    with pytest.raises(ValidationError, match="session_id must not be empty"):
        store.create_session("", "cli")


def test_creating_with_an_unknown_field_is_refused(store: Any) -> None:
    with pytest.raises(ValidationError, match="unknown session fields"):
        store.create_session("s1", "cli", nonsense=1)


def test_a_title_cannot_be_shared(store: Any) -> None:
    """Titles are globally unique; the loser of the race writes nothing at all."""

    store.create_session("first", "cli")
    store.create_session("second", "cli")
    store.set_title("first", "Shared")

    with pytest.raises(TitleConflict) as conflict:
        store.set_title("second", "Shared")

    assert isinstance(conflict.value, ConflictError)
    assert conflict.value.holder == "first"
    assert store.get_session("first")["title"] == "Shared"
    assert store.get_session("second")["title"] is None


def test_ensure_session_is_idempotent(store: Any) -> None:
    """A resumed session keeps its original source; ``ensure`` is "create if absent", nothing more."""

    assert store.ensure_session("s1", "cli") == "s1"
    assert store.ensure_session("s1", "telegram") == "s1"

    assert store.get_session("s1")["source"] == "cli"


def test_ensure_session_creates_when_absent(store: Any) -> None:
    store.ensure_session("fresh")

    row = store.get_session("fresh")
    assert row is not None
    assert row["source"] == "unknown"


def test_get_unknown_session_is_none_not_an_error(store: Any) -> None:
    assert store.get_session("never-existed") is None


def test_end_session_records_the_first_reason(store: Any) -> None:
    store.create_session("s1", "cli")

    assert store.end_session("s1", "completed") is None
    store.end_session("s1", "expired")  # a second end is a no-op, not a second ending

    row = store.get_session("s1")
    assert row["ended_at"] is not None
    assert row["end_reason"] == "completed"


def test_ending_an_unknown_session_is_refused(store: Any) -> None:
    with pytest.raises(NotFoundError):
        store.end_session("never-existed")


def test_delete_removes_the_session(store: Any) -> None:
    store.create_session("s1", "cli")

    assert store.delete_session("s1") == ["s1"]
    assert store.get_session("s1") is None


def test_delete_unknown_session_is_refused(store: Any) -> None:
    with pytest.raises(NotFoundError):
        store.delete_session("never-existed")


def test_delete_takes_its_delegates_with_it(store: Any) -> None:
    store.create_session("parent", "cli")
    store.create_session("child", "cli", parent_session_id="parent")

    removed = store.delete_session("parent")

    assert set(removed) == {"parent", "child"}
    assert store.get_session("child") is None


def test_delete_can_leave_delegates_behind(store: Any) -> None:
    """``cascade_delegates=False`` is the documented way to keep a child's transcript."""

    store.create_session("parent", "cli")
    store.create_session("child", "cli", parent_session_id="parent")

    assert store.delete_session("parent", cascade_delegates=False) == ["parent"]
    assert store.get_session("child") is not None


def test_expiry_finalisation_roundtrips(store: Any) -> None:
    store.create_session("s1", "cli")

    assert store.set_expiry_finalized("s1", True) is True
    assert store.get_session("s1")["expiry_finalized"] in (1, True)
    assert store.set_expiry_finalized("s1", False) is True
    assert store.set_expiry_finalized("never-existed", True) is False


def test_stamp_activity_is_best_effort(store: Any) -> None:
    """§4: activity stamping never raises for a session that is not there — it is telemetry, not a write."""

    store.create_session("s1", "cli")

    assert store.stamp_activity("s1", "ran a tool", at=1_700_000_000.0) is None
    assert store.stamp_activity("never-existed", "ran a tool") is None

    assert store.get_session("s1")["last_activity_at"] == 1_700_000_000.0


def test_a_fresh_store_lists_nothing(store: Any) -> None:
    assert store.list_sessions() == []
    assert store.list_sessions_rich() == []
    assert store.search_sessions("anything") == []


def test_listing_defaults_to_newest_first(store: Any, seed: Any) -> None:
    for name in ("first", "second", "third"):
        seed(name, name)

    rows = store.list_sessions()

    assert _ids(rows) == ["third", "second", "first"]
    assert [row["started_at"] for row in rows] == sorted(
        (row["started_at"] for row in rows), reverse=True
    )


def test_started_asc_is_the_mirror_of_started_desc(store: Any, seed: Any) -> None:
    for name in ("first", "second", "third"):
        seed(name, name)

    descending = store.list_sessions(order="started_desc")
    ascending = store.list_sessions(order="started_asc")

    # Only meaningful while the timestamps are distinct; if they collide the store breaks ties by row id and
    # the mirror assertion below would be asserting a property of the fixture, not of the store.
    assert len({row["started_at"] for row in descending}) == len(descending)
    assert _ids(ascending) == list(reversed(_ids(descending)))


def test_updated_desc_puts_recent_activity_first(store: Any, seed: Any) -> None:
    for name in ("first", "second", "third"):
        seed(name, name)

    store.append_message("first", {"role": "user", "content": "still talking"})

    assert _ids(store.list_sessions(order="updated_desc"))[0] == "first"


@pytest.mark.parametrize("order", ["started_desc", "started_asc", "updated_desc"])
def test_paging_windows_are_contiguous_and_disjoint(
    store: Any, seed: Any, order: str
) -> None:
    """Every ``(limit, offset)`` page must be the slice of the full listing it claims to be.

    This is the regression that matters: an ascending page used to be cut from the wrong end of the window, so
    ``limit=2, order='started_asc'`` returned the two *newest* sessions.
    """

    for name in ("a", "b", "c", "d", "e"):
        seed(name, name)
    store.append_message("b", {"role": "user", "content": "b again"})
    store.append_message("d", {"role": "user", "content": "d again"})

    full = _ids(store.list_sessions(order=order))
    for limit in (1, 2, 3, 10):
        for offset in (0, 1, 3):
            page = _ids(store.list_sessions(order=order, limit=limit, offset=offset))
            assert page == full[offset : offset + limit], (order, limit, offset)


def test_offset_pages_do_not_overlap(store: Any, seed: Any) -> None:
    for name in ("a", "b", "c", "d", "e", "f"):
        seed(name, name)

    seen = []
    for offset in range(0, 6, 2):
        seen.extend(_ids(store.list_sessions(limit=2, offset=offset)))

    assert len(seen) == len(set(seen)) == 6


def test_a_zero_limit_returns_nothing(store: Any, seed: Any) -> None:
    seed("s1", "one")

    assert store.list_sessions(limit=0) == []


def test_an_offset_past_the_end_is_empty(store: Any, seed: Any) -> None:
    seed("s1", "one")

    assert store.list_sessions(offset=50) == []


def test_negative_paging_is_refused(store: Any) -> None:
    with pytest.raises(ValidationError, match="limit must not be negative"):
        store.list_sessions(limit=-1)
    with pytest.raises(ValidationError, match="offset must not be negative"):
        store.list_sessions(offset=-1)


def test_an_unknown_order_is_refused(store: Any) -> None:
    with pytest.raises(ValidationError, match="unknown order"):
        store.list_sessions(order="sideways")


def test_an_unknown_filter_is_refused(store: Any) -> None:
    """Filters are a closed vocabulary: a typo must not silently list everything."""

    with pytest.raises(ValidationError, match="unknown session filters"):
        store.list_sessions(status="running")


def test_listing_filters_by_source(store: Any, seed: Any) -> None:
    seed("cli-1", "one", source="cli")
    seed("tg-1", "two", source="telegram")

    assert _ids(store.list_sessions(source="telegram")) == ["tg-1"]


def test_listing_hides_archived_sessions_unless_asked(store: Any, seed: Any) -> None:
    seed("keep", "one")
    seed("stale", "two")

    archived = store.archive_stale_sessions(1e-9)
    assert archived >= 1

    assert "stale" not in _ids(store.list_sessions())
    assert "stale" in _ids(store.list_sessions(include_archived=True))


def test_older_than_is_exclusive(store: Any, seed: Any) -> None:
    seed("one", "first")
    seed("two", "second")
    boundary = store.get_session("two")["started_at"]

    assert _ids(store.list_sessions(older_than=boundary)) == ["one"]
    assert _ids(store.list_sessions(older_than=boundary + 1)) == ["two", "one"]


def test_older_than_composes_with_an_ascending_page(store: Any, seed: Any) -> None:
    for name in ("a", "b", "c", "d"):
        seed(name, name)
    boundary = store.get_session("d")["started_at"]

    rows = store.list_sessions(order="started_asc", older_than=boundary, limit=2)

    assert _ids(rows) == ["a", "b"]


def test_list_sessions_rich_agrees_with_list_sessions(store: Any, seed: Any) -> None:
    for name in ("a", "b", "c"):
        seed(name, name)

    assert store.list_sessions_rich() == store.list_sessions()
    assert store.list_sessions_rich(limit=1) == store.list_sessions(limit=1)


def test_gateway_listing_only_carries_addressable_sessions(store: Any) -> None:
    store.create_session(
        "g1", "telegram", session_key="peer-1", chat_id="c1", chat_type="dm"
    )
    store.create_session(
        "g2", "telegram", session_key="peer-2", chat_id="c2", chat_type="dm"
    )
    store.create_session("cli-1", "cli")

    assert set(_ids(store.list_gateway_sessions())) == {"g1", "g2"}
    assert _ids(store.list_gateway_sessions(platform="telegram")) == [
        row["id"] for row in store.list_gateway_sessions()
    ]

    store.end_session("g2", "completed")
    assert _ids(store.list_gateway_sessions()) == ["g1"]
    assert set(_ids(store.list_gateway_sessions(active_only=False))) == {"g1", "g2"}


def test_gateway_listing_is_totally_ordered(store: Any) -> None:
    for index in range(5):
        store.create_session(
            f"g{index}", "telegram", session_key=f"peer-{index}", chat_id=f"c{index}"
        )

    rows = store.list_gateway_sessions()

    keys = [(-row["last_active"], -row["started_at"], row["id"]) for row in rows]
    assert keys == sorted(keys)


def test_search_finds_a_session_by_title(store: Any, seed: Any) -> None:
    seed("wanted", "hello")
    seed("other", "hello")
    store.set_title("wanted", "AN-94 disassembly")

    assert _ids(store.search_sessions("disassembly")) == ["wanted"]


def test_search_finds_a_session_by_id(store: Any, seed: Any) -> None:
    seed("abc123", "hello")
    seed("other", "hello")

    assert "abc123" in _ids(store.search_sessions("abc123"))


def test_search_ignores_punctuation(store: Any, seed: Any) -> None:
    """``an94`` has to reach ``AN-94``: the id prefix is how users quote a session back to us."""

    seed("an", "hello")
    store.set_title("an", "AN-94 disassembly")

    assert _ids(store.search_sessions("an94")) == ["an"]


def test_search_returns_nothing_for_a_needle_nobody_has(store: Any, seed: Any) -> None:
    seed("s1", "hello")

    assert store.search_sessions("qqqzzz") == []


def test_search_honours_limit_and_offset(store: Any, seed: Any) -> None:
    for name in ("needle-1", "needle-2", "needle-3"):
        seed(name, "hello")

    assert len(store.search_sessions("needle")) == 3
    assert (
        store.search_sessions("needle", limit=1) == store.search_sessions("needle")[:1]
    )
    assert (
        store.search_sessions("needle", offset=1) == store.search_sessions("needle")[1:]
    )


def test_an_empty_search_is_empty(store: Any, seed: Any) -> None:
    seed("s1", "hello")

    assert store.search_sessions("") == []
    assert store.search_sessions("   ") == []


def test_title_sources_are_ranked(store: Any) -> None:
    """A derived title never overwrites an LLM title, and an LLM title never overwrites a human one."""

    store.create_session("s1", "cli")

    assert store.set_title("s1", "derived name", source="derived") is True
    assert store.set_title("s1", "llm name", source="llm") is True
    assert store.get_session("s1")["title"] == "llm name"

    assert store.set_title("s1", "human name", source="user") is True
    assert store.get_session("s1")["title"] == "human name"

    # A later automatic title loses to the human one.
    assert store.set_title("s1", "llm again", source="llm") is False
    assert store.get_session("s1")["title"] == "human name"


def test_a_title_can_be_cleared(store: Any) -> None:
    store.create_session("s1", "cli")
    store.set_title("s1", "named", source="user")

    assert store.set_title("s1", None, source="user") is True
    assert store.get_session("s1")["title"] is None


def test_an_unknown_title_source_is_a_validation_error(store: Any) -> None:
    """§3: callers see Hermes error types. A bad enum is a ``ValidationError``, never a bare ``ValueError``."""

    store.create_session("s1", "cli")

    with pytest.raises(ValidationError, match="unknown title source"):
        store.set_title("s1", "name", source="nope")


def test_an_automatic_title_must_not_be_empty(store: Any) -> None:
    store.create_session("s1", "cli")

    with pytest.raises(ValidationError, match="non-empty"):
        store.set_title("s1", "", source="llm")


def test_a_whitespace_title_is_sanitised_to_nothing(store: Any) -> None:
    store.create_session("s1", "cli")

    assert store.set_title("s1", "   ", source="llm") is True

    assert store.get_session("s1")["title"] is None


def test_renaming_an_unknown_session_is_false(store: Any) -> None:
    assert store.set_title("never-existed", "name", source="user") is False


def test_session_errors_are_persistable(store: Any) -> None:
    """Every error the session verbs raise is a ``PersistenceError`` — the taxonomy callers switch on."""

    with pytest.raises(PersistenceError):
        store.create_session("s1", "cli", nonsense=1)

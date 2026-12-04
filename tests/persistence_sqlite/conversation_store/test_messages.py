"""Messages: append, read, views, replace, rewind, search, usage.

A transcript read is not "the rows in the table": callers ask for the view they mean — the active conversation,
the display view (compacted turns rolled up), or everything ever written. Those three views are different on
purpose, and swapping two of them is invisible until a user sees a rewound turn come back or a compacted turn
vanish. The view tests below are the regression pin for exactly that.
"""

from __future__ import annotations

from typing import Any

import pytest

from hermes_state_store import (
    CapabilityUnsupported,
    NotFoundError,
    PersistenceError,
    ValidationError,
)
from persistence import SessionRowMissing


def _contents(rows: list[dict[str, Any]]) -> list[str]:
    return [row["content"] for row in rows]


def test_appending_returns_increasing_row_ids(store: Any, seed: Any) -> None:
    seed("s1")

    first = store.append_message("s1", {"role": "user", "content": "one"})
    second = store.append_message("s1", {"role": "assistant", "content": "two"})

    assert isinstance(first, int)
    assert second > first
    assert _contents(store.get_messages("s1")) == ["one", "two"]


def test_a_batch_is_ordered_and_empty_is_allowed(store: Any, seed: Any) -> None:
    seed("s1")

    ids = store.append_messages(
        "s1",
        [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
        ],
    )

    assert ids == sorted(ids)
    assert _contents(store.get_messages("s1")) == ["q", "a"]
    assert store.append_messages("s1", []) == []


def test_appending_to_an_unknown_session_is_refused(store: Any) -> None:
    with pytest.raises(SessionRowMissing) as missing:
        store.append_message("never-existed", {"role": "user", "content": "x"})

    assert isinstance(missing.value, PersistenceError)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("not a mapping", "must be a mapping"),
        ({"content": "no role"}, "needs a role"),
        ({"role": "user"}, "missing message fields"),
        ({"role": "user", "content": "x", "nonsense": 1}, "unknown message fields"),
    ],
)
def test_a_malformed_message_is_a_validation_error(
    store: Any, seed: Any, message: Any, expected: str
) -> None:
    """§3: callers never see ``TypeError``/``KeyError`` from the store's boundary."""

    seed("s1")

    with pytest.raises(ValidationError, match=expected):
        store.append_message("s1", message)


def test_a_malformed_batch_writes_nothing(store: Any, seed: Any) -> None:
    seed("s1")

    with pytest.raises(ValidationError):
        store.append_messages(
            "s1",
            [{"role": "user", "content": "good"}, {"role": "user"}],
        )

    assert store.message_count("s1") == 0
    assert store.append_message("s1", {"role": "user", "content": "good"}) > 0


def test_reading_an_unknown_session_is_empty(store: Any) -> None:
    assert store.get_messages("never-existed") == []
    assert store.get_messages_as_conversation("never-existed") == []
    assert store.message_count("never-existed") == 0


def test_reading_is_paged(store: Any, seed: Any) -> None:
    seed("s1", "one", "two", "three", "four")

    assert _contents(store.get_messages("s1", limit=2)) == ["one", "two"]
    assert _contents(store.get_messages("s1", limit=2, offset=2)) == ["three", "four"]


def test_reading_around_a_row(store: Any, seed: Any) -> None:
    seed("s1", "one", "two", "three", "four", "five")
    third = store.get_messages("s1")[2]["id"]

    around = _contents(store.get_messages("s1", around=third, window=1))

    assert around == ["two", "three", "four"]


def test_a_deactivated_row_leaves_the_active_view_only(store: Any, seed: Any) -> None:
    """ "Rewound" is not the same as "deleted": the row survives in the full view."""

    seed("s1", "one", "two", "three")
    target = store.get_messages("s1")[1]["id"]

    assert store.deactivate_message("s1", target) == 1

    assert _contents(store.get_messages("s1")) == ["one", "three"]
    assert _contents(store.get_messages("s1", include_compacted=True)) == [
        "one",
        "three",
    ]
    assert _contents(store.get_messages("s1", include_inactive=True)) == [
        "one",
        "two",
        "three",
    ]


def test_deactivating_a_row_that_is_not_there_is_a_no_op(store: Any, seed: Any) -> None:
    seed("s1", "one")

    assert store.deactivate_message("s1", 999) == 0


def test_a_compacted_conversation_reads_as_its_summary(store: Any, seed: Any) -> None:
    seed("s1", *[f"m{index}" for index in range(1, 7)])

    assert store.archive_and_compact(
        "s1",
        [
            {"role": "user", "content": "[summary] earlier turns"},
            {"role": "assistant", "content": "[summary] acknowledged"},
        ],
        watermark_row_id=6,
    )

    assert _contents(store.get_messages("s1")) == [
        "[summary] earlier turns",
        "[summary] acknowledged",
    ]


def test_the_display_view_keeps_compacted_rows_and_drops_rewound_ones(
    store: Any, seed: Any
) -> None:
    """The three views, pinned: active = live turns, display = +compacted, all = +rewound.

    ``include_compacted`` used to return *everything* while ``include_inactive`` returned the display view, so a
    caller asking for the rollup got rewound turns back. Each leg is asserted here so the swap cannot return.
    """

    seed("s1", *[f"m{index}" for index in range(1, 7)])
    store.deactivate_message("s1", store.get_messages("s1")[0]["id"])
    store.archive_and_compact("s1", [{"role": "user", "content": "[summary]"}])

    active = _contents(store.get_messages("s1"))
    display = _contents(store.get_messages("s1", include_compacted=True))
    everything = _contents(store.get_messages("s1", include_inactive=True))

    assert active == ["[summary]"]
    assert "m1" not in display, "a rewound row must not come back in the display view"
    assert "[summary]" in display
    assert set(everything) >= set(display)


def test_compacted_rows_are_still_counted_and_addressable(
    store: Any, seed: Any
) -> None:
    seed("s1", "one", "two")
    store.archive_and_compact("s1", [{"role": "user", "content": "[summary]"}])

    assert store.message_count("s1") == 3
    assert len(store.get_messages("s1", include_compacted=True)) == 3
    assert store.latest_message_row_id("s1") is not None


def test_replace_rewrites_the_transcript(store: Any, seed: Any) -> None:
    seed("s1", "one", "two", "three")

    assert (
        store.replace_messages(
            "s1",
            [
                {"role": "user", "content": "fresh"},
                {"role": "assistant", "content": "ok"},
            ],
        )
        == 2
    )

    assert _contents(store.get_messages("s1")) == ["fresh", "ok"]
    assert store.message_count("s1") == 2


def test_replace_with_nothing_clears_the_transcript(store: Any, seed: Any) -> None:
    seed("s1", "one", "two")

    assert store.replace_messages("s1", []) == 0

    assert store.get_messages("s1") == []
    assert store.message_count("s1") == 0


def test_clear_empties_the_transcript(store: Any, seed: Any) -> None:
    seed("s1", "one", "two")

    assert store.clear_messages("s1") is None

    assert store.get_messages("s1") == []
    assert store.message_count("s1") == 0


def test_rewind_truncates_the_conversation_and_keeps_the_tail_for_audit(
    store: Any, seed: Any
) -> None:
    """A rewind ends the conversation at the target turn; the dropped rows survive as ``rewound``."""

    seed("s1", "u1")
    store.append_message("s1", {"role": "assistant", "content": "a1"})
    store.append_message("s1", {"role": "user", "content": "u2"})
    store.append_message("s1", {"role": "assistant", "content": "a2"})
    store.append_message("s1", {"role": "user", "content": "u3"})
    target = store.get_messages("s1")[2]["id"]

    removed = store.rewind_to_message("s1", target)

    assert removed == 3
    assert _contents(store.get_messages("s1")) == ["u1", "a1"]
    assert store.message_count("s1") == 2
    full = store.get_messages("s1", include_inactive=True)
    assert _contents(full) == ["u1", "a1", "u2", "a2", "u3"]
    assert {row["visibility"] for row in full[2:]} == {"rewound"}


def test_rewind_only_accepts_a_user_turn_start(store: Any, seed: Any) -> None:
    seed("s1", "u1", "u2")
    assistant = store.append_message("s1", {"role": "assistant", "content": "a1"})

    with pytest.raises(ValidationError, match="does not start a user turn"):
        store.rewind_to_message("s1", assistant)


def test_latest_message_row_id_can_walk_backwards(store: Any, seed: Any) -> None:
    seed("s1", "u1")
    store.append_message("s1", {"role": "assistant", "content": "a1"})
    second_user = store.append_message("s1", {"role": "user", "content": "u2"})

    assert store.latest_message_row_id("s1") == second_user
    assert store.latest_message_row_id("s1", role="assistant") == second_user - 1
    assert (
        store.latest_message_row_id("s1", offset=1) == store.get_messages("s1")[0]["id"]
    )
    assert store.latest_message_row_id("never-existed") is None


def test_message_count_covers_one_session_or_all(store: Any, seed: Any) -> None:
    seed("s1", "one", "two")
    seed("s2", "three")

    assert store.message_count("s1") == 2
    assert store.message_count() == 3


def test_conversation_revision_reports_a_moving_high_water_mark(
    store: Any, seed: Any
) -> None:
    seed("s1", "one")

    revision, high_water = store.conversation_revision("s1")
    store.append_message("s1", {"role": "user", "content": "two"})
    later_revision, later_high_water = store.conversation_revision("s1")

    assert isinstance(revision, int) and isinstance(high_water, int)
    assert later_high_water > high_water
    assert later_revision >= revision


def test_reading_as_conversation_returns_the_model_facing_shape(
    store: Any, seed: Any
) -> None:
    seed("s1", "q")
    store.append_message("s1", {"role": "assistant", "content": "a"})
    store.deactivate_message("s1", store.get_messages("s1")[0]["id"])

    rows = store.get_messages_as_conversation("s1")

    assert _contents(rows) == ["a"]
    assert {"role", "content", "message_id"} <= set(rows[0])


def test_search_marks_the_needle(store: Any, seed: Any) -> None:
    seed("s1", "the needle is here")

    hits = store.search_messages("needle")

    assert len(hits) == 1
    assert ">>>needle<<<" in hits[0]["snippet"]
    assert hits[0]["session_id"] == "s1"
    assert {"message_id", "role", "snippet", "session_id"} <= set(hits[0])


def test_search_can_be_restricted_to_sessions(store: Any, seed: Any) -> None:
    seed("s1", "needle")
    seed("s2", "needle")

    assert {hit["session_id"] for hit in store.search_messages("needle")} == {
        "s1",
        "s2",
    }
    assert [
        hit["session_id"] for hit in store.search_messages("needle", session_ids=["s2"])
    ] == ["s2"]
    assert store.search_messages("needle", session_ids=["s3"]) == []


def test_search_can_be_restricted_by_source(store: Any, seed: Any) -> None:
    seed("cli-1", "needle", source="cli")

    assert store.search_messages("needle", source="telegram") == []
    assert len(store.search_messages("needle", source="cli")) == 1


def test_search_of_nothing_is_empty(store: Any, seed: Any) -> None:
    seed("s1", "hello")

    assert store.search_messages("qqqzzz") == []
    assert store.search_messages("") == []


def test_search_refuses_a_zero_limit(store: Any, seed: Any) -> None:
    seed("s1", "hello")

    with pytest.raises(ValidationError, match="limit must be positive"):
        store.search_messages("hello", limit=0)


def test_search_follows_the_conversation_view(store: Any, seed: Any) -> None:
    """A rewound turn leaves the search index with the conversation; it is not a back door into dropped rows."""

    seed("s1", "one", "findable")
    assert len(store.search_messages("findable")) == 1

    store.deactivate_message("s1", store.get_messages("s1")[1]["id"])

    assert store.search_messages("findable") == []


def test_usage_roundtrips(store: Any, seed: Any) -> None:
    seed("s1")

    assert (
        store.record_model_usage(
            "s1",
            {
                "tokens": {"input_tokens": 10, "output_tokens": 5},
                "api_call_count": 1,
                "estimated_cost_usd": 0.5,
            },
        )
        is None
    )

    usage = store.get_session_usage("s1")
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] == 5
    assert usage["api_call_count"] == 1
    assert usage["estimated_cost_usd"] == 0.5


def test_usage_of_an_unknown_session_is_none(store: Any) -> None:
    assert store.get_session_usage("never-existed") is None


def test_usage_rejects_fields_it_cannot_store(store: Any, seed: Any) -> None:
    seed("s1")

    with pytest.raises(ValidationError, match="unknown usage fields"):
        store.record_model_usage("s1", {"nonsense": 1})


def test_usage_rollups_name_their_grouping(store: Any, seed: Any) -> None:
    seed("s1")
    store.record_model_usage(
        "s1", {"tokens": {"input_tokens": 10, "output_tokens": 5}, "api_call_count": 1}
    )
    # ``record_model_usage`` queues a delta and the session row's totals settle on the next draining read
    # (``get_session``/listings); ``aggregate_usage`` reads committed totals and does not drain, by design.
    store.get_session("s1")

    report = store.aggregate_usage(group_by=["day"])

    assert report["group_by"] == ["day"]
    assert report["rows"], "a recorded call must appear in a day rollup"
    assert report["rows"][0]["input_tokens"] == 10


def test_usage_rollups_require_a_dimension(store: Any) -> None:
    with pytest.raises(ValidationError, match="group_by must name at least one"):
        store.aggregate_usage(group_by=[])


def test_usage_rollups_refuse_a_dimension_they_do_not_have(store: Any) -> None:
    """§3: a capability gap is refused loudly (``CapabilityUnsupported``), never silently ignored."""

    with pytest.raises(CapabilityUnsupported, match="source"):
        store.aggregate_usage(source="cli")


def test_usage_rollups_can_be_bounded_by_time(store: Any, seed: Any) -> None:
    seed("s1")
    store.record_model_usage("s1", {"tokens": {"input_tokens": 10}})
    store.get_session("s1")

    assert store.aggregate_usage(since=2**31, group_by=["day"])["rows"] == []
    assert store.aggregate_usage(until=2**31, group_by=["day"])["rows"]


def test_an_exported_session_carries_its_messages(store: Any, seed: Any) -> None:
    seed("s1", "one", "two")

    exported = store.export_session("s1")

    assert exported["id"] == "s1"
    assert exported["message_count"] == 2
    assert _contents(exported["messages"]) == ["one", "two"]
    assert store.export_session("never-existed") is None


def test_absent_rows_are_none_not_errors(store: Any) -> None:
    """Reads of a session that never existed answer ``None``; only a *write* about it raises"""

    assert store.get_session("nope") is None
    assert store.get_session_usage("nope") is None
    assert store.export_session("nope") is None

    with pytest.raises(NotFoundError):
        store.delete_session("nope")

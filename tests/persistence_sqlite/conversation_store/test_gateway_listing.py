"""``list_gateway_sessions``: the routing view ``hermes status`` and the channel directory read.

The verb exists on the contract so those two callers stop reaching for ``open_persistence`` and stop spelling out
``<home>/state.db`` themselves. The properties pinned here are the ones they depend on: rows keyed by ``id``, a decoded
``origin`` (the session row carries ``origin_json``), ``last_active`` as an epoch, a case-insensitive platform filter,
``active_only`` selecting live rows, and a total order.
"""

from __future__ import annotations

import pytest

TELEGRAM = {"chat_id": "1", "chat_type": "dm", "origin": {"chat_id": "1", "chat_name": "Alice"}}


def test_row_carries_decoded_origin_and_last_active(store, seed):
    seed("s1", source="telegram", session_key="tg:1:0", **TELEGRAM)

    [row] = store.list_gateway_sessions()

    assert row["id"] == "s1"
    assert row["session_key"] == "tg:1:0"
    assert row["origin"] == {"chat_id": "1", "chat_name": "Alice"}
    assert float(row["last_active"] or 0) > 0
    assert row["chat_type"] == "dm"


def test_session_without_a_session_key_is_not_a_gateway_row(store, seed):
    seed("cli-1", "hello")

    assert store.list_gateway_sessions() == []


def test_platform_filter_ignores_case(store, seed):
    seed("s1", source="telegram", session_key="tg:1:0", **TELEGRAM)

    assert [row["id"] for row in store.list_gateway_sessions(platform="Telegram")] == ["s1"]
    assert store.list_gateway_sessions(platform="discord") == []


def test_active_only_drops_ended_rows(store, seed):
    seed("s1", source="telegram", session_key="tg:1:0", **TELEGRAM)
    store.end_session("s1", "closed")

    assert store.list_gateway_sessions(active_only=True) == []
    assert [row["id"] for row in store.list_gateway_sessions(active_only=False)] == ["s1"]


def test_order_is_total_and_stable(store, seed):
    """The declared order is total: a second call returns the identical order, not whatever SQLite happens to emit
    when two rows tie or carry a NULL ``last_active``."""
    seed("s1", source="telegram", session_key="tg:1:0", **TELEGRAM)
    seed("s2", source="telegram", session_key="tg:2:0", chat_id="2", chat_type="dm", origin={"chat_id": "2"})

    first = [row["id"] for row in store.list_gateway_sessions()]
    second = [row["id"] for row in store.list_gateway_sessions()]

    assert len(first) == len(second) == 2
    assert set(first) == {"s1", "s2"}
    assert first == second


@pytest.mark.asyncio
async def test_async_twin_returns_the_same_rows(store, seed):
    seed("s1", source="telegram", session_key="tg:1:0", **TELEGRAM)

    assert await store.alist_gateway_sessions() == store.list_gateway_sessions()
    assert await store.alist_gateway_sessions(platform="discord") == []

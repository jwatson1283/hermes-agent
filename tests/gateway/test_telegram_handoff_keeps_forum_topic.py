"""``/handoff`` keeps the forum topic it lands in instead of dropping or resetting it.

For a group forum topic the handoff must leave the conversation in the home topic (or the fresh
topic it opened) and a later message in that topic must run the handed-off session, not the old
one. Forum lanes are routed by the session key, so the assertions are on the route and on a
simulated next message; the DM lane's persisted binding move is covered by
``test_telegram_topic_handoff_move.py``.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import HomeChannel, Platform
from gateway.session import SessionStore, build_session_key
from tests.fixtures.storage_seed import seed_session
from tests.gateway.test_telegram_topic_mode import _make_group_source, _make_runner

GROUP = "-100123"
USER = "208214988"


def _forum_runner(tmp_path):
    """A group forum chat whose home is topic 42; no topic is bound to it yet."""
    runner = _make_runner()
    store = SessionStore(tmp_path / "sessions", runner.config)
    runner.session_store, runner._async_session_store = store, None
    db = store.persistence
    db.routing.enable_topic_mode(chat_id=GROUP, user_id=USER)
    runner.persistence = runner._session_db = db
    runner.config.platforms[Platform.TELEGRAM].home_channel = HomeChannel(
        platform=Platform.TELEGRAM, chat_id=GROUP, name="Forum", thread_id="42")
    runner._handle_message = AsyncMock(return_value=None)
    runner._clear_conversation_scope = MagicMock()
    seed_session(db, "cli-a", "cli")
    return runner, store, db


def _route(store, thread_id):
    """The session a message in that forum topic would run."""
    return store.peek_session_id(build_session_key(_make_group_source(thread_id=thread_id)))


async def _handoff(runner):
    return (await asyncio.gather(runner._process_handoff(
        {"id": "cli-a", "title": "A", "handoff_platform": "telegram"}), return_exceptions=True))[0]


@pytest.mark.asyncio
async def test_handoff_into_forum_topic_keeps_it_and_next_message_uses_it(tmp_path):
    """Topic creation unavailable → the handoff lands in the home forum topic 42, routes there,
    and the next inbound message in 42 runs the CLI session rather than a stale one."""
    runner, store, db = _forum_runner(tmp_path)
    runner.adapters[Platform.TELEGRAM].create_handoff_thread = AsyncMock(return_value=None)
    runner._handle_message = AsyncMock(return_value="handoff ok")

    assert await _handoff(runner) is None

    assert _route(store, "42") == "cli-a"
    assert db.routing.get_topic_binding(chat_id=GROUP, thread_id="42").session_id == "cli-a"
    # The next inbound message in the topic resolves to the handed-off session.
    assert _route(store, "42") == "cli-a"
    # The synthetic turn is dispatched into topic 42; the reply delivery is asserted by the
    # existing DM handoff test (test_telegram_topic_handoff_move.py).
    synthetic_source = runner._handle_message.await_args.args[0].source
    assert synthetic_source.thread_id == "42"
    assert synthetic_source.chat_id == GROUP


@pytest.mark.asyncio
async def test_handoff_move_leaves_only_the_new_topic_routed_to_the_handed_off_session(tmp_path):
    """Two handoffs move the conversation to 701 then 702; 702 routes to the CLI session and
    701 is released, so a later message in the new topic cannot fall back to the old session."""
    runner, store, db = _forum_runner(tmp_path)
    create = runner.adapters[Platform.TELEGRAM].create_handoff_thread = AsyncMock(side_effect=["701", "702"])

    assert await _handoff(runner) is None
    assert _route(store, "701") == "cli-a"
    assert db.routing.get_topic_binding(chat_id=GROUP, thread_id="701").session_id == "cli-a"
    assert _route(store, "42") is None

    assert await _handoff(runner) is None
    assert _route(store, "702") == "cli-a"
    assert db.routing.get_topic_binding(chat_id=GROUP, thread_id="702").session_id == "cli-a"
    # The old topic is released on the move, not left routing to the new session.
    assert _route(store, "701") is None
    assert db.routing.get_topic_binding(chat_id=GROUP, thread_id="701") is None
    # A later message in the new topic resolves to the CLI session.
    assert _route(store, "702") == "cli-a"
    assert runner._handle_message.await_count == 2
    assert create.await_count == 2
"""Failed relay replies and their replay after a reconnect.

The original bug: a final sent once whose outcome was unknown (``ledger_attempted_final``) was
saved with no routing metadata, so a relay replay deferred it on every reconnect with
"relay routing metadata unavailable" and dropped it after 24h. The row now keeps the routing the
send used, and these tests pin that fix plus the edges around it: missing routing, a platform the
relay does not front yet, the order of a batch replay, one failure not blocking the batch, and
duplicate events or duplicate sweeps.

Every test builds the row through the real ``ledger_attempted_final`` path (the buggy one) or the
real store, then drives ``GatewayRunner._redeliver_pending_obligations`` with a fresh relay
adapter standing in for the reconnect.
"""

from __future__ import annotations

import json
from typing import cast
from unittest.mock import AsyncMock

import pytest

from gateway import delivery_ledger as dl
from gateway.config import Platform, PlatformConfig
from gateway.delivery_ledger import RECOVERED_MARKER
from gateway.platforms.event import MessageEvent, MessageType
from gateway.relay.adapter import RelayAdapter
from gateway.relay.transport import RelayTransport
from gateway.session import SessionSource
from persistence_assembly import profile_scope
from tests.gateway.relay.stub_connector import StubConnector
from tests.gateway.relay.test_relay_adapter import make_desc
from tests.gateway.test_delivery_ledger import (
    TestGatewayRedeliverySweep as _ReplayHarness,
    _execute,
    _holder,
    _orphan,
    _record,
)

ROUTING = {"scope_id": "workspace", "user_id": "second-user", "profile": "worker"}


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=tmp_path))
    monkeypatch.setattr(dl, "ledger_enabled", lambda: True)


class SelectiveConnector(StubConnector):
    """Stub transport that refuses sends whose content ends with *suffix* (a dead target)."""

    def __init__(self, descriptor, *, suffix: str):
        super().__init__(descriptor)
        self.suffix = suffix

    async def send_outbound(self, action, *, platform=None):
        if str(action.get("content", "")).endswith(self.suffix):
            return {
                "success": False,
                "error": "target not routed to an onboarded tenant",
            }
        return await super().send_outbound(action, platform=platform)


def relay(platform: str = "slack", connector_type=StubConnector, **kwargs):
    """A relay adapter over a stub transport; the transport's identities are its platforms."""
    descriptor = make_desc(platform=platform)
    connector = connector_type(descriptor, **kwargs)
    adapter = RelayAdapter(
        PlatformConfig(), descriptor, cast(RelayTransport, connector)
    )
    return adapter, connector


def replay_runner(adapter):
    runner = _ReplayHarness._runner()
    runner._async_session_store.lookup_by_session_key = AsyncMock(return_value=None)
    runner.adapters = {Platform.RELAY: adapter}
    runner._running = True
    runner._background_tasks = set()
    return runner


def _event(
    chat_id: str, message_id: str, *, platform: str = "slack", text: str = "question"
):
    source = SessionSource(
        platform=Platform(platform),
        chat_id=chat_id,
        scope_id="workspace",
        user_id="second-user",
        profile="worker",
    )
    return MessageEvent(
        text=text,
        message_type=MessageType.TEXT,
        source=source,
        message_id=message_id,
    )


def _ob_row(obligation_id: str) -> dict:
    with _holder()._read_ctx() as conn:
        row = conn.execute(
            """SELECT obligation_id, platform, chat_id, content, state, attempts,
                      last_error, updated_at, owner_pid, routing_metadata
               FROM delivery_obligations WHERE obligation_id=?""",
            (obligation_id,),
        ).fetchone()
    assert row is not None, obligation_id
    keys = (
        "obligation_id",
        "platform",
        "chat_id",
        "content",
        "state",
        "attempts",
        "last_error",
        "updated_at",
        "owner_pid",
        "routing_metadata",
    )
    return dict(zip(keys, row))


def _obligation_ids() -> list[str]:
    with _holder()._read_ctx() as conn:
        return [
            r[0]
            for r in conn.execute(
                "SELECT obligation_id FROM delivery_obligations ORDER BY rowid"
            )
        ]


def _routing(obligation_id: str) -> dict:
    raw = _ob_row(obligation_id)["routing_metadata"]
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ── the original failed replay ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_original_streamed_final_replays_exactly_once_with_its_routing():
    """The regression: a row saved after an uncertain streamed send carries the send's routing
    and redelivers once on reconnect, with the duplicate marker and its tenant."""
    original, _ = relay()
    assert await original.ledger_attempted_final(
        _event("C1", "turn-1"),
        "session",
        "answer",
        error="Timed out: the streamed send may not have landed",
    )

    ids = _obligation_ids()
    assert len(ids) == 1
    oid = ids[0]
    assert _routing(oid) == ROUTING
    assert _ob_row(oid)["state"] == "failed"
    assert _ob_row(oid)["attempts"] == 0

    _orphan(oid)
    replacement, connector = relay()
    runner = replay_runner(replacement)

    assert await runner._redeliver_pending_obligations() == 1
    row = _ob_row(oid)
    assert row["state"] == "delivered"
    assert row["last_error"] is None
    assert len(connector.sent) == 1
    sent = connector.sent[0]
    assert sent["op"] == "send"
    assert sent["content"] == RECOVERED_MARKER + "answer"
    assert {key: sent["metadata"][key] for key in ROUTING} == ROUTING

    # A duplicate sweep after delivery is a no-op, not a second send.
    assert await runner._redeliver_pending_obligations() == 0
    assert len(connector.sent) == 1


# ── missing relay targets ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "routing",
    [None, {}, {"profile": "worker"}, {"thread_id": "171.001"}],
    ids=["none", "empty", "profile-only", "unrelated-keys"],
)
@pytest.mark.asyncio
async def test_missing_routing_defers_without_spending_attempts_or_sending(routing):
    """Fail-closed: a row with no scope/user has no tenant to send to, so it is deferred without
    spending the retry budget and stays recoverable once the row's routing is repaired."""
    _record(routing_metadata=routing)
    _orphan("ob-1")
    adapter, connector = relay()
    runner = replay_runner(adapter)

    assert await runner._redeliver_pending_obligations() == 0
    row = _ob_row("ob-1")
    assert row["state"] == "failed"
    assert row["attempts"] == 0
    assert row["last_error"] == "relay routing metadata unavailable"
    assert connector.sent == []

    # Repeated sweeps neither claim nor spend the budget on an unrouted row.
    for _ in range(dl.MAX_ATTEMPTS + 1):
        assert (
            await runner._redeliver_failed_obligations_for_platform(Platform.SLACK) == 0
        )
    assert _ob_row("ob-1")["attempts"] == 0


@pytest.mark.asyncio
async def test_platform_the_relay_does_not_front_stays_pending_until_it_does():
    """A row for a platform the relay adapter does not front is not a deliverable target: it waits
    without an extra attempt, and delivers once the relay advertises that platform."""
    original, _ = relay()
    assert await original.ledger_attempted_final(
        _event("C9", "turn-9", platform="irc"),
        "session",
        "answer for irc",
        error="Timed out: the streamed send may not have landed",
    )
    oid = _obligation_ids()[0]
    assert _routing(oid) == ROUTING
    _orphan(oid)

    adapter, connector = relay()  # fronts slack only
    runner = replay_runner(adapter)

    assert await runner._redeliver_pending_obligations() == 0
    row = _ob_row(oid)
    assert row["state"] == "failed"
    assert (
        row["attempts"] == 0
    )  # not re-claimed while the relay does not front the platform
    assert connector.sent == []

    # The relay now fronts the plugin platform; the same row redelivers.
    connector._identities = [("irc", "")]
    assert await runner._redeliver_pending_obligations() == 1
    assert _ob_row(oid)["state"] == "delivered"
    assert _ob_row(oid)["attempts"] == 1
    assert len(connector.sent) == 1
    assert connector.sent[0]["content"] == RECOVERED_MARKER + "answer for irc"
    assert connector.sent[0]["chat_id"] == "C9"


# ── replay ordering and partial failures ─────────────────────────────────────


@pytest.mark.asyncio
async def test_replay_delivers_a_batch_in_creation_order():
    """A reconnect sweeps owed rows in creation order and sends each once."""
    original, _ = relay()
    expected = [("C1", "answer one"), ("C2", "answer two"), ("C3", "answer three")]
    for index, (chat_id, content) in enumerate(expected):
        assert await original.ledger_attempted_final(
            _event(chat_id, f"turn-{index}"),
            "session",
            content,
            error="Timed out: the streamed send may not have landed",
        )
    ids = _obligation_ids()
    assert len(ids) == 3
    for oid in ids:
        assert _routing(oid) == ROUTING
        _orphan(oid)

    replacement, connector = relay()
    runner = replay_runner(replacement)
    assert await runner._redeliver_pending_obligations() == 3

    assert [frame["chat_id"] for frame in connector.sent] == [
        chat for chat, _ in expected
    ]
    assert [frame["content"] for frame in connector.sent] == [
        RECOVERED_MARKER + content for _, content in expected
    ]
    assert all(_ob_row(oid)["state"] == "delivered" for oid in ids)


@pytest.mark.asyncio
async def test_one_failed_relay_delivery_does_not_block_the_batch():
    """A dead target in the middle is marked failed and the sweep continues with the rest."""
    original, _ = relay()
    for index, chat_id in enumerate(["C1", "C2", "C3"], 1):
        assert await original.ledger_attempted_final(
            _event(chat_id, f"turn-{index}"),
            "session",
            f"answer {index}",
            error="Timed out: the streamed send may not have landed",
        )
    ids = _obligation_ids()
    assert len(ids) == 3
    for oid in ids:
        _orphan(oid)

    replacement, connector = relay(connector_type=SelectiveConnector, suffix="answer 2")
    runner = replay_runner(replacement)
    assert await runner._redeliver_pending_obligations() == 2

    assert [frame["chat_id"] for frame in connector.sent] == ["C1", "C3"]
    failed = _ob_row(ids[1])
    assert failed["state"] == "failed"
    assert (
        failed["attempts"] == 1
    )  # the replay claim; the uncertain save itself recorded 0
    assert failed["last_error"] == "target not routed to an onboarded tenant"
    assert _ob_row(ids[0])["state"] == "delivered"
    assert _ob_row(ids[2])["state"] == "delivered"


# ── duplicate events ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_duplicate_saves_of_one_event_are_one_obligation_and_one_send():
    """Re-saving the same uncertain final (a duplicate webhook or a retried bookkeeping write)
    replaces the obligation rather than adding one, so the replay sends it once."""
    original, _ = relay()
    event = _event("C1", "turn-dup")
    assert await original.ledger_attempted_final(
        event,
        "session",
        "answer",
        error="Timed out: the streamed send may not have landed",
    )
    assert await original.ledger_attempted_final(
        event,
        "session",
        "answer",
        error="Timed out: the streamed send may not have landed",
    )

    ids = _obligation_ids()
    assert len(ids) == 1
    oid = ids[0]
    assert _routing(oid) == ROUTING
    _orphan(oid)

    replacement, connector = relay()
    runner = replay_runner(replacement)
    assert await runner._redeliver_pending_obligations() == 1
    assert _ob_row(oid)["state"] == "delivered"
    assert len(connector.sent) == 1
    assert connector.sent[0]["content"] == RECOVERED_MARKER + "answer"


@pytest.mark.asyncio
async def test_distinct_turns_with_identical_content_are_separate_obligations():
    """Dedupe is per turn (session + message id + content), not per content: two replies with the
    same text to different chats are two obligations and both redeliver."""
    original, _ = relay()
    for index, chat_id in enumerate(["C1", "C2"], 1):
        assert await original.ledger_attempted_final(
            _event(chat_id, f"turn-{index}", text="same question"),
            "session",
            "same answer",
            error="Timed out: the streamed send may not have landed",
        )

    ids = _obligation_ids()
    assert len(ids) == 2
    for oid in ids:
        assert _routing(oid) == ROUTING
        _orphan(oid)

    replacement, connector = relay()
    runner = replay_runner(replacement)
    assert await runner._redeliver_pending_obligations() == 2
    assert sorted(frame["chat_id"] for frame in connector.sent) == ["C1", "C2"]
    assert all(
        frame["content"] == RECOVERED_MARKER + "same answer" for frame in connector.sent
    )
    assert all(_ob_row(oid)["state"] == "delivered" for oid in ids)


@pytest.mark.asyncio
async def test_delivered_row_is_not_resent_by_a_later_duplicate_sweep():
    """Once delivered, a row survives even if its owner dies: a later sweep never re-sends it."""
    original, _ = relay()
    assert await original.ledger_attempted_final(
        _event("C1", "turn-1"),
        "session",
        "answer",
        error="Timed out: the streamed send may not have landed",
    )
    oid = _obligation_ids()[0]
    _orphan(oid)

    replacement, connector = relay()
    runner = replay_runner(replacement)
    assert await runner._redeliver_pending_obligations() == 1
    assert _ob_row(oid)["state"] == "delivered"

    _orphan(oid)  # simulate the process that delivered it dying afterwards
    assert await runner._redeliver_pending_obligations() == 0
    assert len(connector.sent) == 1

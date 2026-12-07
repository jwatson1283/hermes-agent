"""Matrix ``/resume`` is participant-scoped for a per-user session, not merely room-scoped (#151756 H-1).

Under the default ``group_sessions_per_user=True`` a Matrix group key carries the member
(``…:matrix:group:!room:hs:@alice:hs`` vs ``…:@bob:hs``), so two co-members of one room hold two
different sessions. The Matrix arm of the ``/resume`` guard compared room + thread only, so Bob
could resume Alice's live per-user session in the same room — where the Telegram arm blocks the
identical attempt. The room match stays necessary; the participant match is now required too.
A *shared* Matrix session (``group_sessions_per_user=False``) keeps resuming for every member:
that is the co-member case by design, not the bug.
"""

import asyncio
import json

import pytest

from gateway.config import Platform
from gateway.session import SessionSource, build_session_key
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.test_telegram_observe_resume_ownership import (
    _assert_blocked,
    _assert_switched,
    _handler_runner,
    _resume,
)

ROOM = "!room:hs"
OTHER_ROOM = "!secret-room:hs"


def _matrix_source(user_id="@alice:hs", chat_id=ROOM, chat_type="group", thread_id=None):
    return SessionSource(platform=Platform.MATRIX, chat_id=chat_id, chat_type=chat_type,
                         user_id=user_id, thread_id=thread_id)


def _seed_matrix_row(db, session_id="alice_row", title="Alice Work", chat_id=ROOM):
    """Alice's titled per-user row in ``chat_id``; returns her source (the row's live origin)."""
    alice = _matrix_source(user_id="@alice:hs", chat_id=chat_id)
    seed_session(db, session_id, "matrix", title=title, user_id=alice.user_id, chat_id=alice.chat_id,
                 chat_type=alice.chat_type, session_key=build_session_key(alice),
                 origin_json=json.dumps(alice.to_dict()))
    return alice


def _runner_for(db, caller, origin, *, group_sessions_per_user=True):
    """A ``/resume`` handler runner whose live-origin lookup resolves Alice's session."""
    runner = _handler_runner(db, caller)
    runner.config.group_sessions_per_user = group_sessions_per_user
    runner._gateway_session_origin_for_id = lambda _sid: origin
    return runner


@pytest.fixture
def db(tmp_path):
    return storage_handle(tmp_path)


def test_co_member_cannot_resume_a_same_room_per_user_session(db):
    """Bob's ``/resume Alice Work`` in Alice's own room must be refused and must not switch."""
    alice = _seed_matrix_row(db)
    bob = _matrix_source(user_id="@bob:hs")
    runner = _runner_for(db, bob, alice)
    _assert_blocked(runner, _resume(runner, bob, "/resume Alice Work"), "Alice Work")


def test_owner_still_resumes_her_own_same_room_session(db):
    """The owner keeps her own session — the fix must not over-block the legitimate case."""
    alice = _seed_matrix_row(db)
    runner = _runner_for(db, alice, alice)
    _assert_switched(runner, _resume(runner, alice, "/resume Alice Work"), "Alice Work", "alice_row")


def test_shared_matrix_room_session_still_resumes_for_every_member(db):
    """``group_sessions_per_user=False``: the room key is one session for every member, by design."""
    shared = SessionSource(platform=Platform.MATRIX, chat_id=ROOM, chat_type="group")
    seed_session(db, "shared_row", "matrix", title="Room Work", user_id=None, chat_id=ROOM,
                 chat_type="group",
                 session_key=build_session_key(shared, group_sessions_per_user=False),
                 origin_json=json.dumps(shared.to_dict()))
    bob = _matrix_source(user_id="@bob:hs")
    runner = _runner_for(db, bob, shared, group_sessions_per_user=False)
    _assert_switched(runner, _resume(runner, bob, "/resume Room Work"), "Room Work", "shared_row")


def test_cross_room_denial_does_not_disclose_the_foreign_room(db):
    """The denial must not name the foreign room id (room ids are the routing handle, not for the caller)."""
    alice = _seed_matrix_row(db, chat_id=OTHER_ROOM)
    bob = _matrix_source(user_id="@bob:hs")
    runner = _runner_for(db, bob, alice)
    reply = _resume(runner, bob, "/resume Alice Work")
    assert OTHER_ROOM not in reply
    _assert_blocked(runner, reply, "Alice Work")

"""Matrix ``/resume --cross-room`` is an administrator override, not a self-grant (#151756 M-2).

Every other adapter reaches ``_resume_target_allowed(allow_override=allow_all or allow_cross_room)``,
which returns True only for ``_resume_caller_is_admin`` and otherwise falls through to the
same-origin proof. The Matrix arm returned ``None`` on ``--cross-room`` before any authority check,
so a plain room member could resume any titled session from any other room — the one and only
platform where the flag's authority model differed. With #151756's participant scoping in place that
early return also skipped the participant check, making the flag the last universal bypass.

The flag stays available: a legitimate same-room resume is still allowed with or without it, and an
explicitly-configured administrator still crosses rooms (and ``--all`` now crosses too, as on every
other adapter).
"""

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
BOB = "@bob:hs"
ALICE = "@alice:hs"


def _matrix_source(user_id=ALICE, chat_id=ROOM, chat_type="group", thread_id=None):
    return SessionSource(platform=Platform.MATRIX, chat_id=chat_id, chat_type=chat_type,
                         user_id=user_id, thread_id=thread_id)


def _seed(db, session_id, title, owner, chat_id):
    seed_session(db, session_id, "matrix", title=title, user_id=owner.user_id, chat_id=chat_id,
                 chat_type="group", session_key=build_session_key(owner),
                 origin_json=json.dumps(owner.to_dict()))


def _runner(db, caller, origin, *, admin_ids=()):
    """A ``/resume`` handler whose live-origin lookup resolves ``origin`` (the target's row)."""
    runner = _handler_runner(db, caller, admin_ids=admin_ids)
    runner._gateway_session_origin_for_id = lambda _sid: origin
    return runner


@pytest.fixture
def db(tmp_path):
    return storage_handle(tmp_path)


def _assert_cross_room_switched(runner, reply, title, target_id):
    """The cross-room success copy says "Cross-room resume: resumed …" (lower-case), not "Resumed"."""
    assert "Cross-room resume" in reply and title in reply, reply
    runner.async_session_store.switch_session.assert_awaited_once()
    assert runner.async_session_store.switch_session.await_args.args[1] == target_id
    runner.async_session_store.switch_session.reset_mock()


def test_non_admin_cannot_self_grant_cross_room(db):
    """Bob, a plain member of ROOM, must not reach Alice's session in OTHER_ROOM via the flag."""
    alice = _matrix_source(ALICE, OTHER_ROOM)
    _seed(db, "alice_other_row", "Alice Other Work", alice, OTHER_ROOM)
    bob = _matrix_source(BOB)
    runner = _runner(db, bob, alice)
    reply = _resume(runner, bob, "/resume --cross-room Alice Other Work")
    _assert_blocked(runner, reply, "Alice Other Work")
    assert "--cross-room" not in reply, f"the denial must not advertise a flag the caller cannot use: {reply!r}"


def test_admin_cross_room_still_resumes(db):
    """The explicit administrator keeps the cross-room capability the flag names."""
    alice = _matrix_source(ALICE, OTHER_ROOM)
    _seed(db, "alice_other_row", "Alice Other Work", alice, OTHER_ROOM)
    bob = _matrix_source(BOB)
    runner = _runner(db, bob, alice, admin_ids=(BOB,))
    _assert_cross_room_switched(runner, _resume(runner, bob, "/resume --cross-room Alice Other Work"),
                                "Alice Other Work", "alice_other_row")


def test_non_admin_flag_on_own_room_session_is_still_resumed(db):
    """The flag must not over-block: Bob may pass ``--cross-room`` for his own room's session."""
    bob = _matrix_source(BOB)
    _seed(db, "bob_row", "Bob Work", bob, ROOM)
    runner = _runner(db, bob, bob)
    _assert_cross_room_switched(runner, _resume(runner, bob, "/resume --cross-room Bob Work"),
                                "Bob Work", "bob_row")


def test_non_admin_cannot_self_grant_cross_room_with_the_all_flag(db):
    """``--all`` is the other spelling of the same override; it must not bypass for a member."""
    alice = _matrix_source(ALICE, OTHER_ROOM)
    _seed(db, "alice_other_row", "Alice Other Work", alice, OTHER_ROOM)
    bob = _matrix_source(BOB)
    runner = _runner(db, bob, alice)
    _assert_blocked(runner, _resume(runner, bob, "/resume --all Alice Other Work"),
                    "Alice Other Work")


def test_admin_all_flag_crosses_rooms_on_matrix(db):
    """An administrator's ``--all`` crosses on Matrix exactly as it does on the other adapters."""
    alice = _matrix_source(ALICE, OTHER_ROOM)
    _seed(db, "alice_other_row", "Alice Other Work", alice, OTHER_ROOM)
    bob = _matrix_source(BOB)
    runner = _runner(db, bob, alice, admin_ids=(BOB,))
    _assert_switched(runner, _resume(runner, bob, "/resume --all Alice Other Work"),
                     "Alice Other Work", "alice_other_row")


def test_non_admin_still_blocked_on_a_co_members_same_room_per_user_row(db):
    """#151756's participant scope survives the flag: same room, per-user row, still refused."""
    alice = _matrix_source(ALICE, ROOM)
    _seed(db, "alice_row", "Alice Work", alice, ROOM)
    bob = _matrix_source(BOB)
    runner = _runner(db, bob, alice)
    _assert_blocked(runner, _resume(runner, bob, "/resume --cross-room Alice Work"), "Alice Work")

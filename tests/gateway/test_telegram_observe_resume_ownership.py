"""Telegram observe mode: ``/resume`` in an observed group may not take over a co-member's per-user session.

Observe-mode commands carry ``shared_session=True`` so they key the shared group session (#151040).
The ``/resume`` ownership guard read that flag off the CALLER, so any member's same-chat per-user
row (pre-observe sessions, ``group_sessions_per_user`` rows) passed as "shared" (#151756). The
target's own key decides now; the shared group session itself still resumes for every member.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_key
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tests.gateway.test_telegram_group_gating import _bot_command_entity, _group_message, _make_adapter


def _observed_command_source(from_user_id, text="/resume@hermes_bot abc", thread_id=None):
    """The source the real adapter gives a ``/resume`` sent in an observed group."""
    adapter = _make_adapter(require_mention=True, allowed_chats=["-100"], group_allowed_chats=["-100"],
                            observe_unmentioned_group_messages=True)
    seen = []
    adapter.handle_message = AsyncMock(side_effect=seen.append)
    adapter._enqueue_text_event = seen.append
    adapter._ensure_forum_commands = AsyncMock()
    msg = _group_message(text, from_user_id=from_user_id, thread_id=thread_id,
                         entities=[_bot_command_entity(text, "/resume@hermes_bot")])
    asyncio.run(adapter._handle_command(SimpleNamespace(update_id=1, message=msg, effective_message=None), None))
    (event,) = seen
    assert event.source.shared_session is True and event.source.user_id == str(from_user_id)
    return event.source


def _runner(db=None, *, thread_sessions_per_user=False, group_sessions_per_user=True):
    class _Runner(GatewayRunner):
        persistence = None  # the storage interface handle ``db``, set below

    runner = object.__new__(_Runner)
    runner.config = GatewayConfig(thread_sessions_per_user=thread_sessions_per_user,
                                  group_sessions_per_user=group_sessions_per_user)
    runner.persistence = db
    runner._gateway_session_origin_for_id = lambda _sid: None
    runner._resume_caller_is_admin = lambda _source: False
    return runner


@pytest.fixture
def db(tmp_path):
    return storage_handle(tmp_path)


def _alice_per_user_row(db):
    alice = SessionSource(platform=_observed_command_source(111).platform, chat_id="-100",
                          chat_type="group", user_id="111", user_name="Alice")
    seed_session(db, "alice_row", "telegram", user_id="111", chat_id="-100", chat_type="group",
                 session_key="agent:main:telegram:group:-100:111", origin_json=json.dumps(alice.to_dict()))
    return alice


def test_observed_command_cannot_resume_a_co_members_persisted_per_user_row(db):
    _alice_per_user_row(db)
    bob = _observed_command_source(222)
    runner = _runner(db)
    assert asyncio.run(runner._resume_target_allowed(bob, "alice_row")) is False
    # The owner keeps access to her own row.
    assert asyncio.run(runner._resume_target_allowed(_observed_command_source(111), "alice_row")) is True


def test_observed_command_cannot_resume_a_co_members_live_per_user_session(db):
    alice = _alice_per_user_row(db)
    runner = _runner(db)
    runner._gateway_session_origin_for_id = lambda _sid: alice
    assert asyncio.run(runner._resume_target_allowed(_observed_command_source(222), "alice_row")) is False


def test_observed_shared_group_session_still_resumes_for_every_member(db):
    shared = SessionSource(platform=_observed_command_source(111).platform, chat_id="-100",
                           chat_type="group", shared_session=True)
    seed_session(db, "shared_row", "telegram", user_id=None, chat_id="-100", chat_type="group",
                 session_key="agent:main:telegram:group:-100", origin_json=json.dumps(shared.to_dict()))
    runner = _runner(db)
    for member in (111, 222):
        assert asyncio.run(runner._resume_target_allowed(_observed_command_source(member), "shared_row")) is True
    runner._gateway_session_origin_for_id = lambda _sid: shared
    assert asyncio.run(runner._resume_target_allowed(_observed_command_source(222), "shared_row")) is True


def test_per_user_row_with_null_user_id_column_refuses_a_co_member(db):
    """Residual of #151756: a per-user row whose ``user_id`` column is NULL but whose stored
    origin names its owner is still that owner's row. An observe-mode (shared) caller must not
    be waved through as \"shared\" merely because the column is empty; the owner herself fails
    closed on the NULL column until a writer stores it."""
    alice = SessionSource(platform=_observed_command_source(111).platform, chat_id="-100",
                          chat_type="group", user_id="111", user_name="Alice")
    seed_session(db, "alice_null_uid_row", "telegram", user_id=None, chat_id="-100",
                 chat_type="group", session_key="agent:main:telegram:group:-100:111",
                 origin_json=json.dumps(alice.to_dict()))
    runner = _runner(db)
    assert asyncio.run(runner._resume_target_allowed(_observed_command_source(222), "alice_null_uid_row")) is False
    assert asyncio.run(runner._resume_target_allowed(_observed_command_source(111), "alice_null_uid_row")) is False


def test_participant_less_row_still_fails_closed_for_a_per_user_caller(db):
    seed_session(db, "legacy_row", "telegram", user_id=None, chat_id="-100", chat_type="group",
                 session_key="agent:main:telegram:group:-100")
    caller = SessionSource(platform=_observed_command_source(111).platform, chat_id="-100",
                           chat_type="group", user_id="222")
    assert asyncio.run(_runner(db)._resume_target_allowed(caller, "legacy_row")) is False


def test_row_minted_under_strict_thread_config_stays_per_user_when_config_relaxes(db):
    """The row's OWN key decides whether it is shared, not the caller's live config: a thread row
    written while ``thread_sessions_per_user=True`` carries a participant, so relaxing that flag
    must not re-read it as the thread's shared session (M-1 of the #151756 review)."""
    _seed_per_user_row(db, "alice_thread_row", "Alice Thread Work", "111", thread_id="42",
                       thread_sessions_per_user=True)
    relaxed = _runner(db)  # thread_sessions_per_user=False
    assert asyncio.run(relaxed._resume_target_allowed(
        _observed_command_source(222, thread_id=42), "alice_thread_row")) is False
    # The owner keeps access to her own strict-minted row under the relaxed config.
    assert asyncio.run(relaxed._resume_target_allowed(
        _observed_command_source(111, thread_id=42), "alice_thread_row")) is True


def test_row_minted_under_group_per_user_config_stays_per_user_when_config_relaxes(db):
    """Same axis through ``group_sessions_per_user``: a group row minted per-user keeps its
    participant in the key, so a later ``group_sessions_per_user=False`` cannot hand it to a
    co-member."""
    _seed_per_user_row(db, "alice_row", "Alice Work", "111")
    relaxed = _runner(db, group_sessions_per_user=False)
    assert asyncio.run(relaxed._resume_target_allowed(
        _observed_command_source(222), "alice_row")) is False
    assert asyncio.run(relaxed._resume_target_allowed(
        _observed_command_source(111), "alice_row")) is True


def test_live_observe_session_stored_before_the_shared_flag_still_resumes_for_members(db):
    """An observe group's live session whose origin predates ``shared_session`` (no participant, no
    flag) stays the group's session for every observed member; a per-user caller is still refused."""
    legacy = SessionSource(platform=_observed_command_source(111).platform, chat_id="-100", chat_type="group")
    seed_session(db, "legacy_live", "telegram", user_id=None, chat_id="-100", chat_type="group",
                 session_key="agent:main:telegram:group:-100", origin_json=json.dumps(legacy.to_dict()))
    runner = _runner(db)
    runner._gateway_session_origin_for_id = lambda _sid: legacy
    for member in (111, 222):
        assert asyncio.run(runner._resume_target_allowed(_observed_command_source(member), "legacy_live")) is True
    per_user = SessionSource(platform=legacy.platform, chat_id="-100", chat_type="group", user_id="222")
    assert asyncio.run(runner._resume_target_allowed(per_user, "legacy_live")) is False


# ---------------------------------------------------------------------------
# Handler-level matrix: the /resume command itself, not just the guard
# predicate. A denial must leave the caller's active session untouched —
# ``switch_session`` is the handler's only route mutation, so the mock's
# call log is the assertion that matters alongside the reply text.
# ---------------------------------------------------------------------------

_NAMES = {"111": "Alice", "222": "Bob", "333": "Admin"}


def _seed_per_user_row(db, sid, title, user_id, *, thread_id="", null_user_id_column=False,
                       thread_sessions_per_user=False):
    """A titled per-user group row for ``user_id`` in chat ``-100``; returns its owner source."""
    owner = SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group",
                          user_id=user_id, user_name=_NAMES.get(user_id, user_id), thread_id=thread_id)
    fields = {"thread_id": thread_id} if thread_id else {}
    seed_session(db, sid, "telegram", title=title,
                 user_id=None if null_user_id_column else user_id, chat_id="-100", chat_type="group",
                 session_key=build_session_key(owner, thread_sessions_per_user=thread_sessions_per_user),
                 origin_json=json.dumps(owner.to_dict()), **fields)
    return owner


def _dm_source(user_id):
    return SessionSource(platform=Platform.TELEGRAM, chat_id=user_id, chat_type="dm",
                         user_id=user_id, user_name=_NAMES.get(user_id, user_id))


def _handler_runner(db, entry_source, *, admin_ids=(), thread_sessions_per_user=False):
    """A ``GatewayRunner`` wired for ``_handle_resume_command`` against ``db``.

    The session store is a mock whose ``switch_session`` call log proves whether
    a resume actually switched the active session; ``entry_source`` only seeds
    the current entry's session key. The admin predicate is stubbed by user id,
    as in ``test_resume_command`` — real policy resolution is covered by
    ``test_slash_access_dispatch``."""
    runner = object.__new__(GatewayRunner)
    runner.adapters = {}
    runner.config = SimpleNamespace(platforms={}, group_sessions_per_user=True,
                                    thread_sessions_per_user=thread_sessions_per_user)
    runner._voice_mode = {}
    runner._running_agents = {}
    runner._is_user_authorized = lambda _source: True
    entry = MagicMock(session_id="current_session", session_key=build_session_key(entry_source))
    runner.session_store = MagicMock()
    runner.session_store.persistence = db  # what ``runner.persistence`` borrows
    runner._async_session_store = SimpleNamespace(
        _store=runner.session_store, get_or_create_session=AsyncMock(return_value=entry),
        load_transcript=AsyncMock(return_value=[]), switch_session=AsyncMock(return_value=entry),
        set_model_override=AsyncMock())
    runner._gateway_session_origin_for_id = lambda _sid: None  # seeded rows take the persisted path
    runner._resume_caller_is_admin = lambda src: getattr(src, "user_id", None) in admin_ids
    return runner


def _resume(runner, source, text):
    return asyncio.run(runner._handle_resume_command(MessageEvent(text=text, source=source)))


def _assert_blocked(runner, reply, title):
    assert "blocked" in reply and title in reply
    runner.async_session_store.switch_session.assert_not_awaited()


def _assert_switched(runner, reply, title, target_id):
    assert "Resumed" in reply and title in reply
    runner.async_session_store.switch_session.assert_awaited_once()
    assert runner.async_session_store.switch_session.await_args.args[1] == target_id
    runner.async_session_store.switch_session.reset_mock()


def test_observed_group_each_member_resumes_only_their_own_row_through_handler(db):
    """Two members, two distinct per-user rows in one observed group: each member's
    ``/resume <title>`` switches only to their own row; the co-member's title is
    blocked and the active session is never switched."""
    _seed_per_user_row(db, "alice_row", "Alice Work", "111")
    _seed_per_user_row(db, "bob_row", "Bob Work", "222")
    alice, bob = _observed_command_source(111), _observed_command_source(222)
    runner = _handler_runner(db, bob)

    _assert_blocked(runner, _resume(runner, bob, "/resume Alice Work"), "Alice Work")
    _assert_switched(runner, _resume(runner, bob, "/resume Bob Work"), "Bob Work", "bob_row")
    _assert_blocked(runner, _resume(runner, alice, "/resume Bob Work"), "Bob Work")
    _assert_switched(runner, _resume(runner, alice, "/resume Alice Work"), "Alice Work", "alice_row")


def test_observed_group_null_user_id_column_row_refuses_co_member_through_handler(db):
    """Handler-level pin of the #151756 residual: Alice's row names her in its stored
    origin but its ``user_id`` column is NULL. Bob's observed command must be blocked
    without switching (pre-fix, the shared-caller shortcut waved him through)."""
    _seed_per_user_row(db, "alice_null_row", "Alice Null Work", "111", null_user_id_column=True)
    runner = _handler_runner(db, _observed_command_source(222))
    _assert_blocked(runner, _resume(runner, _observed_command_source(222), "/resume Alice Null Work"),
                    "Alice Null Work")


def test_dm_resume_is_scoped_to_the_dm_owner(db):
    """DM control: Alice resumes her own DM row; Bob, from his own DM, cannot — a
    title from another DM is another origin, blocked without switching."""
    alice_dm, bob_dm = _dm_source("111"), _dm_source("222")
    seed_session(db, "alice_dm_row", "telegram", title="Alice DM Work", user_id="111",
                 chat_id="111", chat_type="dm", session_key=build_session_key(alice_dm),
                 origin_json=json.dumps(alice_dm.to_dict()))
    guard = _runner(db)
    assert asyncio.run(guard._resume_target_allowed(alice_dm, "alice_dm_row")) is True
    assert asyncio.run(guard._resume_target_allowed(bob_dm, "alice_dm_row")) is False

    runner = _handler_runner(db, bob_dm)
    _assert_blocked(runner, _resume(runner, bob_dm, "/resume Alice DM Work"), "Alice DM Work")
    _assert_switched(runner, _resume(runner, alice_dm, "/resume Alice DM Work"), "Alice DM Work",
                     "alice_dm_row")


def test_thread_scoped_resume_in_observed_group(db):
    """Thread matrix under ``thread_sessions_per_user``: a forum thread is a different
    session, so ownership is same-thread AND same-user — for persisted rows and live
    origins alike. Under the default config threads are shared by design, pinned last."""
    owner = _seed_per_user_row(db, "alice_thread_row", "Alice Thread Work", "111",
                               thread_id="42", thread_sessions_per_user=True)
    alice_42 = _observed_command_source(111, thread_id=42)
    bob_42 = _observed_command_source(222, thread_id=42)
    alice_43 = _observed_command_source(111, thread_id=43)
    alice_root = _observed_command_source(111)

    runner = _runner(db, thread_sessions_per_user=True)
    assert asyncio.run(runner._resume_target_allowed(alice_42, "alice_thread_row")) is True
    assert asyncio.run(runner._resume_target_allowed(bob_42, "alice_thread_row")) is False
    assert asyncio.run(runner._resume_target_allowed(alice_43, "alice_thread_row")) is False
    assert asyncio.run(runner._resume_target_allowed(alice_root, "alice_thread_row")) is False
    # Live-origin path agrees with the persisted-row path.
    runner._gateway_session_origin_for_id = lambda _sid: owner
    assert asyncio.run(runner._resume_target_allowed(alice_42, "alice_thread_row")) is True
    assert asyncio.run(runner._resume_target_allowed(bob_42, "alice_thread_row")) is False
    assert asyncio.run(runner._resume_target_allowed(alice_43, "alice_thread_row")) is False

    # Default config (``thread_sessions_per_user=False``): a thread minted SHARED (no participant
    # segment) resumes for every member in that thread — by design, not by the bug. The row above
    # was minted under the strict flag, so it stays Alice's; asserting otherwise was asserting the
    # M-1 bug itself (superseded by test_row_minted_under_strict_thread_config_stays_per_user_when_
    # config_relaxes, which pins the corrected behaviour).
    shared_thread = SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group",
                                  thread_id="42", shared_session=True)
    seed_session(db, "shared_thread_row", "telegram", title="Thread Shared Work", user_id=None,
                 chat_id="-100", chat_type="group", thread_id="42",
                 session_key=build_session_key(shared_thread, thread_sessions_per_user=False),
                 origin_json=json.dumps(shared_thread.to_dict()))
    shared_runner = _runner(db)
    assert asyncio.run(shared_runner._resume_target_allowed(bob_42, "shared_thread_row")) is True
    assert asyncio.run(shared_runner._resume_target_allowed(alice_42, "shared_thread_row")) is True


def test_admin_all_flag_is_what_unlocks_cross_user_resume_in_observed_group(db):
    """Admin control: ``--all`` is the explicit cross-origin intent. An explicitly
    configured admin (333) is still blocked on a plain ``/resume`` of Alice's row and
    a non-admin gains nothing from ``--all``; only admin + ``--all`` switches."""
    _seed_per_user_row(db, "alice_row", "Alice Work", "111")
    admin = _observed_command_source(333)
    runner = _handler_runner(db, admin, admin_ids={"333"})

    _assert_blocked(runner, _resume(runner, admin, "/resume Alice Work"), "Alice Work")
    _assert_blocked(runner, _resume(runner, _observed_command_source(222), "/resume --all Alice Work"),
                    "Alice Work")
    _assert_switched(runner, _resume(runner, admin, "/resume --all Alice Work"), "Alice Work", "alice_row")

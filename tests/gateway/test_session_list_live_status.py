"""``session.list``'s live rows carry the turn's live status on a canonical gateway.

The TUI's ``/indicator word`` reads the roster's status (liveSessions.applyLiveSessionRoster,
current?.status) when it polls ``session.list``; on a canonical owner that roster is
``session.list`` — the active verb is not in its path — so the rows need the same status the
active verb reports or the word shows no state and a queued prompt reads as idle.
"""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from tests.fixtures.storage_seed import seed_session


@pytest_asyncio.fixture
async def owner(tmp_path, monkeypatch):
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore
    from gateway.session_authority import LiveSession, initialize_session_authority
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    started, release = asyncio.Event(), asyncio.Event()

    async def answer(event):
        # A long foreground tool: the turn emits nothing until it returns.
        started.set()
        await release.wait()
        return event.text

    runner = SimpleNamespace(_session_db=store.persistence, session_store=store, _draining=False,
                             _handle_message=answer, _adapter_for_source=lambda source: None)
    authority = await initialize_session_authority(runner, profile_id='live', instance_id='owner')
    seed_session(store.persistence, 'chat', 'telegram')
    authority.sessions['chat'] = LiveSession(SessionSource(platform=Platform.TELEGRAM, chat_id='chat'), 'chat')
    connection = AuthorityConnection(authority, object(), {'user_id': 'viewer'})

    async def listing(**params):
        reply = await connection.dispatch({'id': 1, 'method': 'session.list', 'params': params})
        assert 'result' in reply, reply
        return {row['id']: row for row in reply['result']['sessions']}

    async def active(**params):
        reply = await connection.dispatch({'id': 2, 'method': 'session.active_list', 'params': params})
        assert 'result' in reply, reply
        return {row['id']: row for row in reply['result']['sessions']}

    async def submit(text):
        from gateway.session_contract import SessionRef, Submission
        await authority.submit(connection.actor, Submission(text, SessionRef('live', 'chat'), {'text': text}, 'queue'))
        await asyncio.wait_for(started.wait(), 5)

    yield SimpleNamespace(authority=authority, listing=listing, active=active, submit=submit, release=release)
    release.set()


@pytest.mark.asyncio
async def test_a_canonical_listing_reads_the_turn_status(owner):
    # The regression: on canonical session.list used to return no status at all, so the roster
    # looked idle while a turn ran.
    assert (await owner.listing())['chat']['status'] == 'idle'
    await owner.submit('hi')
    row = (await owner.listing())['chat']
    assert (row['status'], row['running']) == ('working', True), row
    owner.release.set()
    await owner.authority.sessions['chat'].task
    assert (await owner.listing())['chat']['status'] == 'idle'


@pytest.mark.asyncio
async def test_a_turn_blocked_on_a_prompt_reads_waiting(owner, monkeypatch):
    # The queued-prompt case: a turn waiting on an approval reads waiting from the roster, which
    # is what the word's "waiting" style needs.
    await owner.submit('hi')
    monkeypatch.setattr(owner.authority.sessions['chat'].controls, 'waiting_kinds',
                        lambda: ['approval'])
    assert (await owner.listing())['chat']['status'] == 'waiting'
    assert (await owner.active())['chat']['status'] == 'waiting'


@pytest.mark.asyncio
async def test_session_list_and_active_list_agree_on_status(owner):
    # Both verbs compute status through session_active_list._status; a divergence here would
    # mean the listing is not reporting the same turn state the TUI's active verb reports.
    assert (await owner.listing())['chat']['status'] == (await owner.active())['chat']['status'] == 'idle'
    await owner.submit('hi')
    assert (await owner.listing())['chat']['status'] == (await owner.active())['chat']['status'] == 'working'
    owner.release.set()
    await owner.authority.sessions['chat'].task
    assert (await owner.listing())['chat']['status'] == (await owner.active())['chat']['status'] == 'idle'
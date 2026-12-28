"""Regression: a renamed profile's API sessions resume under the new name.

``hermes profile rename`` moves the profile home and migrates the profile-name-keyed identity:
session keys, the receipt's origin, routing rows, API bindings and their declared keys. A session
created under ``alpha`` must resume under ``gamma`` on the route ``agent:gamma:api_server:dm:<id>``
with its binding still resolving the caller's declared key. Two names break that cycle today if
the migration is wrong or partial:

* the profile literally named ``main`` (``agent:main~:``, trailing tilde — not ``agent:main:``) so
  a rekey that builds the namespace from the name leaves those rows behind;
* repeated renames (``alpha`` -> ``beta`` -> ``gamma``), where each hop must rekey again rather
  than depend on the original name.

Also covered: a resume that names a session that does not exist (or belongs to another profile)
must be ``not_found`` — never a fallback to the old profile or to a neighbour profile — and a
rename that is refused (target exists) or whose identity migration fails must not present itself
as a clean rename that leaves the API unable to find the session.
"""

import contextlib
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from gateway.session_api import bind_api_session, declared_api_session, restore_api_session
from gateway.session_persistence import authority_persistence
from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite._backend import translated
from persistence.sqlite.housekeeping.profile_identity import SQLiteProfileIdentityRepository
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import api_binding_key
from tests.gateway.test_session_authorities_multiplex import _reserve_homes, _runner


def _shutdown(runner):
    """Close every store handle a (possibly half-initialized) runner opened; one failing close
    must not leave the rest open."""
    if runner is None:
        return
    for authority in list(getattr(runner, 'session_authorities', None) or []):
        with contextlib.suppress(Exception):
            close_stores_under(authority.persistence.scope.profile_dir)
    with contextlib.suppress(Exception):
        runner.session_store.close_all_db_handles()
    with contextlib.suppress(Exception):
        runner.close_all_session_db_handles()


@contextlib.asynccontextmanager
async def _serving(root, homes, home):
    """A multiplexed runner serving *homes*; yields *home*'s authority, every store closed and every
    home released on exit."""
    from gateway.run_runtime import initialize_gateway_runtime
    from gateway.runtime_ownership import process_ownership
    runner = None
    process_ownership.reserve([h for _, h in homes])
    try:
        runner = _runner(root, homes)
        await initialize_gateway_runtime(runner)
        yield runner.session_authorities.for_home(home)
    finally:
        _shutdown(runner)
        for _, h in homes:
            process_ownership.release(h)


def _rename(root, homes, old, new):
    """What ``rename_profile`` does with no live multiplexer: move the home, then migrate identity.
    Returns the updated homes and the new home."""
    from hermes_cli.profile_identity import _migrate_profile_identity
    renamed = root / 'profiles' / new
    old_home = next(h for name, h in homes if name == old)
    old_home.rename(renamed)
    assert _migrate_profile_identity(old, new, False), f"identity migration {old} -> {new} failed"
    return [item for item in homes if item[0] != old] + [(new, renamed)], renamed


def _authority(runner, home):
    return runner.session_authorities.for_home(home)


@pytest.mark.asyncio
async def test_renamed_profile_main_namespace_api_session_restores(tmp_path, monkeypatch):
    """The profile named ``main`` keys its sessions ``agent:main~:``; renaming it must move those
    rows too, or the API receipt still routes to the retired name and the session is lost."""
    root, homes = _reserve_homes(tmp_path, monkeypatch, names=('main',))
    async with _serving(root, homes, homes[1][1]) as main:
        authority_persistence(main).sessions.create(NewSession(session_id='api-main', source='api_server'))
        bind_api_session(main, 'api-main', declared_key='main-convo')
        # Guard: the namespace really is the tilde one, so the test cannot pass by accident.
        assert main.sessions['api-main'].route == 'agent:main~:api_server:dm:api-main'

    renamed_homes, renamed = _rename(root, homes, 'main', 'gamma')
    async with _serving(root, renamed_homes, renamed) as gamma:
        gamma.sessions.clear()  # drive restore_api_session itself, whatever boot recovery loaded
        restored = restore_api_session(gamma, 'api-main')
        live = gamma.sessions[restored.session_id]
        assert (live.source.profile, live.route) == ('gamma', 'agent:gamma:api_server:dm:api-main')
        # The receipt still resolves the original declared key after the rekey.
        assert declared_api_session(authority_persistence(gamma), 'main-convo') == 'api-main'


@pytest.mark.asyncio
async def test_renamed_profile_api_session_survives_repeated_renames(tmp_path, monkeypatch):
    """Two hops: a session created under ``alpha`` must survive ``alpha`` -> ``beta`` -> ``gamma``,
    still bound and still answering the declared key at the end."""
    root, homes = _reserve_homes(tmp_path, monkeypatch, names=('alpha',))
    async with _serving(root, homes, homes[1][1]) as alpha:
        authority_persistence(alpha).sessions.create(NewSession(session_id='api-hop', source='api_server'))
        bind_api_session(alpha, 'api-hop', declared_key='hop-key')

    homes, home = _rename(root, homes, 'alpha', 'beta')
    async with _serving(root, homes, home) as beta:
        beta.sessions.clear()
        restored = restore_api_session(beta, 'api-hop')
        assert beta.sessions[restored.session_id].route == 'agent:beta:api_server:dm:api-hop'

    homes, home = _rename(root, homes, 'beta', 'gamma')
    async with _serving(root, homes, home) as gamma:
        gamma.sessions.clear()
        restored = restore_api_session(gamma, 'api-hop')
        live = gamma.sessions[restored.session_id]
        assert (live.source.profile, live.route) == ('gamma', 'agent:gamma:api_server:dm:api-hop')
        bind_api_session(gamma, 'api-hop', declared_key='hop-key')
        assert declared_api_session(authority_persistence(gamma), 'hop-key') == 'api-hop'


@pytest.mark.asyncio
async def test_missing_api_session_after_rename_raises_not_found(tmp_path, monkeypatch):
    """After a rename, resuming an id that does not exist — and one that lives in another profile —
    is ``not_found``; the old profile is never falled back to."""
    root, homes = _reserve_homes(tmp_path, monkeypatch, names=('alpha', 'beta'))
    async with _serving(root, homes, homes[1][1]) as alpha:
        authority_persistence(alpha).sessions.create(NewSession(session_id='api-alpha', source='api_server'))
        bind_api_session(alpha, 'api-alpha', declared_key='alpha-key')
        beta_home = next(h for name, h in homes if name == 'beta')
        beta = _authority(alpha.runner, beta_home)
        authority_persistence(beta).sessions.create(NewSession(session_id='api-beta', source='api_server'))
        bind_api_session(beta, 'api-beta')

    homes, home = _rename(root, homes, 'alpha', 'gamma')
    async with _serving(root, homes, home) as gamma:
        gamma.sessions.clear()
        with pytest.raises(AuthorityRefusal, match='not_found'):
            restore_api_session(gamma, 'never-existed')
        # A live session of the neighbour profile must not be borrowed either.
        with pytest.raises(AuthorityRefusal, match='not_found'):
            restore_api_session(gamma, 'api-beta')
        # The session of the renamed profile itself still resolves.
        restored = restore_api_session(gamma, 'api-alpha')
        assert gamma.sessions[restored.session_id].route == 'agent:gamma:api_server:dm:api-alpha'


@pytest.mark.asyncio
async def test_refused_rename_to_existing_target_keeps_source_api_session(tmp_path, monkeypatch):
    """Renaming onto an existing profile is refused before any move or rekey, so the source profile
    keeps its API session, its route and its declared key."""
    from hermes_cli.profiles import rename_profile

    root, homes = _reserve_homes(tmp_path, monkeypatch, names=('alpha', 'beta'))
    async with _serving(root, homes, homes[1][1]) as alpha:
        authority_persistence(alpha).sessions.create(NewSession(session_id='api-kept', source='api_server'))
        bind_api_session(alpha, 'api-kept', declared_key='kept-key')
        with patch('hermes_cli.profiles.check_alias_collision', return_value='skip'), \
             patch('hermes_cli.profiles._live_default_multiplexer', return_value=False):
            with pytest.raises(FileExistsError):
                rename_profile('alpha', 'beta')  # beta already exists

        # Nothing moved, nothing rekeyed: the session still resolves under alpha exactly as before.
        alpha.sessions.clear()
        restored = restore_api_session(alpha, 'api-kept')
        live = alpha.sessions[restored.session_id]
        assert (live.source.profile, live.route) == ('alpha', 'agent:alpha:api_server:dm:api-kept')
        bind_api_session(alpha, 'api-kept', declared_key='kept-key')
        assert declared_api_session(authority_persistence(alpha), 'kept-key') == 'api-kept'
        # And no half-made profile appeared under the new name.
        assert not (root / 'profiles' / 'gamma').exists()


def test_failed_live_gateway_migration_reports_incomplete(tmp_path, monkeypatch, capsys):
    """With a live gateway that refuses the migration, the rename must not claim success: the
    profile moved, but the gateway still holds the old identity until it is restarted and the
    migration is retried."""
    from hermes_cli.profiles import create_profile, rename_profile
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    default_home = tmp_path / '.hermes'
    default_home.mkdir(exist_ok=True)
    monkeypatch.setenv('HERMES_HOME', str(default_home))

    alpha = create_profile('alpha', no_alias=True)
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.sessions import NewSession
    with open_persistence(profile_scope(home=alpha)) as store:
        store.sessions.create(NewSession(session_id='api-live', source='api_server'))

    token = set_hermes_home_override(alpha)
    try:
        with patch('hermes_cli.profiles.check_alias_collision', return_value='skip'), \
             patch('hermes_cli.profiles._live_default_multiplexer', return_value=True), \
             patch('gateway.control_socket.migrate_gateway_profile_identity',
                   return_value={'ok': False, 'reason': 'test refusal'}):
            rename_profile('alpha', 'gamma')
    finally:
        reset_hermes_home_override(token)

    combined = capsys.readouterr().out + capsys.readouterr().err
    assert 'incomplete' in combined.lower()
    assert '✓ Renamed' not in combined
    assert (default_home / 'profiles' / 'gamma').exists()


def test_failed_migration_reports_incomplete_instead_of_success(tmp_path, monkeypatch, capsys):
    """A rename whose identity migration fails must not print success: the operator has to know the
    profile moved but its sessions/routing still point at the old name."""
    from hermes_cli.profiles import create_profile, rename_profile
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    default_home = tmp_path / '.hermes'
    default_home.mkdir(exist_ok=True)
    monkeypatch.setenv('HERMES_HOME', str(default_home))

    alpha = create_profile('alpha', no_alias=True)
    with open_persistence(profile_scope(home=alpha)) as store:
        store.sessions.create(NewSession(session_id='api-failed', source='api_server'))

    def _boom(*_args, **_kwargs):
        with translated():
            raise sqlite3.OperationalError('disk I/O error')

    token = set_hermes_home_override(alpha)
    try:
        with patch('hermes_cli.profiles.check_alias_collision', return_value='skip'), \
             patch('hermes_cli.profiles._live_default_multiplexer', return_value=False), \
             patch.object(SQLiteProfileIdentityRepository, 'rekey_profile', _boom):
            rename_profile('alpha', 'gamma')
    finally:
        reset_hermes_home_override(token)

    out = capsys.readouterr()
    combined = out.out + out.err
    assert 'identity migration failed' in combined or 'incomplete' in combined.lower()
    assert '✓ Renamed' not in combined
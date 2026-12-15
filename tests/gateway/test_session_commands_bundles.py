"""Local-session slash dispatch of skill bundles (#150311 follow-up).

A local (Desktop/Ink) session's ``/<bundle>`` used to be refused
``unsupported_command`` at ``gateway.session_commands._skill_directive``, which only
consulted the individual-skill table — while the completion popup offered the bundle
and the messaging/CLI/TUI paths all expanded it. These tests pin the bundle stage
added there: successful resolution (both members in one directive, bundle wins a
shared slug), missing/invalid handling (skipped-member notice, an all-members-missing
bundle refused ``command_unavailable`` with a detail instead of an empty turn or a
fallthrough to a same-named skill, a malformed bundle file treated as no bundle),
platform scoping of the member check, and parity across the two local dispatch
shapes (``slash.exec`` and ``command.dispatch``) like
``test_session_commands.test_command_authority_precedes_resolution_and_mutation``,
and review follow-ups: a non-UTF-8 bundle file skipped rather than fatal, a
platform-disabled member named in the directive ``notice``, and resolution
failure degraded to ``command_unavailable`` instead of hanging the client.
"""
import json
from types import SimpleNamespace

import pytest

from gateway.session_commands import _skill_directive
from persistence.core.errors import AuthorityRefusal


def _make_skill(skills_dir, slug, body):
    skill_dir = skills_dir / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / 'SKILL.md').write_text(
        f'---\nname: {slug}\ndescription: fixture {slug}\n---\n# {slug}\n{body}\n')


def _make_bundle(bundles_dir, filename, name, members):
    bundles_dir.mkdir(parents=True, exist_ok=True)
    (bundles_dir / f'{filename}.yaml').write_text(
        json.dumps({'name': name, 'skills': members}))


@pytest.fixture
def bundle_env(tmp_path, monkeypatch):
    """An isolated profile home: three skills and four bundles under ``tmp_path``."""
    home = tmp_path
    skills_dir = home / 'skills'
    bundles_dir = home / 'skill-bundles'
    skills_dir.mkdir()
    (home / 'config.yaml').write_text('{}\n')

    _make_skill(skills_dir, 'alpha', 'ALPHA BODY')
    _make_skill(skills_dir, 'beta', 'BETA BODY')
    _make_skill(skills_dir, 'collide', 'SKILL-SIDE COLLIDE BODY')
    _make_bundle(bundles_dir, 'bundle-demo', 'bundle-demo', ['alpha', 'beta'])
    _make_bundle(bundles_dir, 'collide-bundle', 'collide', ['alpha'])
    _make_bundle(bundles_dir, 'holey-bundle', 'holey-bundle', ['alpha', 'ghost-one'])
    _make_bundle(bundles_dir, 'empty-bundle', 'empty-bundle', ['ghost-one', 'ghost-two'])

    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_BUNDLES_DIR', str(bundles_dir))
    monkeypatch.delenv('HERMES_PLATFORM', raising=False)
    import tools.skills_tool as skills_tool_module
    monkeypatch.setattr(skills_tool_module, 'SKILLS_DIR', skills_dir)
    import agent.skill_bundles as bundle_module
    monkeypatch.setattr(bundle_module, '_bundles_cache', {})
    monkeypatch.setattr(bundle_module, '_bundles_cache_mtime', None)
    import agent.skill_commands as skill_commands_module
    monkeypatch.setattr(skill_commands_module, '_skill_commands_by_key', {})
    monkeypatch.setattr(skill_commands_module, '_last_interactive_skill_commands_by_key', {})
    return home


def test_bundle_loads_every_member_into_one_directive(bundle_env):
    directive = _skill_directive('bundle-demo', 'do it', 'route', platform='local')
    assert directive['type'] == 'skill'
    assert directive['name'] == 'bundle-demo'
    assert 'ALPHA BODY' in directive['message']
    assert 'BETA BODY' in directive['message']
    # Bundle display keeps the separator as typed (a space), unlike a skill's em dash.
    assert directive['display'] == '/bundle-demo do it'
    assert 'notice' not in directive


def test_bundle_name_resolves_with_underscore(bundle_env):
    directive = _skill_directive('bundle_demo', 'do it', 'route', platform='local')
    assert directive['name'] == 'bundle-demo'
    assert 'ALPHA BODY' in directive['message']


def test_bundle_directive_is_none_for_a_non_bundle(bundle_env):
    # None is what lets the individual-skill path decide for ordinary skills.
    from gateway.session_commands import _bundle_directive
    assert _bundle_directive('alpha', 'do it', 'route', 'local') is None


def test_bundle_wins_over_a_skill_sharing_its_slug(bundle_env):
    directive = _skill_directive('collide', 'do it', 'route', platform='local')
    assert directive['name'] == 'collide'
    assert 'ALPHA BODY' in directive['message']
    assert 'SKILL-SIDE COLLIDE BODY' not in directive['message']


def test_bundle_with_a_missing_member_reports_skipped_notice(bundle_env):
    directive = _skill_directive('holey-bundle', 'do it', 'route', platform='local')
    assert 'ALPHA BODY' in directive['message']
    assert directive['notice'] == 'Skipped missing skills: ghost-one'


def test_bundle_with_no_member_loaded_is_refused(bundle_env, caplog):
    with pytest.raises(AuthorityRefusal) as excinfo:
        _skill_directive('empty-bundle', 'do it', 'route', platform='local')
    assert excinfo.value.reason == 'command_unavailable'
    assert excinfo.value.detail == (
        "bundle 'empty-bundle' loaded no skills (declared: ghost-one, ghost-two)")
    assert 'no member loaded' in caplog.text


def test_empty_bundle_never_falls_through_to_a_same_named_skill(bundle_env):
    # A skill sharing the dead bundle's slug must not silently load instead.
    _make_skill(bundle_env / 'skills', 'empty-bundle', 'EMPTY SKILL-SIDE BODY')
    import agent.skill_commands as skill_commands_module
    skill_commands_module._skill_commands_by_key.clear()
    skill_commands_module._last_interactive_skill_commands_by_key.clear()
    with pytest.raises(AuthorityRefusal) as excinfo:
        _skill_directive('empty-bundle', 'do it', 'route', platform='local')
    assert excinfo.value.reason == 'command_unavailable'


def test_malformed_bundle_file_is_no_bundle(bundle_env):
    bundles_dir = bundle_env / 'skill-bundles'
    (bundles_dir / 'broken-bundle.yaml').write_text('{not: valid yaml: [')
    with pytest.raises(AuthorityRefusal) as excinfo:
        _skill_directive('broken-bundle', 'do it', 'route', platform='local')
    assert excinfo.value.reason == 'unsupported_command'


def test_unknown_name_is_unsupported(bundle_env):
    with pytest.raises(AuthorityRefusal) as excinfo:
        _skill_directive('not-a-thing', 'do it', 'route', platform='local')
    assert excinfo.value.reason == 'unsupported_command'
    assert excinfo.value.detail is None


def test_single_skill_resolution_is_unchanged(bundle_env):
    directive = _skill_directive('alpha', 'do it', 'route', platform='local')
    assert directive['type'] == 'skill'
    assert directive['name'] == 'alpha'
    assert directive['display'] == '/alpha do it'
    assert 'ALPHA BODY' in directive['message']
    assert 'BETA BODY' not in directive['message']


def test_bundle_members_are_scoped_to_the_session_platform(bundle_env, monkeypatch):
    """The session's platform decides the disabled check, not the gateway
    process's ambient platform (``HERMES_PLATFORM``)."""
    import agent.skill_utils as skill_utils_module

    monkeypatch.setattr(
        skill_utils_module, 'get_disabled_skill_names',
        lambda platform=None: {'beta'} if platform == 'local' else set())

    local = _skill_directive('bundle-demo', 'do it', 'route', platform='local')
    assert 'ALPHA BODY' in local['message']
    assert 'BETA BODY' not in local['message']

    telegram = _skill_directive('bundle-demo', 'do it', 'route', platform='telegram')
    assert 'ALPHA BODY' in telegram['message']
    assert 'BETA BODY' in telegram['message']


def _local_connection(home, monkeypatch):
    from gateway.config import Platform
    from gateway.session import SessionSource
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_controls import AuthorityConnection

    runner = SimpleNamespace(_draining=False, _adapter_for_source=lambda source: None)
    # A legacy runner with no adapter for the local source: the authority
    # check is stubbed, the session itself still resolves for real.
    import gateway.session_local as session_local_module
    monkeypatch.setattr(session_local_module, 'authorize_local_source',
                        lambda *_a, **_k: True)
    authority = SessionAuthority(runner, profile_id=str(home), instance_id='owned',
                                 epoch=1, persistence=None)
    source = SessionSource(platform=Platform.LOCAL, chat_id='local-test', user_id='owner')
    authority.sessions['local-test'] = LiveSession(source, 'route')
    return AuthorityConnection(
        authority, object(),
        {'user_id': 'owner', 'capabilities': ['session:read', 'session:submit']},
        operator=True)


@pytest.mark.asyncio
async def test_local_session_dispatches_bundle_on_both_shapes(bundle_env, monkeypatch):
    connection = _local_connection(bundle_env, monkeypatch)
    try:
        for method, payload in [
                ('slash.exec', {'command': 'bundle-demo do it'}),
                ('command.dispatch', {'name': 'bundle-demo', 'arg': 'do it'})]:
            result = await connection.dispatch(
                {'id': 1, 'method': method,
                 'params': {'session_id': 'local-test', **payload}})
            resolved = result.get('result') or {}
            assert resolved.get('type') == 'skill', result
            assert resolved.get('name') == 'bundle-demo', result
            assert 'ALPHA BODY' in resolved['message'], result
            assert 'BETA BODY' in resolved['message'], result
            assert resolved['display'] == '/bundle-demo do it', result
            # Resolution only: no member body leaks into the display, no turn runs.
            assert 'ALPHA BODY' not in resolved['display'], result
        # Control: an individual skill still resolves through the same shapes.
        result = await connection.dispatch(
            {'id': 1, 'method': 'slash.exec',
             'params': {'session_id': 'local-test', 'command': 'alpha do it'}})
        resolved = result.get('result') or {}
        assert resolved.get('type') == 'skill', result
        assert 'ALPHA BODY' in resolved['message'], result
        assert 'BETA BODY' not in resolved['message'], result
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_local_session_refuses_dead_bundle_on_both_shapes(bundle_env, monkeypatch):
    connection = _local_connection(bundle_env, monkeypatch)
    try:
        for method, payload, reason, detail_part in [
                ('slash.exec', {'command': 'empty-bundle do it'},
                 'command_unavailable', 'ghost-one'),
                ('command.dispatch', {'name': 'empty-bundle', 'arg': 'do it'},
                 'command_unavailable', 'ghost-one'),
                ('slash.exec', {'command': 'not-a-thing do it'},
                 'unsupported_command', None)]:
            result = await connection.dispatch(
                {'id': 1, 'method': method,
                 'params': {'session_id': 'local-test', **payload}})
            error = result.get('error') or {}
            assert error.get('message') == reason, result
            if detail_part is not None:
                assert detail_part in (error.get('data') or {}).get('detail', ''), result
    finally:
        await connection.close()


def test_bundle_with_platform_disabled_member_reports_skipped_notice(bundle_env, monkeypatch):
    """A member disabled for the session platform is named in ``notice`` —
    the user-visible field — not only in the message body header, so the
    dropped skill is explained where the user looks (as missing members are)."""
    import agent.skill_utils as skill_utils_module

    monkeypatch.setattr(
        skill_utils_module, 'get_disabled_skill_names',
        lambda platform=None: {'beta'} if platform == 'local' else set())

    directive = _skill_directive('bundle-demo', 'do it', 'route', platform='local')
    assert 'ALPHA BODY' in directive['message']
    assert 'BETA BODY' not in directive['message']
    assert directive['notice'] == 'Skipped disabled skills: beta'


@pytest.mark.asyncio
async def test_non_utf8_bundle_file_does_not_break_skill_dispatch(bundle_env, monkeypatch):
    """A non-UTF-8 file in ``skill-bundles/`` is skipped (logged), never
    fatal. The bundle scanner sits on every local slash command with no
    registered definition, so one corrupt file must not take down dispatch
    for a plain skill, a real bundle, or an unknown name."""
    (bundle_env / 'skill-bundles' / 'broken.yaml').write_bytes(b'\xff\xfe not utf-8')
    connection = _local_connection(bundle_env, monkeypatch)
    try:
        result = await connection.dispatch(
            {'id': 1, 'method': 'slash.exec',
             'params': {'session_id': 'local-test', 'command': 'alpha do it'}})
        resolved = result.get('result') or {}
        assert resolved.get('type') == 'skill', result
        assert 'ALPHA BODY' in resolved['message'], result

        result = await connection.dispatch(
            {'id': 1, 'method': 'slash.exec',
             'params': {'session_id': 'local-test', 'command': 'bundle-demo do it'}})
        resolved = result.get('result') or {}
        assert resolved.get('type') == 'skill', result
        assert 'ALPHA BODY' in resolved['message'], result
        assert 'BETA BODY' in resolved['message'], result

        result = await connection.dispatch(
            {'id': 1, 'method': 'slash.exec',
             'params': {'session_id': 'local-test', 'command': 'not-a-thing do it'}})
        error = result.get('error') or {}
        assert error.get('message') == 'unsupported_command', result
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_skill_resolution_failure_degrades_to_command_unavailable(bundle_env, monkeypatch):
    """Defense in depth: an unexpected failure while resolving a skill or
    bundle degrades to a renderable ``command_unavailable`` refusal instead
    of escaping dispatch, where the control socket would leave the client
    with a hung request and no response."""
    import gateway.session_commands as session_commands_module

    def _boom(*_args, **_kwargs):
        raise RuntimeError('scanner exploded')

    monkeypatch.setattr(session_commands_module, '_skill_directive', _boom)
    connection = _local_connection(bundle_env, monkeypatch)
    try:
        result = await connection.dispatch(
            {'id': 1, 'method': 'slash.exec',
             'params': {'session_id': 'local-test', 'command': 'alpha do it'}})
        error = result.get('error') or {}
        assert error.get('message') == 'command_unavailable', result
    finally:
        await connection.close()

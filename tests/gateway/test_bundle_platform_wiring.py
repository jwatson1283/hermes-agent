"""Dispatch-level platform wiring for local bundle slash commands.

The unit-seam platform test in ``test_session_commands_bundles`` calls
``_skill_directive(..., platform=...)`` directly, so it cannot catch the
call site in ``gateway.session_commands`` dropping (or mistyping) the
platform argument. This pins the live session's platform — not the gateway
process's ambient ``HERMES_PLATFORM`` — through a real
``AuthorityConnection.dispatch``.
"""
import pytest

from tests.gateway.test_session_commands_bundles import bundle_env, _local_connection


@pytest.mark.asyncio
async def test_dispatch_scopes_members_to_the_live_session_platform(bundle_env, monkeypatch):
    import agent.skill_utils as skill_utils_module

    monkeypatch.setattr(
        skill_utils_module, 'get_disabled_skill_names',
        lambda platform=None: {'beta'} if platform == 'local' else set())
    # One gateway process serves several platforms: the ambient env names another one.
    monkeypatch.setenv('HERMES_PLATFORM', 'telegram')
    connection = _local_connection(bundle_env, monkeypatch)
    try:
        result = await connection.dispatch(
            {'id': 1, 'method': 'slash.exec',
             'params': {'session_id': 'local-test', 'command': 'bundle-demo do it'}})
        resolved = result.get('result') or {}
        assert resolved.get('type') == 'skill', result
        assert 'ALPHA BODY' in resolved['message'], result
        assert 'BETA BODY' not in resolved['message'], result
    finally:
        await connection.close()

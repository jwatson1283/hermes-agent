"""Park/revive must restore adopted profiles' MCP tools, exactly once (#141223).

A shared connection's park deregisters its tools from the owner AND every adopting
profile (``handlers._deregister_mcp_tool_all_scopes``), but a revival re-publishes
the owner's tools only. Before the fix the adopter stayed tool-less until
``/reload-mcp`` or a restart, behind a healthy-looking status. The fix records the
adopters at park time (``runtime._remember_orphaned_adopters``), drains them after
the owner's revival re-registration (``MCPServerTask._register_discovered_tools_if_needed``),
and defers the drain off the MCP loop thread (the revival runs there, and the drain
may connect servers, which blocks its calling thread on the loop).
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hermes_constants import hermes_home_key, reset_hermes_home_override, set_hermes_home_override


def _tool():
    return SimpleNamespace(
        name="t",
        description="d",
        inputSchema={"type": "object", "properties": {}},
        annotations=None,
    )


_LEDGERS = (
    "servers",
    "scope_keys",
    "tool_scopes",
    "adopted_identities",
    "connecting",
    "connect_errors",
    "orphaned_adopters",
    "lazy_configs",
    "lazy_fingerprints",
    "lazy_tool_names",
    "connect_retry_after",
    "connect_failures",
    "error_counts",
    "breaker_opened_at",
    "errors_all_application",
    "trust_levels",
    "tool_read_only_hints",
    "cost_policies",
    "parallel_safe",
    "tool_server_names",
)


@pytest.fixture
def two_profiles(tmp_path, monkeypatch):
    from tools.mcp import connection as _conn
    from tools.mcp import transport as _transport
    from tools.mcp.models import get_runtime_store
    from tools.registry import registry

    store = get_runtime_store()
    homes = {k: tmp_path / "profiles" / k for k in ("a", "b")}
    for home in homes.values():
        home.mkdir(parents=True)
    monkeypatch.setattr("agent.secret_scope.is_multiplex_active", lambda: True)
    monkeypatch.setattr(_conn, "_ensure_mcp_sdk", lambda: True)
    monkeypatch.setattr(_transport, "_filter_suspicious_mcp_servers", lambda servers: servers)
    saved = {n: type(getattr(store, n))(getattr(store, n)) for n in _LEDGERS}
    for n in _LEDGERS:
        getattr(store, n).clear()
    tokens = []

    def enter(which):
        tokens.append(set_hermes_home_override(homes[which]))
        return hermes_home_key(homes[which])

    yield enter
    for toolset in ("mcp-x", "mcp-s"):
        for tool_name in list(registry.get_tool_names_for_toolset(toolset)):
            for home in homes.values():
                registry.deregister(tool_name, scope=hermes_home_key(home))
    for token in reversed(tokens):
        reset_hermes_home_override(token)
    for n in _LEDGERS:
        getattr(store, n).clear()
        getattr(store, n).update(saved[n])
    try:
        from tools.mcp.runtime import _stop_mcp_loop

        _stop_mcp_loop()
    except Exception:
        pass


def test_park_revive_reregisters_profiles_that_adopted_its_connection(two_profiles, caplog):
    import asyncio
    import logging

    from tools.mcp import handlers as reg
    from tools.mcp import manager as disc
    from tools.mcp.connection import MCPServerTask
    from tools.mcp.models import get_runtime_store
    from tools.registry import registry

    store = get_runtime_store()
    cfg = {"url": "https://mcp.example/x", "headers": {"Authorization": "Bearer shared"}}
    two_profiles("a")
    srv_a = MCPServerTask("x")
    srv_a._config = cfg
    srv_a._tools = [_tool()]
    srv_a.session = object()
    srv_a._resolved_identity = reg._adopter_identity_digest("x", cfg)
    disc._adopt_server("x", srv_a)
    srv_a._registered_tool_names = reg._register_server_tools("x", srv_a, cfg)

    scope_b = two_profiles("b")
    assert reg.register_connected_into_current_scope({"x": cfg}) == 1
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]

    two_profiles("a")
    srv_a._shutdown_event.set()
    assert asyncio.run(srv_a._park("test")) is True
    # Adopters are recorded at park time, before the all-scopes deregistration.
    assert store.orphaned_adopters == {scope_b: {"x"}}, dict(store.orphaned_adopters)
    assert registry.get_tool_names_for_toolset("mcp-x") == []
    two_profiles("b")
    assert registry.get_tool_names_for_toolset("mcp-x") == []

    two_profiles("a")
    srv_a.session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[_tool()]))
    )
    # A real revival publishes the adopter overlay on the MCP loop
    # (``restore_adopter_overlay_for_server``); give the task a live loop + ready flag.
    from tools.mcp.runtime import _ensure_mcp_loop

    _ensure_mcp_loop()
    srv_a._ready.set()
    with caplog.at_level(logging.INFO, logger="tools.mcp.client"), patch(
        "tools.mcp.transport._load_mcp_config", lambda: {"x": cfg}
    ):
        asyncio.run(srv_a._discover_tools())
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]
    assert store.orphaned_adopters == {}
    # The revive names the restored adopter scope — the failure it fixes was invisible.
    assert scope_b in caplog.text
    two_profiles("b")
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]

    # Exactly once: a second registration pass (tools already live) must not
    # double-register or resurrect the drain record.
    two_profiles("a")
    srv_a._register_discovered_tools_if_needed()
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]
    assert store.orphaned_adopters == {}
    two_profiles("b")
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]


def test_drain_defers_off_the_mcp_loop_thread(two_profiles, monkeypatch):
    from agent import memory_provider
    from tools.mcp import runtime as lifecycle
    from tools.mcp.models import get_runtime_store

    store = get_runtime_store()
    scope_a = two_profiles("a")
    with store.lock:
        store.orphaned_adopters.setdefault(scope_a, set()).add("x")

    started = []

    class _FakeThread:
        def __init__(self, target, **kwargs):
            self.target, self.kwargs = target, kwargs
            self.undrained_at_spawn = bool(store.orphaned_adopters)
            started.append(self)

        def start(self):
            previous, store.thread = store.thread, None
            try:
                self.target()
            finally:
                store.thread = previous

    monkeypatch.setattr(
        memory_provider, "spawn_context_thread", lambda target, **kwargs: _FakeThread(target, **kwargs)
    )
    monkeypatch.setattr(store, "thread", threading.current_thread())
    lifecycle._reregister_orphaned_adopters()
    assert started and started[0].target is lifecycle._reregister_orphaned_adopters
    assert started[0].kwargs["name"] == "mcp-adopter-rereg"
    assert started[0].undrained_at_spawn
    assert not store.orphaned_adopters

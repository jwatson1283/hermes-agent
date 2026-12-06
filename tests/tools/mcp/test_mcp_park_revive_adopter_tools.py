"""Park/revive must restore adopted profiles' MCP tools, exactly once (#141223).

A shared connection's park deregisters its tools from the owner AND every adopting
profile (``handlers._deregister_mcp_tool_all_scopes``), but a revival re-publishes
the owner's tools only. Before the fix the adopter stayed tool-less until
``/reload-mcp`` or a restart, behind a healthy-looking status. The fix records the
adopters at park time (``runtime._remember_orphaned_adopters``), drains them after
the owner's revival re-registration (``MCPServerTask._register_discovered_tools_if_needed``),
and defers the drain off the MCP loop thread (the revival runs there, and the drain
may connect servers, which blocks its calling thread on the loop).

Beyond the single park/revive cycle, the restoration must stay exact across
repeated park/revive cycles and with several adopted profiles at once: every
adopter gets its tool back exactly once, a profile that removed the server from
its own config while parked gets no stale tool resurrected, and no duplicate or
stale registration remains in any scope.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hermes_constants import (
    get_hermes_home,
    hermes_home_key,
    reset_hermes_home_override,
    set_hermes_home_override,
)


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
def profiles(tmp_path, monkeypatch):
    from tools.mcp import connection as _conn
    from tools.mcp import transport as _transport
    from tools.mcp.models import get_runtime_store
    from tools.registry import registry

    store = get_runtime_store()
    homes = {k: tmp_path / "profiles" / k for k in ("a", "b", "c")}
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


def _shared_cfg():
    return {"url": "https://mcp.example/x", "headers": {"Authorization": "Bearer shared"}}


def _connected_owner(profiles):
    """Owner profile ``a`` with server ``x`` live and its tool registered."""
    from tools.mcp import handlers as reg
    from tools.mcp import manager as disc
    from tools.mcp.connection import MCPServerTask

    cfg = _shared_cfg()
    profiles("a")
    srv = MCPServerTask("x")
    srv._config = cfg
    srv._tools = [_tool()]
    srv.session = object()
    srv._resolved_identity = reg._adopter_identity_digest("x", cfg)
    disc._adopt_server("x", srv)
    srv._registered_tool_names = reg._register_server_tools("x", srv, cfg)
    return srv, cfg


def _adopt(profiles, which, cfg):
    from tools.mcp import handlers as reg

    scope = profiles(which)
    assert reg.register_connected_into_current_scope({"x": cfg}) == 1
    return scope


def _park_owner(profiles, srv):
    import asyncio

    profiles("a")
    srv._shutdown_event.clear()
    srv._shutdown_event.set()
    assert asyncio.run(srv._park("test")) is True


def _revive_owner(profiles, srv, load_config):
    import asyncio

    from tools.mcp.runtime import _ensure_mcp_loop

    profiles("a")
    srv.session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[_tool()]))
    )
    _ensure_mcp_loop()
    srv._ready.set()
    with patch("tools.mcp.transport._load_mcp_config", lambda: load_config()):
        asyncio.run(srv._discover_tools())


def _tool_names_in(profiles, which):
    from tools.registry import registry

    profiles(which)
    return registry.get_tool_names_for_toolset("mcp-x")


def _snapshot(scope):
    from tools.registry import registry

    return registry.snapshot_registration("mcp__x__t", scope=scope)


def _key_for(srv):
    from tools.mcp.models import get_runtime_store

    store = get_runtime_store()
    with store.lock:
        return next(k for k, v in store.servers.items() if v is srv)


def _assert_tools_gone_everywhere(profiles, scopes_by_name):
    for which, scope in scopes_by_name.items():
        assert _tool_names_in(profiles, which) == [], which
        # Local-slot snapshot: no global fallback can mask a stale overlay.
        assert _snapshot(scope) is None, which


def _assert_restored_exactly_once(profiles, srv, scopes_by_name, adopter_scopes):
    from tools.mcp.models import get_runtime_store

    store = get_runtime_store()
    for which, scope in scopes_by_name.items():
        # Exact list equality: one registration, under its own name as the only
        # mcp-x tool in that scope — no duplicates, nothing stale alongside it.
        assert _tool_names_in(profiles, which) == ["mcp__x__t"], which
        assert _snapshot(scope) is not None, which
    assert srv._registered_tool_names == ["mcp__x__t"]
    assert srv._adopter_tool_names == {s: {"mcp__x__t"} for s in adopter_scopes}
    key = _key_for(srv)  # before _store.lock: it is non-reentrant
    with store.lock:
        assert store.tool_scopes.get(key) == set(scopes_by_name.values())
    assert store.orphaned_adopters == {}


def test_park_revive_reregisters_profiles_that_adopted_its_connection(profiles, caplog):
    import asyncio
    import logging

    from tools.mcp import handlers as reg
    from tools.mcp import manager as disc
    from tools.mcp.connection import MCPServerTask
    from tools.mcp.models import get_runtime_store
    from tools.registry import registry

    store = get_runtime_store()
    cfg = {"url": "https://mcp.example/x", "headers": {"Authorization": "Bearer shared"}}
    profiles("a")
    srv_a = MCPServerTask("x")
    srv_a._config = cfg
    srv_a._tools = [_tool()]
    srv_a.session = object()
    srv_a._resolved_identity = reg._adopter_identity_digest("x", cfg)
    disc._adopt_server("x", srv_a)
    srv_a._registered_tool_names = reg._register_server_tools("x", srv_a, cfg)

    scope_b = profiles("b")
    assert reg.register_connected_into_current_scope({"x": cfg}) == 1
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]

    profiles("a")
    srv_a._shutdown_event.set()
    assert asyncio.run(srv_a._park("test")) is True
    # Adopters are recorded at park time, before the all-scopes deregistration.
    assert store.orphaned_adopters == {scope_b: {"x"}}, dict(store.orphaned_adopters)
    assert registry.get_tool_names_for_toolset("mcp-x") == []
    profiles("b")
    assert registry.get_tool_names_for_toolset("mcp-x") == []

    profiles("a")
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
    profiles("b")
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]

    # Exactly once: a second registration pass (tools already live) must not
    # double-register or resurrect the drain record.
    profiles("a")
    srv_a._register_discovered_tools_if_needed()
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]
    assert store.orphaned_adopters == {}
    profiles("b")
    assert registry.get_tool_names_for_toolset("mcp-x") == ["mcp__x__t"]


def test_drain_defers_off_the_mcp_loop_thread(profiles, monkeypatch):
    from agent import memory_provider
    from tools.mcp import runtime as lifecycle
    from tools.mcp.models import get_runtime_store

    store = get_runtime_store()
    scope_a = profiles("a")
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


def test_repeated_park_revive_cycles_restore_adopter_tools_exactly_once(profiles):
    from tools.mcp.models import get_runtime_store

    store = get_runtime_store()
    srv, cfg = _connected_owner(profiles)
    scope_a = profiles("a")
    scope_b = _adopt(profiles, "b", cfg)
    scopes = {"a": scope_a, "b": scope_b}

    for cycle in range(3):
        _assert_restored_exactly_once(profiles, srv, scopes, adopter_scopes={scope_b})

        _park_owner(profiles, srv)
        # Each park re-records the adopter (exactly that one) and strips the
        # tool from every scope — owner and adopter alike, with no stale slot.
        assert store.orphaned_adopters == {scope_b: {"x"}}, (cycle, dict(store.orphaned_adopters))
        _assert_tools_gone_everywhere(profiles, scopes)
        assert srv._registered_tool_names == []

        _revive_owner(profiles, srv, lambda: {"x": cfg})
        assert store.orphaned_adopters == {}, cycle

    # Final state after the last revive: restored once, drained, nothing stale.
    _assert_restored_exactly_once(profiles, srv, scopes, adopter_scopes={scope_b})


def test_multiple_adopted_profiles_all_restored_on_revive(profiles):
    from tools.mcp.models import get_runtime_store

    store = get_runtime_store()
    srv, cfg = _connected_owner(profiles)
    scope_a = profiles("a")
    scope_b = _adopt(profiles, "b", cfg)
    scope_c = _adopt(profiles, "c", cfg)
    scopes = {"a": scope_a, "b": scope_b, "c": scope_c}
    _assert_restored_exactly_once(profiles, srv, scopes, adopter_scopes={scope_b, scope_c})

    _park_owner(profiles, srv)
    # Both adopters — and only they — are recorded for the revival drain.
    assert store.orphaned_adopters == {scope_b: {"x"}, scope_c: {"x"}}, dict(store.orphaned_adopters)
    _assert_tools_gone_everywhere(profiles, scopes)

    _revive_owner(profiles, srv, lambda: {"x": cfg})

    # Owner and BOTH adopters restored exactly once; the drain record is drained
    # for every scope, and no scope keeps a stale or duplicate registration.
    _assert_restored_exactly_once(profiles, srv, scopes, adopter_scopes={scope_b, scope_c})


def test_revive_does_not_resurrect_tool_for_adopter_that_removed_the_server(profiles):
    from tools.mcp.models import get_runtime_store

    store = get_runtime_store()
    srv, cfg = _connected_owner(profiles)
    scope_a = profiles("a")
    scope_b = _adopt(profiles, "b", cfg)
    scope_c = _adopt(profiles, "c", cfg)

    _park_owner(profiles, srv)
    assert store.orphaned_adopters == {scope_b: {"x"}, scope_c: {"x"}}

    # Profile c removed server x from its own config while the connection was
    # parked. The drain runs under each adopter's home, so its config load sees
    # no server for c — it must not resurrect a stale tool there, and must not
    # block b's restoration.
    def load_config():
        if hermes_home_key(get_hermes_home()) == scope_c:
            return {}
        return {"x": cfg}

    _revive_owner(profiles, srv, load_config)

    assert store.orphaned_adopters == {}
    assert _tool_names_in(profiles, "a") == ["mcp__x__t"]
    assert _snapshot(scope_a) is not None
    assert _tool_names_in(profiles, "b") == ["mcp__x__t"]
    assert _snapshot(scope_b) is not None
    assert srv._adopter_tool_names.get(scope_b) == {"mcp__x__t"}
    # c: no tool visible in its scope, and no live overlay slot left behind.
    assert _tool_names_in(profiles, "c") == []
    assert _snapshot(scope_c) is None

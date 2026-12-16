"""Park/revive must restore adopted profiles' MCP tools, exactly once (#141223).

A shared connection's park deregisters its tools from the owner AND every adopting
profile (``handlers._deregister_mcp_tool_all_scopes``), but a revival re-publishes
the owner's tools only. Before the fix the adopter stayed tool-less until
``/reload-mcp`` or a restart, behind a healthy-looking status. The fix records the
adopters at park time (``runtime._remember_orphaned_adopters``), drains them after
the owner's revival re-registration (``MCPServerTask._serve_session``, after ``_ready`` is
set) and defers the drain off the MCP loop thread (the revival runs there, and the drain
may connect servers, which blocks its calling thread on the loop).

Beyond the single park/revive cycle, the restoration must stay exact across
repeated park/revive cycles and with several adopted profiles at once: every
adopter gets its tool back exactly once, a profile that removed the server from
its own config while parked gets no stale tool resurrected, and no duplicate or
stale registration remains in any scope.
"""

from __future__ import annotations

import threading
import time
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
    monkeypatch.setattr(
        _transport, "_filter_suspicious_mcp_servers", lambda servers: servers
    )
    saved = {n: type(getattr(store, n))(getattr(store, n)) for n in _LEDGERS}
    for n in _LEDGERS:
        getattr(store, n).clear()
    tokens = []

    def enter(which):
        tokens.append(set_hermes_home_override(homes[which]))
        return hermes_home_key(homes[which])

    yield enter
    for toolset in ("mcp-x", "mcp-y", "mcp-s"):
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
    return {
        "url": "https://mcp.example/x",
        "headers": {"Authorization": "Bearer shared"},
    }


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


def _revive_owner(profiles, srv, load_config, adopter_scopes, fail_restore_for=()):
    """Drive the real revival path on the MCP loop: ``_serve_session`` with the two network
    handshakes stubbed.

    ``_ready`` is deliberately NOT pre-set: the adopter drain must run after
    ``_ready.set()`` inside ``_serve_session`` -- a drain before it gates on
    ``_server_is_ready`` and drops the pending record, losing the adopter's tools
    (#141223). The drain is deferred to a context thread and publishes on the loop, so the
    lifecycle event is held open until EVERY adopter's overlay has landed, then returns
    "shutdown". Production blocks in ``_wait_for_lifecycle_event`` just as long; tearing
    down here would let the teardown beat the deferred drain and make the test pass/fail on
    a race that does not exist in production. The record is then polled with a bounded
    deadline.

    ``fail_restore_for`` names servers whose overlay restore must raise (M1: one bad server
    must not abandon the adopter's remaining servers); the drain is expected to fall back
    to ``register_mcp_servers`` for those.
    """
    import asyncio

    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from tools.mcp import handlers
    from tools.mcp import runtime as lifecycle
    from tools.mcp.models import get_runtime_store
    from tests.waiting import async_wait_until, wait_until

    profiles("a")
    srv.session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[_tool()]))
    )
    srv._negotiate_session = AsyncMock(return_value=SimpleNamespace(capabilities=None))

    drain_done = threading.Event()
    lifecycle._ensure_mcp_loop()
    loop = lifecycle._store.loop
    assert loop is not None, "MCP loop must be running before the revival"
    from agent import memory_provider

    real_restore = handlers.restore_adopter_overlay_for_server
    real_spawn = memory_provider.spawn_context_thread
    restored: set[str] = set()
    fail_restore_for = set(fail_restore_for)

    def _restore_spy(*args, **kwargs):
        # args: (key, name, server, adopter_scope)
        name = kwargs.get("name", args[1] if len(args) > 1 else None)
        if name in fail_restore_for:
            raise RuntimeError(f"injected restore failure for {name!r}")
        ok = real_restore(*args, **kwargs)
        scope = kwargs.get("adopter_scope", args[3] if len(args) > 3 else None)
        if ok and scope is not None:
            restored.add(scope)
        return ok

    def _spawn_spy(target, **kwargs):
        # The drain runs on a context thread; record when it has finished so the lifecycle
        # event is not released while the drain is still working through the next adopter.
        def _wrapped():
            try:
                target()
            finally:
                drain_done.set()

        return real_spawn(_wrapped, **kwargs)

    async def _wait_for_lifecycle_event():
        # Hold the lifecycle open until the deferred drain has finished AND every adopter
        # that should be restored has landed. Production blocks in _wait_for_lifecycle_event
        # just as long; tearing down earlier would let the teardown beat the deferred drain
        # and make the test pass/fail on a race that does not exist in production.
        try:
            await async_wait_until(
                lambda: drain_done.is_set() and adopter_scopes <= restored,
                timeout=5.0,
                what="the deferred adopter drain to finish restoring every adopter",
            )
        except AssertionError:
            pass
        return "shutdown"

    srv._wait_for_lifecycle_event = _wait_for_lifecycle_event
    with (
        patch.object(handlers, "restore_adopter_overlay_for_server", _restore_spy),
        patch.object(memory_provider, "spawn_context_thread", _spawn_spy),
        patch("tools.mcp.transport._load_mcp_config", lambda: load_config()),
    ):
        lifecycle._run_on_mcp_loop(lambda: srv._serve_session(srv.session, 30.0))
    # The drain is deferred off the loop thread; wait for the record to clear with a
    # bounded deadline before asserting the tools.
    wait_until(lambda: get_runtime_store().orphaned_adopters == {}, timeout=5.0)


def _tool_names_in(profiles, which):
    from tools.registry import registry

    profiles(which)
    return registry.get_tool_names_for_toolset("mcp-x")


def _tools_for(server_name):
    """Tools registered in the CURRENT profile scope (call ``profiles(home)`` first)."""
    from tools.registry import registry

    return registry.get_tool_names_for_toolset(f"mcp-{server_name}")


def _snapshot_for(tool_name, scope):
    from tools.registry import registry

    return registry.snapshot_registration(tool_name, scope=scope)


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
    cfg = {
        "url": "https://mcp.example/x",
        "headers": {"Authorization": "Bearer shared"},
    }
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
    # Real revival on the MCP loop: _serve_session with the handshakes stubbed, _ready NOT
    # pre-set, so the drain runs after it and restores every adopter exactly once.
    with caplog.at_level(logging.INFO):
        _revive_owner(profiles, srv_a, lambda: {"x": cfg}, adopter_scopes={scope_b})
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
    """The loop thread must hand the drain to a context thread and return immediately;
    the drain then runs off-thread and clears the record."""
    from agent import memory_provider
    from tools.mcp import runtime as lifecycle
    from tools.mcp.models import get_runtime_store
    from tests.waiting import wait_until

    store = get_runtime_store()
    scope_a = profiles("a")
    with store.lock:
        store.orphaned_adopters.setdefault(scope_a, set()).add("x")

    drain_entered = threading.Event()
    release_drain = threading.Event()

    class _DeferredThread:
        """Stands in for spawn_context_thread: starts a real thread that holds the drain
        open until released, so a loop thread that waited for it would be observable."""

        def __init__(self, target, **kwargs):
            self.target, self.kwargs = target, kwargs

        def start(self):
            threading.Thread(target=self._run, daemon=True).start()

        def _run(self):
            drain_entered.set()
            release_drain.wait(timeout=5.0)
            self.target()

    monkeypatch.setattr(
        memory_provider,
        "spawn_context_thread",
        lambda target, **kwargs: _DeferredThread(target, **kwargs),
    )

    returned = threading.Event()
    elapsed = {}

    def on_loop_thread():
        # Simulate the MCP loop thread: the store believes this thread is the loop.
        store.thread = threading.current_thread()
        t0 = time.monotonic()
        lifecycle._reregister_orphaned_adopters()
        elapsed["value"] = time.monotonic() - t0
        returned.set()

    worker = threading.Thread(target=on_loop_thread, name="mcp-event-loop", daemon=True)
    # monkeypatch restores the previous store.thread at teardown; the worker simulates the
    # MCP loop thread for the duration of the call.
    monkeypatch.setattr(store, "thread", worker)
    worker.start()

    # The loop thread must return while the drain is still blocked off-thread.
    assert returned.wait(2.0), "loop thread blocked inside the adopter drain"
    assert elapsed["value"] < 2.0, (
        f"loop thread blocked {elapsed['value']:.2f}s in the drain"
    )
    assert drain_entered.is_set(), "drain was never handed to a context thread"
    with store.lock:
        assert store.orphaned_adopters, (
            "loop thread drained inline; the record must still be pending"
        )

    release_drain.set()
    worker.join(5.0)
    assert not worker.is_alive(), (
        "loop thread did not finish after the drain was released"
    )
    # The deferred drain runs off-thread and still clears the record.
    wait_until(lambda: not store.orphaned_adopters, timeout=5.0)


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
        assert store.orphaned_adopters == {scope_b: {"x"}}, (
            cycle,
            dict(store.orphaned_adopters),
        )
        _assert_tools_gone_everywhere(profiles, scopes)
        assert srv._registered_tool_names == []

        _revive_owner(profiles, srv, lambda: {"x": cfg}, adopter_scopes={scope_b})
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
    _assert_restored_exactly_once(
        profiles, srv, scopes, adopter_scopes={scope_b, scope_c}
    )

    _park_owner(profiles, srv)
    # Both adopters — and only they — are recorded for the revival drain.
    assert store.orphaned_adopters == {scope_b: {"x"}, scope_c: {"x"}}, dict(
        store.orphaned_adopters
    )
    assert _assert_tools_gone_everywhere(profiles, scopes) is None

    _revive_owner(profiles, srv, lambda: {"x": cfg}, adopter_scopes={scope_b, scope_c})

    # Owner and BOTH adopters restored exactly once; the drain record is drained
    # for every scope, and no scope keeps a stale or duplicate registration.
    _assert_restored_exactly_once(
        profiles, srv, scopes, adopter_scopes={scope_b, scope_c}
    )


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

    _revive_owner(profiles, srv, load_config, adopter_scopes={scope_b})

    assert store.orphaned_adopters == {}
    assert _tool_names_in(profiles, "a") == ["mcp__x__t"]
    assert _snapshot(scope_a) is not None
    assert _tool_names_in(profiles, "b") == ["mcp__x__t"]
    assert _snapshot(scope_b) is not None
    assert srv._adopter_tool_names.get(scope_b) == {"mcp__x__t"}
    # c: no tool visible in its scope, and no live overlay slot left behind.
    assert _tool_names_in(profiles, "c") == []
    assert _snapshot(scope_c) is None


def test_revival_survives_one_failing_adopter_overlay_restore(profiles, caplog):
    """M1 (#141223): an adopter with two adopted servers where one
    ``restore_adopter_overlay_for_server`` raises must still restore the other server, and
    the failing one must be settled by the ``register_mcp_servers`` fallback — the drain
    record is only left empty once both are actually restored, never with the failing one
    silently dropped.

    x is parked for real (records b and strips x from every scope, owner included). y's adopter
    overlay is dropped while its live shared connection and b's adoption stay intact — the
    second pending entry. A parked server would also detach its session, which the fallback
    needs in order to heal the overlay, so y is left live: same drained overlay state (tool
    gone, adoption intact), just without the disconnect.
    """
    import logging

    from tools.mcp import handlers as reg
    from tools.mcp import manager as disc
    from tools.mcp.connection import MCPServerTask
    from tools.mcp.models import get_runtime_store
    from tools.registry import registry

    store = get_runtime_store()
    cfg_x = _shared_cfg()
    cfg_y = {**cfg_x, "url": "https://mcp.example/y"}

    profiles("a")
    srv_x = MCPServerTask("x")
    srv_x._config = cfg_x
    srv_x._tools = [_tool()]
    srv_x.session = object()
    srv_x._resolved_identity = reg._adopter_identity_digest("x", cfg_x)
    disc._adopt_server("x", srv_x)
    srv_x._registered_tool_names = reg._register_server_tools("x", srv_x, cfg_x)

    srv_y = MCPServerTask("y")
    srv_y._config = cfg_y
    srv_y._tools = [_tool()]
    srv_y.session = object()
    srv_y._resolved_identity = reg._adopter_identity_digest("y", cfg_y)
    disc._adopt_server("y", srv_y)
    srv_y._registered_tool_names = reg._register_server_tools("y", srv_y, cfg_y)

    scope_b = profiles("b")
    assert reg.register_connected_into_current_scope({"x": cfg_x, "y": cfg_y}) == 2
    assert _tools_for("x") == ["mcp__x__t"]
    assert _tools_for("y") == ["mcp__y__t"]

    # Park x for real: records b for x and strips x from every scope (owner included).
    _park_owner(profiles, srv_x)
    assert store.orphaned_adopters == {scope_b: {"x"}}, dict(store.orphaned_adopters)

    # y's adopter overlay is dropped while its live shared connection and b's adoption stay
    # intact — the second pending entry the drain must settle.
    reg._deregister_mcp_tool_all_scopes(srv_y, "mcp__y__t")
    profiles("a")
    srv_y._registered_tool_names = reg._register_server_tools("y", srv_y, cfg_y)
    with store.lock:
        store.orphaned_adopters.setdefault(scope_b, set()).add("y")
    assert store.orphaned_adopters == {scope_b: {"x", "y"}}, dict(
        store.orphaned_adopters
    )
    # b still adopts both, but both overlays are gone.
    profiles("b")
    assert _tools_for("x") == []
    assert _tools_for("y") == []

    calls = []
    real_register = disc.register_mcp_servers

    def _register_spy(servers):
        calls.append(dict(servers))
        return real_register(servers)

    with patch.object(disc, "register_mcp_servers", _register_spy):
        profiles("a")
        with caplog.at_level(logging.INFO):
            _revive_owner(
                profiles,
                srv_x,
                lambda: {"x": cfg_x, "y": cfg_y},
                adopter_scopes={scope_b},
                fail_restore_for={"y"},
            )

    # The record is empty only because BOTH servers are restored: the failing server was
    # repaired by the fallback, not dropped when the record was cleared.
    assert store.orphaned_adopters == {}, dict(store.orphaned_adopters)
    # Check the adopter's scope, not the owner's: the drain repaired both overlays in b.
    profiles("b")
    # The other server was restored through the live shared connection (stripped by the park).
    assert _tools_for("x") == ["mcp__x__t"]
    assert _snapshot_for("mcp__x__t", scope_b) is not None
    # The failing server was retried through the fallback with its config and restored.
    assert any(set(servers) == {"y"} and servers["y"] == cfg_y for servers in calls), (
        calls
    )
    assert _tools_for("y") == ["mcp__y__t"]
    assert _snapshot_for("mcp__y__t", scope_b) is not None
    assert srv_y._adopter_tool_names.get(scope_b) == {"mcp__y__t"}

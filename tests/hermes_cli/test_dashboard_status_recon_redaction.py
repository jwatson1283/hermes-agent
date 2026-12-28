"""A signed-out caller on a gated standalone dashboard gets liveness, not deployment recon.

``/api/status`` is public (``PUBLIC_API_PATHS``), so an all-interfaces dashboard is reachable by
anyone on the network. The gateway's Webapp already answers a signed-out caller with the liveness
and sign-in allowlist; the dashboard answered with the full body, which carries the tenancy map
(gateway_shared_with), install identity, the account-state oracle, the heartbeat wedge timer, and
per-platform ``listener_base``/``metrics`` (host ports and an internal metrics endpoint).

This pins the dashboard case, the nested platform payload, the ``?profile=`` oracle on a gated
bind, and the success/error paths for signed-in and ungated callers.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

import plugins.dashboard_auth.basic as basic_plugin
from hermes_cli import web_server
from hermes_cli.dashboard_auth import clear_providers, register_provider
from hermes_cli.dashboard_auth.routes import _reset_password_rate_limit
from hermes_cli.web_routers import status as status_module

LAN = "http://192.168.50.220:9131"
RECON_TOP_LEVEL = frozenset({
    "gateway_shared_with", "install_id", "nous_session_valid", "gateway_heartbeat_stale_s"})
RECON_PLATFORM = frozenset(("listener_base", "metrics"))


def _walk_keys(value):
    """Every key in a JSON body, at any nesting (platform payloads are nested dicts)."""
    if isinstance(value, dict):
        yield from value
        for child in value.values():
            yield from _walk_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_keys(child)


@pytest.fixture(scope="module")
def password_hash():
    return basic_plugin.hash_password("hunter2")


def _gateway_stub() -> dict:
    """A running gateway with two platforms, each carrying internal recon."""
    return {
        "gateway_running": True,
        "gateway_state": "running",
        "gateway_pid": 4242,
        "gateway_exit_reason": None,
        "gateway_updated_at": "2026-12-28T00:00:00Z",
        "gateway_heartbeat_stale_s": 95.0,
        "gateway_shared_with": ["coder"],
        "gateway_platforms": {
            "telegram": {"state": "connected", "listener_base": "http://127.0.0.1:8642",
                         "metrics": {"url": "http://127.0.0.1:8642/metrics"},
                         "writer_pid": 111},
            "email": {"state": "connected", "listener_base": "http://127.0.0.1:8643",
                      "metrics": {"url": "http://127.0.0.1:8643/metrics"}},
        },
        "runtime": {"gateway_state": "running", "platforms": {}, "active_agents": 0},
    }


async def _resolve_gateway_status_stub(profile_dir, health_url) -> dict:
    return _gateway_stub()


def _local_reads_stub() -> dict:
    return {"version": "1.2.3", "config_version": 7, "latest_config_version": 7,
            "can_update_hermes": False, "nous_session_valid": "valid"}


async def _components_stub(gateway: dict) -> dict:
    return {"gateway": {"status": "ok", "state": "running"},
            "dashboard": {"status": "ok"},
            "storage": {"status": "ok"},
            "platforms": {"status": "ok", "configured": 2, "connected": 2}}


@pytest.fixture(params=["dashboard", "webapp"])
def gated(request, monkeypatch, password_hash):
    """An all-interfaces listener behind the bundled username/password sign-in."""
    monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)
    surface = "webapp" if request.param == "webapp" else "dashboard"
    for key, value in (("bound_host", "0.0.0.0"), ("bound_port", 9131),
                       ("auth_required", True), ("trusted_public_hosts", frozenset())):
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    for key in ("ui_surface", "listener_public_url", "webapp_home", "gateway_runner"):
        if hasattr(web_server.app.state, key):
            monkeypatch.delattr(web_server.app.state, key)
    monkeypatch.setattr(web_server.app.state, "ui_surface", surface, raising=False)
    monkeypatch.setattr(web_server.app.state, "listener_public_url", "", raising=False)

    monkeypatch.setattr(status_module, "_resolve_gateway_status",
                        _resolve_gateway_status_stub)
    monkeypatch.setattr(status_module, "_collect_profile_gateway_topology_cached", lambda: {
        "profiles": ["default", "coder"], "parked_profiles": [],
        "gateway_mode": "multiplex", "gateways": [], "profile_platforms": {}})
    monkeypatch.setattr(status_module, "_status_local_reads", _local_reads_stub)
    monkeypatch.setattr(status_module, "_component_health", _components_stub)
    monkeypatch.setattr(status_module, "_advisory_pressure",
                        lambda status, home: asyncio.sleep(0))
    monkeypatch.setattr(status_module, "_resolve_restart_drain_timeout", lambda: 0)
    monkeypatch.setattr(status_module, "_hosted_webapp_move", lambda: None)
    monkeypatch.setattr(status_module, "get_install_id", lambda: "test-install-id")

    clear_providers()
    register_provider(basic_plugin.BasicAuthProvider(
        username="admin", password_hash=password_hash, secret=b"s" * 32))
    _reset_password_rate_limit()
    yield surface
    clear_providers()


def _signed_in(client: TestClient) -> TestClient:
    login = client.post("/auth/password-login",
                        json={"provider": "basic", "username": "admin", "password": "hunter2"})
    assert login.status_code == 200, login.text
    return client


def _keys_of(body: dict) -> set:
    return set(_walk_keys(body))


def test_unsigned_status_never_carries_recon(gated):
    client = TestClient(web_server.app, base_url=LAN)
    body = client.get("/api/status").json()

    assert body["auth_required"] is True and body["auth_providers"] == ["basic"]
    assert body["gateway_running"] is True and body["gateway_state"] == "running"
    assert body["overall"] == "ok" and body["version"] == "1.2.3"
    if gated == "dashboard":
        assert body["profiles"] == ["default", "coder"]  # Hermes Cloud's profile-list contract (#60585)
    assert not (RECON_TOP_LEVEL & set(body)), sorted(RECON_TOP_LEVEL & set(body))
    assert not (RECON_PLATFORM & _keys_of(body)), sorted(RECON_PLATFORM & _keys_of(body))
    # No host/port figures anywhere, and no ungated-only top-level fields.
    assert "hermes_home" not in body and "config_path" not in body and "gateway_pid" not in body
    assert "gateways" not in body


def test_unsigned_dashboard_ignores_profile_and_does_not_answer_404(gated):
    if gated != "dashboard":
        pytest.skip("the Webapp allowlist already ignores ?profile=")
    client = TestClient(web_server.app, base_url=LAN)
    for name in ("nope", "coder"):
        response = client.get(f"/api/status?profile={name}")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["profiles"] == ["default", "coder"]
        assert not (RECON_TOP_LEVEL & set(body))
        assert not (RECON_PLATFORM & _keys_of(body))


def test_signed_in_dashboard_keeps_recon_and_profile_switch(gated):
    if gated != "dashboard":
        pytest.skip("the Webapp allowlist is stricter by design")
    client = _signed_in(TestClient(web_server.app, base_url=LAN))
    body = client.get("/api/status").json()
    # Authorization must not degrade the product surface either.
    assert body["install_id"] == "test-install-id"
    assert body["nous_session_valid"] == "valid"
    assert body["gateway_heartbeat_stale_s"] == 95.0
    assert body["gateway_shared_with"] == ["coder"]
    platforms = {key: value for key, value in body["gateway_platforms"].items()
                 if isinstance(value, dict)}
    assert platforms["telegram"]["listener_base"] == "http://127.0.0.1:8642"
    assert platforms["telegram"]["metrics"]["url"] == "http://127.0.0.1:8642/metrics"

    # An authorized caller still resolves a real profile and still gets a 404 for a fake one.
    assert client.get("/api/status?profile=default").status_code == 200
    assert client.get("/api/status?profile=nope").status_code == 404


def test_projection_strips_writer_identity_before_redaction():
    """The projection layer is the writer-identity gate; redaction is the recon layer.

    Both run on every gated-unsigned body, so a platform entry must survive projection
    without writer_pid and lose listener_base/metrics without losing its state.
    """
    from hermes_cli.web_routers.status import _project_gateway_platforms, _redact_public_status

    projected = _project_gateway_platforms(
        {"telegram": {"state": "connected", "listener_base": "http://127.0.0.1:8642",
                      "metrics": {"url": "http://127.0.0.1:8642/metrics"}, "writer_pid": 111}},
        None, True, "running")
    assert "writer_pid" not in projected["telegram"]
    assert projected["telegram"]["state"] == "connected"

    body = {"gateway_platforms": projected, "install_id": "x"}
    _redact_public_status(body)
    assert "listener_base" not in body["gateway_platforms"]["telegram"]
    assert "metrics" not in body["gateway_platforms"]["telegram"]
    assert body["gateway_platforms"]["telegram"]["state"] == "connected"
    assert "install_id" not in body


@pytest.fixture
def open_dashboard(monkeypatch):
    """Loopback bind with auth_required False: ungated, but full detail still needs the SPA token."""
    monkeypatch.setattr(web_server.app.state, "bound_host", "127.0.0.1", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_port", 9131, raising=False)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "trusted_public_hosts", frozenset(), raising=False)
    for key in ("ui_surface", "listener_public_url", "webapp_home", "gateway_runner"):
        if hasattr(web_server.app.state, key):
            monkeypatch.delattr(web_server.app.state, key)
    monkeypatch.setattr(web_server.app.state, "ui_surface", "dashboard", raising=False)
    monkeypatch.setattr(web_server.app.state, "listener_public_url", "", raising=False)
    monkeypatch.setattr(status_module, "_resolve_gateway_status",
                        _resolve_gateway_status_stub)
    monkeypatch.setattr(status_module, "_collect_profile_gateway_topology_cached", lambda: {
        "profiles": ["default", "coder"], "parked_profiles": [],
        "gateway_mode": "multiplex", "gateways": [], "profile_platforms": {}})
    monkeypatch.setattr(status_module, "_status_local_reads", _local_reads_stub)
    monkeypatch.setattr(status_module, "_component_health", _components_stub)
    monkeypatch.setattr(status_module, "_advisory_pressure",
                        lambda status, home: asyncio.sleep(0))
    monkeypatch.setattr(status_module, "_resolve_restart_drain_timeout", lambda: 0)
    monkeypatch.setattr(status_module, "_hosted_webapp_move", lambda: None)
    monkeypatch.setattr(status_module, "get_install_id", lambda: "test-install-id")


def _client() -> TestClient:
    return TestClient(web_server.app, base_url="http://127.0.0.1:9131")


def test_loopback_unsigned_dashboard_drops_recon(open_dashboard):
    body = _client().get("/api/status").json()
    assert body["auth_required"] is False
    assert body["gateway_running"] is True and body["profiles"] == ["default", "coder"]
    assert not (RECON_TOP_LEVEL & set(body)), sorted(RECON_TOP_LEVEL & set(body))
    assert not (RECON_PLATFORM & _keys_of(body)), sorted(RECON_PLATFORM & _keys_of(body))


def test_loopback_verified_keeps_the_full_payload(open_dashboard):
    # _require_token demands the SPA-injected token even when auth_required is False, so an
    # ungated bind is "no gate", not "no credential".
    body = _client().get("/api/status",
                         headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}).json()
    assert body["auth_required"] is False
    assert body["install_id"] == "test-install-id"
    assert body["nous_session_valid"] == "valid"
    assert body["gateway_heartbeat_stale_s"] == 95.0
    assert body["gateway_shared_with"] == ["coder"]
    assert body["hermes_home"] and body["gateway_pid"] == 4242
    assert body["gateways"] == []
    assert body["gateway_platforms"]["telegram"].get("listener_base") == "http://127.0.0.1:8642"


def test_redact_helper_is_idempotent_and_shape_tolerant():
    body = {"install_id": "x", "gateway_shared_with": ["coder"],
            "gateway_heartbeat_stale_s": 1.0,
            "gateway_platforms": {"telegram": {"state": "connected", "listener_base": "u",
                                              "metrics": {}, "writer_pid": 1},
                                  "email": "not-a-dict"}}
    status_module._redact_public_status(body)
    assert not (RECON_TOP_LEVEL & set(body))
    assert "listener_base" not in body["gateway_platforms"]["telegram"]
    assert body["gateway_platforms"]["telegram"]["state"] == "connected"
    # A list-shaped platform map and a missing gateway_platforms must not raise either.
    for shape in ({"gateway_platforms": [{"listener_base": "u", "metrics": {}}]},
                  {}, {"gateway_platforms": "scalar"}):
        status_module._redact_public_status(shape)
    assert status_module._redact_public_status({"install_id": "x"}) == {}


def test_in_process_caller_is_not_treated_as_signed_out():
    """Direct calls (no HTTP request) keep the full body; only a real caller can be unsigned."""
    assert asyncio.run(status_module._caller_signed_out(None)) is False
"""hermes-phone-use: gap coverage for the shipping tree (`plugins/hermes-phone-use`).

The canonical suite (`plugins/hermes-phone-use/tests/test_plugin.py`) exercises the core
`run_tool`/`PinkyClient` paths. These tests cover what it does not:

* the error JSON a model actually sees: 401 through a registered handler (no retry, no
  secret echoed), an unreachable endpoint, and fail-closed registration/handling when
  unconfigured — canonical only raises `PinkyError` at the client level;
* HTTP 404 on an established session -> exactly one re-init and one retry (400 is not retried
  at all: it can arrive after execution, so replaying it would re-run the action).
* unattended/cron behaviour *through the handler*: `_unattended()` reads
  `current_cron_execution()` and turns it into `wait_s=0`, so a cron run returns
  `approval_pending` after one call with no chat notice instead of waiting for a person who
  cannot answer
  (canonical passes `wait_s=0` directly and never touches `_unattended`);
* the two approval-oriented tools, `phone_request_approval` and `phone_handoff`, on the
  pending -> one notify -> repeat with `approval_id` -> success path (canonical uses
  `phone_tap`);
* screenshots landing under `$HERMES_HOME/plugin-data/hermes-phone-use/screenshots/` and
  keeping `.jpg` for `image/jpeg` (canonical only uses a bare `tmp_path` folder and PNG).

`plugins/hermes-phone-use` is the shipped, authoritative tree. It equals the catalog pin
a2fc998c except for a recorded local patch set (the 5-minute wait bound, the prompt wording
that hands the `approval_id` back, the cleartext warning, and not retrying 400) — recorded in
the pin fixture's `shipped_files` and guarded by
`test_phone_use_pinned.py::test_shipped_tree_matches_pin_manifest`. `PHONE_USE_PLUGIN_DIR`
overrides the tree under test — used for mutation checks, not in the normal run.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = Path(
    os.environ.get("PHONE_USE_PLUGIN_DIR") or REPO_ROOT / "plugins" / "hermes-phone-use"
)

spec = importlib.util.spec_from_file_location(
    "phone_use_under_test", PLUGIN_DIR / "__init__.py"
)
assert spec is not None and spec.loader is not None
pu = importlib.util.module_from_spec(spec)
sys.modules["phone_use_under_test"] = pu
spec.loader.exec_module(pu)

import hermes_constants  # ships with the plugin's host; patched per test

SERVER_TOKEN = "s" * 40
SECTION_ARG = (
    object()
)  # register_system_prompt_section passes an info object; this hook ignores it
PNG_B64 = base64.b64encode(b"\x89PNG fake").decode()


class FakePinky(BaseHTTPRequestHandler):
    """Fake Pinky: SSE answers, token gate, pending approvals, session expiry, 400s."""

    sessions: dict = {}
    inits: list = []
    attempts: list = []
    requests: list = []
    pending_left: int = 0
    reject_status: int = 0
    reject_sid: str = ""
    mime: str = "image/png"
    server_token: str = SERVER_TOKEN

    def log_message(self, *args):
        pass

    def _send(self, status: int, payload: dict | None = None, sid: str | None = None):
        if getattr(self, "_record", None) is not None:
            self._record["status"] = status
        self.send_response(status)
        if sid:
            self.send_header("Mcp-Session-Id", sid)
        if payload is None:
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        # Record every request, including unauthorized ones, so a test can prove the plugin
        # made exactly one attempt instead of asserting "no authorized call" only.
        self._record = {
            "auth": self.headers.get("Authorization"),
            "method": msg.get("method"),
            "name": (msg.get("params") or {}).get("name"),
            "args": (msg.get("params") or {}).get("arguments"),
            "status": None,
        }
        FakePinky.requests.append(self._record)
        if self.headers.get("Authorization") != f"Bearer {self.server_token}":
            return self._send(401)
        if msg["method"] == "initialize":
            sid = f"s{len(self.inits) + 1}"
            self.inits.append(sid)
            self.sessions[sid] = True
            return self._send(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"serverInfo": {"name": "pinky"}},
                },
                sid,
            )

        sid = self.headers.get("Mcp-Session-Id")
        if msg["method"] == "tools/call":
            self.attempts.append(
                (sid, msg["params"]["name"], dict(msg["params"]["arguments"]))
            )
        if (
            FakePinky.reject_status
            and sid == FakePinky.reject_sid
            and msg["method"] == "tools/call"
        ):
            return self._send(FakePinky.reject_status)
        if sid not in self.sessions:
            return self._send(404)
        if "id" not in msg:
            return self._send(202)
        if msg["method"] == "tools/list":
            tools = json.loads((PLUGIN_DIR / "pinky_tools.json").read_text())["tools"]
            return self._send(
                200, {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": tools}}
            )

        if FakePinky.pending_left > 0:
            FakePinky.pending_left -= 1
            text = "approval_pending · Bruce's iPhone\napproval_id: ap_42\nThe person is deciding."
        else:
            text = 'settled · Bruce\'s iPhone\n[1] button "OK"'
        content = [
            {"type": "text", "text": text},
            {"type": "image", "mimeType": self.mime, "data": PNG_B64},
        ]
        return self._send(
            200, {"jsonrpc": "2.0", "id": msg["id"], "result": {"content": content}}
        )


@pytest.fixture
def pinky():
    FakePinky.sessions, FakePinky.inits, FakePinky.attempts = {}, [], []
    FakePinky.requests = []
    FakePinky.pending_left = 0
    FakePinky.reject_status = 0
    FakePinky.mime = "image/png"
    FakePinky.server_token = SERVER_TOKEN
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakePinky)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def isolated_plugin_state():
    """`_client`/`_ctx` are module globals; never leak one test's client or config into the next."""
    pu._ctx, pu._client, pu._client_key = None, None, ()
    yield
    pu._ctx, pu._client, pu._client_key = None, None, ()


class Ctx:
    """Minimal Hermes tool-context: records registrations, posts notices, reports cron runs."""

    def __init__(self, config: dict | None = None, cron: bool = False):
        self.config = config or {}
        self.cron = cron
        self.tools: list[dict] = []
        self.sections: list[tuple[str, str]] = []
        self.skills: list[str] = []
        self.messages: list[str] = []

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_tool(self, **kw):
        self.tools.append(kw)

    def register_system_prompt_section(self, section_id, content, **kw):
        self.sections.append((section_id, content))

    def register_skill(self, name, path, description=""):
        self.skills.append(name)

    def post_message(self, text):
        self.messages.append(text)

    def current_cron_execution(self):
        return object() if self.cron else None


@pytest.fixture
def make_ctx(monkeypatch, pinky):
    """Register the plugin against the fake Pinky; override the secret with `token`."""

    def _make(
        config: dict | None = None, cron: bool = False, token: str | None = SERVER_TOKEN
    ):
        monkeypatch.setattr(pu, "_token", lambda: token)
        ctx = Ctx({"url": pinky} if config is None else config, cron)
        pu.register(ctx)
        return ctx

    return _make


def handler_for(ctx: Ctx, name: str):
    for tool in ctx.tools:
        if tool["name"] == name:
            return tool["handler"]
    raise AssertionError(f"{name} was not registered")


def _closed_port() -> str:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.close()
    return f"127.0.0.1:{port}"


def test_401_is_not_retried_and_the_token_is_not_echoed(make_ctx, pinky):
    ctx = make_ctx(token="wrong")
    body = json.loads(handler_for(ctx, "phone_tap")({"ref": 1}))
    assert body["success"] is False
    assert "401" in body["error"] and "PINKY_TOKEN" in body["error"]
    # Every request is recorded, including the rejected one. Pinky refused the very first
    # request, and the plugin must not retry it: a retry would resend the same bad token and
    # would replay the action if 401 ever followed execution. One 401, zero authorized calls.
    assert [r["status"] for r in FakePinky.requests] == [401], (
        f"expected a single 401, got {[r['status'] for r in FakePinky.requests]}"
    )
    assert FakePinky.requests[0]["auth"] == "Bearer wrong"
    assert FakePinky.attempts == [], "no authorized tool call reached Pinky"
    assert SERVER_TOKEN not in json.dumps(body)
    assert SERVER_TOKEN not in json.dumps(FakePinky.requests)


def test_registered_handler_reports_unreachable_endpoint(make_ctx):
    url = _closed_port()
    ctx = make_ctx({"url": url})
    body = json.loads(handler_for(ctx, "phone_observe")({}))
    assert body["success"] is False
    assert "unreachable" in body["error"] and url in body["error"]
    assert "Is the Mac awake" in body["error"]


@pytest.mark.parametrize("status", [404])
def test_session_error_reinitializes_once_and_retries(make_ctx, pinky, status):
    FakePinky.reject_status, FakePinky.reject_sid = status, "s1"
    ctx = make_ctx()
    out = handler_for(ctx, "phone_tap")({"ref": 1})
    assert "settled" in out
    assert len(FakePinky.inits) == 2, "exactly one re-init, not a retry loop"
    assert len(FakePinky.attempts) == 2
    assert FakePinky.attempts[0][0] == "s1" and FakePinky.attempts[1][0] == "s2"
    assert FakePinky.attempts[0][1:] == FakePinky.attempts[1][1:], (
        "retry re-sends the same tool call"
    )


def test_400_is_not_retried_as_session_expiry(make_ctx, pinky):
    """A 400 can arrive after the action was executed; replaying it would re-run the action.
    Only 404 (the session/lease is gone) is retried, and only once."""
    FakePinky.reject_status, FakePinky.reject_sid = 400, "s1"
    ctx = make_ctx()
    body = json.loads(handler_for(ctx, "phone_tap")({"ref": 1}))
    assert body["success"] is False
    assert "HTTP 400" in body["error"]
    assert len(FakePinky.inits) == 1, "no re-init for a 400"
    assert len(FakePinky.attempts) == 1, "a 400 must not replay the tool call"
    calls = [r for r in FakePinky.requests if r["method"] == "tools/call"]
    assert len(calls) == 1 and calls[0]["name"] == "phone_tap", "no second call at all"


def test_wait_budget_is_below_the_host_tool_deadline():
    """The host's sequential tool deadline is 420 s (agent/tool_executor.py:144), and plugin
    tools carry no execution_timeout, so a longer wait would be abandoned as tool_timeout
    before the person could answer."""
    assert 0 < pu.WAIT_FOR_PERSON_S < 420


def test_handler_returns_pending_with_approval_id_when_the_wait_expires(
    make_ctx, pinky, monkeypatch
):
    """With a tiny budget the handler must stop polling, return the pending text with the
    approval_id, and hand the model the re-call instruction instead of blocking out."""
    FakePinky.pending_left = 1000
    monkeypatch.setattr(pu, "WAIT_FOR_PERSON_S", 0.05)
    ctx = make_ctx()
    started = time.monotonic()
    out = handler_for(ctx, "phone_request_approval")({"summary": "Deploy?"})
    elapsed = time.monotonic() - started
    assert out.startswith("approval_pending")
    assert "approval_id: ap_42" in out
    assert "re-call with this approval_id" in out
    assert len(FakePinky.attempts) >= 1
    assert len(ctx.messages) == 1, "the one-time chat notice still fires"
    assert elapsed < 2.0, "must stop at the budget, not wait the full 600 s"


def test_cron_handler_returns_pending_immediately_without_notifying(make_ctx, pinky):
    FakePinky.pending_left = 5
    ctx = make_ctx(cron=True)
    started = time.monotonic()
    out = handler_for(ctx, "phone_request_approval")({"summary": "Deploy?"})
    elapsed = time.monotonic() - started
    assert out.startswith("approval_pending")
    assert len(FakePinky.attempts) == 1, "unattended must not poll or block"
    assert ctx.messages == [], "no chat notice during a cron run"
    assert elapsed < 2.0, "would be ~600s if the 10-minute wait were honoured"


@pytest.mark.parametrize("tool", ["phone_request_approval", "phone_handoff"])
def test_approval_tools_pending_notifies_once_then_repeats_with_approval_id(
    make_ctx, pinky, tool
):
    FakePinky.pending_left = 1
    ctx = make_ctx()
    args = (
        {"summary": "Deploy?"}
        if tool == "phone_request_approval"
        else {"reason": "Unlock the phone?"}
    )
    out = handler_for(ctx, tool)(args)
    assert "settled" in out
    assert [c[2].get("approval_id") for c in FakePinky.attempts] == [None, "ap_42"]
    assert len(ctx.messages) == 1 and "waiting for you in Pinky" in ctx.messages[0]


def test_screenshot_saved_under_hermes_home_plugin_data(
    make_ctx, pinky, monkeypatch, tmp_path
):
    home = tmp_path / "home"
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: str(home))
    ctx = make_ctx()
    out = handler_for(ctx, "phone_observe")({"screenshot": True})
    shot = Path(out.split("screenshot: ")[1].split(" ")[0])
    assert (
        shot.parent.resolve()
        == (home / "plugin-data" / "hermes-phone-use" / "screenshots").resolve()
    )
    assert shot.read_bytes() == base64.b64decode(PNG_B64)
    assert f"MEDIA:{shot}" in out


def test_jpeg_screenshot_keeps_jpg_extension(make_ctx, pinky, monkeypatch, tmp_path):
    FakePinky.mime = "image/jpeg"
    home = tmp_path / "home"
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: str(home))
    ctx = make_ctx()
    out = handler_for(ctx, "phone_observe")({"screenshot": True})
    shot = Path(out.split("screenshot: ")[1].split(" ")[0])
    assert shot.suffix == ".jpg"
    assert (
        shot.parent.resolve()
        == (home / "plugin-data" / "hermes-phone-use" / "screenshots").resolve()
    )


def test_check_fn_requires_both_url_and_token(monkeypatch):
    monkeypatch.setattr(pu, "_token", lambda: None)
    ctx = Ctx({})
    pu.register(ctx)
    assert ctx.tools[0]["check_fn"]() is False, (
        "no url and no token must not register as available"
    )

    _, content = ctx.sections[0]
    rendered = content(SECTION_ARG) if callable(content) else content
    assert rendered == "", "prompt section stays empty when unconfigured"

    monkeypatch.setattr(pu, "_token", lambda: SERVER_TOKEN)
    token_only = Ctx({})
    pu.register(token_only)
    assert len(token_only.tools) == 14
    assert all(t["check_fn"]() is False for t in token_only.tools), (
        "token alone is not enough"
    )

    configured = Ctx({"url": "10.0.0.5:7465"})
    pu.register(configured)
    assert configured.tools[0]["check_fn"]() is True
    section_content = configured.sections[0][1]
    assert (
        section_content(SECTION_ARG) if callable(section_content) else section_content
    ).strip()


def test_handler_fails_closed_when_unconfigured(make_ctx, pinky, monkeypatch):
    monkeypatch.setattr(pu, "_token", lambda: None)
    ctx = make_ctx({}, token=None)
    body = json.loads(handler_for(ctx, "phone_tap")({"ref": 1}))
    assert body["success"] is False
    assert "Set the url setting" in body["error"]
    assert FakePinky.attempts == [] and FakePinky.inits == [], (
        "unconfigured tool must not call Pinky"
    )

"""undo-send: catalog entry and pinned-plugin tests.

undo-send is an external plugin (helenn-szn/undo-send) pinned by commit in
``plugin-catalog/undo-send.yaml``. The pinned tree is vendored unmodified at
``tests/plugins/fixtures/undo-send-pin-<sha>/`` so these tests run offline, and
``PIN.json`` hashes every vendored file.

The integration tests drive the real delivery path, not a re-implementation:
plugin manager -> registered middleware/hook/commands -> the plugin's SQLite
store -> the dashboard API, with a temp HERMES_HOME and a fake gateway adapter.

Coverage:
  * successful undo: /unsend <id>, /unsend (newest), /unsend all, /sendnow,
    the Desktop API, and chat "undo" for an allowlisted sender in the same chat
  * cancellation-window expiry: a held action does not run before its due time
    and runs once (with a real HTTP call in one test)
  * invalid requests: unknown ids, empty queue, actions that already sent or
    cancelled, API 404/ok-false shapes
  * permission checks: chat undo is allowlisted (platform:user_id), scoped to
    the action's chat, and off by default
  * catalog validation: the entry passes the catalog validator and matches the
    vendored pin's sha/version/capabilities; the vendored tree matches the
    upstream commit when git+network are available

No catalog metadata or schema change is needed: the live undo-send entry is
final, so this task only adds tests and the test fixture.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import hermes_yaml as yaml
from hermes_cli import plugins as plugins_mod

PIN_SHA = "10d388c951245ceeabc1101bb8ff65e75f4f6737"
FIXTURE = Path(__file__).parent / "fixtures" / f"undo-send-pin-{PIN_SHA}"
REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRY = REPO_ROOT / "plugin-catalog" / "undo-send.yaml"
UPSTREAM = "https://github.com/helenn-szn/undo-send"
VENDORED_EXTRA = {"PIN.json", "VENDORED.md"}

if str(FIXTURE) not in sys.path:
    sys.path.insert(0, str(FIXTURE))

from undo_send.classify import Rules, classify
from undo_send.origin import current_origin, parse_senders


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _pin() -> dict:
    return json.loads((FIXTURE / "PIN.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def _write_home(tmp_path, monkeypatch, *, window=30, senders=("telegram:100",)):
    """Install the vendored plugin into a throwaway HERMES_HOME and load it."""
    home = tmp_path / "hermes-home"
    (home / "plugins").mkdir(parents=True)
    shutil.copytree(
        FIXTURE,
        home / "plugins" / "undo-send",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    bundled = tmp_path / "bundled-plugins"
    bundled.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "plugins": {
                    "enabled": ["undo-send"],
                    "entries": {
                        "undo-send": {
                            "settings": {
                                "window_seconds": window,
                                "undo_senders": list(senders),
                            }
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    plugins_mod._reset_plugin_managers_for_tests()
    plugins_mod.discover_plugins()

    manager = plugins_mod.get_plugin_manager()
    loaded = [p for p in manager.list_plugins() if p["name"] == "undo-send"]
    assert len(loaded) == 1, loaded
    assert loaded[0]["enabled"] and loaded[0]["error"] is None
    return home


def _load_api():
    spec = importlib.util.spec_from_file_location(
        "_undo_send_api_under_test", FIXTURE / "dashboard" / "plugin_api.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._store = None
    return module


def _env(tmp_path, monkeypatch, *, window=30, senders=("telegram:100",)):
    """Loaded plugin + its dashboard API mounted at the catalog prefix."""
    home = _write_home(tmp_path, monkeypatch, window=window, senders=senders)
    api = _load_api()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/undo-send")
    return SimpleNamespace(
        home=Path(home),
        api=api,
        client=TestClient(app),
        store_path=Path(home) / "plugin-data" / "undo-send" / "pending.db",
        unsend=plugins_mod.get_plugin_command_handler("unsend"),
        sendnow=plugins_mod.get_plugin_command_handler("sendnow"),
        listing=plugins_mod.get_plugin_command_handler("undo-send"),
    )


@pytest.fixture
def undo(tmp_path, monkeypatch):
    return _env(tmp_path, monkeypatch, window=30, senders=("telegram:100",))


@pytest.fixture
def undo_off(tmp_path, monkeypatch):
    return _env(tmp_path, monkeypatch, window=30, senders=())


def _pending(env) -> list[dict]:
    return env.client.get("/api/plugins/undo-send/pending").json()["items"]


def _recent(env) -> list[dict]:
    return env.client.get("/api/plugins/undo-send/recent").json()["items"]


def _wait_pending(env, timeout=5.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = _pending(env)
        if rows:
            return rows
        time.sleep(0.02)
    return _pending(env)


def _wait_pending_count(env, count: int, timeout=5.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = _pending(env)
        if len(rows) >= count:
            return rows[:count]
        time.sleep(0.02)
    return _pending(env)


def _wait_until(predicate, timeout=5.0, interval=0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _hold(tool_name="send_message", args=None, *, execute=None):
    """Run the plugin's registered middleware in a thread.

    Returns (thread, box, ran). ``ran`` records every tool call the middleware
    let through; ``execute`` optionally performs the real tool call (used by
    the HTTP test). Without it the call is recorded and returns a canned result.
    """
    args = {"channel": "telegram", "to": "100", "text": "hi"} if args is None else args
    ran = []
    box = {}

    if execute is None:

        def next_call(a):
            ran.append(a)
            return '{"ok": true}'
    else:

        def next_call(a):
            ran.append(a)
            return execute(a)

    def call():
        box["out"] = plugins_mod.invoke_middleware(
            "tool_execution",
            tool_name=tool_name,
            args=args,
            original_args=args,
            session_id="test-session",
            conversation_id="test-session",
            next_call=next_call,
        )

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    return thread, box, ran


def _finish(thread, box, timeout=10):
    thread.join(timeout)
    assert not thread.is_alive(), "middleware did not finish"
    return box.get("out")


def _hook(env, text, *, user_id="100", chat_id="100", platform="telegram"):
    """Invoke the registered pre_gateway_dispatch hook with a fake gateway."""
    sent = []

    class Adapter:
        async def send(self, chat_id_, text_, reply_to=None):
            sent.append((chat_id_, text_, reply_to))

    platform_name = platform
    user_name = user_id
    chat_name = chat_id

    gateway = SimpleNamespace(adapters={platform_name: Adapter()})
    source = SimpleNamespace(
        platform=platform_name, user_id=user_name, chat_id=chat_name
    )

    event = SimpleNamespace(text=text, source=source, message_id="msg-1")

    result = asyncio.run(
        plugins_mod._delivery_manager().ainvoke_hook(
            "pre_gateway_dispatch",
            event=event,
            gateway=gateway,
            session_store=None,
        )
    )
    return result, sent


def _store(env):
    return env.api.Store(env.store_path)


def _hold_row(
    env,
    *,
    tool="send_message",
    summary="send_message to 100",
    window=30,
    origin="telegram:100",
    session="sess",
):
    store = _store(env)
    aid = store.add(tool, summary, window, session, origin)
    return aid, store.get(aid)


class _HitHandler(BaseHTTPRequestHandler):
    hits = None

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        type(self).hits.append(self.path)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def hit_server():
    _HitHandler.hits = []
    server = HTTPServer(("127.0.0.1", 0), _HitHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield _HitHandler.hits, server.server_port
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# catalog + vendored fixture (unit)
# ---------------------------------------------------------------------------


def test_catalog_entry_validates_and_matches_pin():
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/validate_plugin_catalog.py"),
            str(ENTRY),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK" in proc.stdout

    entry = yaml.safe_load(ENTRY.read_text(encoding="utf-8"))
    manifest = yaml.safe_load((FIXTURE / "plugin.yaml").read_text(encoding="utf-8"))
    pin = _pin()

    assert entry["name"] == "undo-send"
    assert entry["sha"] == PIN_SHA == pin["pin_sha"]
    assert entry["version"] == manifest["version"] == pin["version"] == "0.3.2"
    assert entry["requires_hermes"] == manifest["requires_hermes"] == ">=0.23.0"
    assert entry["repo"] == "https://github.com/helenn-szn/undo-send"
    assert entry["maintainer"] == "helenn-szn"
    assert entry["tier"] == "community"
    assert entry["category"] == "tools"
    assert entry["readme"] is True
    assert entry["platforms"] == []

    caps = entry["capabilities"]
    assert caps["provides_tools"] == manifest["provides_tools"] == []
    assert (
        caps["provides_hooks"] == manifest["provides_hooks"] == ["pre_gateway_dispatch"]
    )
    assert (
        caps["provides_middleware"]
        == manifest["provides_middleware"]
        == ["tool_execution"]
    )
    assert caps["requires_env"] == []


def test_vendored_files_match_pin_manifest():
    pin = _pin()
    vendored = {
        str(p.relative_to(FIXTURE))
        for p in FIXTURE.rglob("*")
        if p.is_file()
        and "__pycache__" not in p.parts
        and p.suffix not in {".pyc", ".pyo"}
    }
    assert vendored == set(pin["files"]) | VENDORED_EXTRA
    for rel, digest in pin["files"].items():
        assert _sha(FIXTURE / rel) == digest, f"vendored file drifted: {rel}"


def test_vendored_tree_matches_upstream_pin(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not available")
    repo = tmp_path / "undo-send-upstream"
    proc = subprocess.run(
        ["git", "clone", "--quiet", UPSTREAM, str(repo)],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        pytest.skip(
            f"upstream unreachable ({proc.stderr.strip()[:200]}); offline hash pinning still applies"
        )

    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{PIN_SHA}^{{commit}}"],
        check=False,
        capture_output=True,
    )
    assert proc.returncode == 0, (
        f"pin {PIN_SHA} not found upstream (rewritten/force-pushed?)"
    )

    tree = tmp_path / "upstream-tree"
    tree.mkdir()
    paths = (
        "plugin.yaml __init__.py undo_send dashboard desktop LICENSE README.md".split()
    )
    archive = tmp_path / "upstream.tar"
    with archive.open("wb") as fh:
        subprocess.run(
            ["git", "-C", str(repo), "archive", PIN_SHA, "--", *paths],
            check=True,
            stdout=fh,
        )
    extract = tmp_path / "upstream-extract"
    extract.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(extract)], check=True)

    vendored = {rel: _sha(FIXTURE / rel) for rel in _pin()["files"]}
    upstream = {
        str(p.relative_to(extract)): _sha(p) for p in extract.rglob("*") if p.is_file()
    }
    assert vendored == upstream, (
        "vendored tree differs from the pinned commit:\n"
        + "\n".join(
            f"  {rel}: vendored={vendored.get(rel)} upstream={upstream.get(rel)}"
            for rel in sorted(set(vendored) | set(upstream))
            if vendored.get(rel) != upstream.get(rel)
        )
    )


def test_classifier_and_origin_rules_are_pure(monkeypatch):
    rules = Rules()
    assert classify("send_message", {}, rules).hold is True
    assert classify("read_file", {}, rules).hold is False
    assert classify("terminal", {"command": "git push origin main"}, rules).hold is True
    assert classify("terminal", {"command": "echo hi"}, rules).hold is False
    assert (
        classify(
            "terminal", {"command": "git push"}, Rules(never_hold={"terminal"})
        ).hold
        is False
    )
    assert (
        classify("send_message", {}, Rules(always_hold={"send_message"})).hold is True
    )

    assert parse_senders("telegram:1, slack:2, discord:3") == {
        "telegram:1",
        "slack:2",
        "discord:3",
    }
    assert parse_senders(["telegram:1", "slack:2"]) == {"telegram:1", "slack:2"}

    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "100")
    assert current_origin() == "telegram:100"
    monkeypatch.delenv("HERMES_SESSION_PLATFORM")
    assert current_origin() == ""


# ---------------------------------------------------------------------------
# plugin registration / pass-through (integration)
# ---------------------------------------------------------------------------


def test_plugin_registers_surfaces_and_passes_through(undo):
    manager = plugins_mod.get_plugin_manager()
    assert plugins_mod.has_middleware("tool_execution")
    assert manager.has_hook("pre_gateway_dispatch")
    assert plugins_mod.get_plugin_command_handler("unsend") is not None
    assert plugins_mod.get_plugin_command_handler("sendnow") is not None
    assert plugins_mod.get_plugin_command_handler("undo-send") is not None

    # A non-outward tool is not held and passes through untouched.
    out = plugins_mod.invoke_middleware(
        "tool_execution",
        tool_name="read_file",
        args={},
        original_args={},
        session_id="s",
        conversation_id="s",
        next_call=lambda args: "PASSED",
    )
    assert out == ["PASSED"]
    assert _pending(undo) == []


# ---------------------------------------------------------------------------
# successful undo
# ---------------------------------------------------------------------------


def test_unsend_command_cancels_before_due(undo):
    thread, box, ran = _hold()
    rows = _wait_pending(undo, timeout=5)
    assert len(rows) == 1
    row = rows[0]

    out = undo.unsend(row["id"])
    assert "never ran" in out

    result = _finish(thread, box, timeout=5)
    assert ran == []
    assert result and "cancelled_by_user" in result[0]
    assert _recent(undo)[0]["id"] == row["id"]
    assert _recent(undo)[0]["status"] == "cancelled"
    assert _pending(undo) == []


def test_unsend_defaults_to_newest_and_all_cancels_pending(undo):
    first_thread, first_box, first_ran = _hold(
        args={"channel": "telegram", "to": "100", "text": "first"}
    )
    first_rows = _wait_pending(undo, timeout=5)
    assert len(first_rows) == 1

    second_thread, second_box, second_ran = _hold(
        args={"channel": "telegram", "to": "200", "text": "second"}
    )
    rows = _wait_pending_count(undo, 2, timeout=5)
    assert len(rows) == 2
    first_row = next(r for r in rows if "to 100" in r["summary"])
    second_row = next(r for r in rows if "to 200" in r["summary"])

    # No target: the newest pending action is cancelled, the older one stays.
    out = undo.unsend()
    assert "never ran" in out
    _finish(second_thread, second_box, timeout=5)
    assert second_ran == []
    assert [r["id"] for r in _pending(undo)] == [first_row["id"]]
    assert first_row["id"] != second_row["id"]

    # /unsend all cancels everything still waiting.
    out_all = undo.unsend("all")
    assert "Cancelled" in out_all
    _finish(first_thread, first_box, timeout=5)
    assert first_ran == []
    assert _pending(undo) == []


def test_sendnow_command_runs_action_immediately(undo, hit_server):
    hits, port = hit_server

    def execute(args):
        return subprocess.run(
            [
                "curl",
                "-sS",
                "-o",
                "/dev/null",
                "-X",
                "POST",
                f"http://127.0.0.1:{port}/held",
            ],
            check=False,
            capture_output=True,
        ).returncode

    thread, box, ran = _hold(execute=execute)
    rows = _wait_pending(undo, timeout=5)
    assert len(rows) == 1

    out = undo.sendnow(rows[0]["id"])
    assert "Sending now" in out

    assert _wait_until(lambda: ran, timeout=5)
    _finish(thread, box, timeout=5)
    assert hits == ["/held"]
    assert box["out"][0] == 0
    assert _recent(undo)[0]["id"] == rows[0]["id"]
    assert _recent(undo)[0]["status"] == "sent"


def test_api_unsend_all_cancels_only_pending(undo):
    first_thread, first_box, first_ran = _hold(
        args={"channel": "telegram", "to": "100", "text": "first"}
    )
    second_thread, second_box, second_ran = _hold(
        args={"channel": "telegram", "to": "200", "text": "second"}
    )
    rows = _wait_pending_count(undo, 2, timeout=5)
    assert len(rows) == 2
    first = next(r for r in rows if "to 100" in r["summary"])
    second = next(r for r in rows if "to 200" in r["summary"])

    assert undo.client.post(f"/api/plugins/undo-send/sendnow/{first['id']}").json() == {
        "ok": True
    }
    assert _wait_until(lambda: first_ran, timeout=5)

    res = undo.client.post("/api/plugins/undo-send/unsend-all")
    assert res.json() == {"ok": True, "cancelled": 1}

    _finish(first_thread, first_box, timeout=5)
    _finish(second_thread, second_box, timeout=5)
    assert first_ran and second_ran == []
    statuses = {r["id"]: r["status"] for r in _recent(undo)}
    assert statuses[first["id"]] == "sent"
    assert statuses[second["id"]] == "cancelled"


def test_chat_undo_cancels_held_action_from_same_chat(undo, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "100")

    thread, box, ran = _hold()
    rows = _wait_pending(undo, timeout=5)
    assert len(rows) == 1
    assert _store(undo).get(rows[0]["id"])["origin"] == "telegram:100"

    result, sent = _hook(undo, "undo", user_id="100", chat_id="100")
    assert result and result[0]["action"] == "skip"
    assert sent and sent[0][0] == "100" and "never ran" in sent[0][1]

    _finish(thread, box, timeout=5)
    assert ran == []
    assert _recent(undo)[0]["id"] == rows[0]["id"]
    assert _recent(undo)[0]["status"] == "cancelled"


def test_listing_shows_recent_outcomes(undo):
    thread, box, ran = _hold()
    rows = _wait_pending(undo, timeout=5)
    assert "never ran" in undo.unsend(rows[0]["id"])
    _finish(thread, box, timeout=5)
    assert ran == []

    out = undo.listing("")
    assert "Nothing waiting" in out
    assert "cancelled" in out.lower()
    assert rows[0]["summary"] in out


# ---------------------------------------------------------------------------
# expiry
# ---------------------------------------------------------------------------


def test_expiry_runs_action_after_window(tmp_path, monkeypatch):
    env = _env(tmp_path / "short-window", monkeypatch, window=1, senders=())
    thread, box, ran = _hold()

    # Before the due time the middleware must still be holding the tool.
    time.sleep(0.4)
    assert ran == []
    rows = _wait_pending(env, timeout=2)
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"

    # Once the window elapses the middleware runs the tool and finishes the row.
    _finish(thread, box, timeout=8)
    assert ran == [
        {
            "channel": "telegram",
            "to": "100",
            "text": "hi",
        }
    ]
    assert _recent(env)[0]["id"] == rows[0]["id"]
    assert _recent(env)[0]["status"] == "sent"
    assert _pending(env) == []


# ---------------------------------------------------------------------------
# invalid requests
# ---------------------------------------------------------------------------


def test_invalid_requests_do_not_cancel(undo):
    # Empty queue / unknown ids are harmless no-ops.
    assert "Nothing is waiting" in undo.unsend()
    assert "Nothing is waiting" in undo.unsend("does-not-exist")
    assert "Nothing is waiting" in undo.sendnow("does-not-exist")
    assert (
        undo.client.post("/api/plugins/undo-send/unsend/does-not-exist").status_code
        == 404
    )
    assert undo.client.post("/api/plugins/undo-send/sendnow/does-not-exist").json() == {
        "ok": False
    }

    # A cancelled action is too late for a second /unsend, and the queue drains.
    thread, box, ran = _hold()
    rows = _wait_pending(undo, timeout=5)
    assert "never ran" in undo.unsend(rows[0]["id"])
    _finish(thread, box, timeout=5)
    assert ran == []

    out = undo.unsend(rows[0]["id"])
    assert "Too late" in out and "already cancelled" in out
    assert rows[0]["summary"] in out
    assert "Nothing is waiting" in undo.unsend()
    assert _pending(undo) == []


def test_unsend_after_send_is_too_late(undo):
    thread, box, ran = _hold()
    rows = _wait_pending(undo, timeout=5)
    assert "Sending now" in undo.sendnow(rows[0]["id"])
    assert _wait_until(lambda: ran, timeout=5)
    _finish(thread, box, timeout=5)

    out = undo.unsend(rows[0]["id"])
    assert "Too late" in out and "already sent" in out
    assert rows[0]["summary"] in out


# ---------------------------------------------------------------------------
# permission checks
# ---------------------------------------------------------------------------


def test_chat_undo_owner_only_in_same_chat(undo):
    store = _store(undo)
    a1, _ = _hold_row(undo, summary="send_message to 100 A", origin="telegram:100")
    b, _ = _hold_row(undo, summary="send_message to 200 B", origin="telegram:200")
    a2, _ = _hold_row(undo, summary="send_message to 100 A2", origin="telegram:100")

    # Allowlisted owner, same chat: cancels the newest action from that chat only.
    result, sent = _hook(undo, "undo", user_id="100", chat_id="100")
    assert result and result[0]["action"] == "skip"
    assert store.get(a2)["status"] == "cancelled"
    assert store.get(a1)["status"] == "pending"
    assert store.get(b)["status"] == "pending"
    assert sent and sent[0][0] == "100" and "never ran" in sent[0][1]

    # Different chat (even allowlisted sender): not this chat's pending action.
    result, sent = _hook(undo, "undo", user_id="200", chat_id="200")
    assert result == []
    assert store.get(b)["status"] == "pending"

    # Allowlisted chat, non-allowlisted sender: ignored.
    result, sent = _hook(undo, "undo", user_id="999", chat_id="100")
    assert result == []
    assert store.get(a1)["status"] == "pending"

    # Not an undo word: normal message, no cancellation.
    result, sent = _hook(undo, "hello there", user_id="100", chat_id="100")
    assert result == []
    assert store.get(a1)["status"] == "pending"


def test_chat_undo_off_by_default(undo_off):
    store = _store(undo_off)
    aid, _ = _hold_row(undo_off, summary="send_message to 100", origin="telegram:100")

    result, sent = _hook(undo_off, "undo", user_id="100", chat_id="100")
    assert result == []
    assert sent == []
    assert store.get(aid)["status"] == "pending"

"""First-byte deadline behaviour (#151943 F4).

A provider that accepts the request and never sends a body must be cut by the
first-byte deadline — not by the full stale budget — while backoff activity
makes the caller look healthy. These tests drive the real streaming monitor
with a wedged (never-yielding) Anthropic stream and the real non-stream
watchdog resolver; no provider is contacted.

Monitor cases use a floor-less model name: reasoning-tier floors legitimately
raise the first-byte budget (opus-class models floor at 240 s), which would
mask the 0.3 s test value.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _anthropic_agent(*, base_url="https://example.com/v1"):
    from run_agent import AIAgent

    agent = AIAgent(api_key="test-key", base_url=base_url, model="test-model-1",
                    quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent.api_mode = "anthropic_messages"
    agent._anthropic_client = MagicMock()
    agent._anthropic_api_key = "test-anthropic-key"
    agent._create_request_anthropic_client = lambda *a, **k: agent._anthropic_client
    agent._consecutive_stale_streams = 0
    return agent


def _stream_of(events_factory):
    def _open(*_args, **_kwargs):
        cm, raw = MagicMock(), MagicMock()
        raw.response = None
        raw.__iter__ = MagicMock(return_value=events_factory())
        cm.__enter__ = MagicMock(return_value=raw)
        cm.__exit__ = MagicMock(return_value=False)
        return cm

    return _open


def _wedged(agent):
    """A stream that yields nothing until released (provider holds the body)."""
    release = threading.Event()

    def _events():
        release.wait(timeout=30.0)
        yield SimpleNamespace(type="message_stop")

    agent._anthropic_client.messages.stream.side_effect = _stream_of(_events)
    return release


def _call_in_thread(agent):
    outcome: dict = {}

    def _run():
        try:
            outcome["value"] = agent._interruptible_streaming_api_call({})
        except BaseException as exc:  # recorded for assertions
            outcome["error"] = exc

    caller = threading.Thread(target=_run, name="first-byte-caller", daemon=True)
    caller.start()
    return caller, outcome


@pytest.fixture(autouse=True)
def _clean_timeout_env(monkeypatch):
    for var in ("HERMES_STREAM_STALE_TIMEOUT", "HERMES_API_CALL_STALE_TIMEOUT",
                "HERMES_FIRST_BYTE_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_first_byte_deadline_cuts_wedged_stream(monkeypatch, caplog):
    """Implicit stale budget is minutes; the 0.3 s first-byte deadline must cut
    the pre-first-chunk wait and abandon the request in seconds."""
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "0.3")
    monkeypatch.setenv("HERMES_STREAM_STALE_GIVEUP", "5")
    agent = _anthropic_agent()
    release = _wedged(agent)
    started = time.monotonic()
    try:
        caller, outcome = _call_in_thread(agent)
        caller.join(timeout=20.0)
    finally:
        release.set()
    elapsed = time.monotonic() - started

    assert not caller.is_alive(), "wedged pre-first-byte call never ended"
    assert elapsed < 20.0
    assert isinstance(outcome.get("error"), TimeoutError), outcome
    assert "request abandoned" in str(outcome["error"])
    assert sum("Stream stale for" in r.getMessage() for r in caplog.records) >= 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_explicit_stale_timeout_is_not_tightened_by_first_byte(monkeypatch):
    """An operator-set stale budget already prices the wait: with
    HERMES_STREAM_STALE_TIMEOUT=30 the 0.3 s first-byte env must not kill."""
    monkeypatch.setenv("HERMES_STREAM_STALE_TIMEOUT", "30")
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "0.3")
    agent = _anthropic_agent()
    release = _wedged(agent)
    caller, outcome = _call_in_thread(agent)
    try:
        caller.join(timeout=2.5)
        assert caller.is_alive(), "first-byte deadline tightened an explicit stale budget"
    finally:
        release.set()
    caller.join(timeout=10.0)
    assert not caller.is_alive()
    assert "error" not in outcome, outcome


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_local_endpoint_is_exempt_from_first_byte(monkeypatch):
    """Local prefill legitimately takes minutes; the first-byte cap must not
    apply to loopback endpoints."""
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "0.3")
    agent = _anthropic_agent(base_url="http://127.0.0.1:11434/v1")
    release = _wedged(agent)
    caller, outcome = _call_in_thread(agent)
    try:
        caller.join(timeout=2.5)
        assert caller.is_alive(), "first-byte deadline killed a local-endpoint stream"
    finally:
        release.set()
    caller.join(timeout=10.0)
    assert not caller.is_alive()
    assert "error" not in outcome, outcome


# --- non-stream watchdog resolver -------------------------------------------


@pytest.fixture
def nonstream_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from run_agent import AIAgent

    return AIAgent(api_key="test-key", base_url="https://example.com/v1",
                   model="test-model-1", quiet_mode=True,
                   skip_context_files=True, skip_memory=True)


_KW = {"messages": [{"role": "user", "content": "hi"}]}


def _wd(agent):
    from agent.chat_completion_helpers import _resolve_nonstream_watchdogs

    return _resolve_nonstream_watchdogs(agent, _KW)


def test_nonstream_first_byte_caps_implicit_stale(nonstream_agent, monkeypatch):
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "45")
    # Implicit remote stale is 90 s (measured); the first-byte budget caps it.
    assert nonstream_agent._compute_non_stream_stale_timeout(_KW) == 90.0
    assert _wd(nonstream_agent).stale_timeout == 45.0


def test_nonstream_explicit_stale_not_capped(nonstream_agent, monkeypatch):
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "45")
    monkeypatch.setenv("HERMES_API_CALL_STALE_TIMEOUT", "1234")
    assert _wd(nonstream_agent).stale_timeout == 1234.0


def test_nonstream_infinite_stale_not_tightened(nonstream_agent, monkeypatch):
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "45")
    monkeypatch.setenv("HERMES_API_CALL_STALE_TIMEOUT", "inf")
    assert _wd(nonstream_agent).stale_timeout == float("inf")


def test_nonstream_local_endpoint_not_capped(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "45")
    from run_agent import AIAgent

    agent = AIAgent(model="test-model-1", provider="custom", api_key="sk-dummy",
                    base_url="http://localhost:11434/v1", quiet_mode=True,
                    skip_context_files=True, skip_memory=True, platform="cli")
    # Local implicit stale is unbounded (measured: inf) and stays untouched.
    assert _wd(agent).stale_timeout == float("inf")


def test_nonstream_codex_keeps_own_watchdog(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "45")
    from run_agent import AIAgent

    agent = AIAgent(model="gpt-5.5", provider="openai-codex", api_key="sk-dummy",
                    base_url="https://chatgpt.com/backend-api/codex", quiet_mode=True,
                    skip_context_files=True, skip_memory=True, platform="cli")
    # Codex keeps its TTFB watchdog; the first-byte cap must not override it.
    assert _wd(agent).stale_timeout == agent._compute_non_stream_stale_timeout(_KW)
    assert _wd(agent).stale_timeout != 45.0

"""Regression for #149552 — specifying/decomposing a task must not delete body content.

The prompt builders clamp the body before it reaches the aux model, and the
model's reply then *replaces* the stored body. Every character the model never
saw is therefore deleted from the task at promotion time, with no error and no
record beyond "body" appearing in ``changed_fields``.

These tests pin the invariant at its narrowest point: a fake model that echoes
back exactly the body it was shown. What the model was shown is the upper bound
on what it can preserve, so a truncated prompt shows up here as a shortened
stored body — the same loss a real rewrite produces.

The two paths share ``_task_prompt_fields``; both are covered, plus the DB
chokepoint (``specify_triage_task``) that records the before/after sizes so a
legitimate-but-lossy rewrite is auditable rather than silent.
"""

from __future__ import annotations

import json as jsonlib
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp
from hermes_cli import kanban_specify as spec

BODY_START = "<<<BODY-START>>>"
BODY_END = "<<<BODY-END>>>"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _body_of_length(length: int) -> str:
    """A deterministic body of exactly ``length`` characters, sentinel-bracketed.

    The sentinels let the fake model tell a complete body from a truncated one
    without depending on the prompt template's exact layout.
    """
    core_len = length - len(BODY_START) - len(BODY_END)
    assert core_len > 0, "requested length is too small to bracket"
    core = ("0123456789" * (core_len // 10 + 1))[:core_len]
    body = f"{BODY_START}{core}{BODY_END}"
    assert len(body) == length
    return body


def _seen_body(prompt: str) -> str | None:
    """The body as the model actually received it, or None when absent.

    A truncated prompt loses the closing sentinel, so we return the visible
    prefix — precisely the content a real model could carry forward.
    """
    start = prompt.find(BODY_START)
    if start < 0:
        return None
    end = prompt.find(BODY_END, start)
    return prompt[start:] if end < 0 else prompt[start:end + len(BODY_END)]


def _echoing_llm(new_title: str = "Refined task", *, fallback_body: str = "**Goal**\nSpecified."):
    """Fake aux model: rewrites the title, reproduces the body it was shown."""
    calls: list[dict] = []

    def _fake(*, task, messages, **kwargs):
        user = messages[-1]["content"]
        calls.append({"task": task, "messages": messages, **kwargs})
        body = _seen_body(user)
        if body is None:
            body = fallback_body
        return _fake_aux_response(jsonlib.dumps({"title": new_title, "body": body}))

    return _fake, calls


def _prompt_of(calls: list[dict]) -> str:
    assert len(calls) == 1, f"expected exactly one aux call, got {len(calls)}"
    return calls[0]["messages"][-1]["content"]


# ---------------------------------------------------------------------------
# The specifier: long bodies reach the model and survive promotion
# ---------------------------------------------------------------------------


def test_specify_sends_the_whole_body_to_the_model(kanban_home):
    """The model must be shown every character: the reply replaces the body."""
    body = _body_of_length(9_000)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=body, triage=True)

    fake, calls = _echoing_llm()
    with patch("agent.auxiliary_client.call_llm", fake):
        outcome = spec.specify_task(tid)

    assert outcome.ok is True
    prompt = _prompt_of(calls)
    assert BODY_END in prompt, (
        f"the prompt carried only {len(_seen_body(prompt) or '')} of {len(body)} body chars — "
        "the model cannot preserve what it never saw"
    )
    assert _seen_body(prompt) == body


def test_specify_preserves_a_long_body_end_to_end(kanban_home):
    """The stored body must still be the original after promotion."""
    body = _body_of_length(9_000)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=body, triage=True)

    fake, _ = _echoing_llm()
    with patch("agent.auxiliary_client.call_llm", fake):
        assert spec.specify_task(tid).ok is True

    with kbc.connect() as conn:
        stored = kb.get_task(conn, tid)
    assert stored is not None
    assert stored.body == body
    assert BODY_END in (stored.body or "")


@pytest.mark.parametrize("length", [4_000, 4_001])
def test_specify_preserves_bodies_around_the_old_clamp(kanban_home, length):
    """Exactly-at and one-past the old 4,000-char clamp both survive intact."""
    body = _body_of_length(length)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=body, triage=True)

    fake, calls = _echoing_llm()
    with patch("agent.auxiliary_client.call_llm", fake):
        assert spec.specify_task(tid).ok is True

    assert _seen_body(_prompt_of(calls)) == body
    with kbc.connect() as conn:
        stored = kb.get_task(conn, tid)
    assert stored is not None
    assert stored.body == body


def test_specify_with_empty_body_does_not_store_the_prompt_placeholder(kanban_home):
    """``(no body)`` is a prompt placeholder, never task content."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body="", triage=True)

    fake, calls = _echoing_llm(fallback_body="**Goal**\nWrite the spec.")
    with patch("agent.auxiliary_client.call_llm", fake):
        assert spec.specify_task(tid).ok is True

    assert "(no body)" in _prompt_of(calls)
    with kbc.connect() as conn:
        stored = kb.get_task(conn, tid)
    assert stored is not None
    assert stored.body == "**Goal**\nWrite the spec."
    assert "(no body)" not in (stored.body or "")


def test_specify_round_trips_a_unicode_body(kanban_home):
    """Multi-byte bodies are neither truncated mid-code-point nor re-encoded."""
    filler = "→ 日本語テキスト e\u0301 👩‍💻 🚀\n"
    body = BODY_START + filler * (4_500 // len(filler)) + BODY_END
    assert len(body) > 4_000
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=body, triage=True)

    fake, calls = _echoing_llm()
    with patch("agent.auxiliary_client.call_llm", fake):
        assert spec.specify_task(tid).ok is True

    assert _seen_body(_prompt_of(calls)) == body
    with kbc.connect() as conn:
        stored = kb.get_task(conn, tid)
    assert stored is not None
    assert stored.body == body
    assert (stored.body or "").endswith(BODY_END)


# ---------------------------------------------------------------------------
# The decomposer: same helper, both routing modes
# ---------------------------------------------------------------------------


def test_decompose_single_preserves_a_long_body(kanban_home):
    body = _body_of_length(9_000)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=body, triage=True)

    fake, calls = _echoing_llm()
    with patch("agent.auxiliary_client.call_llm", fake):
        outcome = decomp.decompose_task(tid)

    assert outcome.ok is True, outcome.reason
    assert _seen_body(_prompt_of(calls)) == body
    with kbc.connect() as conn:
        stored = kb.get_task(conn, tid)
    assert stored is not None
    assert stored.body == body


def test_decompose_fanout_reads_the_whole_body(kanban_home):
    """Fan-out children are written from the parent body; it must be complete."""
    body = _body_of_length(9_000)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=body, triage=True)

    calls: list[dict] = []

    def _fake(*, task, messages, **kwargs):
        calls.append({"task": task, "messages": messages, **kwargs})
        payload = {
            "fanout": True,
            "rationale": "split",
            "tasks": [
                {"title": "child one", "body": "first half", "assignee": None, "parents": []},
                {"title": "child two", "body": "second half", "assignee": None, "parents": [0]},
            ],
        }
        return _fake_aux_response(jsonlib.dumps(payload))

    from types import SimpleNamespace

    fakes = [
        patch("hermes_cli.profiles.list_profiles", return_value=[
            SimpleNamespace(name="default", is_default=True, description="d",
                            description_auto=False, model="m", provider="p", skill_count=1),
        ]),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x == "default"),
        patch("hermes_cli.profiles.get_active_profile_name", return_value="default"),
    ]
    for f in fakes:
        f.start()
    try:
        with patch("agent.auxiliary_client.call_llm", _fake):
            outcome = decomp.decompose_task(tid)
    finally:
        for f in fakes:
            f.stop()

    assert outcome.ok is True, outcome.reason
    assert _seen_body(_prompt_of(calls)) == body
    with kbc.connect() as conn:
        parent = kb.get_task(conn, tid)
    assert parent is not None
    # Fan-out never rewrites the parent body.
    assert parent.body == body


# ---------------------------------------------------------------------------
# The DB chokepoint: a lossy rewrite is recorded, not silent
# ---------------------------------------------------------------------------




def test_a_lossy_rewrite_is_visible_in_the_audit_event(kanban_home):
    """A rewrite that drops content is recorded, not silently applied."""
    original = "x" * 9_000
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=original, triage=True)
        kb.specify_triage_task(conn, tid, title="tightened", body="short spec", author="ace")
        stored = kb.get_task(conn, tid)
        events = [e for e in kb.list_events(conn, tid) if e.kind == "specified"]

    assert stored is not None
    assert stored.body == "short spec"
    payload = events[0].payload or {}
    assert payload["body_chars_before"] == 9_000
    assert payload["body_chars_after"] == len("short spec")


def test_a_growing_rewrite_records_sizes_without_alarm(kanban_home):
    """A one-liner expanded into a spec is the normal path: sizes only, no warning."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body="do it", triage=True)
        kb.specify_triage_task(conn, tid, title="tightened", body="**Goal**\nDo it well.", author="ace")
        events = [e for e in kb.list_events(conn, tid) if e.kind == "specified"]

    payload = events[0].payload or {}
    assert payload["body_chars_before"] == len("do it")
    assert payload["body_chars_after"] == len("**Goal**\nDo it well.")


def test_specify_warns_when_the_rewrite_shrinks_the_body(kanban_home, caplog):
    """The shrink alarm lives in the caller, where 'tightening' is a judgement
    call; the DB layer only records sizes. Either way the drop is not silent."""
    body = _body_of_length(6_000)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=body, triage=True)

    def fake(*_a, **_k):
        return _fake_aux_response(jsonlib.dumps({"title": "tight", "body": "short"}))

    with patch("agent.auxiliary_client.call_llm", fake):
        with caplog.at_level(logging.WARNING, logger="hermes_cli.kanban_specify"):
            assert spec.specify_task(tid).ok is True

    assert any("body 6000 -> 5 chars" in r.getMessage() for r in caplog.records)

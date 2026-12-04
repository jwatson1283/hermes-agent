"""``hermes status`` counts live gateway sessions from the store, mirror only as fallback."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hermes_state_store import conversation_store

SESSION = {"session_key": "tg:{chat}:0", "chat_id": "{chat}", "chat_type": "dm", "origin": {"chat_id": "{chat}"}}


def _seed(tmp_path, monkeypatch, count: int) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("", encoding="utf-8")
    writer = conversation_store()
    try:
        for index in range(count):
            fields = {key: value.format(chat=index) if isinstance(value, str) else {"chat_id": str(index)}
                      for key, value in SESSION.items()}
            writer.create_session(f"s-{index}", "telegram", **fields)
    finally:
        writer.close()


def _mirror(tmp_path, count: int) -> None:
    directory = tmp_path / "sessions"
    directory.mkdir(exist_ok=True)
    (directory / "sessions.json").write_text(
        json.dumps({f"key-{index}": {} for index in range(count)}), encoding="utf-8")


def test_counts_live_sessions_from_the_store(tmp_path, monkeypatch, capsys):
    from hermes_cli import status

    _seed(tmp_path, monkeypatch, 2)
    monkeypatch.setattr(status, "get_hermes_home", lambda: tmp_path)
    status._render_sessions(SimpleNamespace(config={}))

    output = capsys.readouterr().out
    assert "2 session(s)" in output
    assert "Last activity:" in output


def test_store_wins_over_a_newer_looking_mirror(tmp_path, monkeypatch, capsys):
    """The mirror is a routing copy, not a count: it must not be able to disagree with the store."""
    from hermes_cli import status

    _seed(tmp_path, monkeypatch, 2)
    _mirror(tmp_path, 9)
    monkeypatch.setattr(status, "get_hermes_home", lambda: tmp_path)
    status._render_sessions(SimpleNamespace(config={}))

    assert "2 session(s)" in capsys.readouterr().out


def test_ended_sessions_are_not_counted(tmp_path, monkeypatch, capsys):
    from hermes_cli import status

    _seed(tmp_path, monkeypatch, 3)
    writer = conversation_store()
    try:
        writer.end_session("s-1", "closed")
    finally:
        writer.close()
    monkeypatch.setattr(status, "get_hermes_home", lambda: tmp_path)
    status._render_sessions(SimpleNamespace(config={}))

    assert "2 session(s)" in capsys.readouterr().out

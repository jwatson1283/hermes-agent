"""The channel directory reads gateway sessions through the ConversationStore contract.

The pre-existing tests cover the sessions.json path and mock ``_build_from_sessions``; these cover
``_build_from_sessions_db`` itself, which is the branch that now opens the store with ``conversation_store()``.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from gateway.channel_directory import _build_from_sessions, _build_from_sessions_db
from hermes_state_store import conversation_store

TELEGRAM_DM = {
    "session_key": "tg:1:0",
    "chat_id": "1",
    "chat_type": "dm",
    "display_name": "Alice",
    "origin": {"chat_id": "1", "chat_name": "Alice"},
}
TELEGRAM_TOPIC = {
    "session_key": "tg:-100:42",
    "chat_id": "-100",
    "chat_type": "group",
    "thread_id": "42",
    "origin": {"chat_id": "-100", "chat_name": "Builders", "thread_id": "42", "chat_topic": "releases"},
}
DISCORD_DM = {
    "session_key": "dc:9:0",
    "chat_id": "9",
    "chat_type": "dm",
    "origin": {"chat_id": "9", "chat_name": "Bob"},
}


@contextmanager
def _profile(tmp_path: Path, sessions: dict[str, dict]):
    """A profile home whose store holds ``sessions`` as gateway rows; HERMES_HOME points at it."""
    (tmp_path / "config.yaml").write_text("", encoding="utf-8")
    with patch.dict(os.environ, {"HERMES_HOME": str(tmp_path)}):
        writer = conversation_store()
        try:
            for session_id, fields in sessions.items():
                writer.create_session(session_id, "telegram", **fields)
        finally:
            writer.close()
        yield


def test_builds_entries_from_store_rows(tmp_path):
    with _profile(tmp_path, {"s-dm": TELEGRAM_DM, "s-topic": TELEGRAM_TOPIC}):
        entries = _build_from_sessions_db("telegram")

    by_id = {entry["id"]: entry for entry in entries}
    assert by_id["1"] == {"id": "1", "name": "Alice", "type": "dm", "thread_id": None}
    assert by_id["-100:42"] == {"id": "-100:42", "name": "Builders / releases", "type": "group",
                                "thread_id": "42"}


def test_platform_filter_is_case_insensitive(tmp_path):
    with _profile(tmp_path, {"s-dm": TELEGRAM_DM}):
        assert [entry["id"] for entry in _build_from_sessions_db("Telegram")] == ["1"]


def test_other_platforms_are_not_listed(tmp_path):
    with _profile(tmp_path, {"s-dm": TELEGRAM_DM}):
        assert _build_from_sessions_db("discord") == []


def test_ended_sessions_keep_their_channel(tmp_path):
    """The directory lists where conversations have been, so an ended session is still a known channel."""
    with _profile(tmp_path, {"s-dm": TELEGRAM_DM}):
        writer = conversation_store()
        try:
            writer.end_session("s-dm", "closed")
        finally:
            writer.close()
        assert [entry["id"] for entry in _build_from_sessions_db("telegram")] == ["1"]


def test_row_without_origin_falls_back_to_its_columns(tmp_path):
    """A row written before origin_json was populated still names its channel from chat_id/display_name."""
    row = {"session_key": "tg:7:0", "chat_id": "7", "chat_type": "dm", "display_name": "Carol"}
    with _profile(tmp_path, {"s-plain": row}):
        assert _build_from_sessions_db("telegram") == [
            {"id": "7", "name": "Carol", "type": "dm", "thread_id": None}]


def test_missing_store_falls_back_to_sessions_json(tmp_path):
    """No store yet: the pre-migration mirror still answers, so an upgrade does not empty the directory."""
    mirror = tmp_path / "sessions" / "sessions.json"
    mirror.parent.mkdir(parents=True)
    mirror.write_text(json.dumps({
        "tg:5:0": {"origin": {"platform": "telegram", "chat_id": "5", "chat_name": "Dave"}, "chat_type": "dm"},
        "_README": {"note": "metadata sentinel"},
    }), encoding="utf-8")
    with patch.dict(os.environ, {"HERMES_HOME": str(tmp_path)}):
        entries = _build_from_sessions("telegram")

    assert [(entry["id"], entry["name"]) for entry in entries] == [("5", "Dave")]


def test_store_rows_win_over_the_mirror(tmp_path):
    with _profile(tmp_path, {"s-dm": TELEGRAM_DM}):
        mirror = tmp_path / "sessions" / "sessions.json"
        mirror.parent.mkdir(parents=True, exist_ok=True)
        mirror.write_text(json.dumps({
            "tg:5:0": {"origin": {"platform": "telegram", "chat_id": "5", "chat_name": "Stale"}, "chat_type": "dm"},
        }), encoding="utf-8")
        assert [entry["id"] for entry in _build_from_sessions("telegram")] == ["1"]


def test_read_only_open_leaves_the_store_untouched(tmp_path):
    with _profile(tmp_path, {"s-dm": TELEGRAM_DM}):
        before = (tmp_path / "state.db").stat().st_mtime_ns
        _build_from_sessions_db("telegram")
        assert (tmp_path / "state.db").stat().st_mtime_ns == before

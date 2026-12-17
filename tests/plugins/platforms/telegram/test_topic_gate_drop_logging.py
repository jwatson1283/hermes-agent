"""Every forum-topic gate drop logs the chat, topic, gate and reason (#52635).

An operator watching the gateway must see *which* gate dropped a topic update and for which
chat/topic, instead of inferring it from silence. The drop line is emitted once per
(chat, topic, gate); repeats are DEBUG so a busy topic cannot flood INFO.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from plugins.platforms.telegram.adapter import TelegramAdapter


def _adapter(extra: dict) -> TelegramAdapter:
    adapter = object.__new__(TelegramAdapter)
    adapter.platform = Platform.TELEGRAM
    adapter.config = SimpleNamespace(
        extra=extra,
        platforms={Platform.TELEGRAM: SimpleNamespace(extra=extra)})
    adapter._bot = SimpleNamespace(id=999, username="hermes_bot")
    return adapter


def _msg(chat_id: int, thread_id, is_topic_message: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        message_thread_id=thread_id,
        is_topic_message=is_topic_message,
    )


def _run(adapter, thread_id, *, warn_non_numeric=False):
    return adapter._topic_gates_pass(thread_id, warn_non_numeric=warn_non_numeric, message=_msg(-100123, thread_id))


def test_allowed_topics_drop_logs_chat_topic_and_reason(caplog):
    caplog.set_level(logging.INFO)
    adapter = _adapter({"allowed_topics": ["846"]})

    assert _run(adapter, "42") is False

    text = caplog.text
    assert "Ignoring messages in chat -100123 topic 42" in text
    assert "not in allowed_topics ['846']" in text
    assert "(gate: allowed_topics)" in text


def test_allowed_topics_drop_logs_once_per_topic(caplog):
    caplog.set_level(logging.DEBUG)
    adapter = _adapter({"allowed_topics": ["846"]})

    assert _run(adapter, "42") is False
    assert _run(adapter, "42") is False

    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    assert "repeat drop; logged once" in caplog.text


def test_ignored_threads_drop_logs_gate(caplog):
    caplog.set_level(logging.INFO)
    adapter = _adapter({"allowed_topics": [], "ignored_threads": [1]})

    assert _run(adapter, "1") is False

    assert "topic 1 is in ignored_threads [1]" in caplog.text
    assert "(gate: ignored_threads)" in caplog.text


def test_non_numeric_thread_id_logs_raw_value(caplog):
    caplog.set_level(logging.INFO)
    adapter = _adapter({"allowed_topics": []})

    assert _run(adapter, "not-a-topic", warn_non_numeric=False) is False

    assert "message_thread_id 'not-a-topic' is not numeric" in caplog.text
    assert "(gate: non_numeric_thread_id)" in caplog.text


def test_allowed_topic_passes_without_a_log(caplog):
    caplog.set_level(logging.DEBUG)
    adapter = _adapter({"allowed_topics": ["846"]})

    assert _run(adapter, "846") is None

    assert caplog.records == []
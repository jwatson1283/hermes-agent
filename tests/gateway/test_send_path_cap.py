"""The Telegram send path is hard-capped at ``MAX_SPLIT_MESSAGES`` (#152012).

When a reply needs more messages than the cap it goes out as one file. If that upload is refused the
old code fell through to every remaining chunk -- a 2 MB reply was 571 messages. The send path now
delivers at most the cap (the first ``cap - 1`` chunks plus one notice) and marks the result
``truncated`` so the consumer does not auto-resume the head into duplicates.

These drive the REAL Telegram adapter against a fake Bot; ``_rich_send_disabled`` keeps the legacy
MarkdownV2 path under test.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram import adapter as telegram_adapter
from plugins.platforms.telegram.adapter import TelegramAdapter, utf16_len
from plugins.platforms.telegram.telegram_chunking import split_formatted_mdv2


@pytest.fixture(autouse=True)
def _parse_mode(monkeypatch):
    monkeypatch.setattr(telegram_adapter, "ParseMode", SimpleNamespace(MARKDOWN_V2="MarkdownV2"))


class _Bot:
    """Records every Bot API call; ``files`` holds each uploaded document's bytes."""

    def __init__(self, *, refuse_documents: bool = False):
        self.calls: list[tuple[str, str]] = []
        self.files: list[bytes] = []
        self._next = 1000
        self._refuse = refuse_documents

    def _id(self) -> int:
        self._next += 1
        return self._next

    async def send_message(self, text="", **_kw):
        self.calls.append(("send", text))
        return SimpleNamespace(message_id=self._id())

    async def send_document(self, document=None, **_kw):
        if self._refuse:
            raise RuntimeError("Bad Request: document upload refused")
        if document is None:
            return None
        self.files.append(document.read())
        self.calls.append(("document", _kw.get("filename", "")))
        return SimpleNamespace(message_id=self._id())

    async def delete_message(self, message_id=None, **_kw):
        return True

    async def send_chat_action(self, **_kw):
        return True


def _telegram(*, refuse_documents: bool = False) -> TelegramAdapter:
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._rich_send_disabled = True
    adapter._telegram_chat_outbound_slot_secs = 0.0
    adapter._bot = _Bot(refuse_documents=refuse_documents)
    return adapter


def _line() -> str:
    return " ".join(f"w{j}" for j in range(10))


def _body(chars: int) -> str:
    lines = []
    for i in range(chars // 70):
        lines.append(" ".join(f"w{i}-{j}" for j in range(10)))
    return "\n".join(lines)


def _chunks(adapter: TelegramAdapter, content: str) -> list[str]:
    return split_formatted_mdv2(
        adapter.format_message(content), adapter.MAX_MESSAGE_LENGTH, adapter.truncate_message, utf16_len)


def _content_for_chunks(adapter: TelegramAdapter, target: int) -> str:
    """Plain prose whose MarkdownV2 split is exactly ``target`` chunks (coarse build, then nudge)."""
    lines = max(1, int(target * adapter.MAX_MESSAGE_LENGTH / 70))
    content = _body(lines * 70)
    while len(_chunks(adapter, content)) < target:
        content = f"{content}\n{_line()}" if content else _line()
    while content and len(_chunks(adapter, content)) > target:
        content = content.rsplit("\n", 1)[0]
    assert len(_chunks(adapter, content)) == target, (len(_chunks(adapter, content)), target)
    return content


def _sent(adapter: TelegramAdapter) -> list[str]:
    return [text for kind, text in adapter._bot.calls if kind == "send"]


@pytest.mark.asyncio
async def test_send_at_cap_sends_messages_and_no_file():
    adapter = _telegram()
    content = _content_for_chunks(adapter, adapter.MAX_SPLIT_MESSAGES)

    result = await adapter.send("4242", content)

    assert result.success is True
    assert _sent(adapter) == _chunks(adapter, content)
    assert adapter._bot.files == []


@pytest.mark.asyncio
async def test_send_over_cap_with_working_upload_is_one_file():
    adapter = _telegram()
    content = _content_for_chunks(adapter, adapter.MAX_SPLIT_MESSAGES + 1)

    result = await adapter.send("4242", content)

    assert result.success is True
    assert adapter._bot.files == [content.encode("utf-8")]
    assert _sent(adapter) == []


@pytest.mark.asyncio
async def test_send_over_cap_with_refused_upload_is_bounded_to_the_cap():
    adapter = _telegram(refuse_documents=True)
    content = _content_for_chunks(adapter, adapter.MAX_SPLIT_MESSAGES + 1)
    chunks = _chunks(adapter, content)

    result = await adapter.send("4242", content)

    assert result.success is True
    assert adapter._bot.files == []
    sent = _sent(adapter)
    assert len(sent) == adapter.MAX_SPLIT_MESSAGES  # never more than the cap, even with the upload refused
    assert all(text.strip() for text in sent)  # no empty messages
    # The head is the reply's own chunks, in order; the last message is the notice, not a chunk.
    assert sent[:-1] == chunks[: adapter.MAX_SPLIT_MESSAGES - 1]
    assert "not delivered" in sent[-1]
    assert result.raw_response["truncated"] is True
    assert result.raw_response["total_chunks"] == len(chunks)
    assert result.raw_response["delivered_chunks"] == adapter.MAX_SPLIT_MESSAGES - 1
    assert result.raw_response["undelivered_chars"] == sum(utf16_len(part) for part in chunks[adapter.MAX_SPLIT_MESSAGES - 1:])


@pytest.mark.asyncio
async def test_send_uses_a_configured_cap_below_the_default():
    adapter = _telegram(refuse_documents=True)
    adapter.MAX_SPLIT_MESSAGES = 3  # the configured cap, not the default of eight
    content = _content_for_chunks(adapter, 5)
    chunks = _chunks(adapter, content)

    result = await adapter.send("4242", content)

    assert result.success is True
    sent = _sent(adapter)
    assert len(sent) == 3  # cap - 1 content chunks plus the notice, never more
    assert sent[:-1] == chunks[:2]
    assert "not delivered" in sent[-1]
    assert result.raw_response["truncated"] is True


@pytest.mark.asyncio
async def test_send_under_cap_is_unchanged():
    adapter = _telegram()
    content = _content_for_chunks(adapter, 3)

    result = await adapter.send("4242", content)

    assert result.success is True
    assert _sent(adapter) == _chunks(adapter, content)
    assert adapter._bot.files == []
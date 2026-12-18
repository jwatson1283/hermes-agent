"""A final edit that needs more than the split cap is capped (#152071 residual).

An oversized ``edit_message(finalize=True)`` used to run through ``edit_overflow_split`` with no cap,
opening one continuation per chunk (49 continuations + the preview for a 170k edit). A final edit now
goes out whole as one file when it can be uploaded, and when the upload is refused the split is bounded
at the configured cap: cap-1 content chunks plus one notice. Preview edits (``finalize=False``) are
never capped — they truncate to one message so the next progressive edit does not re-split (#48648).

These drive the REAL adapter against a fake Bot; no Telegram calls leave the process.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram import adapter as telegram_adapter
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.fixture(autouse=True)
def _parse_mode(monkeypatch):
    monkeypatch.setattr(
        telegram_adapter, "ParseMode", SimpleNamespace(MARKDOWN_V2="MarkdownV2")
    )


class _Bot:
    """Records every Bot API call; ``files`` holds each uploaded document's bytes."""

    def __init__(self, *, refuse_documents: bool = False, delete_returns: bool = True):
        self.calls: list[tuple[str, str]] = []
        self.files: list[bytes] = []
        self.deleted: list[int] = []
        self.edits: list[str] = []
        self._next = 1000
        self._refuse = refuse_documents
        self._delete_returns = delete_returns

    def _id(self) -> int:
        self._next += 1
        return self._next

    async def send_message(self, text="", **_kw):
        self.calls.append(("send", text))
        return SimpleNamespace(message_id=self._id())

    async def edit_message_text(self, text="", **_kw):
        self.edits.append(text)
        self.calls.append(("edit", text))
        return True

    async def send_document(self, document=None, **_kw):
        if self._refuse:
            raise RuntimeError("Bad Request: document upload refused")
        self.files.append(document.read())
        self.calls.append(("document", _kw.get("filename", "")))
        return SimpleNamespace(message_id=self._id())

    async def delete_message(self, message_id=None, **_kw):
        if not self._delete_returns:
            return False
        self.deleted.append(int(message_id))
        return True

    async def send_chat_action(self, **_kw):
        return True


def _telegram(**bot_kw) -> TelegramAdapter:
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._rich_send_disabled = True
    adapter._telegram_chat_outbound_slot_secs = 0.0
    adapter._bot = _Bot(**bot_kw)
    return adapter


def _body(chars: int) -> str:
    return "\n".join(
        " ".join(f"w{i}-{j}" for j in range(10)) for i in range(chars // 70)
    )


def _kinds(adapter) -> list[str]:
    return [kind for kind, _ in adapter._bot.calls]


def _edit(adapter, text: str, *, finalize: bool):
    return adapter.edit_message("4242", "1000", text, finalize=finalize)


@pytest.mark.asyncio
async def test_an_over_cap_final_edit_arrives_as_one_file_and_the_preview_is_deleted():
    adapter = _telegram()
    text = _body(100_000)

    result = await _edit(adapter, text, finalize=True)

    assert result.success
    assert adapter._bot.files == [
        text.encode("utf-8")
    ]  # the exact full text, one upload
    assert _kinds(adapter) == ["document"]  # no per-chunk sends, no preview edit
    assert adapter._bot.deleted == [
        1000
    ]  # the preview goes away once the upload is confirmed
    assert adapter._bot.edits == []


@pytest.mark.asyncio
async def test_a_refused_upload_bounds_the_final_edit_at_the_cap():
    adapter = _telegram(refuse_documents=True)
    cap = adapter.MAX_SPLIT_MESSAGES
    text = _body(100_000)

    result = await _edit(adapter, text, finalize=True)

    assert result.success, (
        "a capped edit is a success, not a partial the consumer would re-send"
    )
    assert adapter._bot.files == []  # upload refused: no file
    sends = _kinds(adapter).count("send")
    assert _kinds(adapter).count("edit") == 1  # chunk 1 still updates the preview
    assert sends == cap - 1, f"expected cap-1 new messages, got {sends}"
    assert 1 + sends == cap, "the edit must occupy at most the configured cap"
    assert "not delivered" in adapter._bot.calls[-1][1]
    assert result.raw_response["truncated"] is True
    assert result.raw_response["total_chunks"] > cap


@pytest.mark.asyncio
async def test_a_final_edit_under_the_cap_is_unchanged():
    adapter = _telegram()
    text = _body(
        5_000
    )  # several chunks, but under the cap: still the plain split, no file

    result = await _edit(adapter, text, finalize=True)

    assert result.success
    assert adapter._bot.files == []
    assert _kinds(adapter).count("edit") == 1
    assert _kinds(adapter).count("send") > 0
    assert "truncated" not in (result.raw_response or {})


@pytest.mark.asyncio
async def test_a_preview_edit_is_never_capped():
    adapter = _telegram()
    text = _body(100_000)

    result = await _edit(adapter, text, finalize=False)

    assert result.success
    assert adapter._bot.files == []  # a preview is never filed
    assert _kinds(adapter) == ["edit"]  # truncated to one message, no continuations
    assert adapter._bot.deleted == []


@pytest.mark.asyncio
async def test_a_refused_delete_leaves_the_file_additive():
    adapter = _telegram(delete_returns=False)
    text = _body(100_000)

    result = await _edit(adapter, text, finalize=True)

    assert result.success
    assert adapter._bot.files == [text.encode("utf-8")]
    assert (
        adapter._bot.deleted == []
    )  # the preview stays: the file is additive, nothing is lost


@pytest.mark.asyncio
async def test_the_capped_edit_delivers_the_head_and_flags_the_tail():
    adapter = _telegram(refuse_documents=True)
    text = _body(170_429)

    await _edit(adapter, text, finalize=True)

    shown = "".join(
        t for _k, t in adapter._bot.calls if _k in ("edit", "send")
    ).replace("\\", "")
    # The first chunk is in the preview edit, so the head is visible and the tail is not.
    assert text.splitlines()[0] in shown
    tail_words = text.splitlines()[-5:]
    assert not any(line in shown for line in tail_words)
    assert adapter._bot.calls[-1][1].count("not delivered") == 1

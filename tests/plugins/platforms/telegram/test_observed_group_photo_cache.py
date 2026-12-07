"""Observed group photos: the file the agent is pointed at is the file that was cached.

An unmentioned group photo is never attached inline — it lands in the shared observed
transcript as text, so the only thing the agent receives is the cached path inside
``observed_media_note``. These tests drive the real ``_cache_observed_media`` ->
``_download_observed_media`` -> ``cache_media_bytes_async`` path with the Telegram file
fetch stubbed (no network), and assert the noted path is exactly the file written to
the image cache, for:

- one message carrying several PhotoSizes (only the largest is fetched/cached),
- several observed photo messages (distinct paths, each with its own bytes),
- cache miss shapes (oversized / unreadable / download failed emit no path at all),
- the pruned-cache miss (the note outlives the file: it states the lease, derived
  from ``MEDIA_CACHE_MAX_AGE_HOURS``, and the resend fallback),
- group-observed vs private chats (private photos dispatch inline with
  ``media_urls`` set and no observed note).
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.provider_media import MEDIA_CACHE_MAX_AGE_HOURS
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import CachedMedia
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.telegram_group_observe import observed_media_note
from tests.gateway.test_telegram_documents import _make_message
from tests.waiting import async_wait_until

# 1x1 transparent PNG (same fixture bytes as the E2E stand-in photo).
_PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d494441"
                     "5478da63fccfc0500f000485018084a98c210000000049454e44ae426082")
_SAVED_AT = re.compile(r"saved at: (\S+)\]")
_GROUP_ID = -100123


def _adapter(tmp_path, monkeypatch, fetch) -> TelegramAdapter:
    """Real adapter with the image cache redirected to tmp and the fetch stubbed."""
    monkeypatch.setattr("gateway.platforms.base.IMAGE_CACHE_DIR", str(tmp_path / "images"))
    monkeypatch.setattr("plugins.platforms.telegram.adapter.fetch_telegram_file", fetch)
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="t"))
    adapter._max_doc_bytes = 2 * 1024 * 1024
    return adapter


def _photo_sizes(payload: bytes, count: int = 3):
    return [SimpleNamespace(file_id=f"size-{i}", file_unique_id=f"u-{i}", width=1 + i, height=1 + i,
                            file_size=len(payload)) for i in range(count)]


def _photo_message(payload: bytes, count: int = 3, *, chat_type: str = "supergroup", caption="desk sheet"):
    msg = _make_message(photo=_photo_sizes(payload, count), caption=caption)
    msg.chat.type = chat_type
    msg.chat.id = _GROUP_ID
    msg.reply_to_message = None
    return msg


def _observed_event(text: str = "desk sheet") -> MessageEvent:
    return MessageEvent(text=text, message_type=MessageType.PHOTO,
                        source=SessionSource(platform=Platform.TELEGRAM, chat_id=str(_GROUP_ID),
                                             user_id="1", chat_type="group"))


def _noted_path(event: MessageEvent) -> str:
    match = _SAVED_AT.search(event.text)
    assert match, event.text
    return match.group(1)


@pytest.mark.asyncio
async def test_single_observed_photo_caches_largest_size_and_note_names_the_cached_file(tmp_path, monkeypatch):
    fetched = []

    async def fetch(source, _what, _root=None):
        fetched.append(source)
        return SimpleNamespace(file_path="photos/desk sheet.png"), _PNG

    adapter = _adapter(tmp_path, monkeypatch, fetch)
    msg = _photo_message(_PNG)
    event = _observed_event()

    await adapter._cache_observed_media(msg, event)

    # One message, three PhotoSizes: exactly one fetch, of the largest (last) size.
    assert fetched == [msg.photo[-1]]
    # The agent-visible note names the exact cached file, says it is not inline, and how to open it.
    path = _noted_path(event)
    assert (f"saved at: {path}] (not attached inline; to look at it use vision_analyze "
            f"with this path as image_url)") in event.text
    # Cache hit: the noted path exists and holds the exact sent bytes.
    assert await asyncio.to_thread(Path(path).read_bytes) == _PNG
    assert event.media_urls == [path]
    assert event.media_types == ["image/png"]
    assert event.message_type == MessageType.PHOTO


@pytest.mark.asyncio
async def test_multiple_observed_photos_get_distinct_paths_with_their_own_bytes(tmp_path, monkeypatch):
    second = _PNG + b"::second-photo"
    fetch = AsyncMock(side_effect=[
        (SimpleNamespace(file_path="photos/first.png"), _PNG),
        (SimpleNamespace(file_path="photos/second.png"), second),
    ])
    adapter = _adapter(tmp_path, monkeypatch, fetch)

    events = []
    for caption in ("first photo", "second photo"):
        event = _observed_event(caption)
        await adapter._cache_observed_media(_photo_message(_PNG, caption=caption), event)
        events.append(event)

    assert fetch.await_count == 2
    paths = [_noted_path(e) for e in events]
    assert paths[0] != paths[1]
    for event, path, payload in zip(events, paths, (_PNG, second)):
        assert "saved at:" in event.text and event.media_urls == [path]
        assert await asyncio.to_thread(Path(path).read_bytes) == payload
    # Each note names its own file only — no cross-pointing between observed photos.
    assert paths[0] not in events[1].text and paths[1] not in events[0].text


@pytest.mark.asyncio
async def test_observed_note_lease_is_derived_from_the_cache_constant(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.provider_media.MEDIA_CACHE_MAX_AGE_HOURS", 7)
    fetch = AsyncMock(return_value=(SimpleNamespace(file_path="photos/desk sheet.png"), _PNG))
    adapter = _adapter(tmp_path, monkeypatch, fetch)
    event = _observed_event()

    await adapter._cache_observed_media(_photo_message(_PNG), event)

    assert "cached copy is kept for 7 h" in event.text
    assert f"cached copy is kept for {MEDIA_CACHE_MAX_AGE_HOURS} h" not in event.text
    assert "ask the user to resend the media" in event.text


@pytest.mark.asyncio
async def test_noted_path_after_prune_is_gone_but_note_says_how_to_recover(tmp_path, monkeypatch):
    fetch = AsyncMock(return_value=(SimpleNamespace(file_path="photos/desk sheet.png"), _PNG))
    adapter = _adapter(tmp_path, monkeypatch, fetch)
    event = _observed_event()
    await adapter._cache_observed_media(_photo_message(_PNG), event)
    path = _noted_path(event)
    assert await asyncio.to_thread(Path(path).read_bytes) == _PNG  # cache hit before the sweep

    os.unlink(path)  # the 24 h image-cache sweep reaches this file; the transcript note stays

    assert not os.path.exists(path)
    assert _noted_path(event) == path
    assert f"cached copy is kept for {MEDIA_CACHE_MAX_AGE_HOURS} h" in event.text
    assert "ask the user to resend the media" in event.text


@pytest.mark.asyncio
async def test_oversized_observed_photo_is_noted_without_downloading(tmp_path, monkeypatch):
    fetch = AsyncMock()
    adapter = _adapter(tmp_path, monkeypatch, fetch)
    msg = _photo_message(_PNG)
    msg.photo[-1].file_size = adapter._max_doc_bytes + 1
    event = _observed_event()

    await adapter._cache_observed_media(msg, event)

    fetch.assert_not_awaited()
    assert "[Observed Telegram attachment too large or unverifiable. Maximum: 2 MB.]" in event.text
    assert "saved at:" not in event.text
    assert event.media_urls == []


@pytest.mark.asyncio
async def test_unreadable_observed_photo_emits_no_path(tmp_path, monkeypatch):
    fetch = AsyncMock(return_value=(SimpleNamespace(file_path="photos/error.png"),
                                    b"<html>upstream error page</html>"))
    adapter = _adapter(tmp_path, monkeypatch, fetch)
    event = _observed_event()

    await adapter._cache_observed_media(_photo_message(_PNG), event)

    assert "[Observed Telegram attachment could not be read, not cached.]" in event.text
    assert "saved at:" not in event.text
    assert event.media_urls == []


@pytest.mark.asyncio
async def test_failed_observed_download_emits_no_path(tmp_path, monkeypatch):
    fetch = AsyncMock(side_effect=RuntimeError("download exploded"))
    adapter = _adapter(tmp_path, monkeypatch, fetch)
    event = _observed_event()

    await adapter._cache_observed_media(_photo_message(_PNG), event)

    assert event.text == "desk sheet"  # caption untouched, nothing pointed at a missing file
    assert "saved at:" not in event.text
    assert event.media_urls == []


def test_observed_media_note_tool_hints_by_kind():
    image = CachedMedia("/cache/img_x.png", "image/png", "image", "img_x.png")
    assert "vision_analyze with this path as image_url" in observed_media_note(image)
    video = CachedMedia("/cache/vid_x.mp4", "video/mp4", "video", "vid_x.mp4")
    note = observed_media_note(video)
    assert "video_analyze with this path as video_url" in note
    assert note.endswith("ask the user to resend the media.")
    other = CachedMedia("/cache/doc_x.bin", "application/octet-stream", "document", "doc_x.bin")
    assert "your file tools on this path" in observed_media_note(other)


def _gate_adapter() -> TelegramAdapter:
    """Adapter with every observe sub-predicate stubbed except chat type / allowlist."""
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="t"))
    adapter._bot = None
    adapter._telegram_observe_unmentioned_group_messages = lambda: True
    adapter._topic_gates_pass = lambda *a, **kw: None
    adapter._telegram_exclusive_bot_mentions = lambda: False
    adapter._telegram_observe_allowed_chats = lambda: {str(_GROUP_ID)}
    adapter._bot_sender_suppressed = lambda _m: False
    adapter._telegram_free_response_chats = lambda: set()
    adapter._telegram_is_free_response_topic = lambda _m: False
    adapter._telegram_require_mention = lambda: True
    adapter._is_reply_to_bot = lambda _m: False
    adapter._message_mentions_bot = lambda _m: False
    adapter._message_matches_mention_patterns = lambda _m: False
    return adapter


@pytest.mark.parametrize("chat_type,expected", [("private", False), ("supergroup", True), ("group", True)])
def test_observe_gate_separates_private_from_allowed_group_chats(chat_type, expected):
    adapter = _gate_adapter()
    msg = _make_message(photo=_photo_sizes(_PNG))
    msg.chat.type = chat_type
    msg.chat.id = _GROUP_ID
    assert adapter._should_observe_unmentioned_group_message(msg) is expected


def test_observe_gate_rejects_group_chat_outside_the_allowlist():
    adapter = _gate_adapter()
    msg = _make_message(photo=_photo_sizes(_PNG))
    msg.chat.type = "supergroup"
    msg.chat.id = -999999  # not in _telegram_observe_allowed_chats
    assert adapter._should_observe_unmentioned_group_message(msg) is False


@pytest.mark.asyncio
async def test_private_photo_dispatches_inline_with_no_observed_note(tmp_path, monkeypatch):
    """Contrast case: a private-chat photo is attached to the turn (media_urls), not
    reduced to a text-only observed note pointing at the cache."""
    cached_path = str(tmp_path / "private.jpg")
    monkeypatch.setattr("plugins.platforms.telegram.adapter.fetch_telegram_file",
                        AsyncMock(return_value=(SimpleNamespace(file_path="photos/private.jpg"), _PNG)))
    monkeypatch.setattr("plugins.platforms.telegram.adapter.cache_image_from_bytes_async",
                        AsyncMock(return_value=cached_path))
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="t"))
    adapter.handle_message = AsyncMock()
    adapter._is_user_authorized_from_message = lambda _m: True

    msg = _photo_message(_PNG, count=1, chat_type="private", caption=None)
    update = SimpleNamespace(update_id=7, message=msg, effective_message=msg, channel_post=None,
                             business_message=None, edited_business_message=None)
    await adapter._handle_media_message(update, MagicMock())
    await async_wait_until(lambda: adapter.handle_message.await_count >= 1, timeout=5)

    event = adapter.handle_message.await_args_list[0].args[0]
    assert event.media_urls == [cached_path]
    assert "not attached inline" not in event.text
    assert "saved at:" not in event.text

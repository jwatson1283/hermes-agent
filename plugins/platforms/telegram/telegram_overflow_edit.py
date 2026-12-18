"""An oversized final/preview edit split across the existing Telegram message plus continuations.

Moved out of the adapter facade (line cap). Every chunk that lands in a final is indexed in the
sent-text store as it lands: Telegram echoes no body in ``reply_to_message``, so a later
quote-reply to any chunk resolves only through that index (#147287).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from gateway.platforms.base import SendResult, utf16_len
from plugins.platforms.telegram.telegram_chunking import (
    separate_chunk_indicator_from_fence,
    split_raw_carrying_emphasis,
)
from plugins.platforms.telegram.telegram_split import quotable_text, _strip_mdv2

# The adapter's logger: overflow lines keep the name operators and tests filter on.
logger = logging.getLogger("plugins.platforms.telegram.adapter")


async def edit_overflow_split(
    adapter: Any,
    chat_id: str,
    message_id: str,
    content: str,
    *,
    finalize: bool,
    metadata: Optional[dict[str, Any]] = None,
    max_messages: Optional[int] = None,
) -> SendResult:
    """Split an oversized edit across the existing message + continuations: edit ``message_id`` with
    chunk 1, send the rest as replies to the previous chunk, return ``message_id=<last-chunk-id>`` so
    the consumer keeps editing the newest message. ``success=False`` only if the first-chunk edit fails.

    ``max_messages`` caps how many messages the edit may occupy when ``finalize``: chunk 1 edits the
    existing message, so the first ``max_messages - 1`` chunks are delivered and the last message is a
    notice naming the undelivered tail, and the result is flagged ``truncated``. The default is uncapped
    so a caller that deliberately wants every chunk keeps it; the adapter passes the cap for a final edit
    so the path cannot open more messages than the adapter's limit (#152071).
    """
    from plugins.platforms.telegram.adapter import _redact_telegram_error_text

    raw_chunks, chunks = split_raw_carrying_emphasis(
        content,
        adapter.MAX_MESSAGE_LENGTH,
        adapter.truncate_message,
        utf16_len,
        formatted_len=(lambda chunk: utf16_len(adapter.format_message(chunk)))
        if finalize
        else None,
    )
    if len(chunks) <= 1:
        chunks = [content]  # defensive: a single chunk just edits normally
    total_chunks = len(chunks)
    notice: Optional[str] = None
    if finalize and max_messages and max_messages > 1 and total_chunks > max_messages:
        # Chunk 1 edits ``message_id``, which is already a message in the chat, so the content budget is
        # max_messages - 1 chunks; the notice is the max_messages-th. Without this a final edit that
        # bypasses the stream ceiling opened one message per chunk (49 continuations for 170k).
        dropped = chunks[max_messages - 1 :]
        chunks = chunks[: max_messages - 1]
        notice = (
            "This edit is longer than one message can carry, so only the first "
            f"{max_messages - 1} messages were updated. The remaining "
            f"{sum(utf16_len(part) for part in dropped):,} characters were not delivered."
        )
        logger.info(
            "[%s] Overflow split: capping final edit at %d messages (%d chunks)",
            adapter.name,
            max_messages,
            total_chunks,
        )
    first_chunk = chunks[0]
    truncated = notice is not None
    try:
        if finalize:
            await adapter._edit_markdown_or_plain(
                chat_id,
                message_id,
                separate_chunk_indicator_from_fence(
                    adapter.format_message(first_chunk)
                ),
                _strip_mdv2(first_chunk),
                "[%s] Overflow split: MarkdownV2 first-chunk edit failed, falling back to plain text: %s",
            )
        else:
            await adapter._edit_text(chat_id, message_id, first_chunk)
    except Exception as e:
        if (
            "not modified" not in str(e).lower()
        ):  # identical first chunk still sends continuations
            logger.error(
                "[%s] Overflow split: first-chunk edit failed: %s",
                adapter.name,
                _redact_telegram_error_text(e),
                exc_info=True,
            )
            return SendResult(success=False, error=_redact_telegram_error_text(e))
    if finalize:
        await adapter._record_sent_text(chat_id, message_id, quotable_text(first_chunk))
    # Continuations call adapter._bot.send_message directly to skip adapter.send's pre-chunking.
    continuation_ids: list[str] = []
    content_ids: list[str] = []
    prev_id = message_id
    last_content_id = message_id
    thread_id = adapter._metadata_thread_id(metadata)
    continuations: list[tuple[str, bool]] = [(chunk, False) for chunk in chunks[1:]]
    if notice is not None:
        continuations.append(
            (notice, True)
        )  # cosmetic: not quotable content, not indexed
    for chunk, is_notice in continuations:
        reply_to_id = int(prev_id) if prev_id else None
        thread_kwargs = adapter._thread_kwargs_for_send(
            chat_id, thread_id, metadata, reply_to_message_id=reply_to_id
        )
        sent_msg = await adapter._send_overflow_continuation(
            chat_id, chunk, reply_to_id, thread_kwargs, thread_id, metadata, finalize
        )
        flood = (
            sent_msg if isinstance(sent_msg, SendResult) else None
        )  # flood-refused: the caller holds off
        if sent_msg is None or flood:
            if is_notice:
                # The cap is already honoured and the content is fully delivered; a refused notice must
                # not turn a complete capped edit into a partial_overflow the consumer would re-send.
                logger.warning(
                    "[%s] Overflow split: %d/%d content chunks delivered; the cap notice was not sent",
                    adapter.name,
                    1 + len(content_ids),
                    max_messages,
                )
                return SendResult(
                    success=True,
                    message_id=last_content_id,
                    raw_response={
                        "truncated": True,
                        "total_chunks": total_chunks,
                        "delivered_chunks": 1 + len(content_ids),
                        "notice_sent": False,
                        "last_message_id": last_content_id,
                        "message_ids": [str(message_id), *continuation_ids],
                    },
                    continuation_message_ids=tuple(continuation_ids),
                )
            # Partial delivery: do NOT report success — the consumer would treat it as final delivery.
            logger.warning(
                "[%s] Overflow split: stopped at %d/%d chunks delivered",
                adapter.name,
                1 + len(content_ids),
                total_chunks,
            )
            delivered_prefix = "".join(
                re.sub(r" \(\d+/\d+\)$", "", delivered)
                for delivered in raw_chunks[: 1 + len(content_ids)]
            )
            raw = {
                "partial_overflow": True,
                "delivered_chunks": 1 + len(content_ids),
                "total_chunks": total_chunks,
                "last_message_id": prev_id,
                "delivered_prefix": delivered_prefix,
                "continuation_message_ids": tuple(continuation_ids),
            }
            if flood and finalize:
                # A flood refusal posted nothing, so the rest is certain-undelivered: hand it over in the
                # shape _resume_partial_send sends (the MarkdownV2 continuation text), as send() does.
                raw["undelivered_chunks"] = tuple(
                    separate_chunk_indicator_from_fence(adapter.format_message(rest))
                    for rest in chunks[1 + len(content_ids) :]
                )
                raw["delivered_message_ids"] = (str(message_id), *continuation_ids)
            if truncated:
                # The tail past the cap is dropped by design, so this is a capped success, not a partial.
                raw.pop("partial_overflow", None)
                raw["truncated"] = True
                raw["notice_sent"] = False
                logger.warning(
                    "[%s] Overflow split: capped edit stopped at %d/%d messages",
                    adapter.name,
                    1 + len(content_ids),
                    max_messages,
                )
                return SendResult(
                    success=True,
                    message_id=last_content_id,
                    raw_response=raw,
                    continuation_message_ids=tuple(continuation_ids),
                )
            return SendResult(
                success=False,
                message_id=prev_id,
                retryable=True,
                retry_after=flood and flood.retry_after,
                error=flood.error if flood else "overflow_continuation_failed",
                raw_response=raw,
                continuation_message_ids=tuple(continuation_ids),
            )
        new_id = str(getattr(sent_msg, "message_id", "")) or prev_id
        if finalize and new_id != prev_id and not is_notice:
            await adapter._record_sent_text(chat_id, new_id, quotable_text(chunk))
        continuation_ids.append(new_id)
        if not is_notice:
            content_ids.append(new_id)
            last_content_id = new_id
        prev_id = new_id
    if truncated:
        logger.info(
            "[%s] Overflow split: capped final edit at %d messages (%d chunks)",
            adapter.name,
            max_messages,
            total_chunks,
        )
        return SendResult(
            success=True,
            message_id=last_content_id,
            raw_response={
                "truncated": True,
                "total_chunks": total_chunks,
                "delivered_chunks": 1 + len(content_ids),
                "notice_sent": True,
                "last_message_id": last_content_id,
                "message_ids": [str(message_id), *continuation_ids],
            },
            continuation_message_ids=tuple(continuation_ids),
        )
    last_id = continuation_ids[-1] if continuation_ids else message_id
    logger.debug(
        "[%s] Overflow split delivered %d chunks; last_id=%s",
        adapter.name,
        1 + len(content_ids),
        last_id,
    )
    return SendResult(
        success=True,
        message_id=last_id,
        continuation_message_ids=tuple(continuation_ids),
    )

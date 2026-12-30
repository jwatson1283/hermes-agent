"""#179583: a compression attempt that commits nothing must retire the "Compacting context" phase.

Regression: automatic compression announced kind="compacting", then returned the transcript
unchanged (no_progress / no_compressible_window) with commit_status="aborted". The lifecycle
suppressed the terminal edge, so Desktop/Mobile stayed compacting until the next stream delta.
"""

import logging
import threading
from unittest.mock import patch

from agent.compaction.host_defaults import CompactionHostDefaults
from agent.compaction.conversation_compression import (
    compress_context,
    is_compaction_progress_status,
)
from agent.compaction.context_compressor import ContextCompressor


class _TodoStore:
    def format_for_injection(self):
        return ""


class _RecordingAgent(CompactionHostDefaults):
    """The same host the compression telemetry tests use, but recording status edges."""

    def __init__(self, compressor):
        self.context_compressor = compressor
        self.session_id = "session-terminal-status"
        self.platform = "cli"
        self.model = "test/main-model"
        self.provider = "test-provider"
        self.tools = []
        self._compression_feasibility_checked = True
        self._compression_feasibility_route = None
        self.compression_in_place = False
        self._memory_manager = None
        self._session_db = None
        self._todo_store = _TodoStore()
        self._cached_system_prompt = None
        self._hard_interrupt_requested = threading.Event()
        self.api_mode = "chat_completions"
        self.compression_checkpoint_required = False
        self._persist_disabled = False
        self._persist_user_message_idx = None
        self.status_events = []
        # A gateway-shaped host: the terminal edge carries an explicit kind, and the host
        # satisfies the NoticeSink protocol the emitter checks for.
        self.status_callback = lambda kind, message: self.status_events.append((kind, str(message)))
        self.event_callback = lambda *args, **kwargs: None
        self._warn_uncompressed_context_overflow = lambda *args, **kwargs: None
        self._clear_context_overflow_warn = lambda: None

    def _emit_status(self, message):
        # Mirror the gateway re-tag: a marked progress line is the "compacting" edge.
        kind = "compacting" if is_compaction_progress_status(message) else "lifecycle"
        self.status_events.append((kind, str(message)))

    def _emit_warning(self, message):
        self.status_events.append(("warn", str(message)))

    def _invalidate_system_prompt(self):
        self._cached_system_prompt = None

    def _build_system_prompt(self, system_message):
        return system_message

    def flush_memory_session(self, _messages):
        pass


def _messages():
    msgs = [{"role": "system", "content": "system prompt"}]
    for idx in range(10):
        msgs.append({"role": "user", "content": f"user message {idx}"})
        msgs.append({"role": "assistant", "content": f"assistant reply {idx}"})
    return msgs


def test_no_compressible_window_retires_the_compacting_phase(caplog):
    compressor = ContextCompressor(
        model="test/main-model",
        provider="test-provider",
        threshold_percent=0.50,
        quiet_mode=True,
        config_context_length=100_000,
    )
    compressor.tail_token_budget = 10
    agent = _RecordingAgent(compressor)
    messages = _messages()

    with patch.object(compressor, "_find_tail_cut_by_tokens", return_value=0):
        with caplog.at_level(logging.INFO, logger="agent.compaction.conversation_compression"):
            compressed, prompt = compress_context(
                agent, messages, "system prompt", approx_tokens=75_000
            )

    assert compressed is messages
    assert prompt == "system prompt"
    kinds = [kind for kind, _ in agent.status_events]
    assert kinds[:1] == ["compacting"], agent.status_events
    assert len(kinds) >= 2, f"no terminal edge after the no-op: {agent.status_events}"
    terminal_kind, terminal_text = agent.status_events[-1]
    assert terminal_kind in ("compacted", "ready"), agent.status_events
    assert "complete" not in terminal_text.lower(), terminal_text
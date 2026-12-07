"""Quota-wall handling for kanban worker turns (#151943, t_0b5ff0f9).

A provider daily-quota 429 must end a worker turn through the existing exit-75 path
instead of waiting the window out in backoff slices, and a provider that accepts the
request but never sends a body must be cut by the first-byte deadline rather than the
whole stale budget. All cases are stubbed — no real provider.
"""

from types import SimpleNamespace

import pytest

from agent.error_classifier import FailoverReason


def _429(retry_after=None):
    """A stub 429 carrying a Retry-After header (or body field), provider-shaped."""
    err = Exception("429 Too Many Requests")
    err.status_code = 429
    if retry_after is not None:
        err.response = SimpleNamespace(headers={"Retry-After": str(retry_after)})
    return err


def _classified(reason, *, quota=False):
    return SimpleNamespace(
        reason=reason,
        retryable=True,
        billing_unverified=False,
        error_context={"quota_exhausted": True} if quota else {},
    )


def _agent(model="gpt-5.5", **ctx):
    return SimpleNamespace(
        model=model,
        _extract_api_error_context=lambda e: dict(ctx),
    )


class TestKanbanQuotaEndsTurn:
    def test_long_retry_after_ends_worker_turn(self, monkeypatch):
        from agent.turn_recovery import kanban_quota_cooldown_ends_turn

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_quota")
        ends, cooldown = kanban_quota_cooldown_ends_turn(
            _agent(), _429(32400), _classified(FailoverReason.rate_limit))
        assert ends is True
        assert cooldown == 32400.0

    def test_short_retry_after_keeps_in_turn_retry(self, monkeypatch):
        from agent.turn_recovery import kanban_quota_cooldown_ends_turn

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_quota")
        ends, cooldown = kanban_quota_cooldown_ends_turn(
            _agent(), _429(60), _classified(FailoverReason.rate_limit))
        assert ends is False
        assert cooldown == 60.0

    def test_quota_exhausted_without_window_ends_turn(self, monkeypatch):
        """Daily caps often omit Retry-After; the classifier's quota verdict is enough."""
        from agent.turn_recovery import kanban_quota_cooldown_ends_turn

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_quota")
        ends, cooldown = kanban_quota_cooldown_ends_turn(
            _agent(), _429(), _classified(FailoverReason.rate_limit, quota=True))
        assert ends is True
        assert cooldown is None

    def test_no_window_no_quota_flag_keeps_retrying(self, monkeypatch):
        from agent.turn_recovery import kanban_quota_cooldown_ends_turn

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_quota")
        ends, _ = kanban_quota_cooldown_ends_turn(
            _agent(), _429(), _classified(FailoverReason.rate_limit))
        assert ends is False

    def test_non_worker_turn_is_unaffected(self, monkeypatch):
        from agent.turn_recovery import kanban_quota_cooldown_ends_turn

        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        ends, _ = kanban_quota_cooldown_ends_turn(
            _agent(), _429(32400), _classified(FailoverReason.rate_limit, quota=True))
        assert ends is False

    def test_non_limit_reason_is_unaffected(self, monkeypatch):
        from agent.turn_recovery import kanban_quota_cooldown_ends_turn

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_quota")
        ends, _ = kanban_quota_cooldown_ends_turn(
            _agent(), _429(32400), _classified(FailoverReason.timeout))
        assert ends is False

    def test_reset_at_epoch_counts_as_declared_window(self, monkeypatch):
        from agent.turn_recovery import kanban_quota_cooldown_ends_turn

        import time

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_quota")
        agent = _agent(reset_at=str(int(time.time()) + 32400))
        ends, cooldown = kanban_quota_cooldown_ends_turn(
            agent, _429(), _classified(FailoverReason.billing))
        assert ends is True
        assert cooldown is not None and cooldown > 600


class TestQuotaStampsOnExhaustedResult:
    """The terminal result carries the declared window so worker bookkeeping can
    propagate it to the dispatcher (partial output is preserved via ``delivered``)."""

    def test_exhausted_result_stamps_quota_window_and_keeps_partial(self):
        from agent.turn_recovery import max_retries_exhausted_result

        agent = SimpleNamespace(
            provider="openrouter", model="m", base_url="https://openrouter.ai/api/v1",
            api_key="sk-or-test", log_prefix="",
            _flush_status_buffer=lambda: None,
            _emit_diagnostic_status=lambda _t: None,
            _summarize_api_error=lambda e: "429 Too Many Requests",
            _vprint=lambda *a, **k: None,
            _persist_session=lambda *a, **k: None,
            _dump_api_request_debug=lambda *a, **k: None,
            _extract_api_error_context=lambda e: {},
            _has_content_after_think_block=lambda _t: False,
        )
        err = _429(32400)
        classified = _classified(FailoverReason.rate_limit, quota=True)
        result = max_retries_exhausted_result(
            agent, err, classified, attempts=1, is_rate_limited=True,
            error_msg="429", api_kwargs=None, api_messages=[], messages=[],
            conversation_history=[], api_call_count=1, approx_tokens=10,
            provider="openrouter", base_url="https://openrouter.ai/api/v1", model="m",
            delivered="partial work product",
            quota_retry_after_seconds=32400.0, quota_exhausted=True,
        )
        assert result["failure_reason"] == "rate_limit"
        assert result["quota_retry_after_seconds"] == 32400.0
        assert result["quota_exhausted"] is True
        assert result.get("partial") is True
        assert "partial work product" in result["final_response"]


class TestQuotaLadderExclusion:
    def test_quota_exhausted_is_not_ladder_eligible(self):
        from agent.turn_recovery_autorecover import ladder_eligible

        agent = SimpleNamespace(
            _auto_recovery_cycles=5,
            _current_streamed_assistant_text="",
            _has_content_after_think_block=lambda _t: False,
        )
        assert ladder_eligible(
            agent, _classified(FailoverReason.rate_limit, quota=True)) is False
        assert ladder_eligible(
            agent, _classified(FailoverReason.timeout)) is True


class TestFirstByteTimeout:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv("HERMES_FIRST_BYTE_TIMEOUT", raising=False)

    def test_default_is_300(self):
        from agent.chat_completion_stream_monitor import resolve_first_byte_timeout

        assert resolve_first_byte_timeout(_agent()) == 300.0

    def test_reasoning_floor_wins(self):
        from agent.chat_completion_stream_monitor import resolve_first_byte_timeout

        assert resolve_first_byte_timeout(_agent(model="o3-pro")) == 600.0

    def test_env_override_and_disable(self, monkeypatch):
        from agent.chat_completion_stream_monitor import resolve_first_byte_timeout

        monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "45")
        assert resolve_first_byte_timeout(_agent()) == 45.0
        monkeypatch.setenv("HERMES_FIRST_BYTE_TIMEOUT", "0")
        assert resolve_first_byte_timeout(_agent()) == float("inf")

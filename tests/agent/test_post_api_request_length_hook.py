"""Regression tests: ``post_api_request`` fires exactly once on ``finish_reason="length"``.

#150324: before the fix, a length-cut reply took the ``finish_reason == "length"`` branch
of ``agent/turn_response_check.check_api_response`` and returned from
``recover_from_truncation`` without ever reaching ``normalize_model_response`` -- the only
``post_api_request`` firing site in ``agent/``.  A truncated attempt therefore reported no
post at all and its Relay logical call stayed open.

Contract under test:

- Every completed API call emits exactly one ``post_api_request`` -- including cut-off
  replies -- or one ``api_request_error`` on the error path.
- The truncated attempt is reported with ``finish_reason="length"`` and the same payload
  shape as a normal completion (assistant message, tool-call count, usage).
- An outer-loop continuation is a new ``api_request_id`` and reports separately.
- An in-loop truncated-tool retry reuses ``api_request_id`` (as ``pre_api_request``
  already does), so post counts are per *physical attempt*, not per id.  Assert on the
  per-attempt sequence, never on unique ids within one turn.
- ``content_filter`` and provider exceptions still post nothing (error path preserved).
- Streaming uses the same accounting: a streamed cut-off posts once and the continuation
  posts once.

The hook is recorded through ``hermes_cli.lifecycle`` -- the same dispatch the real
``post_api_request`` / ``api_request_error`` subscribers use -- with a fake plugin
manager, so no plugins need to be installed in the test environment.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent
from tests.agent.test_first_chunk_at_hook import _make_stream_chunk
from tests.agent.test_run_agent import (
    _make_tool_defs,
    _mock_response,
    _mock_tool_call,
)

_HOOK_NAMES = {"pre_api_request", "post_api_request", "api_request_error"}


def _usage(prompt_tokens: int = 4000, completion_tokens: int = 40) -> dict:
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


@pytest.fixture()
def agent():
    """Minimal AIAgent with a mocked OpenAI client, ready for ``run_conversation``."""
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs("web_search")),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        a = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        a.client = MagicMock()
    a._cached_system_prompt = "You are helpful."
    a._use_prompt_caching = False
    a.compression_enabled = False
    a.save_trajectories = False
    return a


def _run_with_hooks(agent, responses, *, stream: bool = False):
    """Run one conversation and return the hook events, API-call count and result.

    ``responses`` are the fake ``chat.completions.create`` returns: plain response
    objects for non-streaming, iterators of chunks for streaming.  When ``stream`` is
    set, a stream delta callback is registered so the agent takes the streaming path
    even though the client is a Mock.
    """
    if stream:
        agent.stream_delta_callback = lambda _text: None
    agent.client.chat.completions.create.side_effect = list(responses)

    records = []
    relay_closes = []

    def _record_hook(name, **kwargs):
        records.append((name, kwargs))
        return []

    def _record_close(*args, **kwargs):
        relay_closes.append(kwargs.get("outcome"))

    with (
        patch("hermes_cli.lifecycle.has_hook", side_effect=lambda name: name in _HOOK_NAMES),
        patch("hermes_cli.lifecycle.invoke_hook", side_effect=_record_hook),
        patch("agent.relay_llm.complete_logical_call", side_effect=_record_close),
        # The provider-error test would otherwise sleep 2.8s + 5.5s between retries.
        patch("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **k: None),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("please do the thing")

    def _summarize(name):
        posts = []
        for n, kw in records:
            if n != name:
                continue
            message = kw.get("assistant_message")
            posts.append({
                "api_request_id": kw.get("api_request_id"),
                "finish_reason": kw.get("finish_reason"),
                "assistant_content": getattr(message, "content", None),
                "assistant_content_chars": kw.get("assistant_content_chars"),
                "assistant_tool_call_count": kw.get("assistant_tool_call_count"),
                "output_tokens": (kw.get("usage") or {}).get("output_tokens"),
                "api_call_count": kw.get("api_call_count"),
                "retry_count": kw.get("retry_count"),
            })
        return posts

    return {
        "posts": _summarize("post_api_request"),
        "pres": _summarize("pre_api_request"),
        "errors": _summarize("api_request_error"),
        "relay": relay_closes,
        "calls": agent.client.chat.completions.create.call_count,
        "result": result,
    }


def _length_posts(run):
    return [p for p in run["posts"] if p["finish_reason"] == "length"]


def _assert_attempt_ids(run, expected):
    """Assert the ``api:N`` suffix of each post, in wire order.

    The full id is a per-session composite (``<session>:<request>:api:N``); only the
    ``api:N`` suffix is stable, and it is what separates outer-loop attempts (new ids)
    from in-loop retries (reused id).
    """
    suffixes = [p["api_request_id"].rsplit(":api:", 1)[-1] for p in run["posts"]]
    assert suffixes == expected, f"post id suffixes: {suffixes} != {expected}"


class TestPostApiRequestOnLengthCutoff:
    def test_control_stop_posts_once(self, agent):
        """Normal completion stays at one post -- the baseline the length path must match."""
        run = _run_with_hooks(
            agent,
            [_mock_response(content="done", finish_reason="stop", usage=_usage())],
        )

        assert run["calls"] == 1
        assert run["posts"][0]["finish_reason"] == "stop"
        _assert_attempt_ids(run, ["1"])
        assert run["result"]["final_response"] == "done"

    def test_length_cutoff_posts_once_and_continues(self, agent):
        """A truncated text reply posts once for that attempt, then the continuation posts once.

        Regression for #150324: before the fix the length attempt produced zero posts
        and only the continuation was reported.
        """
        run = _run_with_hooks(
            agent,
            [
                _mock_response(content="part one", finish_reason="length", usage=_usage()),
                _mock_response(content="part two", finish_reason="stop", usage=_usage()),
            ],
        )

        assert run["calls"] == 2
        # One post per physical attempt: the cut-off attempt and the continuation.
        assert [p["finish_reason"] for p in run["posts"]] == ["length", "stop"]
        _assert_attempt_ids(run, ["1", "2"])
        # The truncated attempt itself is reported exactly once, not zero and not twice.
        assert len(_length_posts(run)) == 1
        truncated = _length_posts(run)[0]
        assert truncated["api_request_id"].endswith(":api:1")
        assert truncated["assistant_content_chars"] == len("part one")
        assert truncated["output_tokens"] == 40
        # The post carries the same usage payload shape as a normal completion.
        assert truncated["api_call_count"] == 1
        assert run["relay"] == ["success", "success"]
        assert "part one" in run["result"]["final_response"]
        assert "part two" in run["result"]["final_response"]

    def test_length_cutoff_with_truncated_tool_call_posts_once_per_attempt(self, agent):
        """A cut-off tool call posts for that attempt; the in-loop retry reuses the id.

        The retry is a new physical attempt on the same ``api_request_id``, so the
        assertion is one post per attempt in wire order -- two posts, not four, and
        not one (the pre-fix behaviour dropped the truncated attempt entirely).
        """
        truncated_call = _mock_tool_call(
            name="get_weather", arguments='{"city": "NYC"', call_id="call_1"
        )
        run = _run_with_hooks(
            agent,
            [
                _mock_response(
                    content=None,
                    finish_reason="length",
                    tool_calls=[truncated_call],
                    usage=_usage(),
                ),
                _mock_response(content="recovered", finish_reason="stop", usage=_usage()),
            ],
        )

        assert run["calls"] == 2
        # Same id on both attempts: the retry reuses it (matching pre_api_request).
        assert [p["finish_reason"] for p in run["posts"]] == ["length", "stop"]
        _assert_attempt_ids(run, ["1", "1"])
        assert len(_length_posts(run)) == 1
        truncated = _length_posts(run)[0]
        assert truncated["assistant_tool_call_count"] == 1
        assert truncated["output_tokens"] == 40
        final = next(p for p in run["posts"] if p["finish_reason"] == "stop")
        assert final["assistant_tool_call_count"] == 0
        assert run["relay"] == ["success", "success"]
        assert run["result"]["final_response"] == "recovered"

    def test_length_and_stop_posts_share_coerced_content_prep(self, agent):
        """The length branch prepares the message exactly like the normal path.

        #150324 review note: the length branch previously bypassed
        ``_coerce_content_text``/``splice_provider_projection``, so llama-server
        list content was posted as a list with a part count. Both attempts below
        carry the same list content; their posts must match.
        """
        content = [
            {"type": "text", "text": "part one"},
            {"type": "text", "text": "part two"},
        ]
        run = _run_with_hooks(
            agent,
            [
                _mock_response(content=content, finish_reason="length", usage=_usage()),
                _mock_response(content=content, finish_reason="stop", usage=_usage()),
            ],
        )

        length_post, stop_post = run["posts"]
        expected_chars = len("part one\npart two")
        assert length_post["assistant_content_chars"] == expected_chars
        assert stop_post["assistant_content_chars"] == expected_chars
        # A raw list would post the part count (2), not the flattened character count.
        assert length_post["assistant_content_chars"] != len(content)
        assert isinstance(length_post["assistant_content"], str)
        assert length_post["assistant_content"] == stop_post["assistant_content"]
        assert length_post["assistant_content"] == "part one\npart two"

    def test_length_cutoffs_record_reply_content_like_normal_path(self, agent):
        """Every completed response, truncated or not, counts in the reply-issue metrics.

        The normal intake path calls ``record_reply_content`` after the post hook;
        the length branch previously returned before it, so truncated attempts were
        missing from the reply-issue denominator.
        """
        with patch(
            "hermes_cli.observability.shared_metrics_harness.record_reply_content"
        ) as record:
            run = _run_with_hooks(
                agent,
                [
                    _mock_response(content="part one", finish_reason="length", usage=_usage()),
                    _mock_response(content="part two", finish_reason="stop", usage=_usage()),
                ],
            )

        assert len(run["posts"]) == 2
        # One row per completed response: the truncated attempt and the continuation.
        assert record.call_count == 2

    def test_repeated_length_cutoffs_each_post_once(self, agent):
        """Two cut-offs before the final stop: one post per attempt, distinct ids."""
        run = _run_with_hooks(
            agent,
            [
                _mock_response(content="a", finish_reason="length", usage=_usage()),
                _mock_response(content="b", finish_reason="length", usage=_usage()),
                _mock_response(content="c", finish_reason="stop", usage=_usage()),
            ],
        )

        assert run["calls"] == 3
        assert [p["finish_reason"] for p in run["posts"]] == ["length", "length", "stop"]
        _assert_attempt_ids(run, ["1", "2", "3"])
        assert len(_length_posts(run)) == 2
        assert run["relay"] == ["success"] * 3
        final = run["result"]["final_response"]
        assert all(part in final for part in ("a", "b", "c"))

    def test_content_filter_posts_nothing_and_reports_error(self, agent):
        """The refusal path stays silent for post_api_request and reports api_request_error."""
        run = _run_with_hooks(
            agent,
            [_mock_response(content="I can't help with that.", finish_reason="content_filter")],
        )

        assert run["posts"] == []
        assert len(run["errors"]) == 1
        assert run["errors"][0]["api_request_id"].endswith(":api:1")
        assert run["calls"] == 1

    def test_provider_exception_posts_nothing(self, agent):
        """A transport/provider error is not a completed call: no post, error per attempt."""
        run = _run_with_hooks(
            agent,
            [RuntimeError("provider exploded")],
        )

        assert run["posts"] == []
        assert len(run["errors"]) >= 1  # the provider error is reported, not swallowed
        assert run["calls"] >= 1


class TestPostApiRequestOnLengthCutoffStreaming:
    def _stream(self, *chunks):
        return iter(list(chunks))

    def test_streamed_control_stop_posts_once(self, agent):
        run = _run_with_hooks(
            agent,
            [self._stream(_make_stream_chunk(content="done", finish_reason="stop"))],
            stream=True,
        )

        assert run["calls"] == 1
        assert [p["finish_reason"] for p in run["posts"]] == ["stop"]
        _assert_attempt_ids(run, ["1"])
        assert run["result"]["final_response"] == "done"

    def test_streamed_length_cutoff_posts_once_and_continues(self, agent):
        """A streamed cut-off reports once; the streamed continuation reports once."""
        run = _run_with_hooks(
            agent,
            [
                self._stream(
                    _make_stream_chunk(content="part one", finish_reason="length"),
                ),
                self._stream(_make_stream_chunk(content="part two", finish_reason="stop")),
            ],
            stream=True,
        )

        assert run["calls"] == 2
        assert [p["finish_reason"] for p in run["posts"]] == ["length", "stop"]
        _assert_attempt_ids(run, ["1", "2"])
        assert len(_length_posts(run)) == 1
        assert _length_posts(run)[0]["assistant_content_chars"] == len("part one")
        assert run["relay"] == ["success", "success"]
        assert "part one" in run["result"]["final_response"]
        assert "part two" in run["result"]["final_response"]
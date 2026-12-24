"""The Google OpenAI-compat shim must never forward xhigh/max reasoning effort.

Google rejects any level outside none/minimal/low/medium/high on …/v1beta/openai, and only
low/medium/high on google.thinking_config.thinking_level, answering HTTP 400. One shared
clamp in ``ChatCompletionsTransport._finish_kwargs`` covers every main build path; the
auxiliary builder applies the same helper to the kwargs it assembles itself.
"""

import json

import pytest

from agent.auxiliary_client import _build_call_kwargs
from agent.transports import get_transport
from agent.transports.chat_completions import clamp_google_openai_compat_efforts
from providers import get_provider_profile

SHIM_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
NON_GOOGLE_BASE = "https://api.openai.com/v1"
MODEL = "gemini-3-flash-preview"
UNSUPPORTED = {"xhigh", "max", "ultra"}


@pytest.fixture
def transport():
    import agent.transports.chat_completions
    return get_transport("chat_completions")


def _walk_efforts(value, path="$"):
    """Yield (path, value) for every string that names an effort level."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _walk_efforts(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk_efforts(item, f"{path}[{index}]")
    elif isinstance(value, str) and value in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
        yield path, value


def _efforts_in(kwargs):
    return dict(_walk_efforts(kwargs))


def _assert_no_unsupported(kwargs):
    offenders = {path: value for path, value in _efforts_in(kwargs).items() if value in UNSUPPORTED}
    assert not offenders, json.dumps(kwargs, default=str)


def _build(transport, **params):
    return transport.build_kwargs(
        model=MODEL,
        messages=[{"role": "user", "content": "hi"}],
        **params,
    )


class TestClampHelper:
    @pytest.mark.parametrize(
        "effort,expected",
        [
            ("none", "none"),
            ("minimal", "minimal"),
            ("low", "low"),
            ("medium", "medium"),
            ("high", "high"),
            ("xhigh", "high"),
            ("max", "high"),
            ("ultra", "high"),
        ],
    )
    def test_reasoning_effort_is_clamped_to_google_levels(self, effort, expected):
        kwargs = {"reasoning_effort": effort}
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE)
        assert out["reasoning_effort"] == expected

    @pytest.mark.parametrize("level,expected", [("low", "low"), ("medium", "medium"), ("high", "high")])
    def test_thinking_levels_pass_through(self, level, expected):
        kwargs = {"extra_body": {"google": {"thinking_config": {"thinking_level": level}}}}
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE)
        assert out["extra_body"]["google"]["thinking_config"]["thinking_level"] == expected

    @pytest.mark.parametrize("level,expected", [("none", "low"), ("minimal", "low"), ("xhigh", "high"), ("max", "high")])
    def test_thinking_level_is_clamped_to_google_three(self, level, expected):
        kwargs = {"extra_body": {"extra_body": {"google": {"thinking_config": {"thinking_level": level}}}}}
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE)
        assert out["extra_body"]["extra_body"]["google"]["thinking_config"]["thinking_level"] == expected

    def test_arbitrary_nesting_and_camel_key_are_clamped(self):
        kwargs = {
            "extra_body": {
                "extra_body": {"google": {"thinking_config": {"thinkingLevel": "max"}}},
                "reasoning": {"enabled": True, "effort": "xhigh"},
                "reasoning_effort": "max",
            }
        }
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE)
        assert out["extra_body"]["extra_body"]["google"]["thinking_config"]["thinkingLevel"] == "high"
        assert out["extra_body"]["reasoning"]["effort"] == "high"
        assert out["extra_body"]["reasoning_effort"] == "high"

    def test_thinking_budget_is_not_rewritten(self):
        kwargs = {"extra_body": {"google": {"thinking_config": {"thinking_level": "xhigh", "thinkingBudget": 2048}}}}
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE)
        assert out["extra_body"]["google"]["thinking_config"]["thinking_level"] == "high"
        assert out["extra_body"]["google"]["thinking_config"]["thinkingBudget"] == 2048

    def test_non_google_routes_are_untouched(self):
        kwargs = {"reasoning_effort": "xhigh", "extra_body": {"reasoning": {"effort": "max"}}}
        out = clamp_google_openai_compat_efforts(kwargs, NON_GOOGLE_BASE)
        assert out is kwargs
        assert kwargs["reasoning_effort"] == "xhigh"
        assert kwargs["extra_body"]["reasoning"]["effort"] == "max"

    def test_trailing_slash_shim_base_is_recognized(self):
        kwargs = {"reasoning_effort": "xhigh"}
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE + "/")
        assert out["reasoning_effort"] == "high"

    def test_native_gemini_base_is_not_the_shim(self):
        # Native Gemini REST/Vertex is not the OpenAI-compat shim and keeps its own carriers.
        kwargs = {"thinking_config": {"thinking_level": "xhigh"}, "tools": []}
        out = clamp_google_openai_compat_efforts(kwargs, "https://generativelanguage.googleapis.com/v1beta")
        assert out is kwargs
        assert kwargs["thinking_config"]["thinking_level"] == "xhigh"


class TestBuildPaths:
    def test_profile_path_clamps_top_level_reasoning_effort(self, transport):
        profile = get_provider_profile("custom")
        kwargs = _build(
            transport,
            provider_profile=profile,
            base_url=SHIM_BASE,
            reasoning_config={"enabled": True, "effort": "xhigh"},
        )
        assert kwargs["reasoning_effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_legacy_path_clamps_every_reasoning_carrier(self, transport):
        kwargs = _build(
            transport,
            provider_name="gemini",
            base_url=SHIM_BASE,
            reasoning_config={"enabled": True, "effort": "xhigh"},
        )
        assert kwargs["extra_body"]["extra_body"]["google"]["thinking_config"]["thinking_level"] == "high"
        _assert_no_unsupported(kwargs)

    def test_legacy_path_clamps_extra_body_reasoning(self, transport):
        kwargs = _build(
            transport,
            provider_name="custom",
            base_url=SHIM_BASE,
            supports_reasoning=True,
            reasoning_config={"enabled": True, "effort": "xhigh"},
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "high"
        _assert_no_unsupported(kwargs)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"reasoning_effort": "xhigh"},
            {"extra_body": {"reasoning_effort": "max"}},
            {"extra_body": {"extra_body": {"google": {"thinking_config": {"thinking_level": "xhigh"}}}}},
        ],
    )
    def test_request_overrides_cannot_reach_google_unclamped(self, transport, overrides):
        kwargs = _build(
            transport,
            provider_name="gemini",
            base_url=SHIM_BASE,
            reasoning_config={"enabled": True, "effort": "high"},
            request_overrides=overrides,
        )
        _assert_no_unsupported(kwargs)

    @pytest.mark.parametrize(
        "mode",
        [{"stream": True}, {"tools": [{"type": "function", "function": {"name": "get_weather"}}]}],
        ids=["streaming", "tool-calling"],
    )
    def test_streaming_and_tool_calling_use_the_same_clamped_request(self, transport, mode):
        kwargs = _build(
            transport,
            provider_name="gemini",
            base_url=SHIM_BASE,
            reasoning_config={"enabled": True, "effort": "xhigh"},
            **mode,
        )
        _assert_no_unsupported(kwargs)


class TestAuxiliaryBuilder:
    def test_aux_on_google_shim_clamps_reasoning_effort(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config={"enabled": True, "effort": "xhigh"},
            base_url=SHIM_BASE,
            task="title",
        )
        _assert_no_unsupported(kwargs)

    def test_aux_on_non_google_route_keeps_xhigh(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model="gpt-5",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config={"enabled": True, "effort": "xhigh"},
            base_url=NON_GOOGLE_BASE,
            task="title",
        )
        assert "xhigh" in json.dumps(kwargs, default=str)
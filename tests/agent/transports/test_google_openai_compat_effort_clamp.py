"""The Google OpenAI-compat shim must never forward xhigh/max reasoning effort.

Google rejects any level outside none/minimal/low/medium/high on …/v1beta/openai, and only
low/medium/high on google.thinking_config.thinking_level, answering HTTP 400. One shared
clamp in ``ChatCompletionsTransport._finish_kwargs`` covers every main build path; the
auxiliary builder applies the same helper to the kwargs it assembles itself.

The build-path matrix below exercises every ladder level through every carrier the main
builders emit, plus overrides injected after the base config. Wire modes are covered too:
streaming is a client-side knob (it never appears in the built kwargs), so the streaming
and non-streaming builds must be byte-identical and equally clamped; tool-calling adds
real tools to the same payload.
"""

import json

import pytest

from agent.auxiliary_client import _build_call_kwargs
from agent.transports import get_transport
from agent.transports.chat_completions import clamp_google_openai_compat_efforts
from providers import get_provider_profile

SHIM_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
NATIVE_BASE = "https://generativelanguage.googleapis.com/v1beta"
NON_GOOGLE_BASE = "https://api.openai.com/v1"
MODEL = "gemini-3-flash-preview"
UNSUPPORTED = {"xhigh", "max", "ultra"}

# Every ladder level and the value Google's shim/three-level thinking carrier accepts.
GOOGLE_EFFORTS = [
    ("none", "none"),
    ("minimal", "minimal"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
    ("xhigh", "high"),
    ("max", "high"),
    ("ultra", "high"),
]
GOOGLE_THINKING_LEVELS = [
    ("none", "low"),
    ("minimal", "low"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
    ("xhigh", "high"),
    ("max", "high"),
    ("ultra", "high"),
]
TOOL = {"type": "function", "function": {"name": "get_weather"}}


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
    elif isinstance(value, str) and value in {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    }:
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


def _profile():
    return get_provider_profile("custom")


def _reasoning(effort):
    return {"enabled": True, "effort": effort}


class TestClampHelper:
    @pytest.mark.parametrize("effort,expected", GOOGLE_EFFORTS)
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

    def test_non_google_nested_thinking_config_is_untouched(self):
        kwargs = {"extra_body": {"google": {"thinking_config": {"thinking_level": "xhigh"}}}}
        out = clamp_google_openai_compat_efforts(kwargs, NON_GOOGLE_BASE)
        assert out is kwargs
        assert kwargs["extra_body"]["google"]["thinking_config"]["thinking_level"] == "xhigh"

    def test_null_efforts_are_left_alone(self):
        kwargs = {
            "reasoning_effort": None,
            "extra_body": {
                "reasoning": {"enabled": True, "effort": None},
                "google": {"thinking_config": {"thinking_level": None}},
            },
        }
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE)
        assert out is kwargs
        assert kwargs["reasoning_effort"] is None
        assert kwargs["extra_body"]["reasoning"]["effort"] is None
        assert kwargs["extra_body"]["google"]["thinking_config"]["thinking_level"] is None

    def test_unknown_effort_label_is_not_silently_remapped(self):
        # The clamp remaps the documented ladder only; bespoke labels and null are left
        # for the provider/SDK to validate rather than guessed at.
        kwargs = {
            "reasoning_effort": "bogus",
            "extra_body": {"google": {"thinking_config": {"thinking_level": "bogus"}}},
        }
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE)
        assert out["reasoning_effort"] == "bogus"
        assert out["extra_body"]["google"]["thinking_config"]["thinking_level"] == "bogus"

    def test_trailing_slash_shim_base_is_recognized(self):
        kwargs = {"reasoning_effort": "xhigh"}
        out = clamp_google_openai_compat_efforts(kwargs, SHIM_BASE + "/")
        assert out["reasoning_effort"] == "high"

    def test_native_gemini_base_is_not_the_shim(self):
        # Native Gemini REST/Vertex is not the OpenAI-compat shim and keeps its own carriers.
        kwargs = {"thinking_config": {"thinking_level": "xhigh"}, "tools": []}
        out = clamp_google_openai_compat_efforts(kwargs, NATIVE_BASE)
        assert out is kwargs
        assert kwargs["thinking_config"]["thinking_level"] == "xhigh"


class TestBuildPaths:
    @pytest.mark.parametrize("effort,expected", GOOGLE_EFFORTS)
    def test_profile_path_clamps_every_reasoning_effort(self, transport, effort, expected):
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=SHIM_BASE,
            reasoning_config=_reasoning(effort),
        )
        assert kwargs["reasoning_effort"] == expected
        _assert_no_unsupported(kwargs)

    @pytest.mark.parametrize("effort,expected", GOOGLE_EFFORTS)
    def test_legacy_extra_body_reasoning_carrier_clamps_every_level(self, transport, effort, expected):
        kwargs = _build(
            transport,
            provider_name="custom",
            base_url=SHIM_BASE,
            supports_reasoning=True,
            reasoning_config=_reasoning(effort),
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == expected
        _assert_no_unsupported(kwargs)

    @pytest.mark.parametrize("level,expected", GOOGLE_THINKING_LEVELS)
    def test_legacy_gemini_thinking_config_carrier_clamps_every_level(self, transport, level, expected):
        kwargs = _build(
            transport,
            provider_name="gemini",
            base_url=SHIM_BASE,
            reasoning_config=_reasoning(level),
        )
        assert kwargs["extra_body"]["extra_body"]["google"]["thinking_config"]["thinking_level"] == expected
        assert "reasoning_effort" not in kwargs
        _assert_no_unsupported(kwargs)

    def test_profile_override_top_level_reasoning_effort_is_clamped(self, transport):
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=SHIM_BASE,
            reasoning_config=_reasoning("low"),
            request_overrides={"reasoning_effort": "xhigh"},
        )
        assert kwargs["reasoning_effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_profile_override_extra_body_reasoning_effort_sibling_is_clamped(self, transport):
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=SHIM_BASE,
            reasoning_config=_reasoning("low"),
            request_overrides={"extra_body": {"reasoning_effort": "max"}},
        )
        assert kwargs["extra_body"]["reasoning_effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_profile_override_extra_body_reasoning_carrier_is_clamped(self, transport):
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=SHIM_BASE,
            reasoning_config=_reasoning("low"),
            request_overrides={"extra_body": {"reasoning": {"effort": "ultra"}}},
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_profile_override_nested_google_thinking_level_is_clamped(self, transport):
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=SHIM_BASE,
            reasoning_config=_reasoning("low"),
            request_overrides={
                "extra_body": {"extra_body": {"google": {"thinking_config": {"thinking_level": "xhigh"}}}}
            },
        )
        assert kwargs["extra_body"]["extra_body"]["google"]["thinking_config"]["thinking_level"] == "high"
        _assert_no_unsupported(kwargs)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"reasoning_effort": "xhigh"},
            {"extra_body": {"reasoning_effort": "max"}},
            {"extra_body": {"extra_body": {"google": {"thinking_config": {"thinking_level": "xhigh"}}}}},
        ],
        ids=["top-level", "extra-body-sibling", "nested-google"],
    )
    def test_request_overrides_cannot_reach_google_unclamped(self, transport, overrides):
        kwargs = _build(
            transport,
            provider_name="gemini",
            base_url=SHIM_BASE,
            reasoning_config=_reasoning("high"),
            request_overrides=overrides,
        )
        _assert_no_unsupported(kwargs)

    def test_legacy_tool_calling_clamps_extra_body_reasoning(self, transport):
        kwargs = _build(
            transport,
            provider_name="custom",
            base_url=SHIM_BASE,
            supports_reasoning=True,
            reasoning_config=_reasoning("xhigh"),
            tools=[TOOL],
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "high"
        assert kwargs["tools"] == [TOOL]
        _assert_no_unsupported(kwargs)

    def test_streaming_and_non_streaming_builds_are_identical_and_clamped(self, transport):
        # Streaming is a client-side knob, not a build-time branch: the built kwargs must
        # not carry a stream key and must be identical for both wire modes.
        common = {
            "provider_profile": _profile(),
            "base_url": SHIM_BASE,
            "reasoning_config": _reasoning("xhigh"),
        }
        non_stream = _build(transport, **common)
        stream = _build(transport, stream=True, **common)
        assert stream == non_stream
        assert "stream" not in stream
        assert non_stream["reasoning_effort"] == "high"
        _assert_no_unsupported(non_stream)

    @pytest.mark.parametrize(
        "mode",
        [{"tools": [TOOL]}, {"stream": True, "tools": [TOOL]}],
        ids=["tool-calling", "streaming-tool-calling"],
    )
    def test_tool_calling_wire_modes_clamp_the_profile_request(self, transport, mode):
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=SHIM_BASE,
            reasoning_config=_reasoning("xhigh"),
            **mode,
        )
        assert kwargs["reasoning_effort"] == "high"
        assert kwargs["tools"] == [TOOL]
        _assert_no_unsupported(kwargs)

    def test_profile_path_extra_body_additions_are_clamped(self, transport):
        # extra_body_additions is merged after the profile's own extras, so it is a real
        # carrier into the same payload — not just an override-shaped dict.
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=SHIM_BASE,
            reasoning_config=_reasoning("low"),
            extra_body_additions={"reasoning_effort": "max"},
        )
        assert kwargs["extra_body"]["reasoning_effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_legacy_endpoint_reasoning_payload_is_clamped(self, transport):
        # Endpoint-profile reasoning is injected as extra_body.reasoning by the legacy builder.
        kwargs = _build(
            transport,
            provider_name="custom",
            base_url=SHIM_BASE,
            supports_reasoning=True,
            profile_endpoint=True,
            endpoint_reasoning={"enabled": True, "effort": "xhigh"},
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_non_google_profile_build_is_not_clamped(self, transport):
        kwargs = _build(
            transport,
            provider_profile=_profile(),
            base_url=NON_GOOGLE_BASE,
            reasoning_config=_reasoning("xhigh"),
        )
        assert kwargs["reasoning_effort"] == "xhigh"

    def test_native_gemini_build_keeps_its_native_thinking_carrier(self, transport):
        kwargs = _build(
            transport,
            provider_name="gemini",
            base_url=NATIVE_BASE,
            reasoning_config=_reasoning("xhigh"),
        )
        assert kwargs["extra_body"]["thinking_config"]["thinkingLevel"] == "high"
        assert "reasoning_effort" not in kwargs


class TestAuxiliaryBuilder:
    def test_aux_on_google_shim_clamps_reasoning_effort(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config=_reasoning("xhigh"),
            base_url=SHIM_BASE,
            task="title",
        )
        assert kwargs["reasoning_effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_aux_on_google_shim_clamps_nested_extra_body_carrier(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config=_reasoning("high"),
            extra_body={"extra_body": {"google": {"thinking_config": {"thinking_level": "xhigh"}}}},
            base_url=SHIM_BASE,
            task="title",
        )
        assert kwargs["extra_body"]["extra_body"]["google"]["thinking_config"]["thinking_level"] == "high"
        _assert_no_unsupported(kwargs)

    def test_aux_on_google_shim_clamps_double_nested_reasoning_sibling(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config=_reasoning("high"),
            extra_body={"extra_body": {"reasoning_effort": "max"}},
            base_url=SHIM_BASE,
            task="title",
        )
        assert kwargs["extra_body"]["extra_body"]["reasoning_effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_aux_on_google_shim_clamps_caller_extra_body_reasoning(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config=_reasoning("high"),
            extra_body={"reasoning": {"effort": "max"}},
            base_url=SHIM_BASE,
            task="title",
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "high"
        _assert_no_unsupported(kwargs)

    def test_aux_on_non_google_route_keeps_extra_body_reasoning_xhigh(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model="gpt-5",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config=_reasoning("xhigh"),
            extra_body={"reasoning": {"effort": "xhigh"}},
            base_url=NON_GOOGLE_BASE,
            task="title",
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "xhigh"

    def test_aux_on_non_google_route_keeps_xhigh(self):
        kwargs = _build_call_kwargs(
            provider="custom",
            model="gpt-5",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_config=_reasoning("xhigh"),
            base_url=NON_GOOGLE_BASE,
            task="title",
        )
        assert "xhigh" in json.dumps(kwargs, default=str)
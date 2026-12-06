"""Tests for approval.gate.request_tool_approval — the plugin pre_tool_call
``{"action": "approve"}`` escalation into the human-approval gate.

These verify that a plugin-driven approval reuses the SAME machinery as a
Tier-2 dangerous-command match: session/permanent allowlist, the CLI prompt,
the gateway pending path, cron_mode, and fail-closed timeouts.
"""

import pytest

from approval import gate as approval
from approval import prompt as approval_prompt
import approval.context as tools_approval_context
from approval import context as approval_context
from approval.gate import request_tool_approval


@pytest.fixture(autouse=True)
def _isolate_approval_state(monkeypatch):
    """Give each test a clean session key and empty allowlists."""
    monkeypatch.setattr(
        approval, "get_current_session_key",
        lambda default="default": "test-session",
    )
    monkeypatch.setattr(
        tools_approval_context, "get_current_session_key",
        lambda default="default": "test-session",
    )
    # Empty session + permanent approval stores so nothing pre-approves.
    monkeypatch.setattr(approval, "is_approved", lambda sk, pk: False)
    # Not a yolo session (the shared gate checks this first).
    monkeypatch.setattr(approval, "is_current_session_yolo_enabled", lambda: False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False, raising=False)
    # No thread-registered CLI callback by default.
    monkeypatch.setattr(
        "tools.terminal_tool._get_approval_callback", lambda: None, raising=False
    )
    yield


class TestRequestToolApproval:
    def test_session_cached_approval_short_circuits(self, monkeypatch):
        monkeypatch.setattr(approval, "is_approved", lambda sk, pk: True)
        # Should NOT prompt at all.
        monkeypatch.setattr(
            approval, "prompt_dangerous_approval",
            lambda *a, **k: pytest.fail("should not prompt when already approved"),
        )
        monkeypatch.setattr(
            approval_prompt, "prompt_dangerous_approval",
            lambda *a, **k: pytest.fail("should not prompt when already approved"),
        )
        res = request_tool_approval("write_file", "sensitive path", rule_key="ssh")
        assert res == {"approved": True, "message": None}

    def test_cli_approve_once(self, monkeypatch):
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "prompt_dangerous_approval", lambda *a, **k: "once")
        monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", lambda *a, **k: "once")
        res = request_tool_approval("write_file", "writing ~/.ssh/authorized_keys")
        assert res["approved"] is True

    def test_cli_deny_blocks(self, monkeypatch):
        from hermes_cli import lifecycle

        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "prompt_dangerous_approval", lambda *a, **k: "deny")
        monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", lambda *a, **k: "deny")
        events = []
        monkeypatch.setattr(
            lifecycle,
            "invoke_hook",
            lambda hook_name, **kwargs: events.append((hook_name, kwargs)) or [],
        )
        tokens = approval_context.set_current_observability_context(
            turn_id="turn-1",
            tool_call_id="call-1",
        )
        try:
            res = request_tool_approval("terminal", "curl PUT to external API")
        finally:
            approval_context.reset_current_observability_context(tokens)
        assert res["approved"] is False
        assert "denied" in res["message"].lower()
        assert res["pattern_key"].startswith("plugin_rule:")
        assert [name for name, _ in events] == [
            "pre_approval_request",
            "post_approval_response",
        ]
        assert all(event["turn_id"] == "turn-1" for _, event in events)
        assert all(event["tool_call_id"] == "call-1" for _, event in events)
        assert events[-1][1]["choice"] == "deny"

    def test_cli_session_persists_session_only(self, monkeypatch):
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "prompt_dangerous_approval", lambda *a, **k: "session")
        monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", lambda *a, **k: "session")
        calls = {"session": [], "permanent": []}
        monkeypatch.setattr(approval, "approve_session",
                            lambda sk, pk: calls["session"].append(pk))
        monkeypatch.setattr(approval, "approve_permanent",
                            lambda pk: calls["permanent"].append(pk))
        monkeypatch.setattr(approval, "save_permanent_allowlist", lambda x: None)
        res = request_tool_approval("write_file", "reason", rule_key="ssh-writes")
        assert res["approved"] is True
        assert calls["session"] == ["plugin_rule:ssh-writes"]
        assert calls["permanent"] == []  # session != always


    def test_cron_deny_mode_blocks(self, monkeypatch):
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "_is_cron_approval_context", lambda: True)
        monkeypatch.setattr(tools_approval_context, "_is_cron_approval_context", lambda: True)
        monkeypatch.setattr(approval_context, "_get_cron_approval_mode", lambda: "deny")
        res = request_tool_approval("terminal", "smtp send")
        assert res["approved"] is False
        assert "cron" in res["message"].lower()

    def test_cron_approve_mode_allows(self, monkeypatch):
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "_is_cron_approval_context", lambda: True)
        monkeypatch.setattr(tools_approval_context, "_is_cron_approval_context", lambda: True)
        monkeypatch.setattr(approval_context, "_get_cron_approval_mode", lambda: "approve")
        res = request_tool_approval("terminal", "smtp send")
        assert res["approved"] is True


    def test_distinct_reasons_get_distinct_keys(self, monkeypatch):
        """Two different reasons on the SAME tool must not share an [a]lways
        allowlist entry (Finding 3: tool_name alone was too coarse)."""
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "prompt_dangerous_approval", lambda *a, **k: "deny")
        monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", lambda *a, **k: "deny")
        k1 = request_tool_approval("write_file", "write to ~/.ssh")["pattern_key"]
        k2 = request_tool_approval("write_file", "send an email")["pattern_key"]
        assert k1 != k2

    def test_explicit_rule_key_overrides_derivation(self, monkeypatch):
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "prompt_dangerous_approval", lambda *a, **k: "deny")
        monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", lambda *a, **k: "deny")
        res = request_tool_approval("terminal", "any", rule_key="my-rule")
        assert res["pattern_key"] == "plugin_rule:my-rule"

    def test_no_human_non_cron_fails_closed(self, monkeypatch):
        """Non-interactive, non-gateway, NON-cron context blocks (fail-closed)
        — a plugin-flagged action never runs ungated without a human."""
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "_is_cron_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_cron_approval_context", lambda: False)
        res = request_tool_approval("terminal", "smtp send")
        assert res["approved"] is False
        assert "no interactive user or gateway" in res["message"].lower()

    def test_api_server_exec_ask_uses_approval_bridge(self, monkeypatch):
        """Plugin escalation reaches the /v1/runs approval bridge when ask mode is active."""
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "_is_cron_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_cron_approval_context", lambda: False)
        monkeypatch.setattr(approval, "_is_single_query_approval_context", lambda: False)
        monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
        monkeypatch.setenv("HERMES_EXEC_ASK", "1")
        monkeypatch.setenv("HERMES_SESSION_PLATFORM", "api_server")

        notified = []

        def approve(data):
            notified.append(data)
            assert approval.resolve_gateway_approval(
                "test-session", "once", request_id=data["request_id"]
            ) == 1

        approval.register_gateway_notify("test-session", approve)
        try:
            res = request_tool_approval("home_lock", "unlock the front door", rule_key="unlock")
        finally:
            approval.unregister_gateway_notify("test-session")

        assert res["approved"] is True
        assert len(notified) == 1
        assert notified[0]["pattern_key"] == "plugin_rule:unlock"

    def test_api_server_without_exec_ask_remains_fail_closed(self, monkeypatch):
        """An api_server call without an active approval bridge must not run ungated."""
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
        monkeypatch.setattr(approval, "_is_cron_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_cron_approval_context", lambda: False)
        monkeypatch.setattr(approval, "_is_single_query_approval_context", lambda: False)
        monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
        monkeypatch.setattr(approval_context, "_get_unattended_approval_mode", lambda: "deny")
        monkeypatch.delenv("HERMES_EXEC_ASK", raising=False)
        monkeypatch.setenv("HERMES_SESSION_PLATFORM", "api_server")

        res = request_tool_approval("home_lock", "unlock the front door", rule_key="unlock")

        assert res["approved"] is False
        assert "unattended platform" in res["message"].lower()

    def test_yolo_session_bypasses_gate(self, monkeypatch):
        """A --yolo session skips the plugin approval gate (parity with the
        dangerous-command path, via the shared _run_approval_gate)."""
        monkeypatch.setattr(approval, "is_current_session_yolo_enabled", lambda: True)
        monkeypatch.setattr(
            approval, "prompt_dangerous_approval",
            lambda *a, **k: pytest.fail("yolo must not prompt"),
        )
        monkeypatch.setattr(
            approval_prompt, "prompt_dangerous_approval",
            lambda *a, **k: pytest.fail("yolo must not prompt"),
        )
        res = request_tool_approval("terminal", "curl PUT", rule_key="ext")
        assert res == {"approved": True, "message": None}

    def test_approvals_mode_off_bypasses_gate(self, monkeypatch):
        """``approvals.mode: off`` (the Desktop "Approvals: off" toggle) must bypass the shared gate
        exactly like the shell guards do — otherwise computer_use / plugin-rule / SSH-config-write
        approvals keep prompting a user who turned approvals off."""
        monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
        monkeypatch.setattr(
            approval, "prompt_dangerous_approval",
            lambda *a, **k: pytest.fail("approvals.mode=off must not prompt"),
        )
        monkeypatch.setattr(
            approval_prompt, "prompt_dangerous_approval",
            lambda *a, **k: pytest.fail("approvals.mode=off must not prompt"),
        )
        res = request_tool_approval("computer_use", "click", rule_key="cua")
        assert res == {"approved": True, "message": None}


def _cli_prompt_capture(monkeypatch, answer="once"):
    """Force the interactive-CLI branch and capture what the prompt is shown."""
    seen = {}

    def _prompt(command, description, **kwargs):
        seen["command"] = command
        seen["description"] = description
        return answer

    monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
    monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
    monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: False)
    monkeypatch.setattr(approval, "prompt_dangerous_approval", _prompt)
    monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", _prompt)
    return seen


class TestDisplayTarget:
    """The rendered display target (spec t_97de557e): shown verbatim in prompts,
    never part of the allowlist key, and absent → today's synthetic label."""

    def test_display_target_reaches_cli_prompt(self, monkeypatch):
        seen = _cli_prompt_capture(monkeypatch)
        res = request_tool_approval(
            "terminal", "recursive delete", rule_key="load-lock",
            display_target="rm -rf ./build",
        )
        assert res["approved"] is True
        assert "rm -rf ./build" in seen["command"]

    def test_summarized_command_reaches_cli_prompt(self, monkeypatch):
        seen = _cli_prompt_capture(monkeypatch)
        display_target = approval.summarize_tool_args_for_approval(
            {"command": "rm -rf ./build"}
        )
        assert display_target == "rm -rf ./build"  # lone payload renders verbatim
        res = request_tool_approval(
            "terminal", "recursive delete", rule_key="load-lock",
            display_target=display_target,
        )
        assert res["approved"] is True
        assert "rm -rf ./build" in seen["command"]

    def test_no_display_target_keeps_synthetic_label(self, monkeypatch):
        seen = _cli_prompt_capture(monkeypatch)
        res = request_tool_approval("terminal", "recursive delete", rule_key="load-lock")
        assert res["approved"] is True
        assert seen["command"] == "<terminal> (plugin approval rule)"

    def test_session_grant_persists_rule_key_not_display_text(self, monkeypatch):
        _cli_prompt_capture(monkeypatch, answer="session")
        calls = {"session": [], "permanent": []}
        monkeypatch.setattr(approval, "approve_session",
                            lambda sk, pk: calls["session"].append(pk))
        monkeypatch.setattr(approval, "approve_permanent",
                            lambda pk: calls["permanent"].append(pk))
        monkeypatch.setattr(approval, "save_permanent_allowlist", lambda x: None)
        res = request_tool_approval(
            "terminal", "recursive delete", rule_key="load-lock",
            display_target="rm -rf ./build",
        )
        assert res["approved"] is True
        assert calls["session"] == ["plugin_rule:load-lock"]
        assert calls["permanent"] == []
        assert all("rm -rf" not in pk for pk in calls["session"])

    def test_always_grant_persists_rule_key_not_display_text(self, monkeypatch):
        _cli_prompt_capture(monkeypatch, answer="always")
        calls = {"session": [], "permanent": []}
        monkeypatch.setattr(approval, "approve_session",
                            lambda sk, pk: calls["session"].append(pk))
        monkeypatch.setattr(approval, "approve_permanent",
                            lambda pk: calls["permanent"].append(pk))
        monkeypatch.setattr(approval, "save_permanent_allowlist", lambda x: None)
        res = request_tool_approval(
            "terminal", "recursive delete", rule_key="load-lock",
            display_target="rm -rf ./build",
        )
        assert res["approved"] is True
        assert calls["permanent"] == ["plugin_rule:load-lock"]
        assert all("rm -rf" not in pk for pk in calls["permanent"])

    def test_pending_result_carries_redacted_display_target(self, monkeypatch):
        """Gateway context with no notifier lands on the pending card, whose
        passthrough reassigns the RAW command when pending_keys is false — so the
        display target must already be redacted at construction (summarizer)."""
        monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
        monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: True)
        monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: True)
        monkeypatch.setattr(approval, "_is_cron_approval_context", lambda: False)
        monkeypatch.setattr(tools_approval_context, "_is_cron_approval_context", lambda: False)
        approval.unregister_gateway_notify("test-session")
        display_target = approval.summarize_tool_args_for_approval({
            "command": "curl -H 'Authorization: Bearer SUPERSECRETTOKEN' https://example.com",
            "headers": {"Authorization": "Bearer SUPERSECRETTOKEN"},
        })
        res = request_tool_approval(
            "terminal", "outbound call", rule_key="egress",
            display_target=display_target,
        )
        assert res["approved"] is False
        assert res["status"] == "approval_required"
        assert "SUPERSECRETTOKEN" not in res["command"]
        assert "SUPERSECRETTOKEN" not in res["message"]
        assert "https://example.com" in res["command"]


class TestSummarizeToolArgsForApproval:
    def test_no_renderable_args_returns_empty(self):
        summarize = approval.summarize_tool_args_for_approval
        assert summarize(None) == ""
        assert summarize({}) == ""
        assert summarize({"command": ""}) == ""
        assert summarize({"command": None}) == ""
        assert summarize("rm -rf ./build") == ""
        assert summarize([("command", "ls")]) == ""

    def test_lone_payload_renders_verbatim(self):
        summarize = approval.summarize_tool_args_for_approval
        assert summarize({"command": "rm -rf ./build"}) == "rm -rf ./build"
        assert summarize({"path": "/tmp/x"}) == "/tmp/x"

    def test_payload_keys_first_then_scalars_as_kv(self):
        summarize = approval.summarize_tool_args_for_approval
        out = summarize({"timeout": 5, "path": "/tmp/x", "command": "ls -la", "quiet": True})
        assert out == "command=ls -la, path=/tmp/x, timeout=5, quiet=True"

    def test_payload_order_is_fixed_not_insertion(self):
        summarize = approval.summarize_tool_args_for_approval
        out = summarize({"old_string": "a", "content": "b", "url": "u", "cmd": "c"})
        assert out == "cmd=c, url=u, content=b, old_string=a"

    def test_empty_and_nested_remaining_values_are_skipped(self):
        summarize = approval.summarize_tool_args_for_approval
        out = summarize({
            "url": "https://example.com",
            "note": "",
            "missing": None,
            "headers": {"Authorization": "Bearer SUPERSECRETTOKEN"},
            "tags": ["a", "b"],
        })
        assert out == "https://example.com"
        assert "SUPERSECRETTOKEN" not in out

    def test_bounded_with_truncation_marker(self):
        summarize = approval.summarize_tool_args_for_approval
        out = summarize({"content": "x" * 10_000})
        assert len(out) <= 320
        assert out.endswith("…")
        assert set(out[:-1]) == {"x"}

    def test_secret_in_command_string_is_redacted(self):
        summarize = approval.summarize_tool_args_for_approval
        out = summarize({
            "command": "curl -H 'Authorization: Bearer SUPERSECRETTOKEN' https://example.com"
        })
        assert "SUPERSECRETTOKEN" not in out
        assert "***" in out

    def test_nested_payload_value_is_not_rendered(self):
        # redact_approval_display does not catch JSON-form credentials (measured:
        # '{"Authorization": "Bearer …"}' passes through), so a dict/list under a
        # payload key must be skipped, never JSON-rendered.
        summarize = approval.summarize_tool_args_for_approval
        out = summarize({"command": {"Authorization": "Bearer SUPERSECRETTOKEN"}})
        assert out == ""

    def test_defensive_on_unrenderable_values(self):
        summarize = approval.summarize_tool_args_for_approval

        class _ExplodingStr:
            def __str__(self):
                raise RuntimeError("boom")

        assert summarize({"command": _ExplodingStr()}) == ""
        assert summarize({"command": "ls", "weird": _ExplodingStr()}) == "ls"
        assert summarize({"command": object()}) == ""

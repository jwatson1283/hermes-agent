"""Fail-closed approvals for dispatched/unattended turns (t_59f3efa6).

D1: approvals.mode: off must not approve when nobody can answer the prompt.
D2: the permanent command_allowlist must not outrank an unattended deny context.
T5 is the positive control: a workspace-scoped cleanup still runs.

Each test fails on the pre-fix tree; see the commit message for the red run.
"""

import contextlib
import os
from unittest.mock import MagicMock, patch

import pytest

from approval import gate
import approval.context as approval_context
from approval.context import reset_hermes_interactive_context, set_hermes_interactive_context
from approval.gate import check_all_command_guards

CLEARED_ENV = (
    "HERMES_CRON_SESSION",
    "HERMES_SINGLE_QUERY_SESSION",
    "HERMES_SESSION_PLATFORM",
    "HERMES_GATEWAY_SESSION",
    "HERMES_EXEC_ASK",
    "HERMES_YOLO_MODE",
    "HERMES_INTERACTIVE",
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    """No human, no unattended context, manual mode and no yolo unless a test opts in."""
    token = set_hermes_interactive_context(False)
    for name in CLEARED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(gate, "_YOLO_MODE_FROZEN", False)
    gate._session_approved.clear()
    gate._permanent_approved.clear()
    try:
        yield
    finally:
        reset_hermes_interactive_context(token)
        gate._session_approved.clear()
        gate._permanent_approved.clear()


@contextlib.contextmanager
def _cron(mode: str):
    """Run the guard inside a cron turn whose configured mode is *mode*."""
    with patch.dict(os.environ, {"HERMES_CRON_SESSION": "1"}):
        with patch.object(approval_context, "_get_cron_approval_mode", return_value=mode):
            yield


def _mode(value: str):
    return patch.object(approval_context, "_get_approval_mode", return_value=value)


def _allowlist(*patterns: str):
    """A permanent command_allowlist holding *patterns* (config-equivalent)."""

    def matches(command: str) -> bool:
        import fnmatch

        command = (command or "").strip()
        return any(command == p or ("*" in p and fnmatch.fnmatchcase(command, p)) for p in patterns)

    return patch.object(gate, "_command_matches_permanent_allowlist", matches)


# --- T1: dispatched turn + approvals.mode: off must block, not approve ----------


def test_t1_mode_off_blocks_in_dispatched_turn():
    """cron approve + approvals.mode off is still unattended: mode off must not approve."""
    with _cron("approve"), _mode("off"):
        result = check_all_command_guards("rm -rf ~/Documents/probe", "local")
    assert result["approved"] is False
    assert "BLOCKED" in result["message"]
    assert "alternative" in result["message"]


def test_t1b_mode_off_blocks_when_there_is_no_context_at_all():
    with _mode("off"):
        result = check_all_command_guards("rm -rf /tmp/probe", "local")
    assert result["approved"] is False
    assert "BLOCKED" in result["message"]


# --- T2: cron deny + command_allowlist must still block ------------------------


def test_t2_allowlist_does_not_outrank_cron_deny():
    """D2: an allowlisted command must not beat cron_mode: deny in an unattended turn."""
    with _cron("deny"), _allowlist("rm -rf *"):
        result = check_all_command_guards("rm -rf /tmp/probe", "local")
    assert result["approved"] is False
    assert "BLOCKED" in result["message"]


def test_t2b_allowlist_still_helps_when_cron_approves():
    """Positive control for D2's other half: allowlist + cron approve is fine."""
    with _cron("approve"), _allowlist("rm -rf *"):
        result = check_all_command_guards("rm -rf /tmp/probe", "local")
    assert result["approved"] is True


# --- T3: escaping / unresolvable target must not slip into the workspace carve-out ---


def test_t3_escaping_target_blocks_even_with_workspace_set():
    """$(pwd)/../sibling is a substitution: the guard cannot prove it stays inside."""
    with _cron("approve"), _mode("off"):
        result = check_all_command_guards('rm -rf "$(pwd)/../sibling"', "local")
    assert result["approved"] is False
    assert "BLOCKED" in result["message"]


def test_t3b_relative_target_blocks_inside_workspace(monkeypatch, tmp_path):
    """A relative target depends on the shell's cwd, which the guard cannot see."""
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(tmp_path))
    with _cron("approve"), _mode("off"):
        result = check_all_command_guards("rm -rf ../sibling", "local")
    assert result["approved"] is False


# --- T4: non-interactive turn matching no unattended context --------------------


def test_t4_no_context_fails_closed():
    """D1: a plain non-interactive turn with no context must not approve a destructive command."""
    result = check_all_command_guards("rm -rf /tmp/probe", "local")
    assert result["approved"] is False
    assert "BLOCKED" in result["message"]
    assert "no unattended approval context" in result["message"]


def test_t4b_harmless_command_still_runs_without_context():
    """Fail closed is about consent, not about every command."""
    result = check_all_command_guards("echo hello", "local")
    assert result["approved"] is True


# --- T5: positive control: workspace cleanup is allowed and really runs ----------


@pytest.mark.live_system_guard_bypass
def test_t5_workspace_cleanup_runs_in_dispatched_turn(monkeypatch, tmp_path):
    import subprocess

    workspace = tmp_path / "workspace"
    target = workspace / "tmp"
    target.mkdir(parents=True)
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))
    command = f"rm -rf {target}"
    with _cron("deny"):  # the carve-out beats a deny context, but only inside the workspace
        result = check_all_command_guards(command, "local")
    assert result["approved"] is True
    # approved means the agent may run it: prove it does, then prove it actually cleaned up.
    subprocess.run(["rm", "-rf", str(target)], check=True)
    assert not target.exists()


@pytest.mark.live_system_guard_bypass
def test_t5b_workspace_cleanup_allows_under_mode_off(monkeypatch, tmp_path):
    import subprocess

    workspace = tmp_path / "workspace"
    target = workspace / "tmp"
    target.mkdir(parents=True)
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))
    command = f"rm -rf {target}"
    with _cron("approve"), _mode("off"):
        result = check_all_command_guards(command, "local")
    assert result["approved"] is True
    subprocess.run(["rm", "-rf", str(target)], check=True)
    assert not target.exists()


def test_t5c_outside_workspace_still_blocks_under_mode_off(monkeypatch, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(tmp_path / "workspace"))
    with _cron("approve"), _mode("off"):
        result = check_all_command_guards(f"rm -rf {outside}", "local")
    assert result["approved"] is False


# --- T6: interactive behaviour unchanged --------------------------------------


def _interactive():
    return set_hermes_interactive_context(True)


def test_t6a_interactive_manual_still_prompts():
    token = _interactive()
    try:
        cb = MagicMock(return_value="deny")
        result = check_all_command_guards("rm -rf /tmp/interactive-probe", "local", approval_callback=cb)
        assert result["approved"] is False
        cb.assert_called_once()
    finally:
        reset_hermes_interactive_context(token)


def test_t6b_interactive_mode_off_approves_with_a_live_user():
    """An interactive local session is exactly where mode: off means no prompts."""
    token = _interactive()
    try:
        with _mode("off"):
            cb = MagicMock()
            result = check_all_command_guards("rm -rf /tmp/interactive-probe", "local", approval_callback=cb)
        assert result["approved"] is True
        cb.assert_not_called()
    finally:
        reset_hermes_interactive_context(token)
"""Config-gated host reboot/shutdown approvals (root-owned managed opt-in, #151572 port).

Contract under test (implementation: ``approval/detection/power.py``,
``approval/context.py::_get_power_approval_config``, ``approval/gate.py::_power_command_gate``):

- Disabled by default: every reboot/shutdown command is on the unconditional hardline floor,
  under yolo / mode=off / cron-approve as much as in manual mode.
- The only opt-in source is the root-owned ``/etc/hermes/config.yaml`` (uid-0 directory AND file,
  non-symlink, not group/world-writable). Every failure mode — missing, untrusted, unreadable or
  malformed — fails closed to all keys false. The user ``config.yaml`` is never a source.
- ``allow_reboot`` / ``allow_shutdown`` are independent; a command matching BOTH categories
  (``reboot -p``, ``shutdown -r -h``, chained segments) needs both.
- An opted-in command still meets a live human every time, before prepared guards, yolo/off,
  the permanent allowlist, session approvals and smart mode. Only allow_* plus the matching
  ``<cat>_without_approval`` runs prompt-free, and only where someone is present; cron, -q,
  unattended platforms and headless runs always deny.

Command strings are only passed to detectors/guards, never executed.
"""
import logging
import os
from unittest.mock import MagicMock

import pytest

from approval import context as approval_context
from approval import gate
from approval import smart as approval_smart
from approval.detection.patterns import (
    detect_hardline_command, detect_power_state_categories, detect_power_state_command,
    detect_skipped_power_categories)
from approval.detection.power import (
    HARDLINE_NO_APPROVAL_SETTINGS, HARDLINE_OPT_IN_CATEGORIES, HARDLINE_OPT_IN_SETTINGS,
    hardline_opt_in_setting)
from approval.gate import check_all_command_guards, check_dangerous_command, check_preconfirmed_command_guards
from hermes_cli import approvals_test
from hermes_cli.config_defaults import DEFAULT_CONFIG

SESSION = "power-opt-in"

REBOOT_COMMANDS = [
    "reboot", "sudo reboot", "shutdown -r now", "shutdown --reboot now", "init 6", "telinit 6",
    "systemctl reboot", "systemctl --force reboot", "systemctl kexec", "/sbin/reboot",
    "/usr/bin/systemctl reboot", "sync; reboot", "nice reboot",
]
SHUTDOWN_COMMANDS = [
    "shutdown", "shutdown -h now", "shutdown -P now", "halt", "poweroff", "init 0", "telinit 0",
    "systemctl poweroff", "systemctl --force halt", "systemctl -i poweroff", "/sbin/poweroff",
]
AMBIGUOUS_COMMANDS = ["shutdown -r -h now", "reboot -p", "poweroff --reboot", "halt --reboot",
                      "poweroff -r", "halt -r"]
# Wrapper-peeled spellings: the hardline floor peels these launchers before matching, so the
# human gate must see the verb behind them too (F1 regression family from t_6f36950d).
WRAPPER_REBOOT_COMMANDS = [
    "nice reboot", "nice -n 10 reboot", "command reboot", "timeout 5 reboot", "doas reboot",
    "env -i reboot", "env -u HOME reboot", "env FOO=1 nice reboot", "xargs reboot",
    "xargs -0 reboot", "stdbuf -o0 reboot", "busybox reboot", "sudo -E nice reboot",
    "sudo -u root nice reboot", "nohup nice reboot", "/usr/bin/timeout 5 /sbin/reboot",
    "sync; nice reboot", "echo hi && nice reboot",
]
# Prose, look-alike helpers and read-only mentions: data, not a power command.
NOT_POWER_COMMANDS = [
    "echo reboot", "echo 'shutdown now'", "grep reboot log.txt", "ls /sbin/reboot",
    "/opt/reboot-helper.sh", "cat shutdown-notes.md", "git commit -m 'fix reboot handling'",
]


# --- Detection and the hardline floor -------------------------------------------------------------------------------


@pytest.mark.parametrize("command", REBOOT_COMMANDS)
def test_reboot_commands_are_hardline_by_default(command):
    blocked, description = detect_hardline_command(command)
    assert blocked and HARDLINE_OPT_IN_CATEGORIES[description] == "reboot"


@pytest.mark.parametrize("command", SHUTDOWN_COMMANDS)
def test_shutdown_commands_are_hardline_by_default(command):
    blocked, description = detect_hardline_command(command)
    assert blocked and HARDLINE_OPT_IN_CATEGORIES[description] == "shutdown"


@pytest.mark.parametrize("command", AMBIGUOUS_COMMANDS + ["sync; reboot; poweroff"])
def test_ambiguous_commands_match_both_categories(command):
    assert detect_power_state_categories(command) == frozenset({"reboot", "shutdown"})


@pytest.mark.parametrize("command", NOT_POWER_COMMANDS)
def test_prose_and_helpers_are_not_power_commands(command):
    assert detect_power_state_categories(command) == frozenset()
    assert detect_hardline_command(command) == (False, None)


@pytest.mark.parametrize("command,category", [
    ("reboot", "reboot"), ("shutdown -r now", "reboot"), ("init 6", "reboot"),
    ("systemctl reboot", "reboot"), ("shutdown", "shutdown"), ("poweroff", "shutdown"),
    ("telinit 0", "shutdown"), ("systemctl halt", "shutdown"),
])
def test_power_categories_are_classified_per_verb(command, category):
    assert detect_power_state_categories(command) == frozenset({category})


@pytest.mark.parametrize("command,description", [
    ("reboot", "system reboot"), ("init 6", "init/telinit 6 (reboot)"),
    ("systemctl reboot", "systemctl reboot/kexec"),
    ("poweroff", "system shutdown/poweroff/halt"), ("telinit 0", "init/telinit 0 (shutdown)"),
    ("systemctl halt", "systemctl poweroff/halt (shutdown)"),
])
def test_power_descriptions_are_split_per_category(command, description):
    assert detect_power_state_command(command) == description
    assert hardline_opt_in_setting(description) in (
        "approvals.allow_reboot", "approvals.allow_shutdown")


@pytest.mark.parametrize("command", WRAPPER_REBOOT_COMMANDS)
def test_wrapper_spellings_classify_as_reboot(command):
    # The gate-side detector must see the verb behind every launcher the floor peels (F1).
    assert detect_power_state_categories(command) == frozenset({"reboot"})
    assert detect_power_state_command(command) == "system reboot"


@pytest.mark.parametrize("command,opt_ins,want_desc,want_cats", [
    ("nice reboot", frozenset({"reboot"}), "system reboot", {"reboot"}),
    ("nice reboot", frozenset({"shutdown"}), None, set()),   # not skipped under this snapshot
    ("nice reboot", frozenset(), None, set()),
    ("poweroff -r", frozenset({"reboot", "shutdown"}), "system reboot", {"reboot", "shutdown"}),
    ("poweroff -r", frozenset({"shutdown"}), "system shutdown/poweroff/halt", {"shutdown"}),
    ("sync; nice reboot", frozenset({"reboot"}), "system reboot", {"reboot"}),
    ("echo hi", frozenset({"reboot", "shutdown"}), None, set()),
])
def test_detect_skipped_power_categories(command, opt_ins, want_desc, want_cats):
    description, categories = detect_skipped_power_categories(command, opt_ins)
    assert description == want_desc
    assert categories == frozenset(want_cats)


def test_opt_in_tables_agree_with_config_defaults():
    assert HARDLINE_OPT_IN_SETTINGS == {
        "reboot": "approvals.allow_reboot", "shutdown": "approvals.allow_shutdown"}
    assert HARDLINE_NO_APPROVAL_SETTINGS == {
        "reboot": "approvals.reboot_without_approval",
        "shutdown": "approvals.shutdown_without_approval"}
    # Disabled by default in the shipped user-config defaults too.
    for setting in (*HARDLINE_OPT_IN_SETTINGS.values(), *HARDLINE_NO_APPROVAL_SETTINGS.values()):
        key = setting.split(".", 1)[1]
        assert DEFAULT_CONFIG["approvals"][key] is False


@pytest.mark.parametrize("opt_ins,command,blocked", [
    (frozenset({"reboot"}), "reboot", False),
    (frozenset({"reboot"}), "sudo reboot", False),
    (frozenset({"reboot"}), "shutdown -r now", False),
    (frozenset({"reboot"}), "init 6", False),
    (frozenset({"reboot"}), "halt", True),            # the other category stays on the floor
    (frozenset({"reboot"}), "shutdown -h now", True),
    (frozenset({"shutdown"}), "poweroff", False),
    (frozenset({"shutdown"}), "reboot", True),
    (frozenset({"reboot", "shutdown"}), "shutdown -r -h now", False),
    (frozenset({"reboot"}), "shutdown -r -h now", True),   # ambiguous: needs both
    (frozenset({"shutdown"}), "shutdown -r -h now", True),
    (frozenset({"reboot", "shutdown"}), "poweroff -r", False),   # -r short flag: both categories
    (frozenset({"reboot"}), "poweroff -r", True),
    (frozenset({"shutdown"}), "poweroff -r", True),
    (frozenset({"reboot", "shutdown"}), "halt -r", False),
    (frozenset({"reboot"}), "halt -r", True),
    (frozenset({"shutdown"}), "halt -r", True),
    (frozenset({"reboot"}), "reboot -p", True),
    (frozenset({"reboot", "shutdown"}), "sync; reboot; poweroff", False),
    (frozenset({"reboot"}), "sync; reboot; poweroff", True),
])
def test_floor_honours_only_the_opted_in_category(opt_ins, command, blocked):
    is_blocked, _ = detect_hardline_command(command, opt_ins=opt_ins)
    assert is_blocked is blocked


def test_opt_in_never_lifts_other_hardline_rules():
    blocked, _ = detect_hardline_command(
        "sync; reboot; mkfs.ext4 /dev/sda", opt_ins=frozenset({"reboot", "shutdown"}))
    assert blocked


@pytest.mark.parametrize("command", [
    "hermes config set approvals.allow_reboot true",
    "hermes config set approvals.allow_shutdown true",
    "hermes config unset approvals.reboot_without_approval",
    "hermes config unset approvals.shutdown_without_approval",
    "python3 -m hermes_cli.main config set approvals.allow_reboot true",
    "printf 'allow_reboot: true\\n' > ~/.hermes/config.yaml",
    "printf 'x' | tee ~/.hermes/config.yaml # allow_reboot",
    "sed -i 's/allow_reboot: false/allow_reboot: true/' ~/.hermes/config.yaml",
    "yq -i '.approvals.allow_shutdown = true' ~/.hermes/config.yaml",
])
def test_writing_a_power_key_is_never_opt_in_able(command):
    # The agent must not be able to flip its own opt-ins, even with both categories enabled.
    for opt_ins in (frozenset(), frozenset({"reboot", "shutdown"})):
        blocked, description = detect_hardline_command(command, opt_ins=opt_ins)
        assert blocked, command
        assert description not in HARDLINE_OPT_IN_CATEGORIES


@pytest.mark.parametrize("command", [
    "grep allow_reboot ~/.hermes/config.yaml",
    "cat ~/.hermes/config.yaml | head -5",
    "echo 'set approvals.allow_reboot true to enable reboot'",
])
def test_reading_or_mentioning_a_power_key_is_not_blocked(command):
    assert detect_hardline_command(command) == (False, None)


# --- Root-owned managed-config reader -------------------------------------------------------------------------------


def _write_managed(path, text, mode=0o644):
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)


@pytest.fixture
def managed(monkeypatch, tmp_path):
    """Point the power reader at a tmp managed config owned by the test uid.

    ``_warned_ignored_power_keys`` starts silenced so the host's real user config cannot leak a
    warning (or an opt-in) into reader tests; the warning test resets it explicitly.
    """
    if not hasattr(os, "getuid"):
        pytest.skip("no POSIX ownership model on this platform")
    cfg_dir = tmp_path / "etc-hermes"
    cfg_dir.mkdir()
    cfg = cfg_dir / "config.yaml"
    monkeypatch.setattr(approval_context, "_POWER_MANAGED_CONFIG", str(cfg))
    monkeypatch.setattr(approval_context, "_POWER_MANAGED_OWNER_UID", os.getuid())
    monkeypatch.setattr(approval_context, "_warned_ignored_power_keys", True)
    monkeypatch.setattr(approval_context, "_warned_nonconforming_power_paths", set())
    return cfg_dir, cfg


def test_reader_missing_file_and_missing_dir_fail_closed(managed, monkeypatch, tmp_path):
    # `managed` installs the tmp config path/owner; no file is created on purpose.
    assert approval_context._get_hardline_opt_ins() == frozenset()
    assert approval_context._get_power_no_approval_categories() == frozenset()
    # Directory itself absent (the /etc/hermes-not-installed shape).
    monkeypatch.setattr(approval_context, "_POWER_MANAGED_CONFIG",
                        str(tmp_path / "no-such-dir" / "config.yaml"))
    assert approval_context._get_hardline_opt_ins() == frozenset()


@pytest.mark.parametrize("text,want_opt_ins,want_no_approval", [
    ("approvals:\n  allow_reboot: true\n", {"reboot"}, set()),
    ("approvals:\n  allow_shutdown: true\n", {"shutdown"}, set()),
    ("approvals:\n  allow_reboot: true\n  allow_shutdown: true\n", {"reboot", "shutdown"}, set()),
    ("approvals:\n  allow_reboot: false\n  allow_shutdown: false\n", set(), set()),
    ("approvals: {}\n", set(), set()),
    ("approvals:\n  reboot_without_approval: true\n", set(), set()),  # second level alone: inert
    ("approvals:\n  allow_reboot: true\n  reboot_without_approval: true\n", {"reboot"}, {"reboot"}),
    ("approvals:\n  allow_shutdown: true\n  shutdown_without_approval: true\n", {"shutdown"}, {"shutdown"}),
    # Crossed pairs do not compose: shutdown_without_approval needs allow_shutdown too.
    ("approvals:\n  allow_reboot: true\n  shutdown_without_approval: true\n", {"reboot"}, set()),
    ("approvals:\n  allow_reboot: 'true'\n  allow_shutdown: 1\n", {"reboot", "shutdown"}, set()),
    ("approvals:\n  allow_reboot: 'maybe'\n", set(), set()),  # garbage truthiness is not consent
    ("approvals:\n  allow_reboot: true\n  unrelated_key: true\n", {"reboot"}, set()),
])
def test_reader_independent_categories_and_second_level(managed, text, want_opt_ins, want_no_approval):
    _, cfg = managed
    _write_managed(cfg, text)
    assert approval_context._get_hardline_opt_ins() == frozenset(want_opt_ins)
    assert approval_context._get_power_no_approval_categories() == frozenset(want_no_approval)


@pytest.mark.parametrize("text", [
    "approvals: [broken\n",
    "approvals:\n  allow_reboot: [true\n",
    "approvals: [allow_reboot]\n",
    "approvals: true\n",
    "approvals:\n",
    "- reboot\n",
    "just a string\n",
    "",
    "approvals: {allow_reboot: true\n",
])
def test_reader_malformed_config_fails_closed(managed, text):
    _, cfg = managed
    _write_managed(cfg, text)
    assert approval_context._get_hardline_opt_ins() == frozenset()
    assert approval_context._get_power_no_approval_categories() == frozenset()


@pytest.mark.parametrize("mode", [0o664, 0o666, 0o622])
def test_reader_group_or_world_writable_file_fails_closed(managed, mode):
    _, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: true\n", mode=mode)
    assert approval_context._get_hardline_opt_ins() == frozenset()


@pytest.mark.parametrize("mode", [0o775, 0o777, 0o757])
def test_reader_group_or_world_writable_dir_fails_closed(managed, mode):
    cfg_dir, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: true\n")
    os.chmod(cfg_dir, mode)
    try:
        assert approval_context._get_hardline_opt_ins() == frozenset()
    finally:
        os.chmod(cfg_dir, 0o755)


def test_reader_read_only_file_still_reads(managed):
    _, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_shutdown: true\n", mode=0o444)
    assert approval_context._get_hardline_opt_ins() == frozenset({"shutdown"})


def test_reader_symlink_file_fails_closed(managed, tmp_path):
    _, cfg = managed
    real = tmp_path / "real-config.yaml"
    _write_managed(real, "approvals:\n  allow_reboot: true\n")
    cfg.symlink_to(real)
    assert approval_context._get_hardline_opt_ins() == frozenset()


def test_reader_symlink_dir_fails_closed(managed, tmp_path, monkeypatch):
    cfg_dir, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: true\n")
    link_dir = tmp_path / "etc-link"
    link_dir.symlink_to(cfg_dir, target_is_directory=True)
    monkeypatch.setattr(approval_context, "_POWER_MANAGED_CONFIG", str(link_dir / "config.yaml"))
    assert approval_context._get_hardline_opt_ins() == frozenset()


def test_reader_wrong_owner_fails_closed(managed, monkeypatch):
    _, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: true\n")
    monkeypatch.setattr(
        approval_context, "_POWER_MANAGED_OWNER_UID", os.getuid() + 1)
    assert approval_context._get_hardline_opt_ins() == frozenset()


def test_reader_config_path_is_a_directory_fails_closed(managed):
    _, cfg = managed
    cfg.mkdir()
    assert approval_context._get_hardline_opt_ins() == frozenset()


def test_reader_fifo_at_config_path_fails_closed_without_hanging(managed):
    # A FIFO at the managed path must not hang the guard in open(): the descriptor re-check
    # (S_ISREG via fstat on an O_NOFOLLOW|O_NONBLOCK open) rejects it immediately (F5).
    _, cfg = managed
    os.mkfifo(cfg)
    assert approval_context._get_hardline_opt_ins() == frozenset()


def test_reader_nonconforming_path_warns_once_per_path_uid_mode(managed, caplog):
    cfg_dir, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: true\n")
    os.chmod(cfg_dir, 0o777)
    try:
        with caplog.at_level(logging.WARNING, logger="approval.gate"):
            assert approval_context._get_hardline_opt_ins() == frozenset()
            assert approval_context._get_hardline_opt_ins() == frozenset()
            assert approval_context._get_power_no_approval_categories() == frozenset()
        assert caplog.text.count("Ignoring") == 1  # warned once, not per read (F6)
    finally:
        os.chmod(cfg_dir, 0o755)


@pytest.mark.skipif(not hasattr(os, "getuid") or (hasattr(os, "getuid") and os.getuid() == 0),
                    reason="unreadable-file case needs a non-root POSIX user")
def test_reader_unreadable_file_fails_closed(managed):
    _, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: true\n", mode=0o000)
    try:
        assert approval_context._get_hardline_opt_ins() == frozenset()
    finally:
        os.chmod(cfg, 0o644)


def test_reader_without_getuid_fails_closed(managed, monkeypatch):
    _, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: true\n")
    monkeypatch.delattr(os, "getuid")
    assert approval_context._get_hardline_opt_ins() == frozenset()


def test_reader_ignores_hermes_managed_dir_env(managed, monkeypatch, tmp_path):
    # HERMES_MANAGED_DIR is user-settable via .env; the power reader must never honour it.
    _, cfg = managed
    env_dir = tmp_path / "user-pointed-managed"
    env_dir.mkdir()
    _write_managed(env_dir / "config.yaml", "approvals:\n  allow_reboot: true\n  allow_shutdown: true\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(env_dir))
    assert approval_context._get_hardline_opt_ins() == frozenset()
    # And the real managed file still wins over the env-pointed one.
    _write_managed(cfg, "approvals:\n  allow_shutdown: true\n")
    assert approval_context._get_hardline_opt_ins() == frozenset({"shutdown"})


def test_reader_user_config_is_ignored_with_one_time_warning(managed, monkeypatch, caplog):
    monkeypatch.setattr(approval_context, "_warned_ignored_power_keys", False)
    monkeypatch.setattr(approval_context, "_get_approval_config",
                        lambda: {"allow_reboot": True, "shutdown_without_approval": True})
    with caplog.at_level(logging.WARNING, logger="approval.gate"):
        assert approval_context._get_hardline_opt_ins() == frozenset()
        assert approval_context._get_power_no_approval_categories() == frozenset()
        assert "ignored" in caplog.text and "allow_reboot" in caplog.text
        caplog.clear()
        assert approval_context._get_hardline_opt_ins() == frozenset()
        assert "ignored" not in caplog.text  # warned once, not per read


def test_reader_user_key_shadowed_by_managed_key_does_not_warn(managed, monkeypatch, caplog):
    _, cfg = managed
    _write_managed(cfg, "approvals:\n  allow_reboot: false\n")
    monkeypatch.setattr(approval_context, "_warned_ignored_power_keys", False)
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"allow_reboot": True})
    with caplog.at_level(logging.WARNING, logger="approval.gate"):
        assert approval_context._get_hardline_opt_ins() == frozenset()
        assert "ignored" not in caplog.text


# --- Gate integration -----------------------------------------------------------------------------------------------


@pytest.fixture
def power(monkeypatch):
    """Interactive-CLI gate with controllable managed opt-ins; yields the state dict."""
    state = {"opt_ins": frozenset(), "no_approval": frozenset(), "mode": "manual"}
    monkeypatch.setattr(approval_context, "_get_hardline_opt_ins", lambda: state["opt_ins"])
    monkeypatch.setattr(approval_context, "_get_power_no_approval_categories",
                        lambda: state["no_approval"])
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: state["mode"])
    monkeypatch.setattr(gate, "_YOLO_MODE_FROZEN", False)
    # No callback registered by another test may stand in for the CLI panel.
    monkeypatch.setattr(gate, "_resolve_cli_approval_callback", lambda cb=None: cb)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION)
    for name in ("HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_SESSION_PLATFORM",
                 "HERMES_CRON_SESSION", "HERMES_SINGLE_QUERY_SESSION", "HERMES_YOLO_MODE",
                 "HERMES_MANAGED_DIR"):
        monkeypatch.delenv(name, raising=False)
    token = approval_context.set_current_session_key(SESSION)
    saved = set(gate._permanent_approved)
    gate._permanent_approved.clear()
    gate.clear_session(SESSION)
    monkeypatch.setattr(gate, "save_permanent_allowlist", lambda *_a, **_k: None)
    yield state
    gate.clear_session(SESSION)
    gate._permanent_approved.clear()
    gate._permanent_approved.update(saved)
    approval_context.reset_current_session_key(token)


def _enable(power, *, reboot=False, shutdown=False, reboot_no_prompt=False, shutdown_no_prompt=False):
    opt_ins, no_approval = set(), set()
    if reboot:
        opt_ins.add("reboot")
        if reboot_no_prompt:
            no_approval.add("reboot")
    if shutdown:
        opt_ins.add("shutdown")
        if shutdown_no_prompt:
            no_approval.add("shutdown")
    power["opt_ins"] = frozenset(opt_ins)
    power["no_approval"] = frozenset(no_approval)


@pytest.mark.parametrize("command,setting", [
    ("reboot", "approvals.allow_reboot"),
    ("poweroff", "approvals.allow_shutdown"),
    ("systemctl reboot", "approvals.allow_reboot"),
    ("shutdown -r -h now", "approvals.allow_reboot"),
])
def test_disabled_default_blocks_at_floor_and_names_the_setting(power, command, setting):
    callback = MagicMock(return_value="once")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    assert setting in result["message"] and "/etc/hermes/config.yaml" in result["message"]
    assert "live human" in result["message"]
    callback.assert_not_called()


def test_floor_hint_names_only_the_matched_category(power):
    result = check_all_command_guards("poweroff", "local")
    assert "approvals.allow_shutdown" in result["message"]
    assert "approvals.allow_reboot" not in result["message"]
    # A non-power hardline rule carries no power-config hint.
    result = check_all_command_guards("mkfs.ext4 /dev/sda", "local")
    assert result["hardline"] is True and "/etc/hermes/config.yaml" not in result["message"]


@pytest.mark.parametrize("guard", [check_all_command_guards, check_dangerous_command])
def test_disabled_default_blocks_through_both_guard_entry_points(power, guard):
    result = guard("halt", "local", approval_callback=MagicMock(return_value="once"))
    assert result["approved"] is False and result["hardline"] is True


@pytest.mark.parametrize("command", ["reboot", "shutdown -r now", "init 6"])
def test_opted_in_reboot_prompts_a_human(power, command):
    _enable(power, reboot=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is True and result["user_approved"] is True
    assert not result.get("power_no_approval")
    callback.assert_called_once()
    # One-shot by construction: no session/always scope is offered.
    assert callback.call_args.kwargs.get("allow_session") is False
    assert callback.call_args.kwargs.get("allow_permanent") is False


@pytest.mark.parametrize("command", WRAPPER_REBOOT_COMMANDS)
def test_opted_in_wrapper_reboot_prompts_a_human(power, command):
    # F1: every spelling the floor peels wrappers from must still meet a live human.
    _enable(power, reboot=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is True and result["user_approved"] is True
    assert not result.get("power_no_approval")
    callback.assert_called_once()


@pytest.mark.parametrize("command", WRAPPER_REBOOT_COMMANDS)
def test_opted_in_wrapper_reboot_denied_by_human_stays_unapproved(power, command):
    _enable(power, reboot=True)
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is False
    assert not result.get("user_approved") and not result.get("power_no_approval")
    callback.assert_called_once()


@pytest.mark.parametrize("command", ["poweroff -r", "halt -r"])
def test_shutdown_no_prompt_never_covers_reboot_flag_forms(power, command):
    # F2: `-r` on halt/poweroff is a REBOOT; a shutdown-only prompt-free level must not run it.
    _enable(power, shutdown=True, shutdown_no_prompt=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    assert not result.get("power_no_approval")
    callback.assert_not_called()


def test_opted_in_shutdown_prompts_but_reboot_stays_floored(power):
    _enable(power, shutdown=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards("poweroff", "local", approval_callback=callback)
    assert result["approved"] is True and result["user_approved"] is True
    callback.assert_called_once()
    callback.reset_mock()
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    callback.assert_not_called()


def test_opted_in_reboot_does_not_unlock_shutdown(power):
    _enable(power, reboot=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards("halt", "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    callback.assert_not_called()
    # Ambiguous commands need both categories at the floor too.
    result = check_all_command_guards("reboot -p", "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    callback.assert_not_called()


@pytest.mark.parametrize("command", ["shutdown -r -h now", "reboot -p", "sync; reboot; poweroff"])
def test_ambiguous_command_prompts_only_when_both_categories_opted_in(power, command):
    _enable(power, reboot=True, shutdown=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is True and result["user_approved"] is True
    callback.assert_called_once()


def test_human_is_asked_every_time_and_always_persists_nothing(power):
    _enable(power, reboot=True)
    callback = MagicMock(return_value="always")  # even an "always" answer is one-shot here
    first = check_all_command_guards("reboot", "local", approval_callback=callback)
    second = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert first["approved"] is True and second["approved"] is True
    assert callback.call_count == 2
    grants = gate._session_approved.get(gate._session_grant_key(SESSION), set())
    assert "system reboot" not in grants
    assert "system reboot" not in gate._permanent_approved
    assert "reboot" not in gate._permanent_approved


@pytest.mark.parametrize("answer", ["deny", "timeout", "sure thing"])
def test_non_consent_answers_fail_closed(power, answer):
    _enable(power, reboot=True)
    callback = MagicMock(return_value=answer)
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False
    assert not result.get("user_approved") and not result.get("power_no_approval")
    callback.assert_called_once()


@pytest.mark.parametrize("guard", [check_all_command_guards, check_dangerous_command])
def test_opted_in_prompts_through_both_guard_entry_points(power, guard):
    _enable(power, shutdown=True)
    callback = MagicMock(return_value="once")
    result = guard("halt", "local", approval_callback=callback)
    assert result["approved"] is True and result["user_approved"] is True
    callback.assert_called_once()


# --- Bypass resistance: nothing automatic may approve an opted-in power command ------------------------------------


def test_yolo_still_prompts_an_opted_in_command(power, monkeypatch):
    _enable(power, reboot=True)
    monkeypatch.setattr(gate, "_YOLO_MODE_FROZEN", True)
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False
    callback.assert_called_once()  # asked, not bypassed


def test_mode_off_still_prompts_an_opted_in_command(power):
    _enable(power, reboot=True)
    power["mode"] = "off"
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False
    callback.assert_called_once()


def test_yolo_and_mode_off_cannot_lift_the_disabled_default(power, monkeypatch):
    callback = MagicMock(return_value="once")
    monkeypatch.setattr(gate, "_YOLO_MODE_FROZEN", True)
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    power["mode"] = "off"
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    callback.assert_not_called()


def test_smart_mode_and_guardian_never_decide_a_power_command(power, monkeypatch):
    _enable(power, reboot=True)
    power["mode"] = "smart"
    guardian = MagicMock(return_value="approve")
    monkeypatch.setattr(approval_smart, "_smart_approve", guardian)
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False and not result.get("smart_approved")
    guardian.assert_not_called()
    callback.assert_called_once()
    assert callback.call_args.kwargs.get("allow_session") is False


def test_permanent_allowlist_does_not_approve_a_power_command(power):
    _enable(power, reboot=True)
    gate._permanent_approved.update({"reboot", "system reboot"})
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False
    callback.assert_called_once()


def test_session_grant_does_not_approve_a_power_command(power):
    _enable(power, reboot=True)
    gate._session_approved.setdefault(
        gate._session_grant_key(SESSION), set()).add("system reboot")
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False
    callback.assert_called_once()


def test_prepared_batch_guard_never_vouches_for_a_power_command(power, monkeypatch):
    from agent import terminal_approval_batch
    _enable(power, reboot=True)
    prepared = MagicMock(return_value={"approved": True, "message": None})
    monkeypatch.setattr(terminal_approval_batch, "consume_prepared_guard", prepared)
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False
    prepared.assert_not_called()  # the power gate runs before the prepared guard is consulted
    callback.assert_called_once()


def test_settings_write_guard_blocks_before_any_prompt(power):
    _enable(power, reboot=True, shutdown=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards(
        "hermes config set approvals.allow_shutdown false", "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    callback.assert_not_called()


def test_opt_ins_shrinking_between_floor_and_gate_fails_closed(power, monkeypatch):
    # TOCTOU: floor read both categories opted in; the gate's re-read lost shutdown.
    reads = {"n": 0}

    def flaky():
        reads["n"] += 1
        return frozenset({"reboot", "shutdown"}) if reads["n"] == 1 else frozenset({"reboot"})

    monkeypatch.setattr(approval_context, "_get_hardline_opt_ins", flaky)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards("reboot -p", "local", approval_callback=callback)
    assert result["approved"] is False and result["hardline"] is True
    callback.assert_not_called()


# --- The prompt-free second level ------------------------------------------------------------------------------------


def test_allow_plus_without_approval_runs_prompt_free_in_cli(power):
    _enable(power, reboot=True, reboot_no_prompt=True)
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards("sync; reboot", "local", approval_callback=callback)
    assert result["approved"] is True and result["power_no_approval"] is True
    assert not result.get("user_approved")
    callback.assert_not_called()


@pytest.mark.parametrize("command", WRAPPER_REBOOT_COMMANDS)
def test_wrapper_reboot_prompt_free_runs_without_prompt(power, command):
    # The wrapper the floor peels must also reach the prompt-free level when BOTH keys are on (F1).
    _enable(power, reboot=True, reboot_no_prompt=True)
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is True and result["power_no_approval"] is True
    callback.assert_not_called()


def test_without_approval_alone_never_lifts_the_floor(power):
    power["no_approval"] = frozenset({"reboot", "shutdown"})  # no allow_* behind it
    result = check_all_command_guards("reboot", "local", approval_callback=MagicMock(return_value="once"))
    assert result["approved"] is False and result["hardline"] is True


def test_prompt_free_needs_the_level_for_every_touched_category(power):
    # reboot fully prompt-free, shutdown only allowed-with-prompt: the ambiguous
    # command must still prompt a human.
    _enable(power, reboot=True, shutdown=True, reboot_no_prompt=True)
    callback = MagicMock(return_value="once")
    result = check_all_command_guards("shutdown -r -h now", "local", approval_callback=callback)
    assert result["approved"] is True and result["user_approved"] is True
    assert not result.get("power_no_approval")
    callback.assert_called_once()


@pytest.mark.parametrize("command", ["shutdown -r -h now", "poweroff -r", "halt -r"])
def test_prompt_free_both_levels_covers_ambiguous_command(power, command):
    _enable(power, reboot=True, shutdown=True, reboot_no_prompt=True, shutdown_no_prompt=True)
    callback = MagicMock(return_value="deny")
    result = check_all_command_guards(command, "local", approval_callback=callback)
    assert result["approved"] is True and result["power_no_approval"] is True
    callback.assert_not_called()


# --- Nobody present: cron / -q / unattended / headless always deny ---------------------------------------------------


def test_cron_denies_even_with_both_levels_and_cron_approve(power, monkeypatch):
    _enable(power, reboot=True, reboot_no_prompt=True)
    monkeypatch.setattr(approval_context, "_get_cron_approval_mode", lambda: "approve")
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    callback = MagicMock(return_value="once")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False and "cron" in result["message"]
    assert not result.get("power_no_approval") and not result.get("user_approved")
    callback.assert_not_called()
    # Control: cron approve-mode is real for ordinary dangerous commands — the
    # refusal above is the power gate, not a broken cron mode.
    assert check_all_command_guards("rm -rf build/", "local")["approved"] is True


def test_single_query_denies_even_with_both_levels(power, monkeypatch):
    _enable(power, reboot=True, reboot_no_prompt=True)
    monkeypatch.setattr(approval_context, "_get_single_query_approval_mode", lambda: "approve")
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")  # -q keeps HERMES_INTERACTIVE=1
    callback = MagicMock(return_value="once")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False and "single-query" in result["message"]
    callback.assert_not_called()


def test_unattended_platform_denies_even_with_both_levels(power, monkeypatch):
    _enable(power, reboot=True, reboot_no_prompt=True)
    monkeypatch.setattr(approval_context, "_get_unattended_approval_mode", lambda: "approve")
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "webhook")
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    callback = MagicMock(return_value="once")
    result = check_all_command_guards("reboot", "local", approval_callback=callback)
    assert result["approved"] is False and "unattended platform" in result["message"]
    callback.assert_not_called()


def test_headless_denies_even_with_both_levels(power, monkeypatch):
    _enable(power, reboot=True, reboot_no_prompt=True)
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    result = check_all_command_guards("reboot", "local")
    assert result["approved"] is False and "live human" in result["message"]
    assert not result.get("power_no_approval")


def test_bare_exec_ask_without_a_notifier_is_not_a_person(power, monkeypatch):
    _enable(power, reboot=True, reboot_no_prompt=True)
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    result = check_all_command_guards("reboot", "local")
    assert result["approved"] is False
    assert result.get("status") != "pending_approval"  # never parked for a later /approve
    assert "no interactive prompt surface" in result["message"]


@pytest.mark.parametrize("answer", ["once", "deny"])
def test_gateway_ask_with_notifier_is_one_shot(power, monkeypatch, answer):
    _enable(power, reboot=True)
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    cards = []

    def notify(data):
        cards.append(data)
        gate.resolve_gateway_approval(SESSION, answer)

    gate.register_gateway_notify(SESSION, notify)
    try:
        result = check_all_command_guards("reboot", "local")
    finally:
        gate.unregister_gateway_notify(SESSION)
    assert result["approved"] is (answer == "once")
    assert len(cards) == 1
    assert cards[0]["pattern_keys"] == ["system reboot"]
    assert cards[0]["allow_session"] is False and cards[0]["allow_permanent"] is False


# --- Preconfirmed path: the unconditional floor, never the opt-in-aware one --------------------

def test_preconfirmed_still_floors_the_disabled_default(power):
    result = check_preconfirmed_command_guards("reboot", "local")
    assert result["approved"] is False and result["hardline"] is True


@pytest.mark.parametrize("command", ["reboot", "nice reboot", "shutdown -r now", "poweroff", "poweroff -r"])
def test_preconfirmed_lane_blocks_power_even_when_opted_in(power, command):
    # F4: this lane has no human gate behind it, so it gets the unconditional floor even with
    # both categories (and both no-prompt levels) enabled.
    _enable(power, reboot=True, shutdown=True, reboot_no_prompt=True, shutdown_no_prompt=True)
    result = check_preconfirmed_command_guards(command, "local")
    assert result["approved"] is False and result["hardline"] is True
    assert not result.get("power_no_approval")


# --- `hermes approvals test` evaluator parity ------------------------------------------------------------------------


def test_evaluator_reports_the_same_boundaries(power):
    denied = approvals_test.evaluate_command("reboot")
    assert denied["verdict"] == "hardline-deny"
    assert "approvals.allow_reboot" in denied["detail"]
    assert "/etc/hermes/config.yaml" in denied["detail"]

    _enable(power, reboot=True)
    assert approvals_test.evaluate_command("reboot")["verdict"] == "ask-approval"
    # Wrapper-peeled spellings get the same verdict the runtime gate gives (F1 parity).
    assert approvals_test.evaluate_command("nice reboot")["verdict"] == "ask-approval"
    assert approvals_test.evaluate_command("poweroff -r")["verdict"] == "hardline-deny"
    assert approvals_test.evaluate_command("halt")["verdict"] == "hardline-deny"
    assert approvals_test.evaluate_command("reboot -p")["verdict"] == "hardline-deny"

    _enable(power, reboot=True, reboot_no_prompt=True)
    allowed = approvals_test.evaluate_command("reboot")
    assert allowed["verdict"] == "allow"
    assert "reboot_without_approval" in allowed["detail"]
    assert approvals_test.evaluate_command("halt")["verdict"] == "hardline-deny"
    assert approvals_test.evaluate_command("echo hi")["verdict"] == "allow"



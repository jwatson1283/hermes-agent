"""Tests for the memory/skill write-approval gate (approval/write_approval.py)
and the shared slash-command handlers (hermes_cli/write_approval_commands.py).

Covers the boolean write_approval gate (off by default = write freely; on =
require approval) for both subsystems, the foreground-vs-background staging
split, pending store CRUD, and the list/approve/reject/diff/approval
subcommand dispatch.
"""

import json
import os
import tempfile
import shutil

import pytest

@pytest.fixture
def hermes_home(monkeypatch):
    d = tempfile.mkdtemp(prefix="hermes_wa_test_")
    home = os.path.join(d, ".hermes")
    os.makedirs(home)
    monkeypatch.setenv("HERMES_HOME", home)
    yield home
    shutil.rmtree(d, ignore_errors=True)

def _set_approval(subsystem, enabled):
    import hermes_cli.config as cfg
    c = cfg.load_config()
    c.setdefault(subsystem, {})["write_approval"] = enabled
    cfg.save_config(c)

# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------

def test_list_pending_skips_non_dict_record(hermes_home):
    """A parseable-but-non-object pending file must be skipped, not crash the sort."""
    from approval import write_approval as wa
    wa.stage_write("memory", {"action": "add", "target": "user", "content": "ok"},
                   summary="ok", origin="foreground")
    pending_dir = wa._pending_path("memory", "").parent
    (pending_dir / "bad.json").write_text('"not a record"', encoding="utf-8")
    records = wa.list_pending("memory")
    assert len(records) == 1 and records[0]["payload"]["content"] == "ok"
    assert wa.get_pending("memory", "bad") is None

def test_normalize_enabled_coerces_values():
    from approval import write_approval as wa
    # Real bools pass through.
    assert wa._normalize_enabled(True) is True
    assert wa._normalize_enabled(False) is False
    # Truthy strings → True (incl. legacy 'approve').
    assert wa._normalize_enabled("on") is True
    assert wa._normalize_enabled("approve") is True
    assert wa._normalize_enabled("true") is True
    # Everything else → False (gate off is the safe default).
    assert wa._normalize_enabled("off") is False
    assert wa._normalize_enabled("garbage") is False
    assert wa._normalize_enabled(None) is False

# ---------------------------------------------------------------------------
# Memory gate
# ---------------------------------------------------------------------------

def test_memory_gate_off_allows_write(hermes_home):
    # Default (gate off) → write straight through, no staging.
    from tools.memory_tool import memory_tool, MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "user", "save me", store=store))
    assert r["success"] is True
    assert r["entry_count"] == 1
    assert wa.pending_count("memory") == 0

def test_cli_memory_approve_without_live_agent_uses_fresh_store(hermes_home, capsys):
    """#46783: ``/memory approve`` from a context with no live agent (e.g. the
    Desktop GUI) passed ``memory_store=None`` into the shared handler, which
    returned "memory store unavailable" and applied nothing. The CLI handler must
    fall back to a freshly loaded on-disk store, like the gateway path does."""
    import json
    from tools.memory_tool import memory_tool, MemoryStore
    from approval import write_approval as wa
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    _set_approval("memory", True)
    staging = MemoryStore(); staging.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "remember the launch date", store=staging))
    assert r.get("pending_id"), r
    assert wa.pending_count("memory") == 1

    # Bare CLI handler with no live agent → store resolves to None pre-fix.
    handler = CLICommandsMixin.__new__(CLICommandsMixin)
    handler.agent = None
    handler._handle_memory_command("/memory approve all")

    out = capsys.readouterr().out
    assert "memory store unavailable" not in out, out
    assert "Approved 1" in out, out
    assert wa.pending_count("memory") == 0
    # The approved write landed in a freshly loaded on-disk store (MEMORY.md).
    reloaded = MemoryStore(); reloaded.load_from_disk()
    assert any("remember the launch date" in e for e in reloaded.memory_entries)

def test_load_on_disk_store_honors_configured_limits_and_permissions(hermes_home, monkeypatch):
    """Fresh approval stores must match the live agent's limits and target gates."""
    from tools.memory_tool import MemoryStore, load_on_disk_store

    # Config override path: helper picks up configured limits and store flags.
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {
            "memory": {
                "memory_char_limit": 999,
                "user_char_limit": 444,
                "memory_enabled": False,
                "user_profile_enabled": True,
            }
        },
    )
    store = load_on_disk_store()
    assert store.memory_char_limit == 999
    assert store.user_char_limit == 444
    assert store.memory_enabled is False
    assert store.user_profile_enabled is True

    # Failure path: config raises → defaults, never blows up.
    def _boom():
        raise RuntimeError("no config")

    monkeypatch.setattr("hermes_cli.config.load_config", _boom)
    fallback = load_on_disk_store()
    defaults = MemoryStore()
    assert fallback.memory_char_limit == defaults.memory_char_limit
    assert fallback.user_char_limit == defaults.user_char_limit
    assert fallback.memory_enabled is True
    assert fallback.user_profile_enabled is True

# ---------------------------------------------------------------------------
# Shared command handler
# ---------------------------------------------------------------------------

def test_handle_approve_all(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    wa.stage_write("memory", {"action": "add", "target": "user", "content": "a"},
                   summary="a", origin="foreground")
    wa.stage_write("memory", {"action": "add", "target": "user", "content": "b"},
                   summary="b", origin="foreground")
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)
    assert "Approved 2" in out
    assert wa.pending_count("memory") == 0
    assert len(store.user_entries) == 2

def test_handle_approve_surfaces_overwritten_entry(hermes_home):
    """#117952: on the /memory approve surface a partial-entry replace must show the
    approver the FULL entry it overwrote — the store's replaced_entries field used to be
    dropped by _apply_one, so the incident path stayed silent."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    entry = "RULE A: gate merges. RULE B: ci per HEAD. RULE C: never squash."
    store.add("memory", entry)
    wa.stage_write("memory", {"action": "batch", "target": "memory", "operations": [
        {"action": "replace", "old_text": "RULE B: ci per HEAD.", "content": "RULE B: CI is per-head.",
         "matched_entry": entry}]},
        summary="batch", origin="background_review")
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)
    assert "Approved 1" in out and entry in out
    assert store.memory_entries == ["RULE B: CI is per-head."]


def test_handle_approve_lists_a_patch_as_the_entry_before_the_edit(hermes_home):
    """An approved patch keeps the rest of its entry; the approve output called it an
    overwrite and told the user to re-add text they had deliberately changed."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    entry = "RULE A: gate merges. RULE B: ci per HEAD. RULE C: never squash."
    store.add("memory", entry)
    wa.stage_write("memory", {"action": "batch", "target": "memory", "operations": [
        {"action": "patch", "old_text": "ci per HEAD", "content": "CI is per-head", "matched_entry": entry}]},
        summary="batch", origin="background_review")
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)
    assert "Patched entry (as it was before the edit):" in out and entry in out
    assert "Overwrote" not in out
    assert store.memory_entries == ["RULE A: gate merges. RULE B: CI is per-head. RULE C: never squash."]


_KEPT = "Repo lives in ~/src/app; tests via make test"
_REVIEWED = "Staging DB: pg-staging-2 (old cluster, retiring)"


def _review_stages_remove(shape):
    """Seed memory, then stage a remove the way the unattended background review does."""
    from tools.memory_tool import MemoryStore, memory_tool
    from tools.skill_provenance import (reset_current_write_origin, reset_review_attended,
                                        set_current_write_origin, set_review_attended)
    store = MemoryStore(); store.load_from_disk()
    for entry in (_KEPT, _REVIEWED):
        assert store.add("memory", entry)["success"]
    op = {"action": "remove", "old_text": "Staging DB"}
    kwargs = op if shape == "single" else {"operations": [op, {"action": "add", "content": "Deploys via make ship"}]}
    origin, attended = set_current_write_origin("background_review"), set_review_attended(False)
    try:
        staged = json.loads(memory_tool(target="memory", store=store, **kwargs))
    finally:
        reset_review_attended(attended)
        reset_current_write_origin(origin)
    assert staged["staged"] is True, staged
    return store, staged["pending_id"]


@pytest.mark.parametrize("shape", ["single", "batch"])
def test_approve_refuses_staged_remove_whose_entry_changed(hermes_home, shape):
    """Approval re-ran the staged old_text search against the file as it is THEN, so it
    deleted the newer entry the live agent had written in place, which the approver never saw."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store, memory_tool
    from approval import write_approval as wa
    store, pid = _review_stages_remove(shape)
    newer = "Staging DB: pg-staging-3 (migrated 2026-09-20, creds in vault 'stg')"
    assert json.loads(memory_tool(action="patch", old_text=_REVIEWED, content=newer, store=store))["success"]

    out = handle_pending_subcommand(wa.MEMORY, ["approve", pid], memory_store=load_on_disk_store())

    assert load_on_disk_store().memory_entries == [_KEPT, newer], out
    assert "changed since it was staged" in out
    assert wa.get_pending(wa.MEMORY, pid) is not None
    # The pending list shows the whole entry the write targets, not just its search string.
    assert _REVIEWED in handle_pending_subcommand(wa.MEMORY, ["pending"])


@pytest.mark.parametrize("shape", ["single", "batch"])
def test_approve_names_the_entry_a_remove_deleted(hermes_home, shape):
    """Approve listed what a replace overwrote but was silent about what a remove deleted."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store
    from approval import write_approval as wa
    _store, pid = _review_stages_remove(shape)
    out = handle_pending_subcommand(wa.MEMORY, ["approve", pid], memory_store=load_on_disk_store())
    assert _REVIEWED not in load_on_disk_store().memory_entries, out
    assert _REVIEWED in out


def test_approve_refuses_unpinned_legacy_remove(hermes_home):
    """A record staged before removes were pinned to their full entry has no verifiable target,
    so approve refuses it (keeping the record) instead of replaying its old_text search."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store
    from approval import write_approval as wa
    _store, pid = _review_stages_remove("single")
    path = wa._pending_path(wa.MEMORY, pid)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["payload"].pop("matched_entry", None)
    path.write_text(json.dumps(record), encoding="utf-8")
    assert "unpinned legacy target" in handle_pending_subcommand(wa.MEMORY, ["pending"])

    out = handle_pending_subcommand(wa.MEMORY, ["approve", pid], memory_store=load_on_disk_store())

    assert "Approved 0" in out and "predates entry pinning" in out, out
    assert _REVIEWED in load_on_disk_store().memory_entries
    assert wa.get_pending(wa.MEMORY, pid) is not None

def test_handle_approval_on(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from approval import write_approval as wa
    captured = {}
    out = handle_pending_subcommand(
        wa.MEMORY, ["approval", "on"],
        set_mode_fn=lambda enabled: captured.update(enabled=enabled),
    )
    assert captured["enabled"] is True
    assert "on" in out

def test_handle_approval_off(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from approval import write_approval as wa
    captured = {}
    out = handle_pending_subcommand(
        wa.SKILLS, ["approval", "off"],
        set_mode_fn=lambda enabled: captured.update(enabled=enabled),
    )
    assert captured["enabled"] is False
    assert "off" in out

# ---------------------------------------------------------------------------
# Inline (interactive CLI) approval path — regression for the bug where the
# per-thread approval callback was never passed to prompt_dangerous_approval,
# so every gated foreground memory write was silently denied.
# ---------------------------------------------------------------------------

@pytest.fixture
def approval_callback_cleanup():
    yield
    from tools.terminal_tool import set_approval_callback
    set_approval_callback(None)

def test_memory_inline_approve_writes(hermes_home, approval_callback_cleanup):
    from tools.memory_tool import memory_tool, MemoryStore
    from tools.terminal_tool import set_approval_callback
    from approval import write_approval as wa
    _set_approval("memory", True)

    calls = []
    def approve_cb(command, description, **kw):
        calls.append((command, description))
        return "once"
    set_approval_callback(approve_cb)

    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "approved fact", store=store))
    assert r["success"] is True
    assert r.get("staged") is None  # real write, not staged
    assert store.memory_entries == ["approved fact"]
    assert wa.pending_count("memory") == 0
    # The registered callback must actually be invoked (not the input() path).
    assert len(calls) == 1
    assert "approved fact" in calls[0][0]

def test_memory_inline_deny_blocks(hermes_home, approval_callback_cleanup):
    from tools.memory_tool import memory_tool, MemoryStore
    from tools.terminal_tool import set_approval_callback
    from approval import write_approval as wa
    _set_approval("memory", True)
    set_approval_callback(lambda command, description, **kw: "deny")

    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "denied fact", store=store))
    assert r["success"] is False
    assert "denied" in r["error"].lower()
    assert store.memory_entries == []
    assert wa.pending_count("memory") == 0  # denied, not staged


@pytest.mark.parametrize("context", ["single_query", "cron", "webhook"])
def test_headless_memory_write_stages_without_inline_prompt(
    hermes_home, approval_callback_cleanup, monkeypatch, context
):
    """`hermes chat -q`, cron and unattended platforms can register the CLI callback but have no human to answer
    it: the write stages at once instead of waiting the approval timeout."""
    from tools.memory_tool import memory_tool, MemoryStore
    from tools.terminal_tool import set_approval_callback
    from approval import write_approval as wa

    _set_approval("memory", True)
    monkeypatch.setenv(*{"single_query": ("HERMES_SINGLE_QUERY_SESSION", "1"), "cron": ("HERMES_CRON_SESSION", "1"),
                         "webhook": ("HERMES_SESSION_PLATFORM", "webhook")}[context])

    calls = []

    def approve_if_prompted(*args, **kwargs):
        calls.append((args, kwargs))
        return "once"

    set_approval_callback(approve_if_prompted)
    store = MemoryStore()
    store.load_from_disk()

    r = json.loads(memory_tool("add", "memory", "headless fact", store=store))

    assert calls == []
    assert r["success"] is True
    assert r["staged"] is True
    assert store.memory_entries == []
    assert wa.pending_count("memory") == 1


def test_memory_invalid_params_rejected_before_staging(hermes_home):
    # Param validation must run BEFORE the gate so a broken write is rejected
    # immediately instead of staged and failing at approve time.
    from tools.memory_tool import memory_tool, MemoryStore
    from approval import write_approval as wa
    _set_approval("memory", True)
    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", None, store=store))
    assert r["success"] is False
    assert wa.pending_count("memory") == 0


# ---------------------------------------------------------------------------
# Staged-write review hint is surface-aware (#98330)
# ---------------------------------------------------------------------------

def _stage_one_memory_write():
    from tools.memory_tool import memory_tool, MemoryStore
    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "surface hint fact", store=store))
    assert r.get("staged") is True, r
    return r


def test_staged_hint_names_the_review_command_on_slash_surfaces(hermes_home):
    from approval import write_approval as wa
    _set_approval("memory", True)
    r = _stage_one_memory_write()
    # No headless markers bound (plain foreground turn) → the slash hint stands.
    assert "/memory pending" in r["message"], r["message"]
    assert wa.pending_count("memory") == 1


def test_staged_hint_names_the_pending_dir_on_headless_surfaces(hermes_home, monkeypatch):
    from approval import write_approval as wa
    _set_approval("memory", True)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    r = _stage_one_memory_write()
    assert "review with /memory pending" not in r["message"], r["message"]
    assert "pending records live in" in r["message"]
    assert str(wa._pending_path(wa.MEMORY, "").parent) in r["message"]
    monkeypatch.delenv("HERMES_CRON_SESSION")

    monkeypatch.setenv("HERMES_KANBAN_TASK", "task-7")
    r = _stage_one_memory_write()
    assert "review with /memory pending" not in r["message"], r["message"]
    monkeypatch.delenv("HERMES_KANBAN_TASK")

    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "api_server")
    r = _stage_one_memory_write()
    assert "review with /memory pending" not in r["message"], r["message"]
    assert "pending records live in" in r["message"]
    monkeypatch.delenv("HERMES_SESSION_PLATFORM")
    assert wa.pending_count("memory") == 3


def test_staged_hint_keeps_command_for_chat_gateway_platform(hermes_home, monkeypatch):
    _set_approval("memory", True)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    r = _stage_one_memory_write()
    assert "/memory pending" in r["message"], r["message"]


# ---------------------------------------------------------------------------
# Approval policy resolves at the decision boundary (#151655, T1-T9)
#
# The gate must enforce policy(now) from the persisted config, not the
# limits/flags frozen into a caller-supplied agent store at construction.
# Pre-fix: raise -> false reject, lower/disable -> silent fail-open,
# degraded config -> silent 2200/1375 defaults.
# ---------------------------------------------------------------------------

def _write_config_file(hermes_home, text):
    with open(os.path.join(hermes_home, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(text)


def _stage_add(target, content):
    from approval import write_approval as wa
    wa.stage_write("memory", {"action": "add", "target": target, "content": content},
                   summary="regression", origin="foreground")


def _on_disk_entries(target):
    from tools.memory_tool import MemoryStore
    store = MemoryStore(10 ** 9, 10 ** 9)
    store.load_from_disk()
    return store.memory_entries if target == "memory" else store.user_entries


def _cli_handler_with_stale_store(stale_store):
    from types import SimpleNamespace

    from hermes_cli.cli_commands_mixin import CLICommandsMixin
    handler = CLICommandsMixin.__new__(CLICommandsMixin)
    handler.agent = SimpleNamespace(_memory_store=stale_store)
    handler._save_write_approval = lambda enabled: None
    return handler


def test_cli_approve_ignores_stale_live_store_raise(hermes_home, capsys):
    """T1: config raised to 2500; a stale store still capped at 1375 must not veto."""
    from tools.memory_tool import MemoryStore

    _write_config_file(hermes_home, "memory:\n  user_char_limit: 2500\n  memory_char_limit: 4000\n")
    _stage_add("user", "r" * 1800)
    handler = _cli_handler_with_stale_store(MemoryStore(2200, 1375))
    handler._handle_memory_command("/memory approve all")
    out = capsys.readouterr().out
    assert "Approved 1" in out, out
    assert sum(len(e) for e in _on_disk_entries("user")) == 1800


def test_cli_approve_ignores_stale_live_store_lower(hermes_home, capsys):
    """T2: config lowered to 800; a stale store still allowing 2500 must not fail open."""
    from approval import write_approval as wa
    from tools.memory_tool import MemoryStore

    _write_config_file(hermes_home, "memory:\n  user_char_limit: 800\n")
    _stage_add("user", "l" * 1200)
    handler = _cli_handler_with_stale_store(MemoryStore(2200, 2500))
    handler._handle_memory_command("/memory approve all")
    out = capsys.readouterr().out
    assert "Approved 0" in out, out
    assert "0/800" in out, out
    assert _on_disk_entries("user") == []
    assert wa.pending_count("memory") == 1


def test_default_approve_honors_disabled_flag(hermes_home):
    """T3: memory_enabled:false in config rejects even though the staged add is small."""
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand

    _write_config_file(hermes_home, "memory:\n  memory_enabled: false\n")
    _stage_add("memory", "d" * 306)
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"])
    assert "Approved 0" in out, out
    assert "disabled" in out, out
    assert _on_disk_entries("memory") == []


def test_tui_dispatch_approve_uses_config_cap(hermes_home, monkeypatch):
    """T4: the TUI fallback dispatch must not resurrect the session agent's stale store."""
    from types import SimpleNamespace

    from tools.memory_tool import MemoryStore
    import tui_gateway.methods_tools as methods_tools

    # `_ok` lives in tui_gateway.server and is only bound when the server imports
    # this module; provide the same envelope here so _exec_out can render.
    monkeypatch.setattr(methods_tools, "_ok", lambda rid, result: {"jsonrpc": "2.0", "id": rid, "result": result}, raising=False)

    _write_config_file(hermes_home, "memory:\n  user_char_limit: 2500\n")
    _stage_add("user", "t" * 1800)
    session = {"agent": SimpleNamespace(_memory_store=MemoryStore(2200, 1375))}
    result = methods_tools._cmd_memory("r1", {}, session, "memory", "approve all")
    assert "Approved 1" in str(result), result
    assert sum(len(e) for e in _on_disk_entries("user")) == 1800


def test_gateway_approve_path_uses_config_cap(hermes_home):
    """T5 (guard): the gateway handler never had a live store; its verdict is unchanged."""
    import asyncio
    from types import SimpleNamespace

    from gateway.slash_commands import GatewaySlashCommandsMixin

    _write_config_file(hermes_home, "memory:\n  user_char_limit: 2500\n")
    _stage_add("user", "g" * 1800)
    handler = GatewaySlashCommandsMixin.__new__(GatewaySlashCommandsMixin)
    handler._write_approval_setter = lambda subsystem, event: (lambda enabled: None)
    event = SimpleNamespace(get_command_args=lambda: "approve all")
    out = asyncio.run(handler._handle_memory_command(event))
    assert "Approved 1" in out, out
    assert sum(len(e) for e in _on_disk_entries("user")) == 1800


def test_load_on_disk_store_strict_raises_on_failed_read(hermes_home):
    """T6: strict mode refuses to guess a cap when the config read degraded."""
    from tools.memory_tool import MemoryConfigUnavailable, load_on_disk_store

    _write_config_file(hermes_home, "memory:\n  user_char_limit: [unclosed\n")
    with pytest.raises(MemoryConfigUnavailable):
        load_on_disk_store(strict=True)


def test_load_on_disk_store_non_strict_still_falls_back(hermes_home):
    """T7 (guard): non-strict loading keeps the historical defaults fallback."""
    from tools.memory_tool import load_on_disk_store

    _write_config_file(hermes_home, "memory:\n  user_char_limit: [unclosed\n")
    store = load_on_disk_store()
    assert store.memory_char_limit == 2200
    assert store.user_char_limit == 1375


def test_approve_with_unreadable_config_applies_nothing(hermes_home):
    """T8: a degraded config stops the approval; nothing lands, the record survives."""
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand

    _write_config_file(hermes_home, "memory:\n  user_char_limit: [unclosed\n")
    _stage_add("user", "x" * 100)
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"])
    assert out.startswith("Cannot approve memory writes:"), out
    assert "No writes were applied." in out, out
    assert _on_disk_entries("user") == []
    assert wa.pending_count("memory") == 1


def test_live_store_refreshes_after_approval(hermes_home):
    """T9 (guard): approving through a fresh store must not lose the live agent's next write."""
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore

    _write_config_file(hermes_home, "memory:\n  user_char_limit: 2500\n")
    _stage_add("user", "approved through the default path")
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"])
    assert "Approved 1" in out, out

    live = MemoryStore(2200, 1375)
    live.load_from_disk()
    assert live.add("user", "agent wrote this after approval")["success"]
    entries = _on_disk_entries("user")
    assert any("approved through the default path" in e for e in entries), entries
    assert any("agent wrote this after approval" in e for e in entries), entries


def test_explicit_memory_store_remains_the_override(hermes_home):
    """An explicitly passed store still governs (test/DI override), over the config cap."""
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore

    _write_config_file(hermes_home, "memory:\n  user_char_limit: 2500\n")
    _stage_add("user", "e" * 1200)
    explicit = MemoryStore(2200, 800)
    explicit.load_from_disk()
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=explicit)
    assert "Approved 0" in out, out
    assert "0/800" in out, out
    assert _on_disk_entries("user") == []


def test_default_approve_uses_default_caps_without_config(hermes_home):
    """No config override: the default path enforces the 2200/1375 defaults."""
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand

    _stage_add("user", "d" * 1800)
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"])
    assert "Approved 0" in out, out
    assert "1,375" in out, out
    assert _on_disk_entries("user") == []


def test_skills_approve_skips_memory_policy_resolution(hermes_home):
    """Strict config resolution is memory-only; a degraded config must not block skills."""
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand

    _write_config_file(hermes_home, "memory:\n  user_char_limit: [unclosed\n")
    out = handle_pending_subcommand(wa.SKILLS, ["approve", "all"])
    assert "No pending skills writes." in out, out

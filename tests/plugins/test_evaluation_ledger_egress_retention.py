"""AC-12 (egress) and AC-13 (retention / no auto-deletion) for the evaluation-ledger entry.

The catalog pins https://github.com/1anter/hermes-research-plugins@48befeaf71f0bfed7916553d1a511c81a37a9c4b,
subdir plugins/evaluation-ledger. That source is not vendored in this repo and the suite must run
offline, so these tests load a byte-pinned snapshot of exactly that commit
(tests/plugins/fixtures/evaluation_ledger_pinned/PROVENANCE.md) through the plugin's real
register()/tool/hook API.

AC-12: with every network primitive patched to fail, all three tools and all three hooks still
run and write the ledger. A static guard fails if the plugin's Python ever gains a network import
or call, so "nothing leaves the machine" is a property of the code, not an accident of this test.

AC-13: the ledger is append-only. The plugin contains no delete/purge statement and no file
removal, and a disable/re-enable cycle (fresh registrations, reads only) leaves every stored
event and artifact row identical — no compaction, no rehash, no truncation.

Edge coverage: report metadata (missing usage counts, per-route fields, semantics/coverage
strings), the 100-session cap, immutable artifact conflicts, unknown artifacts, structural
exact-JSON checks, idempotent duplicate appends, and the 1,000,000-character TEXT cap.
Three strict xfails record upstream plugin gaps D1/D2/D3; no fix is vendored and no pin moves.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

# The pinned snapshot is a test fixture and must stay source-only: never write
# __pycache__ bytecode next to it. test_fixture_is_the_complete_pinned_subdir_with_no_extras
# enforces this; the flag is set before the ledger fixture imports the package.
sys.dont_write_bytecode = True

FIXTURE = Path(__file__).parent / "fixtures" / "evaluation_ledger_pinned"
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_snapshot():
    """Import the pinned snapshot as a package so its relative `.common` import resolves."""
    spec = importlib.util.spec_from_file_location(
        "evaluation_ledger_pinned",
        FIXTURE / "__init__.py",
        submodule_search_locations=[str(FIXTURE)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["evaluation_ledger_pinned"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def ledger() -> Any:
    return _load_snapshot()


@pytest.fixture
def plugin_data(tmp_path, monkeypatch):
    """Point the plugin's data dir at a throwaway directory instead of the real profile home."""
    import plugins.plugin_storage as storage

    data = tmp_path / "plugin-data" / "evaluation-ledger"
    data.mkdir(parents=True)
    monkeypatch.setattr(storage, "plugin_data_dir", lambda name: data)
    return data


class FakeCtx:
    """The slice of the plugin host API the plugin registers against."""

    def __init__(self, observe_usage: bool = False):
        self.config = {"observe_usage": observe_usage}
        self.tools: dict[str, object] = {}
        self.hooks: dict[str, list] = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_tool(self, **kwargs):
        self.tools[kwargs["name"]] = kwargs["handler"]

    def register_hook(self, kind, callback):
        self.hooks.setdefault(kind, []).append(callback)


def _registered(ledger, plugin_data, observe_usage: bool = False) -> FakeCtx:
    ctx = FakeCtx(observe_usage)
    ledger.register(ctx)
    return ctx


def _call(ctx: FakeCtx, name: str, args: dict) -> dict:
    """Tools are schema-wrapped and return canonical JSON strings."""
    return json.loads(ctx.tools[name](args))


def _snapshot(data_dir: Path) -> dict:
    """A read-only, canonical view of every row in the ledger."""
    db = data_dir / "ledger.sqlite"
    assert db.exists(), "plugin should create its ledger on first write"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {
            table: con.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in ("events", "artifacts")
        }
    finally:
        con.close()


# A plausible request/tool call per hook kind, enough to exercise every callback.
HOOK_CASES = [
    ("post_api_request", {
        "session_id": "s1", "api_request_id": "req-1", "model": "gpt-test", "provider": "openai",
        "status_code": 200, "usage": {"input_tokens": 10, "output_tokens": 5},
    }),
    ("api_request_error", {
        "session_id": "s1", "api_request_id": "req-2", "status_code": 429, "reason": "rate_limit",
    }),
    ("post_tool_call", {
        "session_id": "s1", "tool_call_id": "tc-1", "tool_name": "evaluation_report", "status": "ok",
    }),
]


def _emit_hooks(ctx: FakeCtx) -> None:
    for kind, kwargs in HOOK_CASES:
        for callback in ctx.hooks[kind]:
            callback(kind, **kwargs)


def _write_artifacts(ctx: FakeCtx) -> None:
    for artifact_id, content in (("a1", "alpha"), ("a2", "beta")):
        result = _call(ctx, "evaluation_artifact", {"run_id": "run-1", "artifact_id": artifact_id, "content": content})
        assert result["ok"] is True and result["data"]["inserted"] is True


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture
def network_attempts(monkeypatch):
    """Any socket/DNS/HTTP attempt is recorded and fails the test."""
    import socket
    import urllib.request

    attempts = []

    def block(*args, **kwargs):
        attempts.append((args, kwargs))
        raise NetworkBlocked("network access attempted by the plugin")

    monkeypatch.setattr(socket, "socket", block)
    monkeypatch.setattr(socket, "create_connection", block)
    monkeypatch.setattr(socket, "getaddrinfo", block)
    monkeypatch.setattr(urllib.request, "urlopen", block)
    return attempts


NETWORK_PATTERNS = (
    r"^\s*(?:import|from)\s+(?:socket|ssl|smtplib|ftplib|telnetlib|http|urllib|urllib2|httpx|requests|aiohttp|http\.client)\b",
    r"\b(?:urlopen|urlretrieve|requests\.|httpx\.|aiohttp\.|socket\.|create_connection|getaddrinfo|HTTPConnection|HTTPSConnection)\b",
)

# The plugin is append-only: no DML other than INSERT, no file removal.
PURGE_PATTERNS = (
    r"(?i)^\s*(?:delete\s+from|drop\s+table|update\s+\w+\s+set|os\.remove|os\.unlink|shutil\.(?:rmtree|remove))\b",
)


def _python_sources() -> list[Path]:
    return sorted(FIXTURE.glob("*.py"))


def test_plugin_sources_contain_no_network_import_or_call(ledger):
    offenders = []
    for path in _python_sources():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if any(re.search(pattern, line) for pattern in NETWORK_PATTERNS):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == [], "evaluation-ledger must not import or call any network primitive"


def test_plugin_sources_contain_no_delete_or_purge_statement(ledger):
    offenders = []
    for path in _python_sources():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(PURGE_PATTERNS[0], line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == [], "evaluation-ledger must be append-only: no delete/update/drop/file removal"


def test_egress_is_none_when_every_tool_and_hook_runs(ledger, plugin_data, network_attempts):
    ctx = _registered(ledger, plugin_data, observe_usage=True)
    assert set(ctx.tools) == {"evaluation_artifact", "evaluation_check", "evaluation_report"}
    assert set(ctx.hooks) == {"post_api_request", "api_request_error", "post_tool_call"}

    _write_artifacts(ctx)
    _emit_hooks(ctx)
    report = _call(ctx, "evaluation_report", {"session_ids": ["s1"]})

    assert report["ok"] is True
    data = report["data"]
    assert {"post_api_request", "api_request_error", "post_tool_call"} <= {e["kind"] for e in data["events"]}
    assert data["usage_by_route"], "usage should be attributed to the reporting route"
    assert network_attempts == [], f"plugin attempted network access: {network_attempts!r}"


def test_retention_no_auto_deletion_survives_disable_and_reenable(ledger, plugin_data):
    _registered(ledger, plugin_data, observe_usage=False)
    on = _registered(ledger, plugin_data, observe_usage=True)
    _write_artifacts(on)
    _emit_hooks(on)

    report = _call(on, "evaluation_report", {"session_ids": ["s1"]})
    events = report["data"]["events"]
    # One event per hook kind for this session; no artifact noise leaks into it.
    assert len(events) == len(HOOK_CASES)
    assert {e["kind"] for e in events} == {kind for kind, _ in HOOK_CASES}
    assert all({"kind", "session_id"} <= set(e) for e in events)
    # Each event carries the correlation field its hook kind observed (no raw prompt/args/errors).
    assert any("api_request_id" in e for e in events if e["kind"] == "post_api_request")
    assert any("api_request_id" in e for e in events if e["kind"] == "api_request_error")
    assert any("tool_call_id" in e for e in events if e["kind"] == "post_tool_call")
    # usage totals aggregate only post_api_request events; api_request_error is reported but not summed
    assert sum(group["calls"] for group in report["data"]["usage_by_route"].values()) == 1

    check = _call(on, "evaluation_check", {
        "run_id": "run-1", "artifact_id": "a1", "expected_sha256": hashlib.sha256(b"alpha").hexdigest(),
    })
    assert check["data"]["passed"] is True

    before = _snapshot(plugin_data)

    # Simulate disable then re-enable: fresh registrations, reads only.
    _registered(ledger, plugin_data, observe_usage=False)
    _registered(ledger, plugin_data, observe_usage=True)
    report = _call(on, "evaluation_report", {"session_ids": ["s1"]})
    assert report["data"]["events"] == events  # nothing purged, reordered or rewritten

    # Re-read both artifacts: same hashes, no compaction or rehash.
    for artifact_id, content in (("a1", "alpha"), ("a2", "beta")):
        check = _call(on, "evaluation_check", {
            "run_id": "run-1", "artifact_id": artifact_id,
            "expected_sha256": hashlib.sha256(content.encode()).hexdigest(),
        })
        assert check["data"]["passed"] is True

    after = _snapshot(plugin_data)
    # The only difference is the two check events the loop appended; no row may disappear.
    assert len(after["events"]) == len(before["events"]) + 2
    assert after["artifacts"] == before["artifacts"]
    assert all(row in after["events"] for row in before["events"])


def test_toggling_observe_usage_does_not_purge_or_write(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    _write_artifacts(on)
    _emit_hooks(on)
    before = _snapshot(plugin_data)

    off = _registered(ledger, plugin_data, observe_usage=False)
    _registered(ledger, plugin_data, observe_usage=True)
    _emit_hooks(off)  # disabled registration must not record anything

    assert _snapshot(plugin_data) == before


# --- edge coverage: report metadata, caps, immutability, idempotency ----------


def _api_request(
    ctx: FakeCtx,
    request_id: str,
    usage: dict[str, int],
    *,
    provider: str = "openai",
    model: str = "gpt-test",
) -> None:
    for callback in ctx.hooks["post_api_request"]:
        callback(
            "post_api_request",
            session_id="s1",
            api_request_id=request_id,
            model=model,
            provider=provider,
            status_code=200,
            usage=usage,
        )


def _api_request_error(ctx: FakeCtx, request_id: str, status_code: int = 429) -> None:
    for callback in ctx.hooks["api_request_error"]:
        callback(
            "api_request_error",
            session_id="s1",
            api_request_id=request_id,
            status_code=status_code,
            reason="rate_limit",
        )


def test_report_exposes_usage_metadata_route_fields_and_coverage_strings(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    _api_request(on, "req-1", {"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 7})
    _api_request(on, "req-2", {})  # no usage: counts as missing usage, not zero
    _api_request(
        on, "req-3", {"input_tokens": 1, "output_tokens": 2},
        provider="anthropic", model="claude-x",
    )
    _api_request_error(on, "req-4")  # errors are reported, never summed

    data = _call(on, "evaluation_report", {"session_ids": ["s1"]})["data"]

    openai_route = data["usage_by_route"]["openai/gpt-test"]
    assert openai_route["calls"] == 2
    assert openai_route["missing_usage_calls"] == 1
    assert openai_route["fields"] == {
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_read_tokens": 7,
    }

    anthropic_route = data["usage_by_route"]["anthropic/claude-x"]
    assert anthropic_route["calls"] == 1
    assert anthropic_route["missing_usage_calls"] == 0
    assert anthropic_route["fields"] == {"input_tokens": 1, "output_tokens": 2}

    assert data["usage_semantics"] == (
        "Reported fields summed separately; do not add cached/reasoning/total fields together. "
        "Unknown usage is not zero."
    )
    assert data["coverage"] == (
        "Observer callbacks are best-effort. Include child session IDs explicitly. "
        "No claim of complete billing."
    )
    assert sum(group["calls"] for group in data["usage_by_route"].values()) == 3
    assert len(data["events"]) == 4


def test_evaluation_report_caps_session_ids_at_100(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    session_ids = [f"session-{index:03d}" for index in range(100)]

    at_cap = _call(on, "evaluation_report", {"session_ids": session_ids})
    assert at_cap["ok"] is True
    assert at_cap["data"]["sessions"] == session_ids

    over_cap = _call(on, "evaluation_report", {"session_ids": session_ids + ["session-100"]})
    assert over_cap["ok"] is False
    assert over_cap["error"] == "ValidationError"


def test_artifact_writes_are_immutable_and_conflicts_are_rejected(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    first = _call(
        on, "evaluation_artifact",
        {"run_id": "run-1", "artifact_id": "a1", "content": "alpha"},
    )
    assert first["data"]["inserted"] is True

    same = _call(
        on, "evaluation_artifact",
        {"run_id": "run-1", "artifact_id": "a1", "content": "alpha"},
    )
    assert same["data"]["inserted"] is False  # identical retry is idempotent

    conflict = _call(
        on, "evaluation_artifact",
        {"run_id": "run-1", "artifact_id": "a1", "content": "beta"},
    )
    assert conflict["ok"] is False
    assert conflict["error"] == "ValueError"

    # The stored bytes are still the original ones: no overwrite and no rehash.
    check = _call(
        on, "evaluation_check",
        {"run_id": "run-1", "artifact_id": "a1",
         "expected_sha256": hashlib.sha256(b"alpha").hexdigest()},
    )
    assert check["data"]["passed"] is True

    tampered = _call(
        on, "evaluation_check",
        {"run_id": "run-1", "artifact_id": "a1",
         "expected_sha256": hashlib.sha256(b"beta").hexdigest()},
    )
    assert tampered["data"]["passed"] is False
    assert tampered["data"]["checks"]["hash_matches"] is False


def test_evaluation_check_rejects_an_unknown_artifact(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    result = _call(
        on, "evaluation_check",
        {"run_id": "run-1", "artifact_id": "missing",
         "expected_sha256": hashlib.sha256(b"x").hexdigest()},
    )
    assert result["ok"] is False
    assert result["error"] == "ValueError"


def test_evaluation_check_exact_json_matches_is_structural(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    content = json.dumps({"a": 1, "b": [2, 3]}, indent=2)
    _call(on, "evaluation_artifact", {"run_id": "run-1", "artifact_id": "j1", "content": content})
    digest = hashlib.sha256(content.encode()).hexdigest()

    same = _call(
        on, "evaluation_check",
        {"run_id": "run-1", "artifact_id": "j1", "expected_sha256": digest,
         "expected_json": {"b": [2, 3], "a": 1}},
    )
    assert same["data"]["passed"] is True
    assert same["data"]["checks"]["exact_json_matches"] is True

    diff = _call(
        on, "evaluation_check",
        {"run_id": "run-1", "artifact_id": "j1", "expected_sha256": digest,
         "expected_json": {"a": 1, "b": [2, 4]}},
    )
    assert diff["data"]["passed"] is False
    assert diff["data"]["checks"]["exact_json_matches"] is False
    assert diff["data"]["checks"]["hash_matches"] is True


def test_duplicate_event_append_is_idempotent(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    _emit_hooks(on)
    first = _call(on, "evaluation_report", {"session_ids": ["s1"]})["data"]

    _emit_hooks(on)  # identical payloads hit the same keys; append returns False

    second = _call(on, "evaluation_report", {"session_ids": ["s1"]})["data"]
    assert len(first["events"]) == len(HOOK_CASES)
    assert second["events"] == first["events"]


def test_artifact_content_cap_is_one_million_characters(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)

    at_cap = _call(
        on, "evaluation_artifact",
        {"run_id": "run-1", "artifact_id": "cap", "content": "x" * 1_000_000},
    )
    assert at_cap["ok"] is True and at_cap["data"]["inserted"] is True

    over_cap = _call(
        on, "evaluation_artifact",
        {"run_id": "run-1", "artifact_id": "cap2", "content": "x" * 1_000_001},
    )
    assert over_cap["ok"] is False
    assert over_cap["error"] == "ValidationError"


# --- upstream plugin gaps: strict xfails, not vendored fixes --------------------
#
# The pinned plugin is catalog data. These tests record behaviour it does not provide and
# are strict xfails: the suite goes red if an upstream fix lands without the pin and this
# test being updated. A fix needs an upstream commit, a new catalog sha, and a fresh snapshot
# in the same change — patching the fixture would change the pin and invalidate the entry.
#
# Upstream has no issues/PRs (GitHub API checked 2026-12-19), so each finding points at the
# pinned file until an issue is filed upstream.

UPSTREAM_REPO = "https://github.com/1anter/hermes-research-plugins"
UPSTREAM_PIN = "48befeaf71f0bfed7916553d1a511c81a37a9c4b"


@pytest.mark.xfail(
    strict=True,
    raises=KeyError,
    reason=(
        "Upstream D1 (plugin-edge-findings.md): with observe_usage=false, evaluation_report "
        "returns an empty report with no collection-enabled signal "
        "(plugins/evaluation-ledger/__init__.py:47-57, 63-64, 84-87), so an empty report is "
        "indistinguishable from 'no events'. Expected: collection_enabled=false (or an "
        "equivalent explicit disabled marker) when observation is off. Needs an upstream fix "
        f"+ new pin ({UPSTREAM_REPO}@{UPSTREAM_PIN}); no upstream issue exists "
        "(0 issues/PRs as of 2026-12-19). Remove this marker when the pin moves."
    ),
)
def test_report_states_when_collection_is_disabled(ledger, plugin_data):
    off = _registered(ledger, plugin_data, observe_usage=False)
    _emit_hooks(off)  # disabled collection must not write
    data = _call(off, "evaluation_report", {"session_ids": ["s1"]})["data"]
    assert data["collection_enabled"] is False


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "Upstream D2: the post_api_request callback calls observe() without catching, and "
        "append() raises ValueError('conflicting event') when the same "
        "digest([kind,session,correlation]) key exists with different metadata "
        "(plugins/evaluation-ledger/__init__.py:14-21, 44, 86-87). A reused correlation id "
        "with different metadata (e.g. api_call_count) therefore raises out of a hook, "
        "contradicting the report's 'callbacks are best-effort' contract. Expected: skip/return "
        "False on conflict, or a stable retry discriminator. Upstream fix + new pin: "
        f"{UPSTREAM_REPO}@{UPSTREAM_PIN}; no upstream issue exists. "
        "Remove this marker when the pin moves."
    ),
)
def test_reused_correlation_with_different_metadata_does_not_raise(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    base = {
        "session_id": "s1",
        "api_request_id": "req-1",
        "model": "gpt-test",
        "provider": "openai",
        "status_code": 200,
    }
    usage = {"input_tokens": 1, "output_tokens": 1}
    for callback in on.hooks["post_api_request"]:
        callback("post_api_request", **base, usage=usage, api_call_count=1)
        # Same correlation key (kind/session/api_request_id), different metadata.
        callback("post_api_request", **base, usage=usage, api_call_count=2)
    data = _call(on, "evaluation_report", {"session_ids": ["s1"]})["data"]
    assert len(data["events"]) == 1


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Upstream D3: evaluation_check's schema uses '^[0-9a-f]{64}$' "
        "(plugins/evaluation-ledger/__init__.py:61), so a valid uppercase SHA-256 is rejected "
        "with a schema error instead of a mismatch. Expected: accept [0-9a-fA-F]{64} and "
        "normalize to lowercase before comparison. Upstream fix + new pin: "
        f"{UPSTREAM_REPO}@{UPSTREAM_PIN}; no upstream issue exists. "
        "Remove this marker when the pin moves."
    ),
)
def test_evaluation_check_accepts_an_uppercase_sha256(ledger, plugin_data):
    on = _registered(ledger, plugin_data, observe_usage=True)
    _write_artifacts(on)
    result = _call(
        on,
        "evaluation_check",
        {
            "run_id": "run-1",
            "artifact_id": "a1",
            "expected_sha256": hashlib.sha256(b"alpha").hexdigest().upper(),
        },
    )
    assert result["ok"] is True and result["data"]["passed"] is True
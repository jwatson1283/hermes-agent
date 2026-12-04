"""Tests for the hermes-time-machine plugin.

Covers the bundled plugin at ``plugins/hermes-time-machine/``:

  * ``policy``: risk scoring for risky vs safe commands.
  * ``snapshot``: create/restore fidelity, id validation, path-traversal refusal.
  * ``handlers``: checkpoint create/list/restore/fork.
  * ``guard``: hook gating (risky vs safe, mutation once per turn).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "plugins" / "hermes-time-machine"


def _load_package():
    spec = importlib.util.spec_from_file_location(
        "hermes_time_machine",
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "hermes_time_machine"
    sys.modules["hermes_time_machine"] = module
    spec.loader.exec_module(module)
    return module


PKG = _load_package()


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    data_dir = tmp_path / "data"
    monkeypatch.setenv("ATM_DATA_DIR", str(data_dir))
    yield tmp_path


@pytest.fixture
def pkg(_isolate_env):
    PKG.guard._reset_for_tests()
    tmp = _isolate_env
    workspace = tmp / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("v1", encoding="utf-8")
    (workspace / "notes.txt").write_text("hello", encoding="utf-8")
    PKG.handlers.configure(
        {
            "workspace": str(workspace),
            "auto_checkpoint": True,
            "risk_threshold": 0.6,
            "max_snapshot_mb": 50,
            "retention": 5,
        }
    )
    PKG._test_workspace = workspace
    return PKG


def test_policy_risky(pkg):
    risky, reasons = pkg.policy.evaluate(
        "terminal", {"command": "git push --force"}, pkg._test_workspace, []
    )
    assert risky >= 0.9
    assert reasons


def test_policy_safe(pkg):
    safe, _ = pkg.policy.evaluate(
        "terminal", {"command": "ls -la"}, pkg._test_workspace, []
    )
    assert safe == 0.0


def test_checkpoint_and_rewind(pkg):
    created = json.loads(pkg.handlers.atm_checkpoint({"label": "before"}))
    assert created["ok"] is True

    ws = pkg._test_workspace
    (ws / "app.py").write_text("v2", encoding="utf-8")
    (ws / "new.txt").write_text("new", encoding="utf-8")

    preview = json.loads(pkg.handlers.atm_rewind({"confirm": False}))
    assert preview["preview"] is True

    restored = json.loads(pkg.handlers.atm_rewind({"confirm": True}))
    assert restored["ok"] is True
    assert (ws / "app.py").read_text(encoding="utf-8") == "v1"
    assert not (ws / "new.txt").exists()


def test_irreversible_effect_blocks_rewind(pkg):
    created = json.loads(pkg.handlers.atm_checkpoint({"label": "before"}))
    checkpoint_id = created["checkpoint"]["id"]

    pkg.storage.append_jsonl(
        pkg.storage.effects_path(),
        {
            "ts": pkg.storage.now_iso(),
            "kind": "git_push",
            "reversible": False,
            "reason": "test",
            "checkpoint_id": checkpoint_id,
        },
    )

    blocked = json.loads(
        pkg.handlers.atm_rewind({"checkpoint_id": checkpoint_id, "confirm": True})
    )
    assert blocked["ok"] is False
    assert "Irreversible" in blocked["error"]

    allowed = json.loads(
        pkg.handlers.atm_rewind(
            {
                "checkpoint_id": checkpoint_id,
                "confirm": True,
                "allow_irreversible": True,
            }
        )
    )
    assert allowed["ok"] is True


def test_fork(pkg):
    json.loads(pkg.handlers.atm_checkpoint({"label": "base"}))
    forked = json.loads(pkg.handlers.atm_fork({"name": "alt"}))
    assert forked["ok"] is True
    path = Path(forked["path"])
    assert path.is_dir()
    assert (path / "app.py").read_text(encoding="utf-8") == "v1"


def test_invalid_checkpoint_id_rejected(pkg):
    assert pkg.handlers._load("../../etc") is None
    assert pkg.handlers._load("ckpt_20260101T000000_ZZZZZZZZ") is None
    result = json.loads(
        pkg.handlers.atm_rewind({"checkpoint_id": "../../etc", "confirm": True})
    )
    assert result["ok"] is False


def test_extract_refuses_path_traversal(pkg):
    root = pkg._test_workspace.parent
    archive = root / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("../escaped.txt")
        data = b"owned"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))

    destination = root / "dest"
    with pytest.raises((pkg.snapshot.SnapshotError, tarfile.TarError)):
        pkg.snapshot._extract(archive, destination)
    assert not (root / "escaped.txt").exists()


def test_hook_checkpoints_only_risky_calls(pkg):
    before = len(pkg.handlers._all_manifests())
    pkg.guard.pre_tool_call(
        tool_name="terminal", args={"command": "ls"}, session_id="s1"
    )
    assert len(pkg.handlers._all_manifests()) == before

    pkg.guard.pre_tool_call(
        tool_name="terminal", args={"command": "git push origin main"}, session_id="s1"
    )
    assert len(pkg.handlers._all_manifests()) == before + 1


def test_mutation_checkpoint_once_per_turn(pkg):
    before = len(pkg.handlers._all_manifests())

    pkg.guard.pre_tool_call(
        tool_name="write_file",
        args={"path": str(pkg._test_workspace / "app.py")},
        turn_id="turn-1",
    )
    assert len(pkg.handlers._all_manifests()) == before + 1

    pkg.guard.pre_tool_call(
        tool_name="patch",
        args={"path": str(pkg._test_workspace / "app.py")},
        turn_id="turn-1",
    )
    assert len(pkg.handlers._all_manifests()) == before + 1

    pkg.guard.pre_tool_call(
        tool_name="write_file",
        args={"path": str(pkg._test_workspace / "app.py")},
        turn_id="turn-2",
    )
    assert len(pkg.handlers._all_manifests()) == before + 2

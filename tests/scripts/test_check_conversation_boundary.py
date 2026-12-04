"""Behavioral tests for the conversation boundary guard."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "check_conversation_boundary.py"


def _run(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        capture_output=True,
        text=True,
        check=False,
    )


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_clean_root_passes(tmp_path):
    _write(tmp_path, {
        "gateway/thing.py": "from hermes_state_store import conversation_store\n",
        "hermes_state_store.py": "def open_conversation_store():\n    ...\n",
    })

    result = _run(tmp_path)

    assert result.returncode == 0, result.stdout
    assert "conversation boundary ok" in result.stdout


@pytest.mark.parametrize("source", [
    "import hermes_state\n",
    "from hermes_state import SessionDB\n",
    "from hermes_state.sessiondb import SessionDB\n",
])
def test_legacy_shim_import_outside_the_shim_fails(tmp_path, source):
    _write(tmp_path, {"gateway/thing.py": source})

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "hermes_state is imported outside the shim" in result.stdout


def test_shim_modules_may_import_the_shim(tmp_path):
    _write(tmp_path, {
        "hermes_state.py": "import hermes_state\n",
        "hermes_state_registry.py": "import hermes_state\n",
        "hermes_state_store.py": "import hermes_state\n",
    })

    assert _run(tmp_path).returncode == 0


def test_documented_exception_may_import_the_shim(tmp_path):
    _write(tmp_path, {"agent/conversation_compression.py": "import hermes_state\n"})

    result = _run(tmp_path)

    assert result.returncode == 0, result.stdout
    assert "2 documented exception(s)" in result.stdout


def test_exception_for_a_file_that_stopped_importing_warns(tmp_path):
    _write(tmp_path, {"agent/conversation_compression.py": "from hermes_state_store import conversation_store\n"})

    result = _run(tmp_path)

    assert result.returncode == 0, result.stdout
    assert "no longer imports hermes_state" in result.stdout


@pytest.mark.parametrize("source", [
    "from hermes_state_store import SqliteConversationStore\ns = SqliteConversationStore(db_path='state.db')\n",
    "import hermes_state_store as h\ns = h.open_conversation_store(p)\n",
    "from hermes_state_store import open_store\ns = open_store(p)\n",
])
def test_store_opened_without_the_door_fails(tmp_path, source):
    _write(tmp_path, {"gateway/thing.py": source})

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "opened without the door" in result.stdout


def test_the_door_and_the_storage_layer_may_open_stores(tmp_path):
    _write(tmp_path, {
        "hermes_state_store.py": "def open_store(p):\n    ...\nstore = open_store(p)\n",
        "persistence_assembly.py": "from hermes_state_store import open_conversation_store\n",
        "persistence/conversation/sessions.py": "store = open_conversation_store(p)\n",
    })

    assert _run(tmp_path).returncode == 0


def test_tests_may_open_stores_by_hand(tmp_path):
    _write(tmp_path, {
        "tests/gateway/test_thing.py": "from hermes_state_store import open_conversation_store\n",
    })

    assert _run(tmp_path).returncode == 0


def test_a_sibling_worktree_is_not_scanned(tmp_path):
    # A worktree is a full checkout: scanning it reported the same import twice from a path that is not
    # first-party source in this tree.
    _write(tmp_path, {".worktrees/t_123/gateway/thing.py": "import hermes_state\n"})

    assert _run(tmp_path).returncode == 0


def test_default_root_is_this_checkout():
    result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout

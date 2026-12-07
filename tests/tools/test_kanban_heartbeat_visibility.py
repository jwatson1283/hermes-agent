"""Auto-heartbeat failures must be visible, not silent (#151943 F2).

``heartbeat_current_worker_from_env`` is the only board-liveness write an agent
turn makes as a side effect of activity. When it fails silently, the board
shows a worker that never beats — indistinguishable from a wedged interpreter.
The delegated-child suppression and the board-fence refusal are pinned in
``tests/tools/test_delegate_kanban_isolation.py``; these cover the remaining
failure paths: a per-op sqlite error (e.g. ``database is locked``) and a
board-bridge/connect failure. Each must warn exactly once (then drop to DEBUG
so a chatty failure cannot spam the log).
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3

import pytest

from tools import kanban_tools


@pytest.fixture
def heartbeat_env(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_hbvis")
    monkeypatch.setattr(kanban_tools, "_is_delegated_child_context", lambda: False)
    monkeypatch.setattr(kanban_tools, "_is_dispatcher_owned_worker", lambda: True)
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_last_attempt", 0.0)
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_error_warned", False)
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_fence_warned", False)
    return kanban_tools


def _warnings(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "auto-heartbeat" in r.getMessage()
    ]


def _allow_next_attempt(monkeypatch):
    # The 60 s throttle window is stamped before the failing writes; reset it
    # so the second call reaches the failure path again.
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_last_attempt", 0.0)


class _LockedKB:
    def heartbeat_claim(self, conn, tid, claimer=None):
        raise sqlite3.OperationalError("database is locked")


def test_sqlite_locked_op_warns_once_not_silent(heartbeat_env, monkeypatch, caplog):
    @contextlib.contextmanager
    def fake_board(*args, **kwargs):
        yield (_LockedKB(), None)

    monkeypatch.setattr(kanban_tools, "_board", fake_board)

    with caplog.at_level(logging.WARNING, logger="tools.kanban_tools"):
        assert heartbeat_env.heartbeat_current_worker_from_env() is False
        warned = _warnings(caplog)
        assert len(warned) == 1
        assert "t_hbvis" in warned[0].getMessage()
        assert isinstance(warned[0].exc_info[1], sqlite3.OperationalError)
        assert heartbeat_env._auto_heartbeat_error_warned is True

        _allow_next_attempt(monkeypatch)
        assert heartbeat_env.heartbeat_current_worker_from_env() is False
        # Second failure: DEBUG only, no second warning.
        assert len(_warnings(caplog)) == 1


def test_board_bridge_failure_warns_once_not_silent(heartbeat_env, monkeypatch, caplog):
    @contextlib.contextmanager
    def boom_board(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
        yield  # pragma: no cover - contextmanager protocol

    monkeypatch.setattr(kanban_tools, "_board", boom_board)

    with caplog.at_level(logging.WARNING, logger="tools.kanban_tools"):
        assert heartbeat_env.heartbeat_current_worker_from_env() is False
        warned = _warnings(caplog)
        assert len(warned) == 1
        assert "t_hbvis" in warned[0].getMessage()
        assert "bridge" in warned[0].getMessage()

        _allow_next_attempt(monkeypatch)
        assert heartbeat_env.heartbeat_current_worker_from_env() is False
        assert len(_warnings(caplog)) == 1

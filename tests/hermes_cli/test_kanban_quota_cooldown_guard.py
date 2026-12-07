"""Quota-window propagation: worker result -> run metadata -> respawn guard (#151943).

The fixed rate-limit cooldown (300 s) must not respawn a card against a provider
daily-quota window the worker already declared. The reclaim sweep copies the window
from the ``worker_result`` event into the run metadata; the guard extends its hold.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _seed_rate_limited(conn, tid, *, metadata=None, ended_at=5_000_000):
    kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    conn.execute(
        "UPDATE task_runs SET outcome='rate_limited', status='rate_limited', "
        "ended_at=?, metadata=? WHERE id=?",
        (ended_at, json.dumps(metadata or {}), run_id),
    )
    conn.execute(
        "UPDATE tasks SET status='ready', current_run_id=NULL, "
        "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
        "last_failure_error=? WHERE id=?",
        ("pid 1 exited rate-limited (quota wall) — requeued", tid),
    )
    conn.commit()
    return run_id


def _exited_status(code: int) -> int:
    return code << 8


class TestDispatchWallClockDefault:
    """B2 (#151943): a task with no explicit max_runtime_seconds is still bounded by
    kanban.dispatch_max_attempt_seconds (default 3600, env-overridable, 0 disables)."""

    def _seed_aged_run(self, conn, *, age_seconds: int = 7200) -> str:
        import time as _time

        tid = kb.create_task(conn, title="aged", assignee="a")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
        kbd._set_worker_pid(conn, tid, 424242)
        started = int(_time.time()) - age_seconds
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET worker_started_at=?, started_at=? WHERE id=?",
                (1, started, tid),
            )
            conn.execute(
                "UPDATE task_runs SET started_at=? WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)",
                (started, tid),
            )
        return tid

    def test_default_wall_clock_times_out_aged_attempt(self, kanban_home, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_DISPATCH_MAX_ATTEMPT_SECONDS", "60")
        with kbc.connect() as conn:
            tid = self._seed_aged_run(conn)
            assert tid in kbd.enforce_max_runtime(conn, signal_fn=lambda *_: None)
            payload = conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='timed_out'", (tid,)
            ).fetchone()
        assert payload is not None
        meta = json.loads(payload["payload"])
        assert meta["limit_seconds"] == 60
        assert meta["limit_source"] == "dispatch_default"

    def test_wall_clock_zero_disables_default(self, kanban_home, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_DISPATCH_MAX_ATTEMPT_SECONDS", "0")
        with kbc.connect() as conn:
            tid = self._seed_aged_run(conn)
            assert kbd.enforce_max_runtime(conn, signal_fn=lambda *_: None) == []

    def test_recent_attempt_survives_default(self, kanban_home, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_DISPATCH_MAX_ATTEMPT_SECONDS", "3600")
        with kbc.connect() as conn:
            tid = self._seed_aged_run(conn, age_seconds=30)
            assert kbd.enforce_max_runtime(conn, signal_fn=lambda *_: None) == []

    def test_resolver_precedence(self, monkeypatch):
        monkeypatch.delenv("HERMES_KANBAN_DISPATCH_MAX_ATTEMPT_SECONDS", raising=False)
        assert kb._dispatch_wall_clock_limit(None, default=7) == (7, "dispatch_default")
        assert kb._dispatch_wall_clock_limit(99, default=7) == (99, "task")
        monkeypatch.setenv("HERMES_KANBAN_DISPATCH_MAX_ATTEMPT_SECONDS", "0")
        assert kb._resolve_dispatch_max_attempt_seconds() == 0
        monkeypatch.setenv("HERMES_KANBAN_DISPATCH_MAX_ATTEMPT_SECONDS", "123")
        assert kb._resolve_dispatch_max_attempt_seconds() == 123


def test_spawned_worker_records_quota_window_event(kanban_home, monkeypatch):
    """The spawned CLI worker path appends the same worker_result event the managed
    path records, so the reclaim sweep can propagate the window either way."""
    from hermes_cli.cli_single_query import _record_kanban_quota_result

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quota-spawned", assignee="a")
        claimed = kb.claim_task(conn, tid)
        run_id = claimed.current_run_id
        conn.commit()
    db_files = list(kanban_home.rglob("*.db"))
    assert db_files, "expected the fixture board DB under the isolated home"
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_files[0]))
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock or "")

    _record_kanban_quota_result({
        "failure_reason": "rate_limit",
        "quota_retry_after_seconds": 32400.0,
        "quota_exhausted": True,
    }, 75)
    # Non-75 exits record nothing.
    _record_kanban_quota_result({"quota_retry_after_seconds": 5.0}, 1)

    with kbc.connect() as conn:
        rows = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='worker_result'",
            (tid,),
        ).fetchall()
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["quota_retry_after_seconds"] == 32400.0
    assert payload["exit_code"] == 75


def test_guard_holds_for_declared_retry_after(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quota-guard", assignee="a")
        _seed_rate_limited(conn, tid, metadata={"quota_retry_after_seconds": 32400.0})

        # Past the fixed 300 s cooldown but inside the declared 9 h window: still held.
        monkeypatch.setattr(kb.time, "time", lambda: now + 400)
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
        monkeypatch.setattr(kb.time, "time", lambda: now + 32_000)
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"

        # Window lifted: probe again (and not trapped by blocker_auth).
        monkeypatch.setattr(kb.time, "time", lambda: now + 32_500)
        assert kbd.check_respawn_guard(conn, tid) is None


def test_guard_holds_until_resets_at(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quota-resets", assignee="a")
        _seed_rate_limited(conn, tid, metadata={"resets_at": float(now + 3600)})

        monkeypatch.setattr(kb.time, "time", lambda: now + 400)
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
        monkeypatch.setattr(kb.time, "time", lambda: now + 3700)
        assert kbd.check_respawn_guard(conn, tid) is None


def test_guard_ignores_bogus_huge_window_past_cap(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quota-bogus", assignee="a")
        _seed_rate_limited(conn, tid, metadata={"quota_retry_after_seconds": 1e12})

        # Capped at 7 days: eight days after the run the guard releases.
        monkeypatch.setattr(kb.time, "time", lambda: now + 8 * 86400)
        assert kbd.check_respawn_guard(conn, tid) is None


def test_reclaim_copies_quota_window_into_run_metadata(kanban_home, monkeypatch):
    """A dead worker that exited 75 with a recorded window books it on the run."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quota-reclaim", assignee="a", max_retries=5)
        claimed = kb.claim_task(conn, tid)
        run_id = claimed.current_run_id
        host = kb._claimer_id().split(":", 1)[0]
        pid = 71000
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
        kb._append_event(conn, tid, "worker_result", {
            "pid": pid, "exit_code": 75, "quota_retry_after_seconds": 32400.0,
            "failure_resets_at": 5_100_000.0, "quota_exhausted": True,
        }, run_id=run_id)
        conn.commit()

        kbd._record_worker_exit(pid, _exited_status(75))  # raw WIFEXITED wait status
        crashed = kbd.detect_crashed_workers(conn)
        assert tid not in crashed  # rate-limited requeue is not a failure

        run = conn.execute(
            "SELECT outcome, metadata FROM task_runs WHERE id=?", (run_id,)
        ).fetchone()
        assert run["outcome"] == "rate_limited"
        meta = json.loads(run["metadata"])
        assert meta["quota_retry_after_seconds"] == 32400.0
        assert meta["resets_at"] == 5_100_000.0
        assert meta["quota_exhausted"] is True

        task = kb.get_task(conn, tid)
        assert task.consecutive_failures == 0
